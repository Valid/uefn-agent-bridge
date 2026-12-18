"""Unit tests for in-editor registry dispatch without requiring UEFN."""

from __future__ import annotations

import json
import os
import queue
import socket
import sys
import threading
import time
import types
import unittest
from unittest import mock


os.environ["UEFN_BRIDGE_NO_AUTOSTART"] = "1"
fake_unreal = sys.modules.get("unreal") or types.ModuleType("unreal")
fake_unreal.log = lambda *_: None
fake_unreal.log_error = lambda *_: None
fake_unreal.log_warning = lambda *_: None
sys.modules["unreal"] = fake_unreal

from bridge import server  # noqa: E402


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
        outcome = pending.poll()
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
