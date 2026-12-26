"""UEFN Agent Bridge - HTTP server that runs inside the UEFN editor.

Provides a local REST API so external tools (AI agents, scripts, CI pipelines)
can execute Python inside the editor.  All `unreal.*` calls are routed to the
main editor thread via Slate tick callbacks, keeping things thread-safe.

Start manually:
    Tools > Execute Python Script > select this file

Or auto-start:
    Copy bridge/ folder + startup.py to <Project>/Content/Python/

Docs & source: https://github.com/Valid/uefn-agent-bridge
"""

from __future__ import annotations

import functools
import hashlib
import hmac
import io
import ipaddress
import json
import os
import re
import tempfile

# Store the script path early. __file__ may be absent in Execute Python Script.
try:
    _SCRIPT_PATH = os.path.abspath(__file__)
except NameError:
    _SCRIPT_PATH = ""  # will be set by _discover_script_path()
import queue
import socket
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

# Execute Python Script does not consistently add the script directory to
# sys.path. Resolve it before importing sibling bridge modules.
if not _SCRIPT_PATH:
    import inspect
    for fi in inspect.stack():
        if fi.filename and "server.py" in fi.filename and os.path.isfile(fi.filename):
            _SCRIPT_PATH = os.path.abspath(fi.filename)
            break
if _SCRIPT_PATH:
    _BRIDGE_DIR = os.path.dirname(_SCRIPT_PATH)
    if _BRIDGE_DIR not in sys.path:
        sys.path.insert(0, _BRIDGE_DIR)

import unreal

try:
    from .routes import (
        LEGACY_TOOLSET_NAMES,
        RETIRED_ALIASES,
        TOOLSET_ROUTES,
        UEFN_EXPOSED_TOOLSETS,
        ToolRoute,
        VS,
        _VERSE_TOOLSET,
        adapt_arguments,
        alias_candidates,
        default_deadline_s,
        is_tool_allowed,
        route_candidates,
        short_tool_name,
    )
    from .uefn_tool_policy import (
        POLICY_SNAPSHOTS,
        UEFN_TOOL_POLICY_REVISION,
        check_not_denied,
        check_tool_guards,
    )
    from .safety import _editor_modals, bridge_token, port_owner
    from . import updates
except ImportError:
    # Execute Python Script loads this file outside the bridge package.
    from routes import (  # type: ignore
        LEGACY_TOOLSET_NAMES,
        RETIRED_ALIASES,
        TOOLSET_ROUTES,
        UEFN_EXPOSED_TOOLSETS,
        ToolRoute,
        VS,
        _VERSE_TOOLSET,
        adapt_arguments,
        alias_candidates,
        default_deadline_s,
        is_tool_allowed,
        route_candidates,
        short_tool_name,
    )
    from uefn_tool_policy import (  # type: ignore
        POLICY_SNAPSHOTS,
        UEFN_TOOL_POLICY_REVISION,
        check_not_denied,
        check_tool_guards,
    )
    from safety import _editor_modals, bridge_token, port_owner  # type: ignore
    import updates  # type: ignore

# ── Configuration ──────────────────────────────────────────────────────────

PORT_RANGE_START = 9210
PORT_RANGE_END = 9220
WORKER_BATCH_SIZE = 8          # max commands per tick
REQUEST_TIMEOUT_S = 30.0
MCP_REQUEST_TIMEOUT_S = 120.0
MAX_REQUEST_BYTES = 16 * 1024 * 1024
POLL_SLEEP_S = 0.015           # ~66 Hz polling
HISTORY_CAP = 500              # max entries in command history
LOG_CAP = 300                  # max log ring entries
VERSION = "0.10.2"
EXEC_QUIET_BUDGET_S = 120.0    # exec: Python with no sign of work for this long is stopped
EXEC_MAX_BUDGET_S = 86400.0
EXEC_LONG_NATIVE_S = 1.0       # a native call this long counts as work, whatever it is
EXEC_NATIVE_GRACE_S = 0.05     # a native call this old is waited for, never stopped mid-way
EXEC_WATCH_INTERVAL_S = 0.25
EXEC_REFIRE_S = 5.0            # a script that swallows the stop is stopped again after this
DEFAULT_MCP_URL = os.environ.get(
    "UEFN_MCP_URL", "http://127.0.0.1:8000/mcp"
)

# ── Runtime state ──────────────────────────────────────────────────────────

_http: Optional[HTTPServer] = None
_http_thread: Optional[threading.Thread] = None
_tick_handle: Optional[object] = None
_active_port: int = 0

_work_queue: queue.Queue = queue.Queue()
_results: Dict[str, Any] = {}
_results_lock = threading.Lock()
_pending_tool_calls: Dict[str, Any] = {}
# Native calls whose caller's deadline passed while they were still running.
# They keep the editor busy until they finish; watched for at most this long.
_outlived_tool_calls: Dict[str, Any] = {}
OUTLIVED_WATCH_S = 1800.0
# Requests whose caller timed out, mapped to the job id their late result is kept under.
_abandoned_requests: Dict[str, str] = {}
# Job ids callers gave with their request, by request id, while the request is open.
_rid_jobs: Dict[str, str] = {}
# Late results by job id (guarded by _results_lock), so a caller that timed out can
# collect the outcome instead of sending the command again.
_jobs: Dict[str, dict] = {}
JOB_KEEP_S = 3600.0        # how long a finished job's result is kept
JOB_CAP = 50               # most jobs kept; the oldest finished go first
JOB_WAIT_MAX_S = 60.0      # longest job.result wait_s
JOB_MAX_RESULT_BYTES = 1024 * 1024
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")

_log_lines: List[str] = []
_history: List[dict] = []

_mcp_url: str = DEFAULT_MCP_URL
_mcp_client: Any = None
_mcp_client_lock = threading.Lock()
_toolset_schema_cache: Optional[List[dict]] = None
_verse_changed_since_build = False
_editor_cache: dict = {"error": "Registry has not been read yet"}
_request_serial_lock = threading.Lock()
_http_lifecycle_lock = threading.Lock()

# ── Logging ────────────────────────────────────────────────────────────────


def _log(msg: str, level: str = "info") -> None:
    ts = time.strftime("%H:%M:%S")
    entry = f"[Bridge {ts}] {msg}"
    _log_lines.append(entry)
    while len(_log_lines) > LOG_CAP:
        _log_lines.pop(0)
    {"error": unreal.log_error, "warn": unreal.log_warning}.get(
        level, unreal.log
    )(entry)


# ── Serialisation helpers ──────────────────────────────────────────────────


def to_json_safe(obj: Any) -> Any:
    """Recursively convert Unreal objects into JSON-friendly Python types."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    if isinstance(obj, dict):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    # Geometry
    if isinstance(obj, unreal.Vector):
        return {"x": obj.x, "y": obj.y, "z": obj.z}
    if isinstance(obj, unreal.Rotator):
        return {"pitch": obj.pitch, "yaw": obj.yaw, "roll": obj.roll}
    if isinstance(obj, unreal.Vector2D):
        return {"x": obj.x, "y": obj.y}
    if isinstance(obj, unreal.Transform):
        return {
            "translation": to_json_safe(obj.translation),
            "rotation": to_json_safe(obj.rotation.rotator()),
            "scale": to_json_safe(obj.scale3d),
        }
    # Colour
    if isinstance(obj, (unreal.LinearColor, unreal.Color)):
        return {"r": obj.r, "g": obj.g, "b": obj.b, "a": obj.a}
    # Assets
    if isinstance(obj, unreal.AssetData):
        info: Dict[str, str] = {
            "asset_name": str(obj.asset_name),
            "package_name": str(obj.package_name),
            "package_path": str(obj.package_path),
        }
        if hasattr(obj, "asset_class_path"):
            info["asset_class"] = str(obj.asset_class_path.asset_name)
        elif hasattr(obj, "asset_class"):
            info["asset_class"] = str(obj.asset_class)
        return info
    # Generic unreal objects
    for attr in ("get_path_name", "get_name"):
        fn = getattr(obj, attr, None)
        if fn:
            return str(fn())
    try:
        return str(obj)
    except Exception:
        return repr(obj)


def _rotator(value: Any) -> unreal.Rotator:
    """Build a rotation from the bridge's wire format.

    Rotations arrive as ``[pitch, yaw, roll]`` in degrees, or as the
    ``{"pitch", "yaw", "roll"}`` object that responses return. The positional
    order of ``unreal.Rotator`` is (roll, pitch, yaw), so it is only ever
    constructed by keyword here.
    """
    if isinstance(value, dict):
        unknown = sorted(set(value) - {"pitch", "yaw", "roll"})
        if unknown:
            raise ValueError(f"rotation has unknown keys {unknown}; expected pitch, yaw, roll")
        pitch, yaw, roll = (float(value.get(key, 0.0)) for key in ("pitch", "yaw", "roll"))
    elif isinstance(value, (list, tuple)) and len(value) == 3:
        pitch, yaw, roll = (float(component) for component in value)
    else:
        raise ValueError(
            'rotation must be [pitch, yaw, roll] or {"pitch": ..., "yaw": ..., "roll": ...}'
        )
    return unreal.Rotator(roll=roll, pitch=pitch, yaw=yaw)


def class_name_of(obj: Any) -> str:
    """Bypass device overrides that return a gameplay option instead of a UClass."""
    try:
        return unreal.Object.get_class(obj).get_name()
    except Exception:
        try:
            return obj.static_class().get_name()
        except Exception:
            return type(obj).__name__


def _safe_actor_summary(actor: unreal.Actor) -> dict:
    try:
        return actor_summary(actor)
    except Exception as exc:
        row = {"name": "", "path": "", "error": str(exc)}
        for key, method in (("name", "get_name"), ("path", "get_path_name")):
            try:
                row[key] = getattr(actor, method)()
            except Exception:
                pass
        return row


def actor_summary(actor: unreal.Actor) -> dict:
    """Return a lightweight dict describing an actor."""
    return {
        "name": actor.get_name(),
        "label": actor.get_actor_label(),
        "class": class_name_of(actor),
        "path": actor.get_path_name(),
        "location": to_json_safe(actor.get_actor_location()),
        "rotation": to_json_safe(actor.get_actor_rotation()),
        "scale": to_json_safe(actor.get_actor_scale3d()),
    }


# ── Command registry ──────────────────────────────────────────────────────

_commands: Dict[str, Callable] = {}


def command(name: str):
    """Register a callable as a bridge command."""
    def _wrap(fn: Callable):
        _commands[name] = fn
        return fn
    return _wrap


class _CommandFailed(RuntimeError):
    """A command failure that carries extra fields for the response envelope."""

    def __init__(self, message: str, **fields: Any) -> None:
        super().__init__(message)
        self.fields = fields


def run_command(name: str, params: dict) -> dict:
    """Look up and execute a registered command (must be called on main thread)."""
    fn = _commands.get(name)
    if fn is None:
        raise KeyError(f"Unknown command '{name}'. Available: {sorted(_commands)}")
    return fn(**params)


def _schedule_editor_callback(
    callback: Callable[[], None],
    delay_s: float = 0.2,
) -> None:
    """Run a callback on a later editor tick after an HTTP response can flush."""
    earliest = time.monotonic() + delay_s
    handle_box: Dict[str, Any] = {"fired": False}

    def _deferred(_dt: float) -> None:
        if handle_box["fired"] or time.monotonic() < earliest:
            return
        handle_box["fired"] = True
        handle = handle_box.pop("handle", None)
        if handle is not None:
            try:
                unreal.unregister_slate_post_tick_callback(handle)
            except Exception:
                pass
        try:
            callback()
        except Exception as exc:
            _log(f"Deferred editor callback failed: {exc}", "error")
            _log(traceback.format_exc(), "error")

    handle_box["handle"] = unreal.register_slate_post_tick_callback(_deferred)


# -- Hybrid Toolset Registry / MCP routing ----------------------------------


class _LocalRegistryUnavailable(RuntimeError):
    """The embedded Toolset Registry cannot service a requested capability."""


class _RegistryOutcomeUnknown(RuntimeError):
    """A registry dispatch failed after execution may have started."""

    outcome_unknown = True


_LOG_COMMANDS = {"verse.build", "session.push_changes", "session.start", "session.start_game"}
_LOG_MATCH = re.compile(r"Error|LogValkyrie|LoadingNewContent|VerseBuild|Validation", re.I)
# Not a warning: the EditorErrors category logs one for every asset it saves with a problem.
_LOG_FAILURE = re.compile(r"^(?!.*\bWarning:).*(\bError:|\bUnable to\b|\bfailed\b)", re.I)
_LOG_PRIVATE = re.compile(r"token|password|secret|Authorization|AUTH_", re.I)
_VERSE_WRITES = {"WriteFile", "Replace", "Move", "Delete", "Copy", "CreateDirectory"}


def _flush_log() -> None:
    """UEFN writes its log late: without this, a call's evidence starts with older lines and misses its last ones."""
    try:
        unreal.log_flush()
    except Exception:
        pass


def _log_offset() -> Optional[Tuple[Path, int]]:
    _flush_log()
    try:
        directory = Path(unreal.Paths.project_log_dir())
        # UEFN writes Lore.log and cef3.log next to its own log, often later.
        logs = [path for path in directory.glob("*.log") if "-backup-" not in path.name]
        editor = [path for path in logs if path.name.startswith("UnrealEditor")]
        log = max(editor or logs, key=lambda path: path.stat().st_mtime_ns)
        return log, log.stat().st_size
    except Exception:
        return None


