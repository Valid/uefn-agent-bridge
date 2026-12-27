"""Tests for the package and local command line interface."""

from __future__ import annotations

import contextlib
import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bridge.updates import BACKUP_DIR_NAME, content_digest
from uefn_agent_bridge import __version__, BridgeError, ConnectionFailed, UEFNBridge
from uefn_agent_bridge import cli


REPO = Path(__file__).resolve().parents[1]
MANIFEST = json.loads((REPO / "bridge" / "release.json").read_text(encoding="utf-8"))


class CLITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / "MyProject"
        self.project.mkdir()
        (self.project / "MyProject.uefnproject").touch()
        self.bridge_dir = self.project / "Content" / "Python" / "bridge"

    def run_cli(self, *args):
        output = io.StringIO()
        error = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
            code = cli.main(list(args))
        return code, output.getvalue(), error.getvalue()

    def test_checkout_import_and_version(self):
        self.assertEqual(__version__, MANIFEST["version"])
        self.assertEqual(UEFNBridge.__name__, "UEFNBridge")

    def test_install_copies_manifest_files_with_matching_digests(self):
        code, output, error = self.run_cli("install", str(self.project))
        self.assertEqual((code, error), (0, ""))
        self.assertIn(MANIFEST["version"], output)
        self.assertEqual(json.loads((self.bridge_dir / "release.json").read_text()), MANIFEST)
        for name, digest in MANIFEST["files"].items():
            with self.subTest(name=name):
                self.assertEqual(content_digest((self.bridge_dir / name).read_bytes()), digest)

    def test_install_requires_project_marker(self):
        other = Path(self.tmp.name) / "empty"
        other.mkdir()
        code, _, error = self.run_cli("install", str(other))
        self.assertEqual(code, 2)
        self.assertIn("uefnproject", error)
        self.assertFalse((other / "Content" / "Python").exists())

    def test_install_backs_up_older_files(self):
        self.bridge_dir.mkdir(parents=True)
        (self.bridge_dir / "server.py").write_bytes(b"old server\n")
        (self.bridge_dir / "release.json").write_text(json.dumps({"version": "0.7.0", "files": {"server.py": "a" * 64}}))
        code, _, error = self.run_cli("install", str(self.project))
        self.assertEqual((code, error), (0, ""))
        backups = list((self.bridge_dir / BACKUP_DIR_NAME).glob("0.7.0-*/server.py"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), b"old server\n")
        self.assertEqual(json.loads((self.bridge_dir / "release.json").read_text()), MANIFEST)

    def test_install_refuses_newer_version_without_force(self):
        self.bridge_dir.mkdir(parents=True)
        (self.bridge_dir / "release.json").write_text(json.dumps({"version": "9.0.0", "files": {"server.py": "a" * 64}}))
        code, _, error = self.run_cli("install", str(self.project))
        self.assertEqual(code, 1)
        self.assertIn("newer", error)
        self.assertFalse((self.bridge_dir / "server.py").exists())
        code, _, error = self.run_cli("install", str(self.project), "--force")
        self.assertEqual((code, error), (0, ""))

    def test_install_refuses_bridge_checkout(self):
        checkout = Path(self.tmp.name) / "checkout"
        (checkout / ".git").mkdir(parents=True)
        (checkout / "bridge").mkdir()
        (checkout / "bridge" / "release.json").write_text("{}")
        project = checkout / "project"
        project.mkdir()
        (project / "Content").mkdir()
        code, _, error = self.run_cli("install", str(project))
        self.assertEqual(code, 1)
        self.assertIn("git pull", error)
        self.assertFalse((project / "Content" / "Python").exists())

    def test_digest_mismatch_preserves_existing_files(self):
        self.bridge_dir.mkdir(parents=True)
        (self.bridge_dir / "server.py").write_bytes(b"old server\n")
        source = Path(self.tmp.name) / "tampered-package"
        source.mkdir()
        (source / "release.json").write_text(json.dumps(MANIFEST))
        for name in MANIFEST["files"]:
            (source / name).write_bytes((REPO / "bridge" / name).read_bytes())
        (source / "server.py").write_bytes(b"tampered\n")
        with mock.patch.object(cli.resources, "files", return_value=source):
            code, _, error = self.run_cli("install", str(self.project))
        self.assertEqual(code, 1)
        self.assertIn("does not match", error)
        self.assertEqual((self.bridge_dir / "server.py").read_bytes(), b"old server\n")
        self.assertFalse((self.bridge_dir / "release.json").exists())

    def test_auto_start_and_existing_init(self):
        init = self.project / "Content" / "Python" / "init_unreal.py"
        code, output, error = self.run_cli("install", str(self.project), "--auto-start")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(init.read_bytes(), (REPO / "bridge" / "startup.py").read_bytes())
        self.assertIn("restart UEFN", output)
        init.write_text("# custom startup\n")
        code, _, error = self.run_cli("install", str(self.project), "--auto-start")
        self.assertEqual(code, 1)
        self.assertIn("init_unreal.py", error)
        self.assertEqual(init.read_text(), "# custom startup\n")
        self.assertTrue((self.bridge_dir / "server.py").exists())
        code, _, error = self.run_cli("install", str(self.project), "--auto-start", "--force")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(init.read_bytes(), (REPO / "bridge" / "startup.py").read_bytes())

    def test_status_and_call_use_client(self):
        instances = []

        class FakeBridge(UEFNBridge):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.sent = None
                instances.append(self)

            def _post(self, payload, timeout=0):
                self.sent = payload
                return {"ok": True, "route": "python", "result": {"answer": 42}}

        with mock.patch.object(cli, "UEFNBridge", FakeBridge):
            code, output, error = self.run_cli("status", "--host", "localhost", "--port", "9220")
            self.assertEqual((code, error), (0, ""))
            self.assertEqual(json.loads(output), {"answer": 42})
            self.assertEqual(instances[-1].base_url, "http://localhost:9220")
            code, output, error = self.run_cli("call", "actors.list", '{"limit": 3}', "--timeout", "12")
            self.assertEqual((code, error), (0, ""))
            self.assertEqual(json.loads(output), {"answer": 42})
            self.assertEqual(instances[-1].sent["command"], "actors.list")
            self.assertEqual(instances[-1].sent["params"], {"limit": 3})
            self.assertEqual(instances[-1].sent["timeout_s"], 12)

    def test_version_and_invalid_call_params(self):
        code, output, error = self.run_cli("--version")
        self.assertEqual((code, output.strip(), error), (0, MANIFEST["version"], ""))
        code, _, error = self.run_cli("call", "actors.list", "[]")
        self.assertEqual(code, 2)
        self.assertIn("JSON object", error)

    def test_call_reads_inline_file_and_stdin_params(self):
        params = {"code": "print('caf\u00e9')\nprint('done')", "limit": 3}
        path = Path(self.tmp.name) / "params with spaces.json"
        # Windows PowerShell can write UTF-8 files with a BOM.
        path.write_text(json.dumps(params, ensure_ascii=False), encoding="utf-8-sig")
        for source in (json.dumps(params), "@" + str(path), "-"):
            with self.subTest(source=source), mock.patch.object(cli, "UEFNBridge") as bridge:
                bridge.return_value.run.return_value = {"answer": 42}
                with mock.patch.object(cli.sys, "stdin", io.StringIO(json.dumps(params))):
                    code, output, error = self.run_cli("call", "exec", source)
                self.assertEqual((code, error), (0, ""))
                self.assertEqual(json.loads(output), {"answer": 42})
                bridge.return_value.run.assert_called_once_with("exec", timeout_s=0, **params)

    def test_call_rejects_bad_params_before_connecting(self):
        path = Path(self.tmp.name) / "bad.json"
        for text in ("[1]", "null", "{bad"):
            path.write_text(text, encoding="utf-8")
            for source in (text, "@" + str(path), "-"):
                with self.subTest(text=text, source=source), mock.patch.object(cli, "UEFNBridge") as bridge:
                    with mock.patch.object(cli.sys, "stdin", io.StringIO(text)):
                        code, output, error = self.run_cli("call", "exec", source)
                    self.assertEqual((code, output), (2, ""))
                    self.assertIn("JSON object", error)
                    bridge.assert_not_called()

    def test_call_reports_missing_or_unreadable_param_input(self):
        missing = Path(self.tmp.name) / "missing.json"
        for source, patcher in (
            ("@" + str(missing), mock.patch.object(cli.sys, "stdin", io.StringIO())),
            ("-", mock.patch.object(cli.sys, "stdin", **{"read.side_effect": OSError("read failed")})),
        ):
            with self.subTest(source=source), patcher, mock.patch.object(cli, "UEFNBridge") as bridge:
                code, output, error = self.run_cli("call", "exec", source)
            self.assertEqual((code, output), (2, ""))
            self.assertIn("Cannot read PARAMS_JSON", error)
            bridge.assert_not_called()

    def test_call_reports_invalid_utf8_param_file(self):
        path = Path(self.tmp.name) / "bad-encoding.json"
        path.write_bytes(b'{"code": "\xff"}')
        with mock.patch.object(cli, "UEFNBridge") as bridge:
            code, output, error = self.run_cli("call", "exec", "@" + str(path))
        self.assertEqual((code, output), (2, ""))
        self.assertIn("Cannot read PARAMS_JSON", error)
        bridge.assert_not_called()

    def test_connection_and_bridge_errors(self):
        with mock.patch.object(cli.UEFNBridge, "status", side_effect=ConnectionFailed("not running")):
            code, _, error = self.run_cli("status")
        self.assertEqual(code, 1)
        self.assertIn("not running", error)
        envelope = {"ok": False, "error": "bad command", "route": "python"}
        with mock.patch.object(cli.UEFNBridge, "run", side_effect=BridgeError("bad command", envelope=envelope)):
            code, _, error = self.run_cli("call", "missing")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(error), envelope)

    def test_pyproject_version_matches_release_manifest(self):
        text = (REPO / "pyproject.toml").read_text(encoding="utf-8")
        try:
            import tomllib
        except ImportError:
            version = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text).group(1)
        else:
            version = tomllib.loads(text)["project"]["version"]
        self.assertEqual(version, MANIFEST["version"])


if __name__ == "__main__":
    unittest.main()
