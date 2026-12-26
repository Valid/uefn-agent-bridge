"""Unit tests for in-editor registry dispatch without requiring UEFN."""

from __future__ import annotations

import json
import os
import queue
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock


os.environ["UEFN_BRIDGE_NO_AUTOSTART"] = "1"
fake_unreal = sys.modules.get("unreal") or types.ModuleType("unreal")
fake_unreal.log = lambda *_: None
fake_unreal.log_error = lambda *_: None
fake_unreal.log_warning = lambda *_: None
sys.modules["unreal"] = fake_unreal

from bridge import server  # noqa: E402
from bridge.routes import ALIAS_ROUTES, OBJ, SG, VS, RouteCandidate  # noqa: E402


class FakeAsyncResult:
    def __init__(self, *, complete=False, value="{}", error=""):
        self.is_complete = complete
        self.value = value
        self.error = error


class FakeRegistry:
    available = True
    registered = {"ValkyrieToolset.SessionToolset"}
    calls = []
    next_result = FakeAsyncResult()
    execute_error = None
    schemas = [
        {
            "name": "ValkyrieToolset.SessionToolset",
            "version": "1.0",
            "tools": [
                {"name": "GetSessionStatus", "inputSchema": {"type": "object"}},
                {"name": "UnapprovedTool", "inputSchema": {"type": "object"}},
            ],
        },
        {
            "name": "Hidden.EditorToolset",
            "version": "1.0",
            "tools": [{"name": "Dangerous", "inputSchema": {"type": "object"}}],
        },
    ]

    @classmethod
    def is_available(cls):
        return cls.available

    @classmethod
    def is_toolset_registered(cls, name):
        return name in cls.registered

    @classmethod
    def get_all_toolset_json_schemas(cls):
        return json.dumps(cls.schemas)

    @classmethod
    def execute_tool(cls, toolset_name, tool_name, json_input):
        cls.calls.append((toolset_name, tool_name, json.loads(json_input)))
        if cls.execute_error is not None:
            raise cls.execute_error
        return cls.next_result