def _add_log_evidence(response: dict, offset: Optional[Tuple[Path, int]]) -> None:
    if offset is None:
        return
    try:
        log, start = offset
        with log.open("rb") as stream:
            stream.seek(start)
            data = stream.read(2 * 1024 * 1024)
            # A partial line might contain a sensitive marker beyond the read limit.
            if stream.tell() < os.fstat(stream.fileno()).st_size:
                data = data[:data.rfind(b"\n") + 1]
        failures, others = [], []
        for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines()):
            # Verse warnings repeat by the hundred and would crowd out the errors; verse.diagnostics has them.
            if _LOG_MATCH.search(line) and not _LOG_PRIVATE.search(line) and "VerseBuild: Warning" not in line:
                (failures if _LOG_FAILURE.search(line) else others).append((number, line[:300]))
        # One push logs hundreds of routine lines before the error that stopped it, so failures get the room first.
        # Of many failures the first ones and the last ones, which say what finally stopped the call.
        room = 25 - min(len(others), 10)
        kept = failures if len(failures) <= room else failures[:room // 2] + failures[room // 2 - room:]
        kept += others[:25 - len(kept)]
        response["log_evidence"] = {"log": str(log), "lines": [line for _, line in sorted(kept)]}
    except Exception:
        pass  # Evidence is optional, even if the file rotates during a call.


def _record_verse_result(command: str, toolset: str, tool: str, ok: bool) -> None:
    global _verse_changed_since_build
    if command == "verse.build":
        _verse_changed_since_build = False
    elif ok and tool in _VERSE_WRITES and (
        toolset in (VS, _VERSE_TOOLSET, LEGACY_TOOLSET_NAMES[_VERSE_TOOLSET])
        or command.startswith("verse.")
    ):
        _verse_changed_since_build = True


class _MCPFallback:
    """Signal the HTTP worker to run an operation through upstream UEFN MCP."""

    def __init__(
        self,
        operation: str,
        *,
        toolset_name: str = "",
        tool_name: str = "",
        arguments: Optional[dict] = None,
        reason: str = "",
        candidates: Optional[List[Tuple[str, str]]] = None,
    ) -> None:
        self.argument_notes: List[str] = []
        self.operation = operation
        self.toolset_name = toolset_name
        self.tool_name = tool_name
        self.arguments = arguments or {}
        self.reason = reason
        # The same tool under other UEFN builds' names, tried in order when
        # the editor's MCP server does not list toolset_name (pre-dispatch).
        self.candidates = candidates or []
        self.adapters: Dict[ToolRoute, Optional[str]] = {}
        self.command = ""
        self.log_offset: Optional[Tuple[Path, int]] = None
        self.started_mono = time.monotonic()


class _PendingRegistryCall:
    """A native tool invocation that must be polled on later editor ticks."""

    def __init__(
        self,
        async_result: Any,
        toolset_name: str,
        tool_name: str,
        arguments: dict,
    ) -> None:
        self.argument_notes: List[str] = []
        self.async_result = async_result
        self.toolset_name = toolset_name
        self.tool_name = tool_name
        self.arguments = arguments
        self.command = ""
        self.log_offset: Optional[Tuple[Path, int]] = None
        self.started_mono = time.monotonic()
        self.deadline_mono = 0.0
        self.expired = False
        self.job_id: Optional[str] = None

    def still_running(self) -> bool:
        """Whether the native call is still working (asked after its caller's deadline)."""
        try:
            return not bool(self.async_result.is_complete)
        except Exception:
            return False

    def outcome_now(self) -> Any:
        """The call's own result, ignoring its deadline (once it has completed)."""
        deadline, self.deadline_mono = self.deadline_mono, 0.0
        try:
            return self.poll()
        finally:
            self.deadline_mono = deadline

    def poll(self) -> Optional[Any]:
        """Return a response/fallback when complete, otherwise None."""
        response = self._poll_result()
        if response is not None:
            if self.argument_notes:
                response["argument_notes"] = self.argument_notes
            if not response.get("outcome_unknown"):
                _record_verse_result(self.command, self.toolset_name, self.tool_name, response["ok"])
                # Here, not in _add_log_evidence: the MCP fallback calls that from an HTTP worker thread.
                if self.log_offset is not None:
                    _flush_log()
                _add_log_evidence(response, self.log_offset)
        return response

    def _poll_result(self) -> Optional[dict]:
        if self.deadline_mono and time.monotonic() >= self.deadline_mono:
            self.expired = True
            return {
                "modals": _editor_modals(),
                "ok": False,
                "route": "toolset_registry",
                "outcome_unknown": True,
                "error": (
                    f"Toolset call '{self.toolset_name}.{self.tool_name}' timed out. "
                    "It was not retried through MCP because the local mutation may "
                    "still complete."
                ),
            }

        try:
            is_complete = bool(self.async_result.is_complete)
        except Exception as exc:
            return {
                "ok": False,
                "route": "toolset_registry",
                "outcome_unknown": True,
                "error": f"Could not poll Toolset Registry result: {exc}",
            }
        if not is_complete:
            return None

        try:
            error = self.async_result.error
        except Exception as exc:
            return {
                "ok": False,
                "route": "toolset_registry",
                "outcome_unknown": True,
                "error": f"Could not read Toolset Registry error state: {exc}",
            }
        if error:
            error_text = str(error)
            if self.toolset_name.endswith("InputToolset") and "dispatch target" in error_text:
                error_text += (
                    " Input runs on a connected game client: start a session, then pass the clientId from "
                    "session.list_clients as client_id, next to request."
                )
            return {
                "ok": False,
                "route": "toolset_registry",
                "error": error_text,
            }

        try:
            value = self.async_result.value
            parsed = json.loads(value) if isinstance(value, str) else to_json_safe(value)
        except Exception as exc:
            return {
                "ok": False,
                "route": "toolset_registry",
                "outcome_unknown": True,
                "error": (
                    f"{self.toolset_name}.{self.tool_name} returned invalid JSON: {exc}"
                ),
            }
        return {"ok": True, "route": "toolset_registry", "result": parsed}


def _registry() -> Any:
    registry = getattr(unreal, "ToolsetRegistry", None)
    if registry is None:
        raise _LocalRegistryUnavailable("unreal.ToolsetRegistry is not exposed")
    try:
        if not registry.is_available():
            raise _LocalRegistryUnavailable("Toolset Registry is not available")
    except AttributeError as exc:
        raise _LocalRegistryUnavailable(
            "Toolset Registry availability API is not exposed"
        ) from exc
    return registry


def _parse_toolset_schemas(raw: Any) -> List[dict]:
    """Normalize all observed registry schema container shapes."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Toolset Registry returned invalid schema JSON: {exc}") from exc

    if isinstance(raw, dict):
        if "name" in raw and "tools" in raw:
            raw = [raw]
        elif isinstance(raw.get("toolsets"), list):
            raw = raw["toolsets"]
        else:
            raw = list(raw.values())
    elif not isinstance(raw, (list, tuple)):
        try:
            raw = list(raw)
        except TypeError as exc:
            raise ValueError(
                f"Unexpected Toolset Registry schema container: {type(raw).__name__}"
            ) from exc

    schemas: List[dict] = []
    for item in raw:
        if isinstance(item, str):
            try:
                item = json.loads(item)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid toolset schema JSON: {exc}") from exc
        if isinstance(item, dict) and item.get("name"):
            schemas.append(item)
    return schemas


def _get_local_toolset_schemas(refresh: bool = False) -> List[dict]:
    """Read and cache native schemas. Must be called on the editor thread."""
    global _toolset_schema_cache, _editor_cache
    if _toolset_schema_cache is not None and not refresh:
        return _toolset_schema_cache
    registry = _registry()
    getter = getattr(registry, "get_all_toolset_json_schemas", None)
    if not callable(getter):
        raise _LocalRegistryUnavailable(
            "Toolset Registry schema discovery API is not exposed"
        )
    try:
        discovered = _parse_toolset_schemas(getter())
    except Exception as exc:
        raise _LocalRegistryUnavailable(
            f"Toolset Registry schema discovery failed safely: {exc}"
        ) from exc
    filtered: List[dict] = []
    for item in discovered:
        toolset_name = item.get("name")
        if toolset_name not in UEFN_EXPOSED_TOOLSETS:
            continue
        tools = item.get("tools")
        if not isinstance(tools, list):
            raise _LocalRegistryUnavailable(
                f"Toolset '{toolset_name}' returned a malformed tools schema"
            )
        visible = dict(item)
        visible["tools"] = [
            tool for tool in tools
            if isinstance(tool, dict)
            and is_tool_allowed(toolset_name, tool.get("name", ""))
        ]
        filtered.append(visible)
    _editor_cache = _editor_fingerprint(discovered, filtered)
    _toolset_schema_cache = filtered
    return _toolset_schema_cache


def _exposes(schemas: List[dict], toolset_name: str, tool_name: str) -> bool:
    described = next(
        (item for item in schemas if item.get("name") == toolset_name), None
    )
    return described is not None and any(
        short_tool_name(toolset_name, tool.get("name", "")) == tool_name
        for tool in described.get("tools", [])
        if isinstance(tool, dict)
    )


def _pick_local_route(candidates: List[Tuple[str, str]]) -> Tuple[str, str]:
    """The first candidate route the running editor's registry exposes.

    UEFN 43.00 renamed toolsets (ValkyrieToolset.VerseToolset became
    VerseToolset.VerseToolset, and so on), so a route can name a toolset this
    editor does not have. Falls back to the first candidate, which then fails
    the usual checks with their usual messages.
    """
    try:
        schemas = _get_local_toolset_schemas()
    except Exception:
        return candidates[0]
    for toolset_name, tool_name in candidates:
        if _exposes(schemas, toolset_name, tool_name):
            return toolset_name, tool_name
    return candidates[0]


# Build Verse Code under every UEFN build's toolset names.
# Newest build first (44.x VerseSourceEditorSubsystem.BuildAll), so a caller naming
# any of them gets the build tool this editor exposes.
_VERSE_BUILD_CANDIDATES = list(dict.fromkeys(
    (c.toolset, c.tool) for c in alias_candidates("verse.build")
))
_VERSE_BUILD_ROUTES = frozenset(_VERSE_BUILD_CANDIDATES)
_LSP_SEVERITIES = {1: "error", 2: "warning", 3: "information", 4: "hint"}


class _VerseBuildAllResult:
    """``VerseSourceEditorSubsystem.build_all()``'s VerseBuildResult, read
    like a Toolset Registry async result (``is_complete``, ``error``, ``value``).

    ``value`` is ``{"diagnostics": [...], "error_count": n, "builder": ...}``:
    the diagnostics JSON from ``get_value_as_json_string()`` with numeric
    (LSP) severities named, so callers read errors the same way as BuildAll's.
    """

    def __init__(self, result: Any) -> None:
        self._result = result

    @property
    def is_complete(self) -> bool:
        return bool(self._result.is_complete)

    @property
    def error(self) -> str:
        try:
            error = getattr(self._result, "error", "")
        except Exception:
            return ""
        return str(error) if error else ""

    @property
    def value(self) -> dict:
        getter = getattr(self._result, "get_value_as_json_string", None)
        raw = getter() if callable(getter) else getattr(self._result, "value", "")
        text = str(raw or "").strip()
        parsed = json.loads(text) if text else []
        diagnostics = parsed
        if isinstance(parsed, dict):
            for key in ("diagnostics", "Diagnostics", "messages", "errors"):
                if isinstance(parsed.get(key), list):
                    diagnostics = parsed[key]
                    break
        if not isinstance(diagnostics, list):
            diagnostics = [diagnostics]
        errors = 0
        named = []
        for item in diagnostics:
            if isinstance(item, dict):
                severity = item.get("severity")
                if isinstance(severity, int) and not isinstance(severity, bool):
                    item = dict(item, severity=_LSP_SEVERITIES.get(severity, str(severity)))
                severity_name = str(item.get("severity", "")).lower()
                if "error" in severity_name or "fatal" in severity_name:
                    errors += 1
            named.append(item)
        return {
            "diagnostics": named,
            "error_count": errors,
            "builder": "VerseSourceEditorSubsystem.build_all",
        }


class _PendingVerseBuildAll(_PendingRegistryCall):
    """A ``build_all()`` Verse build, polled on editor ticks like a registry call."""

    def poll(self) -> Optional[Any]:
        response = super().poll()
        if isinstance(response, dict):
            response["route"] = "verse_source_subsystem"
        return response


def _verse_build_without_toolset(
    candidates: List[Tuple[str, str]],
) -> Optional[_PendingRegistryCall]:
    """Build Verse with the editor's VerseSourceEditorSubsystem when no Verse
    build toolset is registered.

    UEFN 44.00 registers no VerseToolset (under either name), and its MCP
    server has none either, so BuildAll fails with "Toolset
    'VerseToolset.VerseToolset' not found". The editor still builds through
    ``unreal.VerseSourceEditorSubsystem.build_all()``. Returns None (the
    toolset route stays) when a candidate toolset is exposed or the
    subsystem is missing.
    """
    try:
        schemas = _get_local_toolset_schemas()
        if any(_exposes(schemas, toolset, tool) for toolset, tool in candidates):
            return None
    except Exception:
        pass  # No readable registry: the subsystem is still the editor's own build.
    subsystem_class = getattr(unreal, "VerseSourceEditorSubsystem", None)
    get_subsystem = getattr(unreal, "get_editor_subsystem", None)
    if subsystem_class is None or not callable(get_subsystem):
        return None
    try:
        subsystem = get_subsystem(subsystem_class)
    except Exception:
        return None
    build_all = getattr(subsystem, "build_all", None) if subsystem is not None else None
    if not callable(build_all):
        return None
    try:
        result = build_all()
    except Exception as exc:
        raise _RegistryOutcomeUnknown(
            f"VerseSourceEditorSubsystem.build_all() failed: {exc}"
        ) from exc
    if result is None:
        raise _RegistryOutcomeUnknown(
            "VerseSourceEditorSubsystem.build_all() returned no build result"
        )
    return _PendingVerseBuildAll(
        _VerseBuildAllResult(result), "VerseSourceEditorSubsystem", "build_all", {}
    )


def _listed_toolset_names(listing: Any) -> List[str]:
    items = listing.get("toolsets", []) if isinstance(listing, dict) else listing
    if not isinstance(items, list):
        return []
    return [
        item.get("name", "") if isinstance(item, dict) else str(item)
        for item in items
    ]


def _pick_mcp_route(
    client: Any, fallback: "_MCPFallback", timeout_s: float
) -> Tuple[str, str]:
    """The first candidate route the editor's MCP server lists.

    Runs only discovery requests (list_toolsets, describe_toolset), so nothing
    has been dispatched yet when it picks. Any discovery failure keeps the
    route the caller named.
    """
    named = (fallback.toolset_name, fallback.tool_name)
    if len(fallback.candidates) < 2:
        return named
    try:
        listed = set(_listed_toolset_names(client.list_toolsets(timeout=timeout_s)))
        present = [c for c in fallback.candidates if c[0] in listed]
        if not present:
            return named
        if len({toolset for toolset, _ in present}) == len(present):
            return present[0]
        described: Dict[str, Any] = {}
        for toolset_name, tool_name in present:
            if toolset_name not in described:
                described[toolset_name] = client.describe_toolset(
                    toolset_name, timeout=timeout_s
                )
            schema = described[toolset_name]
            if isinstance(schema, dict) and _exposes([schema], toolset_name, tool_name):
                return toolset_name, tool_name
    except Exception:
        return named
    return named


def _matches_type(value: Any, kind: str) -> bool:
    if kind == "integer":
        return type(value) is int or (isinstance(value, float) and value.is_integer())
    if kind == "number":
        return type(value) in (int, float)
    types = {"boolean": bool, "array": list, "object": dict, "string": str, "null": type(None)}
    return kind not in types or isinstance(value, types[kind])


def _validate_arguments(arguments: dict, schema: Optional[dict]) -> List[str]:
    """Check only top-level arguments, encoding structured string inputs in place."""
    if not schema:
        return []
    properties = schema.get("properties", {})
    unknown = arguments.keys() - properties.keys()
    if schema.get("additionalProperties") is False and unknown:
        raise ValueError(
            f"Unknown arguments: {', '.join(sorted(unknown))}. "
            f"Allowed: {', '.join(sorted(properties)) or '(none)'}"
        )
    missing = set(schema.get("required", [])) - arguments.keys()
    if missing:
        raise ValueError(f"Missing required arguments: {', '.join(sorted(missing))}")
    notes = []
    for key, value in arguments.items():
        kind = properties.get(key, {}).get("type")
        if value is None or not kind:
            continue
        kinds = kind if isinstance(kind, list) else [kind]
        if any(_matches_type(value, t) for t in kinds):
            continue
        if "string" in kinds and isinstance(value, (dict, list)):
            arguments[key] = json.dumps(value, allow_nan=False)
            notes.append(f"JSON-encoded {key} as a string")
        else:
            raise ValueError(f"Argument '{key}' must be {' or '.join(kinds)}")
    return notes


def _start_local_tool_call(
    toolset_name: str,
    tool_name: str,
    arguments: Optional[dict] = None,
    allow_mcp_fallback: bool = True,
    candidates: Optional[List[ToolRoute]] = None,
) -> Any:
    """Start a native registry call without blocking the editor thread."""
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise TypeError("Tool arguments must be an object")
    try:
        encoded_arguments = json.dumps(arguments, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Tool arguments are not valid JSON: {exc}") from exc
    tool_name = short_tool_name(toolset_name, tool_name)
    if candidates is None:
        candidates = route_candidates(toolset_name, tool_name) if tool_name else []
    if len(candidates) > 1:
        toolset_name, tool_name = _pick_local_route(candidates)
    if (toolset_name, tool_name) in _VERSE_BUILD_ROUTES:
        # Every build route names the same build: on 44.x a caller's VerseToolset
        # BuildAll runs as VerseSourceEditorSubsystem.BuildAll.
        toolset_name, tool_name = _pick_local_route(_VERSE_BUILD_CANDIDATES)
        candidates = list(_VERSE_BUILD_CANDIDATES)  # MCP may list another build route
        built = _verse_build_without_toolset(_VERSE_BUILD_CANDIDATES)
        if built is not None:
            return built
    try:
        if tool_name is None or not is_tool_allowed(toolset_name, tool_name):
            raise _LocalRegistryUnavailable(
                f"Tool '{toolset_name}.{tool_name or '<invalid>'}' is not approved "
                "for UEFN local routing"
            )
        schemas = _get_local_toolset_schemas()
        described = next(
            (item for item in schemas if item.get("name") == toolset_name),
            None,
        )
        definition = next((
            tool for tool in (described or {}).get("tools", [])
            if isinstance(tool, dict) and short_tool_name(toolset_name, tool.get("name", "")) == tool_name
        ), None)
        if definition is None:
            raise _LocalRegistryUnavailable(
                f"Tool '{toolset_name}.{tool_name}' is not exposed by the "
                "current UEFN Toolset Registry"
            )
        registry = _registry()
        is_registered = getattr(registry, "is_toolset_registered", None)
        if callable(is_registered) and not is_registered(toolset_name):
            raise _LocalRegistryUnavailable(
                f"Toolset '{toolset_name}' is not registered"
            )
    except _LocalRegistryUnavailable as exc:
        if allow_mcp_fallback:
            return _MCPFallback(
                "call",
                toolset_name=toolset_name,
                tool_name=tool_name,
                arguments=arguments,
                reason=str(exc),
                candidates=candidates,
            )
        raise
    except Exception as exc:
        if allow_mcp_fallback:
            return _MCPFallback(
                "call",
                toolset_name=toolset_name,
                tool_name=tool_name,
                arguments=arguments,
                reason=str(exc),
                candidates=candidates,
            )
        raise

    # A validation refusal must never switch transports.
    arguments = arguments.copy()
    notes = _validate_arguments(arguments, definition.get("inputSchema"))
    if notes:
        encoded_arguments = json.dumps(arguments, allow_nan=False)

    # execute_tool is the dispatch boundary. Nothing after this point may
    # switch transports because a mutation may already have started.
    try:
        async_result = registry.execute_tool(
            toolset_name, tool_name, encoded_arguments
        )
    except Exception as exc:
        raise _RegistryOutcomeUnknown(
            f"Toolset Registry dispatch for '{toolset_name}.{tool_name}' failed; "
            "the operation was not retried because it may still complete: "
            f"{exc}"
        ) from exc
    pending = _PendingRegistryCall(async_result, toolset_name, tool_name, arguments)
    pending.argument_notes = notes
    return pending


@command("toolsets.list")
def _cmd_toolsets_list(refresh: bool = False) -> Any:
    """List native editor toolsets through the fast in-process registry."""
    try:
        schemas = _get_local_toolset_schemas(refresh=refresh)
    except _LocalRegistryUnavailable as exc:
        return _MCPFallback("list", reason=str(exc))
    toolsets = [
        {
            "name": item.get("name", ""),
            "version": item.get("version", ""),
            "description": item.get("description", ""),
            "tool_count": len(item.get("tools", [])),
        }
        for item in schemas
    ]
    return {"toolsets": toolsets, "count": len(toolsets)}


@command("toolsets.describe")
def _cmd_toolsets_describe(toolset_name: str, refresh: bool = False) -> Any:
    """Return one native toolset's complete JSON schema."""
    try:
        schemas = _get_local_toolset_schemas(refresh=refresh)
    except _LocalRegistryUnavailable as exc:
        return _MCPFallback(
            "describe", toolset_name=toolset_name, reason=str(exc)
        )
    for schema in schemas:
        if schema.get("name") == toolset_name:
            return schema
    return _MCPFallback(
        "describe",
        toolset_name=toolset_name,
        reason=f"Toolset '{toolset_name}' is not registered locally",
    )


_CONTROL_KEYS = {
    "allow_save_all", "allow_unverified_build", "allow_project_wide", "confirm_delete",
    "allow_mcp_fallback", "job_id", "timeout_s", "if_busy",
}


def _native_arguments(arguments: Optional[dict]) -> Optional[dict]:
    if not isinstance(arguments, dict):
        return arguments
    return {key: value for key, value in arguments.items() if key not in _CONTROL_KEYS}


@command("toolsets.call")
def _cmd_toolsets_call(
    toolset_name: str,
    tool_name: str,
    arguments: Optional[dict] = None,
    allow_mcp_fallback: bool = True,
    allow_save_all: bool = False,
    allow_project_wide: bool = False,
    confirm_delete: bool = False,
) -> Any:
    """Call a tool locally, falling back to UEFN MCP only if unavailable."""
    arguments = _native_arguments(arguments)
    check_tool_guards(
        toolset_name, tool_name, arguments, allow_save_all=allow_save_all,
        allow_project_wide=allow_project_wide, confirm_delete=confirm_delete,
    )
    return _start_local_tool_call(
        toolset_name,
        tool_name,
        arguments,
        allow_mcp_fallback=allow_mcp_fallback,
    )


def _check_push(schemas: List[dict]) -> Optional[str]:
    if _verse_changed_since_build:
        raise ValueError("Verse changed since the last build: run verse.build first")
    tool = "GetLastBuildDiagnostics"
    if not _exposes(schemas, VS, tool):
        return
    try:
        response = _start_local_tool_call(VS, tool, {}, allow_mcp_fallback=False).poll()
    except Exception as exc:
        raise ValueError(f"Could not verify Verse build: {exc}") from exc
    limited = "so the push gate checked only for Verse edits since the last build"
    if response is None:
        return f"Verse diagnostics were not ready, {limited}"
    if not response["ok"]:
        raise ValueError(f"Could not verify Verse build: {response['error']}")
    diagnostics = response.get("result")
    if isinstance(diagnostics, dict):
        diagnostics = next((diagnostics[key] for key in ("returnValue", "diagnostics")
                            if isinstance(diagnostics.get(key), list)), None)
    if not isinstance(diagnostics, list):
        return f"Verse diagnostics had an unexpected shape, {limited}"
    errors = []
    for diagnostic in diagnostics:
        if not isinstance(diagnostic, dict):
            continue
        severity = diagnostic.get("severity")
        if str(severity).lower() == "error" or severity == 1:
            span = diagnostic.get("span")
            line = (span if isinstance(span, dict) else diagnostic).get("startLine")
            location = diagnostic.get("filePath", "")
            if type(line) is int:
                location = f"{location}:{line + 1}"
            errors.append(f"{location}: {diagnostic.get('message', '')}")
            if len(errors) == 5:
                break
    if errors:
        raise ValueError("Verse build has errors:\n" + "\n".join(errors))


def _start_alias_call(alias: str, arguments: dict, allow_mcp_fallback: bool) -> Any:
    candidates = alias_candidates(alias)
    try:
        schemas = _get_local_toolset_schemas()
    except Exception:
        schemas = []  # Let the normal local checks report the reason or fall back.
    picked = next((c for c in candidates if _exposes(schemas, c.toolset, c.tool)), None)
    route = picked or candidates[0]
    check_tool_guards(
        route.toolset, route.tool, arguments,
        allow_save_all=arguments.get("allow_save_all", False),
        allow_project_wide=arguments.get("allow_project_wide", False),
        confirm_delete=arguments.get("confirm_delete", False),
    )
    push_note = None
    if alias == "session.push_changes" and arguments.get("allow_unverified_build") is not True:
        push_note = _check_push(schemas)
    arguments = _native_arguments(arguments)
    adapted = adapt_arguments(picked.adapter, picked.tool, arguments) if picked else arguments
    offset = _log_offset() if alias in _LOG_COMMANDS else None
    result = _start_local_tool_call(
        route.toolset, route.tool, adapted, allow_mcp_fallback,
        candidates=[(route.toolset, route.tool)],
    )
    if push_note:
        result.argument_notes.append(push_note)
    result.command = alias
    result.log_offset = offset
    if isinstance(result, _MCPFallback):
        # MCP may expose a different candidate. Adapt the original arguments once.
        result.arguments = arguments
        result.adapters = {(c.toolset, c.tool): c.adapter for c in candidates}
        result.candidates = list(result.adapters)
    elif route.adapter == "object_set" and isinstance(arguments.get("values"), (dict, list)):
        # This adapter already encoded the value before schema validation.
        result.argument_notes.append("JSON-encoded values as a string")
    return result


def _make_toolset_route(alias: str) -> Callable:
    toolset_name, tool_name = TOOLSET_ROUTES[alias]

    def _route(allow_mcp_fallback: bool = True, **arguments: Any) -> Any:
        return _start_alias_call(alias, arguments, allow_mcp_fallback)

    _route.__name__ = f"_route_{tool_name}"
    _route.__doc__ = (
        f"Hybrid alias for {toolset_name}.{tool_name}. "
        "Uses the local registry before MCP."
    )
    return _route


for _alias in TOOLSET_ROUTES:
    if _alias in _commands:
        raise RuntimeError(f"Hybrid route collides with command '{_alias}'")
    command(_alias)(_make_toolset_route(_alias))


def _mcp_client_type() -> Any:
    try:
        from .mcp_client import UnrealMCPClient
    except ImportError:
        from mcp_client import UnrealMCPClient
    return UnrealMCPClient


def _get_mcp_client() -> Any:
    global _mcp_client
    with _mcp_client_lock:
        if _mcp_client is None:
            _mcp_client = _mcp_client_type()(
                endpoint=_mcp_url,
                timeout=MCP_REQUEST_TIMEOUT_S,
            )
        return _mcp_client


def _close_mcp_client_quietly(client: Any) -> None:
    try:
        client.close(timeout=3.0)
    except Exception:
        pass


def _close_mcp_client_serialized_quietly(client: Any) -> None:
    """Serialize shutdown DELETE with every upstream MCP request."""
    with _request_serial_lock:
        _close_mcp_client_quietly(client)


def _reset_mcp_client(url: str = "", close_async: bool = False) -> None:
    global _mcp_client, _mcp_url
    candidate = None
    if url:
        # Validate before changing the live client or endpoint.
        candidate = _mcp_client_type()(
            endpoint=url,
            timeout=MCP_REQUEST_TIMEOUT_S,
        )
    with _mcp_client_lock:
        previous = _mcp_client
        _mcp_client = candidate
        if candidate is not None:
            _mcp_url = candidate.endpoint
    if previous is not None:
        if close_async:
            threading.Thread(
                target=_close_mcp_client_serialized_quietly,
                args=(previous,),
                daemon=True,
            ).start()
        else:
            _close_mcp_client_quietly(previous)


def _mcp_port_owner() -> dict:
    try:
        port = urllib.parse.urlsplit(_mcp_url).port or 8000
    except ValueError:
        return {"port": None, "pid": None, "owner": "unknown"}
    return port_owner(port)


def _execute_mcp_fallback(
    fallback: _MCPFallback,
    timeout_s: float = MCP_REQUEST_TIMEOUT_S,
) -> dict:
    """Run an upstream MCP request from the bridge HTTP worker thread."""
    owner = _mcp_port_owner()
    if owner["owner"] == "other":
        return {
            "ok": False, "route": "mcp", "refused": True,
            "error": (
                f"UEFN MCP port {owner['port']} belongs to another process (pid {owner['pid']}), "
                "not this editor; the first editor started owns it"
            ),
        }
    try:
        client = _get_mcp_client()
        if fallback.operation == "list":
            result = client.list_toolsets(timeout=timeout_s)
        elif fallback.operation == "describe":
            result = client.describe_toolset(
                fallback.toolset_name, timeout=timeout_s
            )
        elif fallback.operation == "call":
            toolset_name, tool_name = _pick_mcp_route(client, fallback, timeout_s)
            check_not_denied(toolset_name, tool_name)
            adapter = fallback.adapters.get((toolset_name, tool_name))
            result = client.call_tool(
                toolset_name,
                tool_name,
                adapt_arguments(adapter, tool_name, fallback.arguments),
                timeout=timeout_s,
            )
            _record_verse_result(fallback.command, toolset_name, tool_name, True)
        else:
            raise ValueError(f"Unknown MCP fallback operation '{fallback.operation}'")
        response = {"ok": True, "route": "mcp", "result": result}
    except Exception as exc:
        # MCPToolError carries the completed tool's result. Transport failures do not.
        failed = getattr(exc, "result", None)
        if isinstance(failed, dict) and failed.get("isError"):
            _record_verse_result(fallback.command, fallback.toolset_name, fallback.tool_name, False)
        response = {
            "ok": False,
            "route": "mcp",
            "error": f"UEFN MCP fallback failed: {exc}",
        }
        if getattr(exc, "outcome_unknown", False):
            response["outcome_unknown"] = True
    if fallback.argument_notes:
        response["argument_notes"] = fallback.argument_notes
    _add_log_evidence(response, fallback.log_offset)
    if fallback.reason:
        response["fallback_reason"] = fallback.reason
    return response


@command("mcp.status")
def _cmd_mcp_status(_timeout_s: float = MCP_REQUEST_TIMEOUT_S) -> dict:
    """Initialize the upstream MCP session and report its negotiated state."""
    client = _get_mcp_client()
    result = client.initialize(timeout=_timeout_s)
    return {"endpoint": client.endpoint, "server": result}


@command("mcp.list_toolsets")
def _cmd_mcp_list_toolsets(
    refresh: bool = False,
    _timeout_s: float = MCP_REQUEST_TIMEOUT_S,
) -> Any:
    return _get_mcp_client().list_toolsets(
        refresh=refresh, timeout=_timeout_s
    )


@command("mcp.describe_toolset")
def _cmd_mcp_describe_toolset(
    toolset_name: str,
    refresh: bool = False,
    _timeout_s: float = MCP_REQUEST_TIMEOUT_S,
) -> Any:
    return _get_mcp_client().describe_toolset(
        toolset_name, refresh=refresh, timeout=_timeout_s
    )


@command("mcp.call")
def _cmd_mcp_call(
    toolset_name: str,
    tool_name: str,
    arguments: Optional[dict] = None,
    _timeout_s: float = MCP_REQUEST_TIMEOUT_S,
    allow_save_all: bool = False,
    allow_project_wide: bool = False,
    confirm_delete: bool = False,
) -> Any:
    arguments = _native_arguments(arguments)
    check_tool_guards(
        toolset_name, tool_name, arguments, allow_save_all=allow_save_all,
        allow_project_wide=allow_project_wide, confirm_delete=confirm_delete,
    )
    return _get_mcp_client().call_tool(
        toolset_name, tool_name, arguments, timeout=_timeout_s
    )


@command("mcp.configure")
def _cmd_mcp_configure(url: str) -> dict:
    """Set a loopback UEFN MCP endpoint and clear the current session."""
    _reset_mcp_client(url)
    return {"endpoint": _mcp_url}


@command("mcp.reset")
def _cmd_mcp_reset() -> dict:
    """Discard the upstream MCP session so the next call reinitializes it."""
    _reset_mcp_client()
    return {"endpoint": _mcp_url, "reset": True}


# ── Built-in commands ──────────────────────────────────────────────────────
# Each command returns a plain dict; the bridge JSON-encodes it for the caller.


def _editor_fingerprint(discovered: List[dict], schemas: List[dict]) -> dict:
    """Compute status on the editor thread while unfiltered names are available."""
    try:
        engine = unreal.SystemLibrary.get_engine_version()
        cl = re.search(r"-(\d+)\+", engine)
        release = re.search(r"Release-([\d.]+)", engine)
        changelist = int(cl.group(1)) if cl else None
        revision = next((r for r in POLICY_SNAPSHOTS if r.endswith(f"-CL-{changelist}")), None)
        toolsets = {item["name"] for item in discovered}
        names = []
        for item in discovered:
            name = item["name"]
            for tool in item.get("tools", []):
                short = short_tool_name(name, tool.get("name"))
                if short:
                    names.append(f"{name}.{short}")
        names.sort()
        missing = {
            alias for alias in TOOLSET_ROUTES
            if not any(_exposes(schemas, c.toolset, c.tool) for c in alias_candidates(alias))
        }
        unpinned = None
        if revision is None:
            newest = POLICY_SNAPSHOTS[UEFN_TOOL_POLICY_REVISION]
            unpinned = {
                "toolsets_added": sorted(toolsets - UEFN_EXPOSED_TOOLSETS)[:50],
                "toolsets_missing": sorted(newest.keys() - toolsets)[:50],
            }
        return {
            "engine_version": engine,
            "release": release.group(1) if release else None,
            "changelist": changelist,
            "registry_hash": hashlib.sha256("\n".join(names).encode()).hexdigest()[:16],
            "registry_counts": [len(toolsets), len(names)],
            "policy_snapshot": revision,
            "aliases_unresolved": sorted(missing - RETIRED_ALIASES.keys()),
            "aliases_retired": sorted(missing & RETIRED_ALIASES.keys()),
            "unpinned": unpinned,
        }
    except Exception as exc:
        return {"error": str(exc)}


def _prime_editor_status() -> None:
    global _editor_cache
    try:
        _get_local_toolset_schemas()
    except Exception as exc:
        _editor_cache = {"error": str(exc)}


@command("status")
def _cmd_status() -> dict:
    # Direct Python callers may ask before start(). HTTP workers only read the cache.
    if _toolset_schema_cache is None and threading.current_thread() is threading.main_thread():
        _prime_editor_status()
    return {
        "bridge_version": VERSION,
        "auth": "token" if bridge_token(_bridge_dir()) else "none",
        "modals": _editor_modals(),
        "mcp_port_owner": _mcp_port_owner(),
        "python": sys.version.split()[0],
        "port": _active_port,
        "uptime_s": round(time.monotonic() - _start_mono, 1) if _start_mono else 0,
        "commands": sorted(_commands),
        "activity": _activity_snapshot(),
        "update": _update_snapshot(),
        "routing": {
            "strategy": ["python", "toolset_registry", "mcp"],
            "toolset_aliases": sorted(TOOLSET_ROUTES),
            "tool_policy_revision": UEFN_TOOL_POLICY_REVISION,
            "editor": _editor_cache,
            "mcp_endpoint": _mcp_url,
        },
    }


# ── exec quiet budget ──────────────────────────────────────────────────────
# exec runs on the editor's game thread, so a script stuck in a Python loop
# freezes UEFN. The bridge stops a script only when its Python has run for the
# quiet budget with no sign of work; a long but active script is never stopped.

EXEC_FILENAME = "<exec>"

try:
    import ctypes as _ctypes

    _set_async_exc_api = _ctypes.pythonapi.PyThreadState_SetAsyncExc
except Exception:  # pragma: no cover - CPython with ctypes has it
    _ctypes = None
    _set_async_exc_api = None


class ExecInterrupted(BaseException):
    """Raised inside an exec script the bridge stops after its quiet budget.

    A BaseException, so a script's ``except Exception`` does not swallow it.
    """


def _set_async_exc(thread_id: int, exc: Optional[type]) -> bool:
    """Raise ``exc`` in a thread at its next Python instruction (None clears it)."""
    if _set_async_exc_api is None:
        return False
    target = _ctypes.c_ulong(thread_id)
    found = _set_async_exc_api(target, _ctypes.py_object(exc) if exc else None)
    if found > 1:
        _set_async_exc_api(target, None)
        return False
    return found == 1


def _unreal_bases() -> tuple:
    names = ("Object", "StructBase", "EnumBase")
    return tuple(base for base in (getattr(unreal, n, None) for n in names) if isinstance(base, type))


_UNREAL_BASES = _unreal_bases()


def _is_unreal_callable(fn: Any) -> bool:
    """Whether a native function a script called belongs to the editor API."""
    try:
        if getattr(fn, "__module__", None) == "unreal":
            return True
        owner = getattr(fn, "__self__", None)
        if owner is None:
            owner = getattr(fn, "__objclass__", None)
        if owner is None:
            return False
        if owner is unreal:
            return True
        cls = owner if isinstance(owner, type) else type(owner)
        if getattr(cls, "__module__", "") == "unreal":
            return True
        return bool(_UNREAL_BASES) and issubclass(cls, _UNREAL_BASES)
    except Exception:
        return False


class _ExecGuard:
    """Stops an exec script whose Python runs for its budget with no sign of work.

    Signs of work: an editor API call returning, any native call of a second or
    more, a print, or ``keep_alive()``. A stop is raised only while the script's
    own Python runs, never inside a native call, so an editor operation finishes.
    """

    def __init__(self, budget_s: float) -> None:
        self.budget_s = budget_s
        self.is_unreal = _is_unreal_callable
        self.thread_id = threading.get_ident()
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.active = False
        self.watching = False
        self.previous_profile: Any = None
        self.started = self.last_work = time.monotonic()
        # Each call in progress: (0.0, False) for Python, (start, is editor API) for native.
        self.stack: List[Tuple[float, bool]] = []
        self.editor_calls = 0
        self.stops = 0
        self.last_stop = 0.0
        self.raised_at = 0.0
        self.quiet_at_stop = 0.0

    def work(self) -> None:
        self.last_work = time.monotonic()

    def quiet_s(self) -> float:
        return time.monotonic() - self.last_work

    def _profile(self, _frame: Any, event: str, arg: Any) -> None:
        if event == "call":
            self.stack.append(_PYTHON_CALL)
        elif event == "c_call":
            self.stack.append((time.monotonic(), self.is_unreal(arg)))
        elif event == "return":
            if self.stack:
                self.stack.pop()
        elif event in ("c_return", "c_exception") and self.stack:
            started, editor = self.stack.pop()
            if started:
                now = time.monotonic()
                if editor:
                    self.editor_calls += 1
                    self.last_work = now
                elif now - started >= EXEC_LONG_NATIVE_S:
                    self.last_work = now

    def _script_running(self) -> bool:
        """The script's own code is running, not a bridge helper or a nested tick."""
        frame = sys._current_frames().get(self.thread_id)
        while frame is not None:
            if frame.f_code in _GUARD_CODES:
                frame = frame.f_back
                continue
            filename = frame.f_code.co_filename
            if filename == EXEC_FILENAME:
                return True
            if filename == _BRIDGE_CODE_FILE:
                return False
            frame = frame.f_back
        return False

    def _watch(self) -> None:
        while not self.done.wait(EXEC_WATCH_INTERVAL_S):
            now = time.monotonic()
            quiet = now - self.last_work
            if quiet < self.budget_s or (self.stops and now - self.last_stop < EXEC_REFIRE_S):
                continue
            try:
                started, editor = self.stack[-1] if self.stack else _PYTHON_CALL
            except IndexError:
                started, editor = _PYTHON_CALL
            # An editor call is work, and any native call already under way may
            # be: a stop raised now would land as it returns, so wait for it.
            if started and (editor or now - started >= EXEC_NATIVE_GRACE_S):
                continue
            if not self._script_running():
                continue
            with self.lock:
                if not self.active:
                    return
                if _set_async_exc(self.thread_id, ExecInterrupted):
                    self.stops += 1
                    self.last_stop = now
                    self.quiet_at_stop = quiet

    def start(self) -> None:
        if self.budget_s <= 0 or _set_async_exc_api is None:
            return
        self.active = self.watching = True
        self.previous_profile = sys.getprofile()
        sys.setprofile(self._profile)
        threading.Thread(target=self._watch, name="uefn-bridge-exec-budget", daemon=True).start()

    def stopped_here(self) -> None:
        """The script's thread caught the stop."""
        self.raised_at = time.monotonic()

    def stop(self) -> None:
        """End the watch. Safe to call again; absorbs a stop that lands meanwhile."""
        while self.watching:
            try:
                sys.setprofile(self.previous_profile)
                with self.lock:
                    self.active = False
                self.done.set()
                if self.stops and self.raised_at < self.last_stop:
                    _take_pending_stop()
                self.watching = False
            except ExecInterrupted:
                self.stopped_here()


def _take_pending_stop() -> None:
    """Let a stop fired but not yet raised arrive, so it lands here, not later.

    Clearing it instead (SetAsyncExc with NULL) leaves CPython 3.11's eval
    breaker set, and the next profiled call then spins forever.
    """
    end = time.monotonic() + 0.5
    while time.monotonic() < end:
        for _ in range(1000):
            pass


_PYTHON_CALL = (0.0, False)
# The guard's own frames, run inside the script's calls: they are not bridge code.
_GUARD_CODES = frozenset({_ExecGuard._profile.__code__, _is_unreal_callable.__code__})


class _WorkIO(io.StringIO):
    """Captured script output; each write counts as a sign of work."""

    def __init__(self, on_write: Callable[[], None]) -> None:
        super().__init__()
        self._on_write = on_write

    def write(self, text: str) -> int:
        self._on_write()
        return super().write(text)


_exec_guard: Optional[_ExecGuard] = None


def _exec_budget(budget_s: Any) -> float:
    if budget_s is None:
        return EXEC_QUIET_BUDGET_S
    if isinstance(budget_s, bool) or not isinstance(budget_s, (int, float)):
        raise ValueError("'budget_s' must be a number of seconds (0 for no limit)")
    if budget_s <= 0:
        return 0.0
    return max(1.0, min(EXEC_MAX_BUDGET_S, float(budget_s)))


def _exec_stopped_message(guard: _ExecGuard) -> str:
    return (
        f"exec was stopped: its Python ran {guard.quiet_at_stop:.0f} s with no editor call, "
        f"print or keep_alive() (quiet budget {guard.budget_s:.0f} s), which looks like an "
        "endless loop. The editor is free again. Changes it made before the stop are kept. "
        "If the script is meant to run that long, print progress or call keep_alive() in "
        "its loop, or send budget_s (seconds, 0 for no limit)."
    )


@command("exec")
def _cmd_exec(code: str, transaction: str = "", budget_s: Optional[float] = None) -> dict:
    """Run arbitrary Python inside the editor.  Assign to `result` to return
    a value; use print() for stdout.

    If ``transaction`` is provided, the code runs inside an
    ``unreal.ScopedEditorTransaction`` so the entire operation is a single
    undo entry in the editor. The namespace includes ``clip_get``, ``clip_set``,
    ``export_t3d``, ``t3d_parse``, and ``find_actor`` for Verse device edits.

    If the code raises, the command fails (``ok: false``) and the response
    still carries ``result``, ``stdout`` and ``stderr``. Changes the code made
    before the exception are not rolled back.

    ``budget_s`` (default 120) is the quiet budget: the script is stopped once
    its Python has run that long with no editor API call, no native call of a
    second or more, no print and no ``keep_alive()`` call. Work inside one
    editor call never counts. 0 turns the budget off.
    """
    global _exec_guard
    guard = _ExecGuard(_exec_budget(budget_s))
    out, err = _WorkIO(guard.work), _WorkIO(guard.work)
    old_out, old_err = sys.stdout, sys.stderr
    ns: Dict[str, Any] = {"__builtins__": __builtins__, "unreal": unreal, "result": None,
                          "keep_alive": guard.work}
    # convenience subsystem refs
    for alias, cls_name in [
        ("actors", "EditorActorSubsystem"),
        ("assets", "EditorAssetSubsystem"),
        ("levels", "LevelEditorSubsystem"),
    ]:
        try:
            ns[alias] = unreal.get_editor_subsystem(getattr(unreal, cls_name))
        except Exception:
            pass
    ns.update({"clip_get": _clip_get, "clip_set": _clip_set, "export_t3d": _export_t3d_impl, "t3d_parse": _t3d_parse, "find_actor": _find_actor})
    raised: Optional[BaseException] = None
    script_traceback = ""
    finished = False
    previous_guard, _exec_guard = _exec_guard, guard
    try:
        try:
            compiled = compile(code, EXEC_FILENAME, "exec")
            sys.stdout, sys.stderr = out, err
            guard.start()
            try:
                if transaction:
                    with unreal.ScopedEditorTransaction(transaction):
                        exec(compiled, ns)
                else:
                    exec(compiled, ns)
                finished = True
            finally:
                guard.stop()
        except (Exception, ExecInterrupted) as exc:
            if isinstance(exc, ExecInterrupted):
                guard.stopped_here()
            if not (finished and isinstance(exc, ExecInterrupted)):
                raised = exc
                script_traceback = traceback.format_exc()
                err.write(script_traceback)
        finally:
            sys.stdout, sys.stderr = old_out, old_err
    except ExecInterrupted:
        # The stop landed after the script, before the watch ended: it already finished.
        guard.stopped_here()
    finally:
        guard.stop()
        sys.stdout, sys.stderr = old_out, old_err
        _exec_guard = previous_guard
    output = {
        "result": to_json_safe(ns.get("result")),
        "stdout": out.getvalue(),
        "stderr": err.getvalue(),
    }
    if isinstance(raised, ExecInterrupted):
        raise _CommandFailed(
            _exec_stopped_message(guard),
            traceback=script_traceback,
            stopped_by_budget={
                "budget_s": guard.budget_s,
                "quiet_s": round(guard.quiet_at_stop, 1),
                "editor_calls": guard.editor_calls,
            },
            **output,
        )
    if raised is not None:
        raise _CommandFailed(
            f"exec raised {type(raised).__name__}: {raised}",
            traceback=script_traceback,
            **output,
        )
    return output


# Every function in this file shares it (it is "<string>" after a reload).
_BRIDGE_CODE_FILE = _cmd_exec.__code__.co_filename


# ── Jobs: results kept for callers that timed out ──────────────────────────


def _open_job_locked(rid: str, cmd: str, since: float = 0.0) -> str:
    """Keep this request's late result under its job id. Hold _results_lock."""
    job_id = _abandoned_requests.get(rid) or _rid_jobs.get(rid) or rid
    record = _jobs.get(job_id)
    if record is None or record["state"] != "running":
        _jobs[job_id] = {
            "job_id": job_id,
            "command": cmd,
            "state": "running",
            "since": since or time.monotonic(),
            "finished": 0.0,
            "response": None,
            "queued": False,
        }
    _prune_jobs_locked()
    return job_id


def _finish_job_locked(job_id: Optional[str], state: str, response: Any) -> None:
    record = _jobs.get(job_id or "")
    if record is None or record["state"] != "running":
        return
    try:
        size = len(json.dumps(response, default=str))
    except Exception:
        size = JOB_MAX_RESULT_BYTES + 1
    if size > JOB_MAX_RESULT_BYTES:
        kept = response if isinstance(response, dict) else {}
        response = {
            "ok": kept.get("ok", False),
            "route": kept.get("route", ""),
            "error": str(kept.get("error", ""))[:2000],
            "result_too_large": size,
            "note": f"The reply was {size} bytes, more than the {JOB_MAX_RESULT_BYTES} a job keeps.",
        }
    record.update(state=state, finished=time.monotonic(), response=response)


def _prune_jobs_locked() -> None:
    now = time.monotonic()
    for job_id, record in list(_jobs.items()):
        if record["finished"] and now - record["finished"] > JOB_KEEP_S:
            del _jobs[job_id]
    if len(_jobs) > JOB_CAP:
        # The oldest finished go first; running jobs only when nothing else is left.
        order = sorted(_jobs.values(), key=lambda r: (r["state"] == "running", r["since"]))
        for record in order[: len(_jobs) - JOB_CAP]:
            del _jobs[record["job_id"]]


def _job_view(record: dict) -> dict:
    now = time.monotonic()
    view = {
        "job_id": record["job_id"],
        "command": record["command"],
        "state": record["state"],
        "seconds": round((record["finished"] or now) - record["since"], 1),
    }
    if record["state"] == "running":
        if record.get("queued"):
            view["waiting_for_turn"] = True
        view["activity"] = _activity_snapshot()
    else:
        view["response"] = record["response"]
    return view


@command("job.result")
def _cmd_job_result(job_id: str = "", wait_s: float = 0) -> dict:
    """The kept result of a command whose caller timed out (the job id its reply gave).

    state is running, done (``response`` is the reply the caller would have had),
    not_started (it never ran) or unknown. ``wait_s`` (up to 60) waits for a
    running job to end. Without ``job_id``, lists the kept jobs. Results are kept
    for an hour after the job ends; a bridge reload clears them.
    """
    if not job_id:
        with _results_lock:
            _prune_jobs_locked()
            records = sorted(_jobs.values(), key=lambda r: r["since"])
            jobs = [{k: v for k, v in _job_view(r).items() if k != "response"} for r in records]
        return {"jobs": jobs}
    if isinstance(wait_s, bool) or not isinstance(wait_s, (int, float)):
        raise ValueError("'wait_s' must be a number of seconds")
    end = time.monotonic() + max(0.0, min(JOB_WAIT_MAX_S, float(wait_s)))
    while True:
        with _results_lock:
            _prune_jobs_locked()
            record = _jobs.get(job_id)
            view = _job_view(record) if record else None
        if view is None:
            raise _CommandFailed(
                f"No job '{job_id}'. Results are kept for {JOB_KEEP_S / 60:.0f} minutes after "
                "a job ends, and a bridge reload clears them; job.result with no job_id lists them."
            )
        if view["state"] != "running" or time.monotonic() >= end:
            return view
        time.sleep(0.2)


@command("log")
def _cmd_log(tail: int = 80) -> dict:
    return {"lines": _log_lines[-tail:]}


@command("history")
def _cmd_history(tail: int = 30) -> dict:
    return {"entries": _history[-tail:]}


@command("shutdown")
def _cmd_shutdown() -> dict:
    """Stop the bridge server.  Re-run the py command to start again."""
    _schedule_editor_callback(stop)
    return {"message": "Shutting down..."}


# Modules next to server.py. A reload evicts them so it picks up new copies.
_SIBLING_MODULES = ("routes", "uefn_tool_policy", "uefn_policy_44_10", "mcp_client", "updates", "safety", "client")


def _reload_from_disk(release_turn: bool = False) -> None:
    """Stop, then run server.py again from disk with fresh sibling modules.

    ``release_turn``: the caller took the dispatch turn so no command could
    start before the reload. It is released once the server has stopped, so
    any request still waiting for it is answered as "stopping".
    """
    global _reload_requested
    script_path = _SCRIPT_PATH
    # Hold the shared install lock from stop to restart, so no install swaps files
    # while they are read. This runs on the editor thread and must not block: if
    # an install holds the lock, ask again and let a later tick retry.
    if not updates._INSTALL_LOCK.acquire(blocking=False):
        if release_turn:
            _request_serial_lock.release()
        _reload_requested = True
        return
    try:
        try:
            stop()
        finally:
            if release_turn:
                _request_serial_lock.release()
        _log("Reloading from disk...")
        for name in _SIBLING_MODULES:
            sys.modules.pop(name, None)
            sys.modules.pop(f"bridge.{name}", None)
        with open(script_path, "r", encoding="utf-8") as f:
            code = f.read()
        exec(code, {"__file__": script_path, "__name__": "__reloaded__", "__builtins__": __builtins__})
    finally:
        updates._INSTALL_LOCK.release()


@command("reload")
def _cmd_reload() -> dict:
    """Stop the server, re-read the bridge files from disk, and restart."""
    script_path = _SCRIPT_PATH
    if not script_path or not os.path.isfile(script_path):
        return {"error": f"Cannot find script path (got: {script_path!r}). Restart manually."}
    if updates.install_in_progress():
        raise RuntimeError("A bridge update is being installed; reload when it finishes.")
    _schedule_editor_callback(_reload_from_disk)
    return {"message": f"Reloading from {script_path}..."}


# ── Updates ────────────────────────────────────────────────────────────────

_update_state: Optional[dict] = None
_update_lock = threading.Lock()
_reload_requested = False       # set off the editor thread; _tick schedules the reload


def _bridge_dir() -> str:
    return os.path.dirname(_SCRIPT_PATH) if _SCRIPT_PATH else ""


def _update_snapshot() -> Optional[dict]:
    with _update_lock:
        state = dict(_update_state) if _update_state else None
    if state is not None:
        bridge_dir = _bridge_dir()
        state["install"] = (
            "unknown" if not bridge_dir
            else "git" if updates.find_git_checkout(bridge_dir)
            else "copy"
        )
    return state


def _record_update_check(state: dict) -> None:
    global _update_state
    with _update_lock:
        _update_state = state
    if state.get("available"):
        bridge_dir = _bridge_dir()
        how = (
            "run git pull in the bridge checkout"
            if bridge_dir and updates.find_git_checkout(bridge_dir)
            else 'run the bridge command "bridge.update"'
        )
        _log(
            f"Bridge {VERSION} is out of date: {state['latest']} is available. "
            f"To update, {how}.",
            "warn",
        )


def _background_update_check(delay_s: float = 3.0) -> None:
    """Check for a newer bridge once after start; install it if auto_update is on."""
    global _reload_requested
    bridge_dir = _bridge_dir()
    settings = updates.load_settings(bridge_dir) if bridge_dir else {"check_for_updates": True, "auto_update": False}
    if not settings["check_for_updates"]:
        return
    time.sleep(delay_s)
    state = updates.check(VERSION)
    _record_update_check(state)
    if not (state.get("available") and settings["auto_update"] and bridge_dir):
        return
    try:
        outcome = updates.apply_update(bridge_dir, VERSION)
    except Exception as exc:
        _log(f"Automatic bridge update failed; nothing was replaced or it was rolled back: {exc}", "error")
        return
    if outcome.get("updated"):
        _log(f"Bridge updated to {outcome['version']} (backup in {outcome['backup']}); "
             "reloading once no command is running", "warn")
    if outcome.get("reload_needed"):
        _reload_requested = True


@command("bridge.check_update")
def _cmd_bridge_check_update() -> dict:
    """Check now whether a newer bridge is published."""
    state = updates.check(VERSION)
    _record_update_check(state)
    return _update_snapshot() or state


@command("bridge.update")
def _cmd_bridge_update(reload: bool = True, allow_downgrade: bool = False) -> dict:
    """Download, verify and install the published bridge files, then reload.

    Every file is verified against the release manifest before anything is
    replaced, and each install keeps the files it replaced in its own
    .bridge-backup/<installed version>-<UTC time>/ folder. A bridge running
    from a git checkout is not changed; use git pull. The reload waits until
    no command is running or pending.
    """
    global _reload_requested
    bridge_dir = _bridge_dir()
    if not bridge_dir or not os.path.isfile(os.path.join(bridge_dir, "server.py")):
        raise RuntimeError("Cannot find the bridge folder to update. Update the files manually.")
    outcome = updates.apply_update(bridge_dir, VERSION, allow_downgrade=allow_downgrade)
    if outcome.get("updated"):
        _record_update_check(updates.check(outcome["version"]))
    # Also reload when an earlier install with reload=false left newer files on disk.
    outcome["reloading"] = bool(outcome.get("reload_needed") and reload)
    if outcome["reloading"]:
        _reload_requested = True
    return outcome


# ── Actor commands ─────────────────────────────────────────────────────────


def _get_actor_sub():
    return unreal.get_editor_subsystem(unreal.EditorActorSubsystem)


def _find_actor(identifier: str) -> unreal.Actor:
    """Resolve an actor by path, label, or internal name."""
    for a in _get_actor_sub().get_all_level_actors():
        if a.get_path_name() == identifier or a.get_actor_label() == identifier or a.get_name() == identifier:
            return a
    raise ValueError(f"Actor not found: {identifier}")


@command("actors.list")
def _cmd_actors_list(class_filter: str = "") -> dict:
    actors = _get_actor_sub().get_all_level_actors()
    if class_filter:
        actors = [a for a in actors if class_name_of(a) == class_filter]
    return {"actors": [_safe_actor_summary(a) for a in actors], "count": len(actors)}


@command("actors.selected")
def _cmd_actors_selected() -> dict:
    actors = _get_actor_sub().get_selected_level_actors()
    return {"actors": [_safe_actor_summary(a) for a in actors], "count": len(actors)}


@command("actors.spawn")
def _cmd_actors_spawn(
    asset_path: str = "",
    actor_class: str = "",
    class_name: str = "",
    location: Optional[List[float]] = None,
    rotation: Optional[List[float]] = None,
    label: str = "",
    transaction: str = "",
) -> dict:
    def _do():
        loc = unreal.Vector(*(location or [0, 0, 0]))
        rot = _rotator(rotation if rotation is not None else [0, 0, 0])
        actor = None
        # Accept class_name as alias for actor_class
        cls_name = actor_class or class_name
        sub = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
        if asset_path:
            asset = unreal.load_asset(asset_path)
            if not asset:
                raise ValueError(f"Asset not found: {asset_path}")
            actor = sub.spawn_actor_from_object(asset, loc, rot)
        elif cls_name:
            cls = getattr(unreal, cls_name, None)
            if cls is None:
                raise ValueError(f"Class not found: {cls_name}")
            actor = sub.spawn_actor_from_class(cls, loc, rot)
        else:
            raise ValueError("Provide asset_path or actor_class")
        if actor is None:
            raise RuntimeError("Spawn failed")
        if label:
            actor.set_actor_label(label)
        return {"actor": actor_summary(actor)}
    txn = transaction or f"Spawn {actor_class or asset_path}"
    with unreal.ScopedEditorTransaction(txn):
        return _do()


@command("actors.duplicate")
def _cmd_actors_duplicate(
    source: str,
    location: Optional[List[float]] = None,
    rotation: Optional[List[float]] = None,
    label: str = "",
    transaction: str = "",
) -> dict:
    """Duplicate an existing actor (preserves mesh, materials, properties).
    source: label or path of actor to duplicate."""
    def _do():
        src = _find_actor(source)
        sub = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
        # Duplicate via EditorActorSubsystem
        dup = sub.duplicate_actor(src)
        if dup is None:
            raise RuntimeError(f"Failed to duplicate {source}")
        if location or rotation or label:
            dup.modify()
        if location:
            dup.set_actor_location(unreal.Vector(*location), False, False)
        if rotation:
            dup.set_actor_rotation(_rotator(rotation), False)
        if label:
            dup.set_actor_label(label)
        return {"actor": actor_summary(dup)}
    txn = transaction or f"Duplicate {source}"
    with unreal.ScopedEditorTransaction(txn):
        return _do()


@command("actors.delete")
def _cmd_actors_delete(targets: List[str], transaction: str = "") -> dict:
    txn = transaction or f"Delete {len(targets)} actor(s)"
    with unreal.ScopedEditorTransaction(txn):
        sub = _get_actor_sub()
        all_actors = sub.get_all_level_actors()
        removed: List[str] = []
        failed: List[dict] = []
        for t in targets:
            actor = next(
                (a for a in all_actors if a.get_path_name() == t or a.get_actor_label() == t),
                None,
            )
            if actor is None:
                failed.append({"target": t, "reason": "not found"})
            elif sub.destroy_actor(actor):
                removed.append(t)
            else:
                # destroy_actor reports failure by return value, not by raising.
                failed.append({"target": t, "reason": "destroy_actor returned False"})
    return {"deleted": removed, "count": len(removed), "failed": failed}


@command("actors.transform")
def _cmd_actors_transform(
    target: str,
    location: Optional[List[float]] = None,
    rotation: Optional[List[float]] = None,
    scale: Optional[List[float]] = None,
    transaction: str = "",
) -> dict:
    txn = transaction or f"Transform {target}"
    with unreal.ScopedEditorTransaction(txn):
        actor = _find_actor(target)
        if location is not None or rotation is not None or scale is not None:
            actor.modify()
        if location is not None:
            actor.set_actor_location(unreal.Vector(*location), False, False)
        if rotation is not None:
            actor.set_actor_rotation(_rotator(rotation), False)
        if scale is not None:
            actor.set_actor_scale3d(unreal.Vector(*scale))
    return {"actor": actor_summary(actor)}


@command("actors.properties")
def _cmd_actors_properties(target: str, properties: List[str]) -> dict:
    actor = _find_actor(target)
    vals = {}
    for p in properties:
        try:
            vals[p] = to_json_safe(actor.get_editor_property(p))
        except Exception as exc:
            vals[p] = f"<error: {exc}>"
    return {"target": target, "properties": vals}


@command("actors.set_color")
def _cmd_actors_set_color(target: str, color: List[float], transaction: str = "") -> dict:
    """Set the color of an actor by creating a MaterialInstanceConstant and applying it.
    color is [r, g, b, a] with 0.0-1.0 range."""
    txn = transaction or f"Set color on {target}"
    with unreal.ScopedEditorTransaction(txn):
        actor = _find_actor(target)
        
        # Create unique material name from color
        color_hex = "".join(f"{int(c*255):02x}" for c in color[:3])
        mat_name = f"MI_{color_hex}"
        mat_path = f"/Game/Materials/{mat_name}"
        
        # Reuse existing material if same color was already created
        mic = None
        if unreal.EditorAssetLibrary.does_asset_exist(mat_path):
            mic = unreal.load_asset(mat_path)
        else:
            parent = unreal.load_asset("/Engine/EditorShapes/Materials/M_ShapeMaster")
            factory = unreal.MaterialInstanceConstantFactoryNew_BaseMaterial()
            asset_tools = unreal.AssetToolsHelpers.get_asset_tools()
            mic = asset_tools.create_asset(mat_name, "/Game/Materials", None, factory)
            mic.set_editor_property("parent", parent)
            
            param = unreal.VectorParameterValue()
            param.parameter_info = unreal.MaterialParameterInfo(name="ShapeColor")
            param.parameter_value = unreal.LinearColor(r=color[0], g=color[1], b=color[2], a=color[3] if len(color) > 3 else 1.0)
            mic.set_editor_property("vector_parameter_values", [param])
        
        # Apply to all material slots on all mesh components
        applied = 0
        for comp in actor.get_components_by_class(unreal.StaticMeshComponent):
            for i in range(comp.get_num_materials()):
                comp.set_material(i, mic)
                applied += 1
    
    return {"target": target, "color": color, "material": mat_path, "slots_applied": applied}


@command("actors.set_property")
def _cmd_actors_set_property(target: str, property_name: str, value: Any, transaction: str = "") -> dict:
    txn = transaction or f"Set {property_name} on {target}"
    with unreal.ScopedEditorTransaction(txn):
        actor = _find_actor(target)
        actor.set_editor_property(property_name, value)
    return {"target": target, "property": property_name, "value": to_json_safe(value)}


# ── Asset commands ─────────────────────────────────────────────────────────


@command("assets.list")
def _cmd_assets_list(
    directory: str = "/Game/",
    recursive: bool = True,
    class_filter: str = "",
) -> dict:
    paths = unreal.EditorAssetLibrary.list_assets(directory, recursive=recursive)
    if class_filter:
        filtered = []
        for p in paths:
            data = unreal.EditorAssetLibrary.find_asset_data(p)
            if data:
                cls = str(data.asset_class_path.asset_name) if hasattr(data, "asset_class_path") else str(getattr(data, "asset_class", ""))
                if cls == class_filter:
                    filtered.append(str(p))
        paths = filtered
    else:
        paths = [str(p) for p in paths]
    return {"assets": paths, "count": len(paths)}


@command("assets.info")
def _cmd_assets_info(path: str) -> dict:
    data = unreal.EditorAssetLibrary.find_asset_data(path)
    if data is None:
        raise ValueError(f"Asset not found: {path}")
    return {"asset": to_json_safe(data)}


@command("assets.exists")
def _cmd_assets_exists(path: str) -> dict:
    return {"exists": unreal.EditorAssetLibrary.does_asset_exist(path), "path": path}


@command("assets.rename")
def _cmd_assets_rename(old_path: str, new_path: str) -> dict:
    ok = unreal.EditorAssetLibrary.rename_asset(old_path, new_path)
    return {"success": ok, "old_path": old_path, "new_path": new_path}


@command("assets.duplicate")
def _cmd_assets_duplicate(source: str, destination: str) -> dict:
    result = unreal.EditorAssetLibrary.duplicate_asset(source, destination)
    return {"success": result is not None, "source": source, "destination": destination}


@command("assets.delete")
def _cmd_assets_delete(path: str) -> dict:
    ok = unreal.EditorAssetLibrary.delete_asset(path)
    return {"success": ok, "path": path}


@command("assets.save")
def _cmd_assets_save(path: str) -> dict:
    ok = unreal.EditorAssetLibrary.save_asset(path)
    return {"success": ok, "path": path}


@command("assets.search")
def _cmd_assets_search(
    query: str = "",
    class_name: str = "",
    directory: str = "/Game/",
    recursive: bool = True,
    limit: int = 25,
    spawnable_only: bool = True,
) -> dict:
    """Search assets by keyword. Returns spawnable BlueprintGeneratedClass assets by default.
    query: keyword to search in asset names (case-insensitive, supports multiple words)
    spawnable_only: if True, only return BlueprintGeneratedClass (props you can spawn)
    """
    reg = unreal.AssetRegistryHelpers.get_asset_registry()
    assets = reg.get_assets_by_path(directory, recursive=recursive)
    
    keywords = [w.lower() for w in query.split()] if query else []
    matches = []
    
    for a in assets:
        name = str(a.asset_name).lower()
        cls = str(a.asset_class_path.asset_name) if hasattr(a, "asset_class_path") else str(a.asset_class)
        
        # Filter by class if specified
        if class_name and class_name.lower() not in cls.lower():
            continue
        
        # Filter to spawnable props by default
        if spawnable_only and "BlueprintGeneratedClass" not in cls:
            continue
        
        # Match all keywords
        if keywords and not all(kw in name or kw in str(a.package_name).lower() for kw in keywords):
            continue
        
        path = str(a.package_name)
        matches.append({
            "name": str(a.asset_name),
            "path": path,
            "spawn_path": f"{path}.{str(a.asset_name)}",
            "class": cls,
        })
        if len(matches) >= limit:
            break
    
    return {"matches": matches, "count": len(matches), "query": query}


@command("assets.selected")
def _cmd_assets_selected() -> dict:
    sel = unreal.EditorUtilityLibrary.get_selected_assets()
    return {"assets": [to_json_safe(a) for a in sel], "count": len(sel)}


@command("assets.import_task")
def _cmd_assets_import(
    source_file: str,
    destination_path: str,
    replace_existing: bool = True,
    automated: bool = True,
    save: bool = True,
) -> dict:
    task = unreal.AssetImportTask()
    task.filename = source_file
    task.destination_path = destination_path
    task.replace_existing = replace_existing
    task.automated = automated
    task.save = save
    unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks([task])
    imported = [str(p) for p in task.imported_object_paths] if hasattr(task, "imported_object_paths") else []
    return {"imported": imported, "source": source_file}


# ── Level commands ─────────────────────────────────────────────────────────


@command("level.info")
def _cmd_level_info() -> dict:
    world = unreal.EditorLevelLibrary.get_editor_world()
    actors = _get_actor_sub().get_all_level_actors()
    return {
        "world_name": world.get_name() if world else "None",
        "actor_count": len(actors),
    }


@command("level.save")
def _cmd_level_save() -> dict:
    ok = unreal.EditorLevelLibrary.save_current_level()
    return {"success": ok}


# ── Viewport commands ──────────────────────────────────────────────────────


@command("viewport.camera")
def _cmd_viewport_camera() -> dict:
    loc, rot = unreal.EditorLevelLibrary.get_level_viewport_camera_info()
    return {"location": to_json_safe(loc), "rotation": to_json_safe(rot)}


@command("viewport.set_camera")
def _cmd_viewport_set_camera(
    location: Optional[List[float]] = None,
    rotation: Optional[List[float]] = None,
) -> dict:
    cur_loc, cur_rot = unreal.EditorLevelLibrary.get_level_viewport_camera_info()
    loc = unreal.Vector(*location) if location else cur_loc
    rot = _rotator(rotation) if rotation else cur_rot
    unreal.EditorLevelLibrary.set_level_viewport_camera_info(loc, rot)
    return {"location": to_json_safe(loc), "rotation": to_json_safe(rot)}


# ── Material commands ──────────────────────────────────────────────────────


@command("materials.create_instance")
def _cmd_materials_create_instance(
    parent_path: str,
    instance_name: str,
    destination: str = "/Game/Materials",
    scalar_params: Optional[Dict[str, float]] = None,
    vector_params: Optional[Dict[str, List[float]]] = None,
    texture_params: Optional[Dict[str, str]] = None,
) -> dict:
    tools = unreal.AssetToolsHelpers.get_asset_tools()
    factory = unreal.MaterialInstanceConstantFactoryNew()
    mi = tools.create_asset(instance_name, destination, unreal.MaterialInstanceConstant, factory)
    if not mi:
        raise RuntimeError(f"Failed to create material instance '{instance_name}'")
    parent = unreal.EditorAssetLibrary.load_asset(parent_path)
    if parent:
        mi.set_editor_property("parent", parent)
    if scalar_params:
        for k, v in scalar_params.items():
            unreal.MaterialEditingLibrary.set_material_instance_scalar_parameter_value(mi, k, v)
    if vector_params:
        for k, v in vector_params.items():
            col = unreal.LinearColor(*v) if len(v) == 4 else unreal.LinearColor(v[0], v[1], v[2], 1.0)
            unreal.MaterialEditingLibrary.set_material_instance_vector_parameter_value(mi, k, col)
    if texture_params:
        for k, v in texture_params.items():
            tex = unreal.EditorAssetLibrary.load_asset(v)
            if tex:
                unreal.MaterialEditingLibrary.set_material_instance_texture_parameter_value(mi, k, tex)
    return {"path": str(mi.get_path_name())}


# ── Verse device commands ──────────────────────────────────────────────────

_clip_ready = False


def _clip_init() -> None:
    global _clip_ready, ctypes, u32, k32, CF_UNICODETEXT, GMEM_MOVEABLE
    if _clip_ready:
        return
    import ctypes
    from ctypes import wintypes
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    u32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32
    u32.OpenClipboard.argtypes = [wintypes.HWND]
    u32.GetClipboardData.restype = wintypes.HANDLE
    u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    u32.SetClipboardData.restype = wintypes.HANDLE
    k32.GlobalAlloc.restype = wintypes.HGLOBAL
    k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    _clip_ready = True


def _open_clip_retry():
    _clip_init()
    for _ in range(40):
        if u32.OpenClipboard(0):
            return True
        time.sleep(0.05)
    return False


def _clip_get():
    _clip_init()
    if not _open_clip_retry():
        raise RuntimeError("OpenClipboard failed")
    try:
        h = u32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return None
        p = k32.GlobalLock(h)
        try:
            return ctypes.wstring_at(p)
        finally:
            k32.GlobalUnlock(h)
    finally:
        u32.CloseClipboard()


def _clip_set(text):
    _clip_init()
    buf = ctypes.create_unicode_buffer(text)
    h = k32.GlobalAlloc(GMEM_MOVEABLE, ctypes.sizeof(buf))
    p = k32.GlobalLock(h)
    ctypes.memmove(p, buf, ctypes.sizeof(buf))
    k32.GlobalUnlock(h)
    if not _open_clip_retry():
        raise RuntimeError("OpenClipboard failed for set")
    try:
        u32.EmptyClipboard()
        if not u32.SetClipboardData(CF_UNICODETEXT, h):
            raise RuntimeError("SetClipboardData failed")
    finally:
        u32.CloseClipboard()


def _export_t3d_impl(actor, filename: str = "") -> str:
    sub = _get_actor_sub()
    previous_selection = sub.get_selected_level_actors()
    path = os.path.abspath(filename or os.path.join(
        tempfile.gettempdir(), f"uefn_t3d_{actor.get_name()}.t3d"
    )).replace("\\", "/")
    try:
        sub.set_selected_level_actors([actor])
        task = unreal.AssetExportTask()
        task.object = unreal.get_editor_subsystem(
            unreal.UnrealEditorSubsystem
        ).get_editor_world()
        task.filename = path
        task.selected = True
        task.automated = True
        task.replace_identical = True
        task.prompt = False
        unreal.Exporter.run_asset_export_task(task)
    finally:
        sub.set_selected_level_actors(previous_selection)
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        raise RuntimeError(f"T3D export failed or produced an empty file: {path}")
    return path


def _t3d_parse(text) -> list[dict]:
    blocks = []
    stack = []
    for line_index, line in enumerate(text.splitlines()):
        stripped = line.strip()
        if stripped.startswith("Begin Object"):
            class_match = re.search(r"Class=([^\s]+)", stripped)
            name_match = re.search(r'Name="([^"]+)"', stripped)
            path_match = re.search(r'ExportPath="([^"]+)"', stripped)
            blocks.append({
                "class": class_match.group(1) if class_match else "",
                "name": name_match.group(1) if name_match else "",
                "export_path": path_match.group(1) if path_match else "",
                "start": line_index,
                "end": None,
                "parent": stack[-1] if stack else None,
            })
            stack.append(len(blocks) - 1)
        elif stripped.startswith("End Object") and stack:
            blocks[stack.pop()]["end"] = line_index
    return blocks


@command("verse.find_device")
def _cmd_verse_find_device(query: str = "", class_filter: str = "VerseDevice_C") -> dict:
    devices = []
    query_lower = query.lower()
    for actor in _get_actor_sub().get_all_level_actors():
        class_name = class_name_of(actor)
        if class_filter and class_name != class_filter:
            continue
        if query and actor.get_name() != query and query_lower not in actor.get_actor_label().lower():
            continue
        try:
            folder = str(actor.get_folder_path())
        except Exception:
            folder = ""
        devices.append({
            "name": actor.get_name(),
            "label": actor.get_actor_label(),
            "class": class_name,
            "path": actor.get_path_name(),
            "folder": folder,
        })
    return {"devices": devices, "count": len(devices)}


@command("verse.export_t3d")
def _cmd_verse_export_t3d(target: str, filename: str = "") -> dict:
    """Export one device. Parse the file programmatically, never dump raw T3D
    at the user; this is the only reliable read path for Verse strings and enums.
    """
    actor = _find_actor(target)
    path = _export_t3d_impl(actor, filename)
    return {"file": path, "size_bytes": os.path.getsize(path), "target": actor.get_name()}


@command("verse.get_properties")
def _cmd_verse_get_properties(path: str, properties: List[str]) -> dict:
    """Read subobject properties. VerseStringProperty fields always error here
    by design; read them via verse.export_t3d instead.
    """
    obj = unreal.load_object(None, path)
    if obj is None:
        raise ValueError(f"Object not found: {path}")
    values = {}
    for property_name in properties:
        try:
            values[property_name] = to_json_safe(obj.get_editor_property(property_name))
        except Exception as exc:
            values[property_name] = f"<error: {exc}>"
    return {"path": path, "class": class_name_of(obj), "properties": values}


@command("verse.set_property")
def _cmd_verse_set_property(
    path: str,
    property_name: str,
    value: Any = None,
    is_object_ref: bool = False,
    transaction: str = "",
) -> dict:
    """Write numeric, object-reference, and object-reference-array properties.
    Verse strings, enums, and options need the clipboard T3D roundtrip via exec;
    see RULES.md.
    """
    obj = unreal.load_object(None, path)
    if obj is None:
        raise ValueError(f"Object not found: {path}")
    resolved_value = value
    if is_object_ref:
        resolved_value = unreal.load_object(None, value)
        if resolved_value is None:
            try:
                resolved_value = _find_actor(value)
            except Exception:
                resolved_value = None
        if resolved_value is None:
            raise ValueError(f"Reference not found: {value}")
    with unreal.ScopedEditorTransaction(transaction or f"Set {property_name}"):
        obj.modify()
        obj.set_editor_property(property_name, resolved_value)
    return {"path": path, "property": property_name, "value": to_json_safe(resolved_value)}


# ── Batch / utility commands ──────────────────────────────────────────────


@command("batch.exec")
def _cmd_batch_exec(commands: List[dict], transaction: str = "") -> dict:
    """Execute multiple commands in sequence within a single undo transaction."""
    # Coerce transaction to string (AI sometimes passes bool)
    txn = str(transaction) if transaction and not isinstance(transaction, str) else (transaction or f"Batch: {len(commands)} commands")
    results = []
    with unreal.ScopedEditorTransaction(txn):
        for i, item in enumerate(commands):
            name = item.get("command", "")
            params = item.get("params", {})
            params.pop("transaction", None)  # avoid nested transactions
            if (
                name.startswith("mcp.")
                or name.startswith("toolsets.")
                or name in TOOLSET_ROUTES
            ):
                results.append({
                    "index": i,
                    "success": False,
                    "error": (
                        f"'{name}' is asynchronous and cannot run inside "
                        "batch.exec. Call it separately."
                    ),
                })
                continue
            if name in _NETWORK_COMMANDS:
                # A batch runs on the editor thread; downloads would freeze the editor.
                results.append({
                    "index": i,
                    "success": False,
                    "error": (
                        f"'{name}' does network work and cannot run inside "
                        "batch.exec. Call it separately."
                    ),
                })
                continue
            try:
                r = run_command(name, params)
                results.append({"index": i, "success": True, "result": r})
            except Exception as exc:
                failure = {"index": i, "success": False, "error": str(exc)}
                failure.update({
                    key: value for key, value in getattr(exc, "fields", {}).items()
                    if key not in failure
                })
                results.append(failure)
    return {"results": results, "count": len(results)}


@command("undo")
def _cmd_undo() -> dict:
    ok = unreal.EditorLoadingAndSavingUtils.unload_unused_assets if hasattr(unreal, "GEditor") else False
    # GEditor access varies; use the transaction system
    try:
        unreal.SystemLibrary.execute_console_command(None, "TRANSACTION UNDO")
        return {"success": True}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


@command("redo")
def _cmd_redo() -> dict:
    try:
        unreal.SystemLibrary.execute_console_command(None, "TRANSACTION REDO")
        return {"success": True}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


@command("fix_throttle")
def _cmd_fix_throttle() -> dict:
    """Disable 'Use Less CPU when in Background'; callable at any time."""
    _disable_background_throttle()
    return {"success": True}


@command("store.install")
def _cmd_store_install(slug: str, version: str = "latest") -> dict:
    """Download and install a script from uefn.sh into the current project.

    Args:
        slug: Script slug from uefn.sh (e.g. 'advanced-matchmaking')
        version: Version string to install, or 'latest' for the newest
    """
    import urllib.request
    import urllib.error
    import tempfile
    import zipfile

    STORE_API = "https://uefn.sh/api/bridge/install"

    # Get the project content directory
    project = unreal.ValkyrieProjectLibrary.get_main_project()
    content_dir = unreal.ValkyrieProjectLibrary.get_project_content_dir(project)
    if not content_dir:
        return {"ok": False, "error": "Could not determine project content directory"}

    # Request download URL from uefn.sh
    _log(f"[store] Requesting install: {slug} v{version}")
    req_data = json.dumps({"slug": slug, "version": version}).encode()
    req = urllib.request.Request(
        STORE_API,
        data=req_data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        resp = urllib.request.urlopen(req, timeout=30)
        data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode())
            return {"ok": False, "error": err.get("error", f"HTTP {e.code}")}
        except Exception:
            return {"ok": False, "error": f"HTTP {e.code}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}

    download_url = data.get("url")
    script_name = data.get("name", slug)
    version_str = data.get("version", version)
    if not download_url:
        return {"ok": False, "error": "No download URL returned"}

    # Download the zip
    _log(f"[store] Downloading {script_name} v{version_str}...")
    tmp_path = os.path.join(tempfile.gettempdir(), f"uefn_store_{slug}.zip")
    try:
        urllib.request.urlretrieve(download_url, tmp_path)
    except Exception as e:
        return {"ok": False, "error": f"Download failed: {e}"}

    # Extract to project content dir
    dest_folder = os.path.join(content_dir, "Scripts", slug)
    os.makedirs(dest_folder, exist_ok=True)

    try:
        with zipfile.ZipFile(tmp_path, "r") as zf:
            zf.extractall(dest_folder)
        file_count = len(os.listdir(dest_folder))
    except Exception as e:
        return {"ok": False, "error": f"Extraction failed: {e}"}
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

    _log(f"[store] Installed {script_name} v{version_str} → {dest_folder} ({file_count} files)")
    return {
        "ok": True,
        "script": script_name,
        "version": version_str,
        "folder": dest_folder,
        "files": file_count,
    }


# ── HTTP layer ─────────────────────────────────────────────────────────────


class _Handler(BaseHTTPRequestHandler):
    """Minimal REST handler.  GET / for health; POST / to run commands."""

    def _authorized(self) -> bool:
        if not self._origin_is_allowed():
            self._respond(403, json.dumps({
                "ok": False,
                "error": "Cross-origin requests must originate from loopback",
            }).encode())
            return False
        token = bridge_token(_bridge_dir())
        # HTTPMessage decodes raw header bytes as Latin-1.
        supplied = self.headers.get("X-Bridge-Token", "").encode("latin-1")
        if token and not hmac.compare_digest(supplied, token.encode()):
            self._respond(401, json.dumps({"ok": False, "error": "bridge token required"}).encode())
            return False
        return True

    def do_GET(self) -> None:
        if not self._authorized():
            return
        body = json.dumps({
            # Clients identify the bridge by this field; it keeps the original
            # project name so existing tools still find it.
            "bridge": "uefn-python-bridge",
            "name": "uefn-agent-bridge",
            "version": VERSION,
            "port": _active_port,
            "commands": sorted(_commands),
            "activity": _activity_snapshot(),
            "update": _update_snapshot(),
        }).encode()
        self._respond(200, body)

    def do_POST(self) -> None:
        # ThreadingHTTPServer lets shutdown proceed while a handler is slow.
        # Do not hold a process-global lock while reading an untrusted body.
        # Actual editor work and MCP network dispatch are serialized later.
        if not self._server_accepts_dispatch():
            self._respond_stopping()
            return
        self._handle_post()

    def _handle_post(self) -> None:
        if not self._authorized():
            return
        content_type = self.headers.get("Content-Type", "")
        media_type = content_type.split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            self._respond(415, json.dumps({
                "ok": False,
                "error": "Content-Type must be application/json",
            }).encode())
            return
        if self.headers.get("Transfer-Encoding"):
            self._respond(400, json.dumps({
                "ok": False,
                "error": "Transfer-Encoding is not supported",
            }).encode())
            return
        try:
            content_length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._respond(411, json.dumps({
                "ok": False,
                "error": "A valid Content-Length header is required",
            }).encode())
            return
        if content_length < 1:
            self._respond(400, json.dumps({
                "ok": False,
                "error": "Request body must not be empty",
            }).encode())
            return
        if content_length > MAX_REQUEST_BYTES:
            self._respond(413, json.dumps({
                "ok": False,
                "error": f"Request body exceeds {MAX_REQUEST_BYTES} bytes",
            }).encode())
            return
        try:
            raw = self.rfile.read(content_length)
            payload = json.loads(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            self._respond(400, json.dumps({"ok": False, "error": f"Bad JSON: {exc}"}).encode())
            return

        if not isinstance(payload, dict):
            self._respond(400, json.dumps({
                "ok": False,
                "error": "Request JSON must be an object",
            }).encode())
            return

        cmd = payload.get("command", "")
        params = payload.get("params", {})
        timeout_s = payload.get("timeout_s")
        if_busy = payload.get("if_busy", "wait")
        if not isinstance(cmd, str) or not cmd:
            self._respond(400, json.dumps({
                "ok": False,
                "error": "'command' must be a non-empty string",
            }).encode())
            return
        if not isinstance(params, dict):
            self._respond(400, json.dumps({"ok": False, "error": "'params' must be an object"}).encode())
            return
        if if_busy not in ("wait", "reject"):
            self._respond(400, json.dumps({
                "ok": False,
                "error": "'if_busy' must be 'wait' or 'reject'",
            }).encode())
            return
        job_id = payload.get("job_id")
        if job_id is not None and not (isinstance(job_id, str) and _JOB_ID_RE.match(job_id)):
            self._respond(400, json.dumps({
                "ok": False,
                "error": "'job_id' must be 1 to 64 letters, digits or . _ : -",
            }).encode())
            return
        # Without an explicit timeout_s, slow native tools (session start, push,
        # Verse build) get a deadline that fits them; everything else gets 30 s.
        request_timeout_s = (
            max(1.0, min(600.0, float(timeout_s)))
            if isinstance(timeout_s, (int, float))
            else default_deadline_s(cmd, params, REQUEST_TIMEOUT_S)
        )

        rid = uuid.uuid4().hex
        deadline = time.monotonic() + request_timeout_s
        if cmd in _UNSERIALIZED_HTTP_COMMANDS:
            job_id = None  # answered at once: nothing to keep
        if job_id:
            # Known from the start, so job.result finds it even while it waits its turn.
            # A job id still running belongs to that command: sharing it would let this
            # request close the job with its own outcome and drop the real result.
            with _results_lock:
                running = _jobs.get(job_id, {}).get("state") == "running"
                if not running:
                    _rid_jobs[rid] = job_id
                    _jobs[_open_job_locked(rid, cmd)]["queued"] = True
            if running:
                self._respond(409, json.dumps({
                    "ok": False,
                    "route": _command_route(cmd),
                    "job_id": job_id,
                    "error": (
                        f"'{cmd}' was not started: job '{job_id}' is still running. Send "
                        "job.result with that job_id for its result, or give this request a new job_id."
                    ),
                }).encode())
                return

        def never_started(response: dict) -> dict:
            if job_id:
                with _results_lock:
                    _rid_jobs.pop(rid, None)
                    _finish_job_locked(job_id, "not_started", response)
            return response

        # Pure status data can remain responsive while an editor tool is active.
        if cmd in _UNSERIALIZED_HTTP_COMMANDS:
            if not self._reserve_dispatch():
                self._respond_stopping()
                return
            resp = _execute_and_respond(rid, cmd, dict(params))
            self._respond(200, json.dumps(resp).encode())
            return

        if if_busy == "reject":
            # Fail fast instead of queueing: nothing was started. A command whose
            # caller timed out can still occupy the editor after releasing the
            # turn, so outstanding editor work counts as busy too.
            acquired = _request_serial_lock.acquire(blocking=False)
            if not acquired or _editor_work_outstanding():
                if acquired:
                    _request_serial_lock.release()
                self._respond(409, json.dumps(never_started({
                    "ok": False,
                    "route": _command_route(cmd),
                    "busy": _activity_snapshot(),
                    "error": f"'{cmd}' was not started because the bridge is busy",
                })).encode())
                return
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not _wait_for_turn(remaining):
                self._respond(200, json.dumps(never_started({
                    "ok": False,
                    "route": _command_route(cmd),
                    "error": f"'{cmd}' expired before serialized dispatch",
                })).encode())
                return
        _set_dispatch_turn(cmd)
        if job_id:
            # A caller that names its job keeps the result however it stops waiting.
            with _results_lock:
                record = _jobs.get(job_id)
                if record is not None and record["state"] == "running":
                    record["queued"] = False
                else:
                    _rid_jobs[rid] = job_id
                    _open_job_locked(rid, cmd)
        status, resp = 500, {"ok": False, "error": f"'{cmd}' failed in the bridge before it answered"}
        try:
            if not self._reserve_dispatch():
                status, resp = 503, {
                    "ok": False,
                    "error": "Bridge server is stopping",
                }
            else:
                status, resp = self._dispatch_serialized(
                    rid, cmd, params, deadline, request_timeout_s
                )
        finally:
            with _results_lock:
                _rid_jobs.pop(rid, None)
                if job_id and rid not in _abandoned_requests and rid not in _outlived_tool_calls:
                    _finish_job_locked(job_id, "done", resp)
            _set_dispatch_turn()
            _request_serial_lock.release()
        try:
            self._respond(status, json.dumps(resp).encode())
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _dispatch_serialized(
        self,
        rid: str,
        cmd: str,
        params: dict,
        deadline: float,
        request_timeout_s: float,
    ) -> tuple[int, dict]:
        """Run one editor or MCP command while the global dispatch lock is held."""
        if cmd in _HTTP_THREAD_COMMANDS:
            direct_params = dict(params)
            if cmd in _MCP_NETWORK_COMMANDS:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return 200, {
                        "ok": False,
                        "route": "mcp",
                        "error": f"'{cmd}' expired before MCP dispatch",
                    }
                direct_params.setdefault("_timeout_s", remaining)
            resp = _execute_and_respond(rid, cmd, direct_params)
            if isinstance(resp, (_MCPFallback, _PendingRegistryCall)):
                resp = {
                    "ok": False,
                    "route": "python",
                    "error": f"'{cmd}' returned an invalid deferred result",
                }
            return 200, resp

        # Unreal-API commands run on the main (game) thread via the tick queue.
        if not self._enqueue_if_active((rid, cmd, params, deadline)):
            return 503, {
                "ok": False,
                "error": "Bridge server is stopping",
            }

        while time.monotonic() < deadline:
            completed = None
            with _results_lock:
                if rid in _results:
                    completed = _results.pop(rid)
            if completed is not None:
                if isinstance(completed, _MCPFallback):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        resp = {
                            "ok": False,
                            "route": "toolset_registry",
                            "error": (
                                f"'{completed.command or cmd}' exhausted its "
                                "deadline before MCP fallback dispatch"
                            ),
                        }
                    else:
                        if not self._reserve_dispatch():
                            resp = {
                                "ok": False,
                                "route": "mcp",
                                "error": "Bridge server stopped before MCP dispatch",
                            }
                        else:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                resp = {
                                    "ok": False,
                                    "route": "mcp",
                                    "error": (
                                        f"'{completed.command or cmd}' exhausted "
                                        "its deadline before MCP dispatch"
                                    ),
                                }
                            else:
                                resp = _execute_mcp_fallback(
                                    completed,
                                    timeout_s=remaining,
                                )
                    _record_history(
                        completed.command or cmd,
                        completed.started_mono,
                        resp,
                    )
                else:
                    resp = completed
                return 200, resp
            time.sleep(POLL_SLEEP_S)
        with _results_lock:
            late = _results.pop(rid, None)
            if late is None:
                job_id = _open_job_locked(rid, cmd)
                _abandoned_requests[rid] = job_id
        if late is not None and not isinstance(late, _MCPFallback):
            return 200, late
        if late is not None:
            return 200, {
                "ok": False,
                "route": "toolset_registry",
                "error": f"'{late.command or cmd}' exhausted its deadline before MCP fallback dispatch",
            }
        return 504, {
            "ok": False,
            "modals": _editor_modals(),
            "route": _command_route(cmd),
            "outcome_unknown": True,
            "job_id": job_id,
            "error": (
                f"'{cmd}' timed out ({request_timeout_s}s). The operation may "
                "still complete if it had already started; it was not retried. "
                f"Its result is kept as job '{job_id}': send job.result with that "
                "job_id (wait_s up to 60) instead of sending the command again."
            ),
        }

    def _server_accepts_dispatch(self) -> bool:
        return (
            self.server is _http
            and bool(getattr(self.server, "_uefn_bridge_accepting", False))
        )

    def _reserve_dispatch(self) -> bool:
        """Commit a worker-thread command before stop marks this server stale."""
        with _http_lifecycle_lock:
            return self._server_accepts_dispatch()

    def _enqueue_if_active(self, item: tuple) -> bool:
        """Atomically validate this server generation and publish editor work."""
        with _http_lifecycle_lock:
            if not self._server_accepts_dispatch():
                return False
            _work_queue.put(item)
            return True

    def _respond_stopping(self) -> None:
        self._respond(503, json.dumps({
            "ok": False,
            "error": "Bridge server is stopping",
        }).encode())

    # Allow cross-origin for web-based tools
    def do_OPTIONS(self) -> None:
        if not self._origin_is_allowed():
            self._respond(403, json.dumps({
                "ok": False,
                "error": "Cross-origin requests must originate from loopback",
            }).encode())
            return
        self.send_response(204)
        self._cors_headers()
        self.end_headers()

    def _respond(self, code: int, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _cors_headers(self) -> None:
        origin = self.headers.get("Origin")
        if origin and self._origin_is_allowed():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Bridge-Token")

    def _origin_is_allowed(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        try:
            parsed = urllib.parse.urlsplit(origin)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                return False
            host = parsed.hostname.rstrip(".").lower()
            if host == "localhost":
                return True
            return ipaddress.ip_address(host).is_loopback
        except (TypeError, ValueError):
            return False

    def log_message(self, *_: Any) -> None:
        pass  # silence default stderr spam


# ── Command execution ──────────────────────────────────────────────────────

_start_mono: float = 0
_dispatch_mode: str = "tick"
_tick_health: int = 0           # incremented by tick callback

# What the bridge is doing, readable from HTTP threads while a command runs.
_activity_lock = threading.Lock()
_last_tick_mono: float = 0.0          # when the editor last ran _tick
_editor_command: Optional[dict] = None   # {"command", "state", "since"} on the editor thread
_dispatch_turn: Optional[dict] = None    # {"command", "since"}: the request whose turn it is
_waiting_requests: int = 0            # requests queued behind that turn


def _set_editor_command(command: str = "", state: str = "running", since: float = 0.0) -> None:
    global _editor_command
    with _activity_lock:
        _editor_command = (
            {"command": command, "state": state, "since": since or time.monotonic()}
            if command else None
        )


def _editor_work_outstanding() -> bool:
    """True while the editor runs, owes or has queued a command, whoever is waiting for it."""
    with _activity_lock:
        running = _editor_command is not None
    return running or bool(_pending_tool_calls) or bool(_outlived_tool_calls) or not _work_queue.empty()


def _set_dispatch_turn(command: str = "") -> None:
    global _dispatch_turn
    with _activity_lock:
        _dispatch_turn = {"command": command, "since": time.monotonic()} if command else None


def _wait_for_turn(timeout_s: float) -> bool:
    """Wait for the one-at-a-time dispatch turn, counted in ``waiting``."""
    global _waiting_requests
    with _activity_lock:
        _waiting_requests += 1
    try:
        return _request_serial_lock.acquire(timeout=timeout_s)
    finally:
        with _activity_lock:
            _waiting_requests -= 1


def _activity_snapshot() -> dict:
    """Report busy versus stalled without waiting for the editor.

    ``editor_tick_age_s`` grows while the editor's game thread is blocked. If
    ``editor_command`` is set, a bridge command is the reason; if it is empty,
    something outside the bridge holds the editor (a modal dialog, a build,
    a hang). ``dispatch_turn`` is the request being served one at a time, and
    ``waiting`` counts the requests queued behind it.
    """
    now = time.monotonic()
    with _activity_lock:
        editor = dict(_editor_command) if _editor_command else None
        turn = dict(_dispatch_turn) if _dispatch_turn else None
        waiting = _waiting_requests
        last_tick = _last_tick_mono
    if editor:
        editor = {"command": editor["command"], "state": editor["state"],
                  "seconds": round(now - editor["since"], 1)}
    if turn:
        turn = {"command": turn["command"], "seconds": round(now - turn["since"], 1)}
    guard = _exec_guard
    if editor and guard is not None:
        # How long the running exec has gone without a sign of work, against its budget.
        editor["exec"] = {
            "quiet_s": round(guard.quiet_s(), 1),
            "budget_s": guard.budget_s,
            "editor_calls": guard.editor_calls,
        }
    return {
        "editor_command": editor,
        "dispatch_turn": turn,
        "waiting": waiting,
        "editor_tick_age_s": round(now - last_tick, 2) if last_tick else None,
    }

# Commands that are safe on the HTTP worker because they make no unreal calls.
_HTTP_THREAD_COMMANDS = frozenset({
    "status",
    "job.result",
    "log",
    "history",
    "bridge.check_update",
    "bridge.update",
    "mcp.status",
    "mcp.list_toolsets",
    "mcp.describe_toolset",
    "mcp.call",
    "mcp.configure",
    "mcp.reset",
})
_MCP_NETWORK_COMMANDS = frozenset({
    "mcp.status",
    "mcp.list_toolsets",
    "mcp.describe_toolset",
    "mcp.call",
})
# Bridge commands that reach the network; they run on the HTTP thread only.
_NETWORK_COMMANDS = frozenset({
    "bridge.check_update",
    "bridge.update",
})
_UNSERIALIZED_HTTP_COMMANDS = frozenset({
    "status",
    "job.result",
    "log",
    "history",
    "bridge.check_update",
})


def _command_route(cmd: str) -> str:
    if cmd.startswith("mcp."):
        return "mcp"
    if cmd.startswith("toolsets.") or cmd in TOOLSET_ROUTES:
        return "toolset_registry"
    return "python"


def _record_history(cmd: str, started_mono: float, resp: dict) -> None:
    elapsed_ms = round((time.monotonic() - started_mono) * 1000, 1)
    entry = {
        "command": cmd,
        "route": resp.get("route", _command_route(cmd)),
        "elapsed_ms": elapsed_ms,
        "ok": resp.get("ok", False),
    }
    if resp.get("fallback_reason"):
        entry["fallback_reason"] = resp["fallback_reason"]
    _history.append(entry)
    while len(_history) > HISTORY_CAP:
        _history.pop(0)


def _execute_and_respond(rid: str, cmd: str, params: dict) -> Any:
    """Execute a command and return the response dict.  Thread-safe logging."""
    t0 = time.monotonic()
    try:
        data = run_command(cmd, params)
        if isinstance(data, (_PendingRegistryCall, _MCPFallback)):
            data.command = cmd
            data.started_mono = t0
            return data
        resp = {"ok": True, "route": _command_route(cmd), "result": data}
    except Exception as exc:
        _log(f"Command '{cmd}' failed: {exc}", "error")
        resp = {
            "ok": False,
            "route": _command_route(cmd),
            "error": str(exc),
            "traceback": traceback.format_exc(),
        }
        if getattr(exc, "outcome_unknown", False):
            resp["outcome_unknown"] = True
        resp.update({
            key: value for key, value in getattr(exc, "fields", {}).items()
            if key not in ("ok", "route", "error")
        })
    _record_history(cmd, t0, resp)
    return resp


def _publish_result(rid: str, result: Any) -> None:
    """Publish a response, or keep it under its job when the caller timed out."""
    with _results_lock:
        if rid in _abandoned_requests:
            job_id = _abandoned_requests.pop(rid)
            outlived = _outlived_tool_calls.get(rid)
            if outlived is not None:
                # Only the deadline passed; the job ends when the native call does.
                outlived.job_id = job_id
            elif isinstance(result, _MCPFallback):
                _finish_job_locked(job_id, "not_started", {
                    "ok": False,
                    "route": "mcp",
                    "error": f"'{result.command}' was not sent to MCP: its caller had timed out",
                })
            else:
                _finish_job_locked(job_id, "done", result)
            return
        _results[rid] = result


def _poll_pending_tool_calls() -> None:
    for rid, pending in list(_pending_tool_calls.items()):
        outcome = pending.poll()
        if outcome is None:
            continue
        del _pending_tool_calls[rid]
        if pending.expired and pending.still_running():
            # The caller hears that it timed out; the native call goes on, and
            # its final result is kept under a job.
            _outlived_tool_calls[rid] = pending
            with _results_lock:
                pending.job_id = _open_job_locked(rid, pending.command, pending.started_mono)
            outcome = dict(outcome, job_id=pending.job_id)
            outcome["error"] += (
                f" It is still running; its result is kept as job '{pending.job_id}': "
                "send job.result with that job_id (wait_s up to 60) instead of sending it again."
            )
        elif pending.expired:
            # It finished as the deadline passed: give its real result.
            outcome = pending.outcome_now()
            _record_history(pending.command, pending.started_mono, outcome)
            _publish_result(rid, outcome)
            continue
        if isinstance(outcome, _MCPFallback):
            outcome.command = pending.command
            outcome.started_mono = pending.started_mono
        else:
            _record_history(pending.command, pending.started_mono, outcome)
        _publish_result(rid, outcome)
    now = time.monotonic()
    for rid, call in list(_outlived_tool_calls.items()):
        if not call.still_running():
            del _outlived_tool_calls[rid]
            final = call.outcome_now() if hasattr(call, "outcome_now") else None
            with _results_lock:
                _finish_job_locked(getattr(call, "job_id", None), "done", final)
        elif now - call.started_mono > OUTLIVED_WATCH_S:
            del _outlived_tool_calls[rid]
            with _results_lock:
                _finish_job_locked(getattr(call, "job_id", None), "unknown", {
                    "ok": False,
                    "route": "toolset_registry",
                    "outcome_unknown": True,
                    "error": f"'{call.command}' was still running after "
                             f"{OUTLIVED_WATCH_S / 60:.0f} minutes; the bridge stopped watching it",
                })
    if not _pending_tool_calls:
        if _outlived_tool_calls:
            oldest = min(_outlived_tool_calls.values(), key=lambda call: call.started_mono)
            _set_editor_command(oldest.command, "outlived_caller", oldest.started_mono)
        else:
            _set_editor_command()


def _cancel_dispatch_state() -> None:
    """Cancel work that must not survive a bridge stop/restart."""
    global _tick_health
    cancellations: Dict[str, dict] = {}
    while True:
        try:
            rid, cmd, _params, _deadline = _work_queue.get_nowait()
        except queue.Empty:
            break
        cancellations[rid] = {
            "ok": False,
            "route": _command_route(cmd),
            "error": f"'{cmd}' was cancelled before editor dispatch",
        }

    for rid, pending in list(_pending_tool_calls.items()):
        cancellations[rid] = {
            "ok": False,
            "route": "toolset_registry",
            "outcome_unknown": True,
            "error": (
                f"'{pending.command}' was pending when the bridge stopped; "
                "the operation may still complete and was not retried"
            ),
        }
    stopped = {
        "ok": False,
        "route": "toolset_registry",
        "outcome_unknown": True,
        "error": "The bridge stopped while this was still running; it may still complete",
    }
    with _results_lock:
        for call in _outlived_tool_calls.values():
            _finish_job_locked(getattr(call, "job_id", None), "unknown", stopped)
    _pending_tool_calls.clear()
    _outlived_tool_calls.clear()
    _set_editor_command()
    _tick_health = 0

    with _results_lock:
        for rid, response in cancellations.items():
            if rid in _abandoned_requests:
                job_id = _abandoned_requests.pop(rid)
                state = "unknown" if response.get("outcome_unknown") else "not_started"
                _finish_job_locked(job_id, state, response)
            else:
                _results[rid] = response


def _tick(dt: float) -> None:
    """Drain the work queue on the editor's main thread (if tick dispatch is active)."""
    global _tick_health, _last_tick_mono, _reload_requested
    _tick_health += 1
    with _activity_lock:
        _last_tick_mono = time.monotonic()
    # A requested reload waits until nothing is running, queued or pending on a
    # native tool, and takes the dispatch turn so nothing starts before it.
    # An install in progress (from any server generation) is waited for, so a
    # reload never reads files that are being swapped.
    if (
        _reload_requested
        and not _pending_tool_calls
        and not _outlived_tool_calls
        and _work_queue.empty()
        and not updates.install_in_progress()
        and _request_serial_lock.acquire(blocking=False)
    ):
        _reload_requested = False
        _schedule_editor_callback(functools.partial(_reload_from_disk, release_turn=True))
    _poll_pending_tool_calls()
    if _pending_tool_calls:
        return
    done = 0
    while not _work_queue.empty() and done < WORKER_BATCH_SIZE:
        try:
            rid, cmd, params, deadline = _work_queue.get_nowait()
        except queue.Empty:
            break
        with _results_lock:
            if rid in _abandoned_requests:
                _finish_job_locked(_abandoned_requests.pop(rid), "not_started", {
                    "ok": False,
                    "route": _command_route(cmd),
                    "error": f"'{cmd}' never started: its caller timed out before the editor reached it",
                })
                done += 1
                continue
        if time.monotonic() >= deadline:
            _publish_result(rid, {
                "ok": False,
                "route": _command_route(cmd),
                "error": f"'{cmd}' expired before it reached the editor thread",
            })
            done += 1
            continue
        _set_editor_command(cmd)
        try:
            response = _execute_and_respond(rid, cmd, params)
        finally:
            _set_editor_command()
        if isinstance(response, _PendingRegistryCall):
            response.deadline_mono = deadline
            _pending_tool_calls[rid] = response
            _set_editor_command(cmd, "waiting_on_tool", response.started_mono)
            done += 1
            break
        else:
            _publish_result(rid, response)
        done += 1
    # Some registry tools complete synchronously. Pick those up this tick.
    _poll_pending_tool_calls()


# ── Start / Stop ───────────────────────────────────────────────────────────


def _pick_port() -> int:
    for port in range(PORT_RANGE_START, PORT_RANGE_END + 1):
        # First check if something is already listening
        test = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        test.settimeout(0.5)
        try:
            test.connect(("127.0.0.1", port))
            test.close()
            continue  # Port in use by a live server
        except (ConnectionRefusedError, OSError, TimeoutError):
            test.close()

        # Try to bind WITHOUT SO_REUSEADDR to avoid ghost binds
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", port))
            s.close()
            return port
        except OSError:
            continue
    raise RuntimeError(f"No free port in {PORT_RANGE_START}-{PORT_RANGE_END}")


def _disable_background_throttle() -> None:
    """Disable 'Use Less CPU when in Background' so tick callbacks fire
    even when UEFN is not the focused window."""
    success = False

    # Method 1: EditorPerformanceSettings CDO
    try:
        settings = unreal.get_default_object(unreal.EditorPerformanceSettings)
        if settings.get_editor_property("use_less_cpu_when_in_background"):
            settings.set_editor_property("use_less_cpu_when_in_background", False)
            _log("Disabled 'Use Less CPU when in Background' via EditorPerformanceSettings")
            success = True
    except Exception as e:
        _log(f"EditorPerformanceSettings method failed: {e}")

    # Method 2: Direct CVar access
    if not success:
        try:
            cvar = unreal.ConsoleVariable.find("t.IdleWhenNotForeground")
            if cvar:
                cvar.set_int(0)
                _log("Disabled background throttle via CVar")
                success = True
        except Exception:
            pass

    # Method 3: Console command with available world context approaches
    if not success:
        for world_ctx in [None]:
            try:
                unreal.SystemLibrary.execute_console_command(
                    world_ctx, "t.IdleWhenNotForeground 0"
                )
                _log("Disabled background throttle via console command")
                success = True
                break
            except Exception:
                pass

    # Method 4: Keep-alive ticker if we cannot disable throttle.
    # ensure ticks fire by periodically requesting focus
    if not success:
        _log("WARNING: Could not disable background CPU throttle. "
             "Manually uncheck: Edit → Editor Preferences → General → "
             "Performance → 'Use Less CPU when in Background'")


def _unregister_tick_callback() -> None:
    """Forget and best-effort unregister the current Slate callback."""
    global _tick_handle
    handle = _tick_handle
    _tick_handle = None
    if handle is None:
        return
    try:
        unreal.unregister_slate_post_tick_callback(handle)
    except Exception as exc:
        _log(f"Tick callback cleanup failed: {exc}", "warn")


def start(port: int = 0, mode: str = "auto") -> int:
    """Start the bridge.  Returns the bound port.

    Args:
        port: Port to bind (0 = auto-detect).
        mode: Deprecated compatibility parameter. Editor work always uses a
            Slate tick callback so Unreal APIs stay on the game thread.
    """
    global _http, _http_thread, _tick_handle, _active_port, _start_mono
    global _dispatch_mode, _toolset_schema_cache, _verse_changed_since_build

    if mode not in ("auto", "direct", "tick"):
        raise ValueError("mode must be 'auto', 'direct', or 'tick'")

    if _http is not None:
        # Check if previous server is actually alive
        if _http_thread and _http_thread.is_alive():
            _log(f"Already running on :{_active_port}", "warn")
            return _active_port
        else:
            _log("Previous server died; cleaning up and restarting")
            with _http_lifecycle_lock:
                _http._uefn_bridge_accepting = False
                _cancel_dispatch_state()
            _unregister_tick_callback()
            try:
                _http.server_close()
            except Exception:
                pass
            _http = None
            _http_thread = None
            _active_port = 0
            _toolset_schema_cache = None

    _verse_changed_since_build = False
    _disable_background_throttle()

    port = port or _pick_port()
    # Override allow_reuse_address to prevent ghost binds
    HTTPServer.allow_reuse_address = False
    http_server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    http_server.daemon_threads = True
    http_server._uefn_bridge_accepting = True
    _http = http_server
    _active_port = port
    _start_mono = time.monotonic()

    # The tick callback is mandatory. A listening server without it would
    # accept editor commands that can only time out in the queue.
    try:
        _tick_handle = unreal.register_slate_post_tick_callback(_tick)
    except Exception as exc:
        http_server._uefn_bridge_accepting = False
        http_server.server_close()
        _http = None
        _http_thread = None
        _tick_handle = None
        _active_port = 0
        _start_mono = 0.0
        _log(f"Tick callback registration failed: {exc}", "error")
        raise RuntimeError(
            "Cannot start bridge without a Slate tick callback"
        ) from exc
    _dispatch_mode = "tick"
    if mode == "direct":
        _log("Dispatch mode 'direct' is deprecated; using safe tick dispatch", "warn")

    def _serve(server_instance: ThreadingHTTPServer = http_server):
        try:
            _log("HTTP server thread started")
            server_instance.serve_forever(poll_interval=0.05)
            _log("HTTP server thread exited normally")
        except Exception as exc:
            _log(f"HTTP server crashed: {exc}", "error")
            import traceback
            _log(traceback.format_exc(), "error")

    _prime_editor_status()
    _http_thread = threading.Thread(target=_serve, daemon=True)
    _http_thread.start()
    _log("Dispatch: tick (game thread)")

    _log(f"Bridge v{VERSION} listening on http://127.0.0.1:{port}")
    _log(f"{len(_commands)} commands registered")
    threading.Thread(target=_background_update_check, daemon=True).start()
    return port


def stop() -> None:
    """Shut the bridge down cleanly."""
    global _http, _http_thread, _tick_handle, _active_port, _toolset_schema_cache

    if _http is None:
        _unregister_tick_callback()
        _cancel_dispatch_state()
        _toolset_schema_cache = None
        _reset_mcp_client(close_async=True)
        _log("Not running", "warn")
        return

    # Mark this server generation stale and drain its editor queue atomically.
    # A handler still reading a request body must not enqueue after this point.
    with _http_lifecycle_lock:
        _http._uefn_bridge_accepting = False
        _cancel_dispatch_state()
    _unregister_tick_callback()
    if _http_thread and _http_thread.is_alive():
        _http.shutdown()
    _http.server_close()
    if _http_thread and _http_thread.is_alive():
        _http_thread.join(timeout=1)

    _log(f"Stopped (was :{_active_port})")
    _http = None
    _http_thread = None
    _active_port = 0
    _toolset_schema_cache = None
    # Waiting handlers consume cancellation results. Late editor results use
    # abandoned-request markers, so neither collection is cleared here.
    _reset_mcp_client(close_async=True)


def restart(port: int = 0) -> int:
    stop()
    time.sleep(0.3)
    return start(port)


# ── Auto-start when executed directly ──────────────────────────────────────

if os.environ.get("UEFN_BRIDGE_NO_AUTOSTART") != "1":
    start()
