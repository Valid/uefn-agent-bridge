"""Install and use the bridge from a regular Python environment."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from importlib import resources
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

from . import BridgeError, ConnectionFailed, UEFNBridge, __version__
from .bridge.updates import BACKUP_DIR_NAME, UpdateError, content_digest, parse_manifest, parse_version


def _project_root(path: str) -> Path | None:
    root = Path(path).expanduser().resolve()
    if root.is_dir() and (any(root.glob("*.uefnproject")) or (root / "Content").is_dir()):
        return root
    return None


def _checkout_containing(path: Path) -> Path | None:
    for parent in (path, *path.parents):
        if (parent / ".git").exists() and (parent / "bridge" / "release.json").is_file():
            return parent
    return None


def _backup_dir(bridge_dir: Path, old_version: str) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = bridge_dir / BACKUP_DIR_NAME / f"{old_version}-{stamp}"
    candidate = base
    suffix = 1
    while candidate.exists():
        suffix += 1
        candidate = Path(f"{base}-{suffix}")
    return candidate


def _install(project: str, auto_start: bool, force: bool) -> int:
    root = _project_root(project)
    if root is None:
        print("PROJECT must contain a *.uefnproject file or a Content/ folder", file=sys.stderr)
        return 2
    checkout = _checkout_containing(root)
    if checkout is not None:
        print(f"{root} is inside the bridge git checkout {checkout}; use git pull", file=sys.stderr)
        return 1

    source = resources.files("uefn_agent_bridge.bridge")
    try:
        manifest_bytes = source.joinpath("release.json").read_bytes()
        manifest = parse_manifest(manifest_bytes)
        files = {name: source.joinpath(name).read_bytes() for name in manifest["files"]}
        for name, data in files.items():
            if content_digest(data) != manifest["files"][name]:
                raise UpdateError(f"{name} does not match the packaged release manifest")
    except (OSError, UpdateError) as exc:
        print(f"Cannot install bridge: {exc}", file=sys.stderr)
        return 1

    bridge_dir = root / "Content" / "Python" / "bridge"
    previous = bridge_dir / "release.json"
    old_version = "unknown"
    if previous.is_file():
        try:
            old_version = parse_manifest(previous.read_bytes())["version"]
        except (OSError, UpdateError) as exc:
            print(f"Cannot read installed release.json: {exc}", file=sys.stderr)
            return 1
        if parse_version(old_version) > parse_version(manifest["version"]) and not force:
            print(f"Installed bridge {old_version} is newer than packaged {manifest['version']}; use --force to replace it", file=sys.stderr)
            return 1

    python_dir = bridge_dir.parent
    try:
        python_dir.mkdir(parents=True, exist_ok=True)
        bridge_dir.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".bridge-install-", dir=python_dir) as staged:
            stage = Path(staged)
            for name, data in (*files.items(), ("release.json", manifest_bytes)):
                (stage / name).write_bytes(data)
                if name != "release.json" and content_digest((stage / name).read_bytes()) != manifest["files"][name]:
                    raise UpdateError(f"{name} did not copy correctly")

            names = [*files, "release.json"]
            existing = [name for name in names if (bridge_dir / name).is_file()]
            backup = _backup_dir(bridge_dir, old_version) if existing else None
            if backup is not None:
                backup.mkdir(parents=True)
                for name in existing:
                    shutil.copy2(bridge_dir / name, backup / name)

            replaced = []
            try:
                for name in names:
                    os.replace(stage / name, bridge_dir / name)
                    replaced.append(name)
                    if name != "release.json" and content_digest((bridge_dir / name).read_bytes()) != manifest["files"][name]:
                        raise UpdateError(f"{name} did not copy correctly")
            except (OSError, UpdateError):
                for name in replaced:
                    saved = backup / name if backup else None
                    if saved is not None and saved.is_file():
                        shutil.copy2(saved, bridge_dir / name)
                    else:
                        (bridge_dir / name).unlink(missing_ok=True)
                raise
    except (OSError, UpdateError) as exc:
        print(f"Cannot install bridge: {exc}", file=sys.stderr)
        return 1

    print(f"Installed bridge {manifest['version']} ({len(files)} files) to {bridge_dir}")
    if auto_start:
        init = python_dir / "init_unreal.py"
        startup = files["startup.py"]
        try:
            existing_init = init.read_bytes() if init.exists() else None
            if existing_init is not None and existing_init != startup and not force:
                print(f"{init} already differs from bridge/startup.py; bridge files are installed. Use --force to replace it", file=sys.stderr)
                return 1
            if existing_init != startup:
                init.write_bytes(startup)
        except OSError as exc:
            print(f"Bridge files are installed, but could not write {init}: {exc}", file=sys.stderr)
            return 1
        print("Next step: restart UEFN")
    else:
        print("Next step: In UEFN enable Python Editor Scripting, then Tools > Execute Python Script > Content/Python/bridge/server.py")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="uefn-agent-bridge")
    parser.add_argument("--version", action="store_true", help="print the packaged version")
    commands = parser.add_subparsers(dest="command")
    install = commands.add_parser("install", help="copy bridge files into a UEFN project")
    install.add_argument("project", metavar="PROJECT")
    install.add_argument("--auto-start", action="store_true")
    install.add_argument("--force", action="store_true")
    status = commands.add_parser("status", help="query the running bridge")
    status.add_argument("--host", default="127.0.0.1")
    status.add_argument("--port", type=int, default=9210)
    call = commands.add_parser("call", help="run a bridge command")
    call.add_argument("bridge_command", metavar="COMMAND")
    call.add_argument("params_json", metavar="PARAMS_JSON", nargs="?", default="{}",
                      help="JSON object, @path to a UTF-8 JSON file, or - for stdin")
    call.add_argument("--host", default="127.0.0.1")
    call.add_argument("--port", type=int, default=9210)
    call.add_argument("--timeout", type=float, default=0)
    args = parser.parse_args(argv)

    if args.version:
        print(__version__)
        return 0
    if args.command == "install":
        return _install(args.project, args.auto_start, args.force)
    if args.command is None:
        parser.print_usage(sys.stderr)
        return 2
    if args.command == "call":
        try:
            source = args.params_json
            if source.startswith("@"):
                source = Path(source[1:]).read_text(encoding="utf-8-sig")
            elif source == "-":
                source = sys.stdin.read().removeprefix("\ufeff")
            params = json.loads(source)
        except (OSError, UnicodeError) as exc:
            print(f"Cannot read PARAMS_JSON: {exc}", file=sys.stderr)
            return 2
        except json.JSONDecodeError as exc:
            print(f"PARAMS_JSON must be a JSON object: {exc}", file=sys.stderr)
            return 2
        if not isinstance(params, dict):
            print("PARAMS_JSON must be a JSON object", file=sys.stderr)
            return 2
    try:
        if args.command == "status":
            result = UEFNBridge(host=args.host, port=args.port).status()
        else:
            result = UEFNBridge(host=args.host, port=args.port).run(
                args.bridge_command, timeout_s=args.timeout, **params
            )
    except ConnectionFailed as exc:
        print(f"Connection failed: {exc}", file=sys.stderr)
        return 1
    except BridgeError as exc:
        print(json.dumps(exc.envelope) if exc.envelope else str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