class NativeSafetyTests(unittest.TestCase):
    session = "ValkyrieFortniteToolset.SessionToolset"
    assets = "EditorToolset.AssetToolset"

    def setUp(self):
        self.registry = mock.Mock()
        self.result = FakeAsyncResult(complete=True)
        self.registry.execute_tool.return_value = self.result
        self.client = mock.Mock()
        self.schemas = []
        for patcher in (
            mock.patch.object(server.unreal, "ToolsetRegistry", self.registry, create=True),
            mock.patch.object(server, "_toolset_schema_cache", self.schemas),
            mock.patch.object(server, "_mcp_client", self.client),
            mock.patch.object(server, "_verse_changed_since_build", False, create=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def expose(self, name, *tools, schema=None):
        self.schemas.append({"name": name, "tools": [
            {"name": name + "." + tool, "inputSchema": schema} for tool in tools
        ]})

    def sent(self):
        return json.loads(self.registry.execute_tool.call_args.args[2])

    def test_validation_refuses_before_dispatch(self):
        schema = {"required": ["n"], "properties": {"n": {"type": "integer"}},
                  "additionalProperties": False}
        self.expose(OBJ, "GetProperties", schema=schema)
        for args, key in (({"n": 2, "extra": True}, "extra"), ({}, "n"), ({"n": False}, "n")):
            response = server._execute_and_respond("rid", "toolsets.call", {
                "toolset_name": OBJ, "tool_name": "GetProperties", "arguments": args,
            })
            self.assertFalse(response["ok"])
            self.assertNotIn("outcome_unknown", response)
            self.assertIn(key, response["error"])
            if "extra" in args:
                self.assertIn("allowed", response["error"].lower())
        self.registry.execute_tool.assert_not_called()
        del schema["additionalProperties"]
        server._cmd_toolsets_call(OBJ, "GetProperties", {"n": 2.0, "extra": True})
        self.assertEqual(self.sent(), {"n": 2.0, "extra": True})

    def test_types_and_string_encoding(self):
        schema = {"properties": {"values": {"type": "string"}, "number": {"type": "number"},
                                 "choice": {"type": ["boolean", "array"]}}}
        self.expose(OBJ, "SetProperties", schema=schema)
        for args in ({"choice": 1}, {"number": True}, {"values": 3}):
            with self.assertRaises(ValueError):
                server._cmd_toolsets_call(OBJ, "SetProperties", args)
        for value in ({"a": 1}, [1]):
            pending = server._cmd_toolsets_call(OBJ, "SetProperties", {
                "values": value, "choice": [], "number": None,
            })
            self.assertEqual(json.loads(self.sent()["values"]), value)
            self.assertIn("values", str(pending.poll()["argument_notes"]))

    def test_validate_adapted_alias_without_controls(self):
        self.expose(OBJ, "GetProperties", schema={
            "required": ["instance"], "properties": {"instance": {"type": "object"}},
            "additionalProperties": False,
        })
        server.run_command("devices.get_properties", {
            "device": {}, "job_id": "j", "timeout_s": 4, "allow_save_all": True,
        })
        self.assertEqual(self.sent(), {"instance": {}})
        with self.assertRaises(ValueError):
            server.run_command("devices.get_properties", {"device": 1})

    def test_no_schema_and_explicit_mcp_skip_validation(self):
        self.expose(OBJ, "SetProperties")
        args = {"values": {"a": 1}}
        server._cmd_toolsets_call(OBJ, "SetProperties", args)
        self.assertEqual(self.sent(), args)
        self.schemas[0]["tools"][0]["inputSchema"] = {"additionalProperties": False}
        server._cmd_mcp_call(OBJ, "SetProperties", args)
        self.client.call_tool.assert_called_once_with(OBJ, "SetProperties", args, timeout=mock.ANY)

    def test_push_waits_for_successful_write_and_completed_build(self):
        self.expose(VS, "WriteFile", "BuildAll")
        self.expose(self.session, "PushChanges")
        self.result.is_complete = False
        pending = server.run_command("verse.write_file", {})
        self.assertIsNone(pending.poll())
        self.assertFalse(server._verse_changed_since_build)
        self.result.is_complete = True
        self.result.error = "write failed"
        pending.poll()
        self.assertFalse(server._verse_changed_since_build)
        self.result.error = ""
        server.run_command("verse.write_file", {}).poll()
        with self.assertRaisesRegex(ValueError, "Verse changed since the last build: run verse.build first"):
            server.run_command("session.push_changes", {})
        build = server.run_command("verse.build", {})
        self.assertTrue(server._verse_changed_since_build)
        self.result.error = "compile error"
        build.poll()
        self.result.error = ""
        self.assertTrue(server.run_command("session.push_changes", {}).poll()["ok"])

    def test_43_writes_and_push_without_diagnostics(self):
        verse = "VerseToolset.VerseToolset"
        tools = ["WriteFile", "Replace", "Move", "Delete", "Copy", "CreateDirectory"]
        self.expose(verse, *tools, "BuildAll")
        self.expose(self.session, "PushChanges")
        for tool in tools:
            server._cmd_toolsets_call(verse, tool).poll()
            self.assertTrue(server._verse_changed_since_build)
            server.run_command("verse.build", {}).poll()
            self.assertFalse(server._verse_changed_since_build)
        server.run_command("session.push_changes", {})
        self.assertEqual(self.registry.execute_tool.call_count, 13)

    def test_push_diagnostics_and_override(self):
        self.expose(VS, "GetLastBuildDiagnostics")
        self.expose(self.session, "PushChanges", schema={"additionalProperties": False})
        errors = [{"severity": "eRrOr" if i else 1, "filePath": "test.verse",
                   "span": {"startLine": 6}, "message": "bad%s" % i} for i in range(6)]
        self.result.value = json.dumps({"returnValue": [{"severity": "Warning"}] + errors})
        with self.assertRaises(ValueError) as caught:
            server.run_command("session.push_changes", {})
        for fragment in ("test.verse:7", "bad0", "bad4"):
            self.assertIn(fragment, str(caught.exception))
        self.assertNotIn("bad5", str(caught.exception))
        self.registry.execute_tool.assert_called_once_with(VS, "GetLastBuildDiagnostics", "{}")
        server._verse_changed_since_build = True
        server.run_command("session.push_changes", {"allow_unverified_build": True})
        self.assertEqual(self.registry.execute_tool.call_count, 2)
        self.assertEqual(self.sent(), {})
        server._verse_changed_since_build = False
        self.result.value = '{"returnValue": [{"severity": "Warning"}]}'
        server.run_command("session.push_changes", {})
        self.assertEqual(self.registry.execute_tool.call_count, 4)

    def test_find_assets_and_delete_guards(self):
        message = ("DeleteEntity restarted the editor in a third-party report (not yet "
                   "reproduced on 44.10); save first, then pass confirm_delete=true")
        for name, tool, alias, override in (
            (self.assets, "FindAssets", "test.find", "allow_project_wide"),
            (SG, "DeleteEntity", "entities.delete", "confirm_delete"),
            ("ValkyrieToolset.EntityToolset", "DeleteEntity", "entities.delete", "confirm_delete"),
        ):
            self.schemas.clear()
            self.expose(name, tool)
            # FindAssets has no friendly command today. Exercise the alias path too.
            route = RouteCandidate(self.assets, "FindAssets")
            with mock.patch.dict(ALIAS_ROUTES, {"test.find": (route,)}), mock.patch.dict(
                server._commands, {"test.find": lambda **args: server._start_alias_call("test.find", args, True)}
            ):
                for entry in ("toolsets.call", "mcp.call", alias):
                    with self.subTest(name=name, entry=entry):
                        self.registry.reset_mock()
                        self.client.reset_mock()
                        args = {"filter": {"folderPath": " "}} if tool == "FindAssets" else {"entity": {}}
                        params = args if entry == alias else {
                            "toolset_name": name, "tool_name": name + "." + tool, "arguments": args,
                        }
                        with self.assertRaises(ValueError) as caught:
                            server.run_command(entry, params)
                        if tool == "DeleteEntity":
                            self.assertEqual(str(caught.exception), message)
                        self.registry.execute_tool.assert_not_called()
                        self.client.call_tool.assert_not_called()
                        server.run_command(entry, dict(params, **{override: True}))
                        if entry == "mcp.call":
                            self.assertEqual(self.client.call_tool.call_args.args[2], args)
                        else:
                            self.assertEqual(self.sent(), args)

    def test_find_assets_requires_folder(self):
        self.expose(self.assets, "FindAssets")
        for args in ({}, {"filter": None}, {"filter": {}}, {"filter": {"folderPath": ""}}):
            with self.assertRaisesRegex(ValueError, "folderPath"):
                server._cmd_toolsets_call(self.assets, "FindAssets", args)
        server._cmd_toolsets_call(self.assets, "FindAssets", {"filter": {"folderPath": "/Game/A"}})
        self.registry.execute_tool.assert_called_once()

    def test_mcp_fallback_write_and_build_error(self):
        from bridge.mcp_client import MCPToolError

        self.client.list_toolsets.return_value = [VS]
        write = server.run_command("verse.write_file", {})
        self.assertFalse(server._verse_changed_since_build)
        self.assertTrue(server._execute_mcp_fallback(write)["ok"])
        self.assertTrue(server._verse_changed_since_build)
        self.client.call_tool.side_effect = MCPToolError("BuildAll", {"isError": True})
        build = server.run_command("verse.build", {})
        self.assertFalse(server._execute_mcp_fallback(build)["ok"])
        self.assertFalse(server._verse_changed_since_build)

    def test_mcp_fallback_guards_and_strips_override(self):
        self.client.list_toolsets.return_value = ["ValkyrieToolset.EntityToolset"]
        with self.assertRaises(ValueError):
            server.run_command("entities.delete", {})
        fallback = server.run_command("entities.delete", {"confirm_delete": True, "entity": {}})
        self.assertTrue(server._execute_mcp_fallback(fallback)["ok"])
        self.client.call_tool.assert_called_once_with(
            "ValkyrieToolset.EntityToolset", "DeleteEntity", {"entity": {}}, timeout=mock.ANY,
        )

    def test_log_evidence_at_completion(self):
        self.expose(VS, "BuildAll")
        self.expose(self.session, "PushChanges", "StartSession", "StartGame")
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
            server.unreal, "Paths", create=True
        ) as paths:
            paths.project_log_dir.return_value = folder
            log = Path(folder) / "editor.log"
            old = Path(folder) / "old.log"
            old.touch()
            os.utime(old, (1, 1))
            for alias in ("verse.build", "session.push_changes", "session.start", "session.start_game"):
                log.write_text("Error old\n", encoding="utf-8")
                pending = server.run_command(alias, {})
                with log.open("a", encoding="utf-8") as stream:
                    stream.write("ignored\nLogValkyrie foo\nLoadingNewContent\nVerseBuild\nValidation\n")
                    for key in ("TOKEN", "PassWord", "secret", "Authorization", "auth_key"):
                        stream.write("Error " + "x" * 300 + key + "\n")
                    stream.write(("Error" + "y" * 400 + "\n") * 30)
                evidence = pending.poll()["log_evidence"]
                self.assertEqual(evidence["log"], str(log))
                self.assertEqual(evidence["lines"][:4], [
                    "LogValkyrie foo", "LoadingNewContent", "VerseBuild", "Validation",
                ])
                self.assertEqual(len(evidence["lines"]), 25)
                self.assertEqual(evidence["lines"][4], "Error" + "y" * 295)

    def test_log_evidence_skips_verse_warnings(self):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "UnrealEditorFortnite.log"
            log.write_text(
                "VerseBuild: Warning: a.verse(1,1): Script warning 2009\n" * 40
                + "VerseBuild: Error: a.verse(2,1): Script error 3506\n",
                encoding="utf-8",
            )
            response = {}
            server._add_log_evidence(response, (log, 0))
            self.assertEqual(response["log_evidence"]["lines"], [
                "VerseBuild: Error: a.verse(2,1): Script error 3506",
            ])

    def test_log_evidence_keeps_a_late_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "UnrealEditorFortnite.log"
            noise = [f"LogValkyrie: Step {n}" for n in range(10)]
            noise += [f"EditorErrors: Warning: Saving illegal placeholder object {n}" for n in range(60)]
            failure = "LogValkyrie: Unable to play: Some assets must be resaved before upload."
            log.write_text("\n".join([*noise, failure, "LogValkyrie: Step 60"]), encoding="utf-8")
            response = {}
            server._add_log_evidence(response, (log, 0))
            self.assertEqual(response["log_evidence"]["lines"], [*noise[:24], failure])
            errors = [f"VerseBuild: Error: a.verse({n},1)" for n in range(60)]
            log.write_text("\n".join([*noise, *errors, failure]), encoding="utf-8")
            server._add_log_evidence(response, (log, 0))
            self.assertEqual(response["log_evidence"]["lines"], [*noise[:10], *errors[:7], *errors[-7:], failure])

    def test_log_evidence_ignores_lines_logged_before_the_call(self):
        self.expose(VS, "BuildAll")
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
            server.unreal, "Paths", create=True
        ) as paths:
            paths.project_log_dir.return_value = folder
            log = Path(folder) / "UnrealEditorFortnite.log"
            log.touch()
            unwritten = ["Error from an earlier call\n"]

            def flush():
                with log.open("a", encoding="utf-8") as stream:
                    stream.writelines(unwritten)
                unwritten.clear()

            with mock.patch.object(server.unreal, "log_flush", flush, create=True):
                pending = server.run_command("verse.build", {})
                unwritten.append("VerseBuild: SUCCESS -- Build complete.\n")
                self.assertEqual(
                    pending.poll()["log_evidence"]["lines"], ["VerseBuild: SUCCESS -- Build complete."]
                )

    def test_mcp_fallback_never_flushes_off_the_editor_thread(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
            server.unreal, "Paths", create=True
        ) as paths, mock.patch.object(server.unreal, "log_flush", create=True) as flush:
            paths.project_log_dir.return_value = folder
            (Path(folder) / "UnrealEditorFortnite.log").touch()
            fallback = server.run_command("session.start", {})
            flush.assert_called_once()
            self.assertIn("log_evidence", server._execute_mcp_fallback(fallback))
            flush.assert_called_once()

    def test_input_without_a_client_says_what_to_pass(self):
        lost = "Toolset InputToolset.InputToolset uses instance dispatch but its dispatch target could not be resolved."
        for toolset, hinted in (("InputToolset.InputToolset", True), ("Other.OtherToolset", False)):
            pending = server._PendingRegistryCall(FakeAsyncResult(complete=True, error=lost), toolset, "ApplyInput", {})
            self.assertEqual("session.list_clients" in pending.poll()["error"], hinted)

    def test_log_evidence_prefers_the_editor_log(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
            server.unreal, "Paths", create=True
        ) as paths:
            paths.project_log_dir.return_value = folder
            editor = Path(folder) / "UnrealEditorFortnite.log"
            editor.touch()
            os.utime(editor, (1, 1))
            for name in ("Lore.log", "cef3.log", "UnrealEditorFortnite-backup-2026.12.18-08.31.21.log"):
                (Path(folder) / name).touch()
            self.assertEqual(server._log_offset(), (editor, 0))

    def test_log_read_limit_and_mcp_fallback(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
            server.unreal, "Paths", create=True
        ) as paths:
            paths.project_log_dir.return_value = folder
            log = Path(folder) / "editor.log"
            log.touch()
            fallback = server.run_command("session.start", {})
            log.write_bytes(b"Error first\nError " + b"x" * (2 * 1024 * 1024) + b"TOKEN\nError after\n")
            response = server._execute_mcp_fallback(fallback)
            self.assertEqual(response["log_evidence"]["lines"], ["Error first"])

    def test_pending_diagnostics_allow_push_with_note(self):
        self.expose(VS, "GetLastBuildDiagnostics")
        self.expose(self.session, "PushChanges")
        self.registry.execute_tool.side_effect = [FakeAsyncResult(), self.result]
        response = server.run_command("session.push_changes", {}).poll()
        self.assertTrue(response["ok"])
        self.assertEqual(response["argument_notes"], [
            "Verse diagnostics were not ready, so the push gate checked only for Verse edits since the last build"
        ])

    def test_pending_diagnostics_note_survives_mcp_fallback(self):
        self.expose(VS, "GetLastBuildDiagnostics")
        self.result.is_complete = False
        self.client.list_toolsets.return_value = [self.session]
        fallback = server.run_command("session.push_changes", {})
        response = server._execute_mcp_fallback(fallback)
        self.assertTrue(response["ok"])
        self.assertIn("Verse diagnostics were not ready", response["argument_notes"][0])

    def test_push_diagnostic_shapes(self):
        self.expose(VS, "GetLastBuildDiagnostics")
        self.expose(self.session, "PushChanges")
        items = [None, 5, {"severity": 1, "filePath": "a", "message": "bad"},
                 {"severity": "Error", "filePath": "b", "startLine": "2", "message": "oops"}]
        for value in (items, {"diagnostics": items}, {"returnValue": items}):
            self.result.value = json.dumps(value)
            with self.assertRaisesRegex(ValueError, r"a: bad\nb: oops"):
                server.run_command("session.push_changes", {})
        for value in (None, {}, {"returnValue": False}, "oops"):
            self.result.value = json.dumps(value)
            response = server.run_command("session.push_changes", {}).poll()
            self.assertTrue(response["ok"])
            self.assertIn("Verse diagnostics had an unexpected shape", response["argument_notes"][0])
        self.result.error = "unavailable"
        with self.assertRaisesRegex(ValueError, "Could not verify Verse build: unavailable"):
            server.run_command("session.push_changes", {})

    def test_legacy_toolsets_call_marks_verse_changed(self):
        legacy = "ValkyrieToolset.VerseToolset"
        self.expose(legacy, "WriteFile")
        server._cmd_toolsets_call(legacy, "WriteFile").poll()
        with self.assertRaisesRegex(ValueError, "Verse changed"):
            server.run_command("session.push_changes", {})

    def test_mcp_owner_checked_before_fallback_discovery(self):
        with mock.patch.object(server, "_mcp_url", "http://127.0.0.1:8123/mcp"), mock.patch.object(
            server, "_mcp_port_owner", return_value={"port": 8123, "pid": 77, "owner": "other"}
        ):
            fallback = server._MCPFallback("call", candidates=[(VS, "WriteFile")])
            response = server._execute_mcp_fallback(fallback)
            self.assertFalse(response["ok"])
            self.assertIn("port 8123 belongs to another process (pid 77)", response["error"])
            self.assertNotIn("outcome_unknown", response)
            self.assertFalse(self.client.mock_calls)
        with mock.patch.object(server, "_mcp_port_owner", return_value={"owner": "unknown"}):
            self.assertTrue(server._execute_mcp_fallback(server._MCPFallback("list"))["ok"])

    def test_status_reports_windows_and_configured_port(self):
        windows = [{"title": "Save", "class": "Dialog"}]
        with mock.patch.object(server, "_editor_modals", return_value=windows), mock.patch.object(
            server, "_mcp_url", "http://127.0.0.1:8123/mcp"
        ):
            status = server._cmd_status()
        self.assertEqual(status["modals"], windows)
        self.assertEqual(status["mcp_port_owner"]["port"], 8123)

    def test_alias_notes_for_structured_set_properties(self):
        self.expose(OBJ, "SetProperties", schema={"properties": {"values": {"type": "string"}}})
        pending = server.run_command("devices.set_property", {"values": {"A": True}})
        self.assertEqual(json.loads(self.sent()["values"]), {"A": True})
        self.assertIn("values", str(pending.poll()["argument_notes"]))

    def test_missing_log_does_not_fail_call(self):
        self.expose(self.session, "StartSession")
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
            server.unreal, "Paths", create=True
        ) as paths:
            paths.project_log_dir.return_value = folder
            self.assertNotIn("log_evidence", server.run_command("session.start", {}).poll())
            log = Path(folder) / "gone.log"
            log.touch()
            pending = server.run_command("session.start", {})
            log.unlink()
            self.assertNotIn("log_evidence", pending.poll())


class HybridServerTests(unittest.TestCase):
    def setUp(self):
        server.unreal.ToolsetRegistry = FakeRegistry
        FakeRegistry.available = True
        FakeRegistry.registered = {"ValkyrieToolset.SessionToolset"}
        FakeRegistry.calls = []
        FakeRegistry.next_result = FakeAsyncResult()
        FakeRegistry.execute_error = None
        server._toolset_schema_cache = None
        server._pending_tool_calls.clear()
        server._history.clear()
        server._mcp_client = None
        with server._results_lock:
            server._results.clear()
            server._abandoned_requests.clear()
        while True:
            try:
                server._work_queue.get_nowait()
            except queue.Empty:
                break

    def use_snapshot(self, revision):
        from bridge.uefn_tool_policy import POLICY_SNAPSHOTS

        snapshot = POLICY_SNAPSHOTS[revision]
        schemas = [{"name": n, "tools": [{"name": n + "." + t} for t in tools]}
                   for n, tools in snapshot.items()]
        patcher = mock.patch.object(FakeRegistry, "schemas", schemas)
        patcher.start()
        self.addCleanup(patcher.stop)
        FakeRegistry.registered = set(snapshot)
        server._toolset_schema_cache = None

    def test_device_alias_uses_build_specific_arguments(self):
        args = {"device": {"refPath": "/x"}, "propertyNames": ["A"]}
        self.use_snapshot("UEFN-v43.00-CL-59596594")
        server._commands["devices.get_properties"](**args)
        self.use_snapshot("UEFN-v44.10-CL-61568780")
        server._commands["devices.get_properties"](**args)
        self.assertEqual(FakeRegistry.calls, [
            ("ValkyrieFortniteToolset.DeviceToolset", "GetDeviceProperties", args),
            ("EditorToolset.ObjectToolset", "GetProperties",
             {"instance": {"refPath": "/x"}, "properties": ["A"]}),
        ])

    def test_mcp_adapts_only_after_picking_route(self):
        FakeRegistry.available = False
        client = server._mcp_client = mock.Mock()
        client.list_toolsets.return_value = ["EditorToolset.ObjectToolset"]
        fallback = server._commands["devices.get_properties"](device="/x", propertyName="A")
        self.assertEqual(fallback.arguments, {"device": "/x", "propertyName": "A"})
        server._execute_mcp_fallback(fallback)
        client.call_tool.assert_called_once_with(
            "EditorToolset.ObjectToolset", "GetProperties",
            {"instance": "/x", "properties": ["A"]}, timeout=mock.ANY,
        )

    def test_editor_fingerprint_uses_unfiltered_cached_names(self):
        revision = "UEFN-v44.10-CL-61568780"
        self.use_snapshot(revision)
        FakeRegistry.schemas.append({"name": "Unknown", "tools": [{"name": "Hidden"}]})
        engine = mock.Mock()
        engine.get_engine_version.return_value = "6.0.0-61568780+++Fortnite+Release-44.10"
        with mock.patch.object(server.unreal, "SystemLibrary", engine, create=True), mock.patch.object(
            FakeRegistry, "get_all_toolset_json_schemas", wraps=FakeRegistry.get_all_toolset_json_schemas
        ) as getter:
            editor = server._cmd_status()["routing"]["editor"]
            self.assertEqual(editor["policy_snapshot"], revision)
            self.assertEqual(editor["changelist"], 61568780)
            self.assertEqual(editor["release"], "44.10")
            self.assertEqual(editor["aliases_unresolved"], [])
            self.assertEqual(editor["aliases_retired"], ["widgets.describe"])
            self.assertIsNone(editor["unpinned"])
            self.assertEqual(editor["registry_counts"], [
                len(FakeRegistry.schemas), sum(len(s["tools"]) for s in FakeRegistry.schemas)
            ])
            self.assertRegex(editor["registry_hash"], "^[0-9a-f]{16}$")
            self.assertEqual(server._cmd_status()["routing"]["editor"], editor)
            getter.assert_called_once()
            engine.get_engine_version.return_value = "6.0.0-123+++Fortnite+Release-45.00"
            FakeRegistry.schemas[-1]["tools"].clear()
            server._get_local_toolset_schemas(refresh=True)
            other = server._cmd_status()["routing"]["editor"]
            self.assertIsNone(other["policy_snapshot"])
            self.assertEqual(other["unpinned"], {"toolsets_added": ["Unknown"], "toolsets_missing": []})
            self.assertNotEqual(other["registry_hash"], editor["registry_hash"])

    def test_http_status_never_calls_unreal(self):
        with mock.patch.object(server, "_get_local_toolset_schemas") as getter:
            worker = threading.Thread(target=server._cmd_status)
            worker.start()
            worker.join()
            getter.assert_not_called()

    def test_status_handles_editor_error(self):
        engine = mock.Mock()
        engine.get_engine_version.side_effect = RuntimeError("no engine")
        with mock.patch.object(server.unreal, "SystemLibrary", engine, create=True):
            self.assertEqual(server._cmd_status()["routing"]["editor"]["error"], "no engine")

    def test_actor_class_bypasses_device_override(self):
        class Device:
            def get_class(self):
                return object()

        base = mock.Mock()
        base.get_class.return_value.get_name.return_value = "Device_C"
        with mock.patch.object(server.unreal, "Object", base, create=True):
            actor = Device()
            self.assertEqual(server.class_name_of(actor), "Device_C")
            base.get_class.assert_called_once_with(actor)
            base.get_class.side_effect = RuntimeError()
            self.assertEqual(server.class_name_of(actor), "Device")
            actor.static_class = mock.Mock()
            actor.static_class.return_value.get_name.return_value = "Static"
            self.assertEqual(server.class_name_of(actor), "Static")

    def test_bad_actor_does_not_break_either_list(self):
        bad = mock.Mock()
        bad.get_name.side_effect = RuntimeError("gone")
        bad.get_path_name.return_value = "/bad"
        sub = mock.Mock()
        sub.get_all_level_actors.return_value = sub.get_selected_level_actors.return_value = [bad, mock.Mock()]
        with mock.patch.object(server, "_get_actor_sub", return_value=sub), mock.patch.object(
            server, "actor_summary", side_effect=[RuntimeError("gone"), {"name": "good"}] * 2
        ):
            for command in ("actors.list", "actors.selected"):
                result = server._commands[command]()
                self.assertEqual(result["count"], 2)
                self.assertEqual(result["actors"][0]["error"], "gone")
                self.assertEqual(result["actors"][0]["path"], "/bad")
                self.assertEqual(result["actors"][1], {"name": "good"})

    def test_modify_precedes_movement(self):
        actor, dup, sub = mock.Mock(), mock.Mock(), mock.Mock()
        sub.duplicate_actor.return_value = dup
        with mock.patch.multiple(
            server.unreal, create=True, ScopedEditorTransaction=mock.MagicMock(),
            get_editor_subsystem=lambda cls: sub, EditorActorSubsystem=object, Vector=lambda *v: v,
        ), mock.patch.object(server, "_find_actor", return_value=actor), mock.patch.object(server, "actor_summary"):
            server._cmd_actors_transform("a", location=[1, 2, 3])
            server._cmd_actors_duplicate("a", location=[1, 2, 3])
        for obj in (actor, dup):
            self.assertEqual(obj.method_calls, [mock.call.modify(), mock.call.set_actor_location((1, 2, 3), False, False)])

    def test_schema_discovery_filters_hidden_registry_toolsets(self):
        schemas = server._get_local_toolset_schemas()
        self.assertEqual(
            [item["name"] for item in schemas],
            ["ValkyrieToolset.SessionToolset"],
        )
        self.assertEqual(
            [tool["name"] for tool in schemas[0]["tools"]],
            ["GetSessionStatus"],
        )

    def test_allowed_tool_starts_locally_and_normalizes_name(self):
        pending = server._start_local_tool_call(
            "ValkyrieToolset.SessionToolset",
            "ValkyrieToolset.SessionToolset.GetSessionStatus",
            {},
        )
        self.assertIsInstance(pending, server._PendingRegistryCall)
        self.assertEqual(
            FakeRegistry.calls,
            [("ValkyrieToolset.SessionToolset", "GetSessionStatus", {})],
        )

    def test_unscoped_save_is_refused_before_any_dispatch(self):
        class RecordingClient:
            calls = []

            def call_tool(self, *args, **kwargs):
                self.calls.append(args)

        client = RecordingClient()
        server._mcp_client = client
        asset_tools = "editor_toolset.toolsets.asset.AssetTools"
        with self.assertRaises(ValueError):
            server._cmd_toolsets_call(asset_tools, "save_assets", {"asset_paths": []})
        with self.assertRaises(ValueError):
            server._cmd_mcp_call(asset_tools, "save_assets", {})
        self.assertEqual(FakeRegistry.calls, [])
        self.assertEqual(client.calls, [])

        server._cmd_mcp_call(asset_tools, "save_assets", {}, allow_save_all=True)
        self.assertEqual(len(client.calls), 1)

    def test_denied_tools_are_refused_on_every_route(self):
        client = mock.Mock()
        server._mcp_client = client
        control = "ValkyrieEditor.ValkyrieRevisionControl"
        denied = [
            (control, "CheckIn"),
            (control, control + ".CheckIn"),
            (control.lower(), "checkin"),
            ("Forge.ForgeToolset", "Anything"),
        ]
        for toolset, tool in denied:
            for name in ("toolsets.call", "mcp.call"):
                with self.subTest(command=name, toolset=toolset, tool=tool):
                    with self.assertRaisesRegex(ValueError, "deny list"):
                        server.run_command(name, {"toolset_name": toolset, "tool_name": tool})
        # The fallback itself has the last word, whichever call built it.
        response = server._execute_mcp_fallback(
            server._MCPFallback("call", toolset_name=control, tool_name="CheckIn")
        )
        self.assertFalse(response["ok"])
        self.assertIn("deny list", response["error"])
        self.assertEqual(FakeRegistry.calls, [])
        client.call_tool.assert_not_called()

    def test_tools_beside_a_denied_one_still_run(self):
        client = mock.Mock()
        client.call_tool.return_value = {"returnValue": True}
        server._mcp_client = client
        control = "ValkyrieEditor.ValkyrieRevisionControl"
        # A tool newer than the pins is unknown, not denied, so it still goes to MCP.
        fallback = server._cmd_toolsets_call(control, "SomeNewerTool")
        self.assertIsInstance(fallback, server._MCPFallback)
        self.assertTrue(server._execute_mcp_fallback(fallback)["ok"])
        server._cmd_mcp_call("EditorToolset.EditorAppToolset", "GetSelectedActors")
        self.assertEqual(client.call_tool.call_count, 2)

    def test_43_route_runs_the_42_toolset_on_a_42_editor(self):
        pending = server._start_local_tool_call(
            "ValkyrieFortniteToolset.SessionToolset", "GetSessionStatus", {}
        )
        self.assertIsInstance(pending, server._PendingRegistryCall)
        self.assertEqual(
            FakeRegistry.calls,
            [("ValkyrieToolset.SessionToolset", "GetSessionStatus", {})],
        )

    def test_42_route_runs_the_43_toolset_on_a_43_editor(self):
        original = FakeRegistry.schemas
        try:
            FakeRegistry.schemas = [{
                "name": "ValkyrieFortniteToolset.SessionToolset",
                "version": "1.0",
                "tools": [{"name": "ValkyrieFortniteToolset.SessionToolset.GetSessionStatus"}],
            }]
            FakeRegistry.registered = {"ValkyrieFortniteToolset.SessionToolset"}
            for toolset in ("ValkyrieToolset.SessionToolset", "ValkyrieFortniteToolset.SessionToolset"):
                server._start_local_tool_call(toolset, "GetSessionStatus", {})
        finally:
            FakeRegistry.schemas = original
        self.assertEqual(
            FakeRegistry.calls,
            [("ValkyrieFortniteToolset.SessionToolset", "GetSessionStatus", {})] * 2,
        )

    def test_mcp_fallback_picks_the_toolset_the_server_lists(self):
        class ListingClient:
            calls = []

            def list_toolsets(self, timeout=None):
                return {"toolsets": [{"name": "VerseToolset.VerseToolset"}]}

            def call_tool(self, toolset, tool, arguments, timeout=None):
                self.calls.append((toolset, tool))
                return {"returnValue": []}

        client = ListingClient()
        server._mcp_client = client
        FakeRegistry.available = False
        fallback = server._start_local_tool_call("ValkyrieToolset.VerseToolset", "BuildAll", {})
        self.assertIsInstance(fallback, server._MCPFallback)
        response = server._execute_mcp_fallback(fallback)
        self.assertTrue(response["ok"])
        self.assertEqual(client.calls, [("VerseToolset.VerseToolset", "BuildAll")])

    def test_mcp_fallback_describes_a_shared_toolset_to_pick_the_tool(self):
        python = "ValkyrieToolset.ValkyriePythonToolset"

        class DescribingClient:
            calls = []

            def list_toolsets(self, timeout=None):
                return {"toolsets": [{"name": python}]}

            def describe_toolset(self, name, timeout=None):
                return {"name": name, "tools": [{"name": python + ".IsPythonEnabledInUEFN"}]}

            def call_tool(self, toolset, tool, arguments, timeout=None):
                self.calls.append((toolset, tool))
                return {"returnValue": True}

        client = DescribingClient()
        server._mcp_client = client
        FakeRegistry.available = False
        fallback = server._start_local_tool_call(python, "IsPythonReadyForMainProject", {})
        server._execute_mcp_fallback(fallback)
        self.assertEqual(client.calls, [(python, "IsPythonEnabledInUEFN")])

    def test_hidden_toolset_is_sent_to_policy_enforcing_mcp(self):
        result = server._start_local_tool_call(
            "Hidden.EditorToolset", "Dangerous", {}
        )
        self.assertIsInstance(result, server._MCPFallback)
        self.assertEqual(FakeRegistry.calls, [])

    def test_unapproved_tool_in_visible_toolset_never_executes_locally(self):
        result = server._start_local_tool_call(
            "ValkyrieToolset.SessionToolset", "UnapprovedTool", {}
        )
        self.assertIsInstance(result, server._MCPFallback)
        self.assertEqual(FakeRegistry.calls, [])

    def test_malformed_local_schema_fails_over_before_dispatch(self):
        original = FakeRegistry.schemas
        try:
            FakeRegistry.schemas = [
                {
                    "name": "ValkyrieToolset.SessionToolset",
                    "tools": None,
                }
            ]
            result = server._cmd_toolsets_list(refresh=True)
        finally:
            FakeRegistry.schemas = original
        self.assertIsInstance(result, server._MCPFallback)
        self.assertEqual(FakeRegistry.calls, [])

    def test_real_tool_error_is_not_retried(self):
        pending = server._PendingRegistryCall(
            FakeAsyncResult(complete=True, error="Invalid property value"),
            "ValkyrieToolset.SessionToolset",
            "StartSession",
            {},
        )
        outcome = pending.poll()
        self.assertIsInstance(outcome, dict)
        self.assertFalse(outcome["ok"])
        self.assertNotIsInstance(outcome, server._MCPFallback)

    def test_post_dispatch_capability_error_is_not_retried(self):
        pending = server._PendingRegistryCall(
            FakeAsyncResult(complete=True, error="Toolset is not registered"),
            "ValkyrieToolset.SessionToolset",
            "StartSession",
            {},
        )
        outcome = pending.poll()
        self.assertIsInstance(outcome, dict)
        self.assertFalse(outcome["ok"])
        self.assertNotIsInstance(outcome, server._MCPFallback)

    def test_execute_exception_is_unknown_and_never_falls_back(self):
        FakeRegistry.execute_error = RuntimeError("dispatch transport failed")
        with self.assertRaises(server._RegistryOutcomeUnknown) as caught:
            server._start_local_tool_call(
                "ValkyrieToolset.SessionToolset",
                "GetSessionStatus",
                {},
            )
        self.assertTrue(caught.exception.outcome_unknown)
        self.assertEqual(len(FakeRegistry.calls), 1)

    def test_async_result_property_failure_is_outcome_unknown(self):
        class BrokenAsyncResult:
            @property
            def is_complete(self):
                raise RuntimeError("poll failed")

        FakeRegistry.next_result = BrokenAsyncResult()
        pending = server._start_local_tool_call(
            "ValkyrieToolset.SessionToolset",
            "GetSessionStatus",
            {},
        )
        outcome = pending.poll()
        self.assertFalse(outcome["ok"])
        self.assertTrue(outcome["outcome_unknown"])

    def test_timeout_is_outcome_unknown_and_not_retried(self):
        pending = server._PendingRegistryCall(
            FakeAsyncResult(complete=False),
            "ValkyrieToolset.SessionToolset",
            "StartSession",
            {},
        )
        pending.deadline_mono = time.monotonic() - 1
        with mock.patch.object(server, "_editor_modals", return_value=[{"title": "Save"}]):
            outcome = pending.poll()
        self.assertEqual(outcome["modals"], [{"title": "Save"}])
        self.assertFalse(outcome["ok"])
        self.assertTrue(outcome["outcome_unknown"])
        self.assertIn("not retried", outcome["error"])

    def test_malformed_post_dispatch_result_has_unknown_outcome(self):
        pending = server._PendingRegistryCall(
            FakeAsyncResult(complete=True, value="not json"),
            "ValkyrieToolset.SessionToolset",
            "StartSession",
            {},
        )
        outcome = pending.poll()
        self.assertFalse(outcome["ok"])
        self.assertTrue(outcome["outcome_unknown"])

    def test_tick_polls_registry_result_without_busy_waiting(self):
        FakeRegistry.next_result = FakeAsyncResult(
            complete=True,
            value=json.dumps({"returnValue": "Connected"}),
        )
        rid = "test-request"
        server._work_queue.put((
            rid,
            "session.status",
            {},
            time.monotonic() + 5,
        ))

        server._tick(0.0)

        with server._results_lock:
            response = server._results.pop(rid)
        self.assertTrue(response["ok"])
        self.assertEqual(response["route"], "toolset_registry")
        self.assertEqual(response["result"]["returnValue"], "Connected")

    def test_tick_does_not_overlap_pending_registry_calls(self):
        first_result = FakeAsyncResult(complete=False)
        FakeRegistry.next_result = first_result
        deadline = time.monotonic() + 5
        server._work_queue.put(("first", "session.status", {}, deadline))
        server._work_queue.put(("second", "session.status", {}, deadline))

        server._tick(0.0)

        self.assertEqual(len(FakeRegistry.calls), 1)
        self.assertEqual(set(server._pending_tool_calls), {"first"})
        self.assertEqual(server._work_queue.qsize(), 1)

        first_result.is_complete = True
        first_result.value = json.dumps({"returnValue": "Connected"})
        server._tick(0.0)
        self.assertEqual(len(FakeRegistry.calls), 2)

    def test_stop_cancellation_prevents_queued_work_surviving_restart(self):
        server._tick_health = 4
        server._work_queue.put((
            "queued-request",
            "actors.delete",
            {"targets": ["Example"]},
            time.monotonic() + 30,
        ))
        pending = server._PendingRegistryCall(
            FakeAsyncResult(complete=False),
            "ValkyrieToolset.SessionToolset",
            "StartSession",
            {},
        )
        pending.command = "session.start"
        server._pending_tool_calls["pending-request"] = pending

        server._cancel_dispatch_state()

        self.assertTrue(server._work_queue.empty())
        self.assertEqual(server._pending_tool_calls, {})
        self.assertEqual(server._tick_health, 0)
        with server._results_lock:
            queued = server._results.pop("queued-request")
            active = server._results.pop("pending-request")
        self.assertFalse(queued["ok"])
        self.assertNotIn("outcome_unknown", queued)
        self.assertTrue(active["outcome_unknown"])

    def test_shutdown_and_reload_are_not_http_thread_commands(self):
        self.assertNotIn("shutdown", server._HTTP_THREAD_COMMANDS)
        self.assertNotIn("reload", server._HTTP_THREAD_COMMANDS)

    def test_editor_thread_reset_does_not_block_on_mcp_delete(self):
        closed = threading.Event()

        class SlowClient:
            def close(self, timeout=None):
                time.sleep(0.1)
                closed.set()

        server._mcp_client = SlowClient()
        started = time.monotonic()
        server._reset_mcp_client(close_async=True)
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 0.05)
        self.assertTrue(closed.wait(1.0))

    def test_invalid_mcp_configuration_preserves_live_client(self):
        class ExistingClient:
            def __init__(self):
                self.closed = False

            def close(self, timeout=None):
                self.closed = True

        class RejectingClient:
            def __init__(self, **_kwargs):
                raise ValueError("invalid endpoint")

        existing = ExistingClient()
        original_url = server._mcp_url
        server._mcp_client = existing
        try:
            with mock.patch.object(
                server, "_mcp_client_type", return_value=RejectingClient
            ):
                with self.assertRaises(ValueError):
                    server._reset_mcp_client("http://bad.example/mcp")
            self.assertIs(server._mcp_client, existing)
            self.assertEqual(server._mcp_url, original_url)
            self.assertFalse(existing.closed)
        finally:
            server._mcp_client = None

    def test_dead_server_restart_cleans_stale_tick_and_queue(self):
        class OldServer:
            _uefn_bridge_accepting = True

            def __init__(self):
                self.closed = False

            def server_close(self):
                self.closed = True

        class DeadThread:
            @staticmethod
            def is_alive():
                return False

        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()

        old_server = OldServer()
        server._http = old_server
        server._http_thread = DeadThread()
        server._tick_handle = "old-tick"
        server._active_port = 9999
        server._work_queue.put((
            "stale-request",
            "actors.list",
            {},
            time.monotonic() + 30,
        ))
        unregistered = []

        def unregister(handle):
            unregistered.append(handle)

        try:
            with mock.patch.object(server, "_disable_background_throttle"), \
                 mock.patch.object(
                     server.unreal,
                     "unregister_slate_post_tick_callback",
                     side_effect=unregister,
                     create=True,
                 ), \
                 mock.patch.object(
                     server.unreal,
                     "register_slate_post_tick_callback",
                     return_value="new-tick",
                     create=True,
                 ):
                self.assertEqual(server.start(port=port, mode="tick"), port)
                self.assertFalse(old_server._uefn_bridge_accepting)
                self.assertTrue(old_server.closed)
                self.assertIn("old-tick", unregistered)
                self.assertTrue(server._work_queue.empty())
                server.stop()
                self.assertIn("new-tick", unregistered)
        finally:
            if server._http is not None:
                server.stop()


if __name__ == "__main__":
    unittest.main()
