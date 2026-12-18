"""verse.build falls back to VerseSourceEditorSubsystem.build_all() when no
Verse toolset is registered (UEFN 44.00), and keeps BuildAll when one is."""

from __future__ import annotations

import json
import os
import sys
import types
import unittest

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


class FakeVerseBuildResult:
    """unreal.VerseBuildResult: diagnostics through get_value_as_json_string()."""

    def __init__(self):
        self.is_complete = False
        self.error = ""
        self.json = "[]"

    def get_value_as_json_string(self):
        return self.json


class FakeVerseSourceEditorSubsystem:
    pass


class FakeSubsystem:
    def __init__(self):
        self.calls = 0
        self.result = FakeVerseBuildResult()

    def build_all(self):
        self.calls += 1
        return self.result


class FakeRegistry:
    registered = set()
    schemas = []
    calls = []
    next_result = None

    @classmethod
    def is_available(cls):
        return True

    @classmethod
    def is_toolset_registered(cls, name):
        return name in cls.registered

    @classmethod
    def get_all_toolset_json_schemas(cls):
        return json.dumps(cls.schemas)

    @classmethod
    def execute_tool(cls, toolset_name, tool_name, json_input):
        cls.calls.append((toolset_name, tool_name, json.loads(json_input)))
        return cls.next_result


_PATCHED = ("ToolsetRegistry", "VerseSourceEditorSubsystem", "get_editor_subsystem")


class VerseBuildAllFallbackTests(unittest.TestCase):
    def setUp(self):
        self._saved = {name: getattr(server.unreal, name, None) for name in _PATCHED}
        self.subsystem = FakeSubsystem()
        self.requested = []

        def get_editor_subsystem(cls):
            self.requested.append(cls)
            return self.subsystem

        server.unreal.ToolsetRegistry = FakeRegistry
        server.unreal.VerseSourceEditorSubsystem = FakeVerseSourceEditorSubsystem
        server.unreal.get_editor_subsystem = get_editor_subsystem
        FakeRegistry.registered = {"ValkyrieToolset.SessionToolset"}
        FakeRegistry.schemas = [{
            "name": "ValkyrieToolset.SessionToolset",
            "version": "1.0",
            "tools": [{"name": "GetSessionStatus", "inputSchema": {"type": "object"}}],
        }]
        FakeRegistry.calls = []
        FakeRegistry.next_result = FakeAsyncResult(
            complete=True, value=json.dumps({"diagnostics": []})
        )
        server._toolset_schema_cache = None

    def tearDown(self):
        for name, value in self._saved.items():
            if value is None:
                if hasattr(server.unreal, name):
                    delattr(server.unreal, name)
            else:
                setattr(server.unreal, name, value)
        server._toolset_schema_cache = None

    def test_no_verse_toolset_builds_with_build_all_and_polls_its_result(self):
        pending = server._start_local_tool_call("VerseToolset.VerseToolset", "BuildAll", {})

        self.assertIsInstance(pending, server._PendingVerseBuildAll)
        self.assertEqual(self.subsystem.calls, 1)
        self.assertEqual(self.requested, [FakeVerseSourceEditorSubsystem])
        self.assertEqual(FakeRegistry.calls, [])

        # Still building: nothing to report yet.
        self.assertIsNone(pending.poll())

        result = self.subsystem.result
        result.json = json.dumps([
            {"severity": 2, "code": "2014", "message": "unused",
             "filePath": "/PvB/towers.verse"},
            {"severity": 1, "code": "3509", "message": "Expected float.",
             "filePath": "/PvB/waves.verse"},
        ])
        result.is_complete = True
        response = pending.poll()

        self.assertTrue(response["ok"])
        self.assertEqual(response["route"], "verse_source_subsystem")
        built = response["result"]
        self.assertEqual(built["builder"], "VerseSourceEditorSubsystem.build_all")
        self.assertEqual(built["error_count"], 1)
        self.assertEqual(
            [item["severity"] for item in built["diagnostics"]], ["warning", "error"]
        )
        # One build: polling never starts another.
        self.assertEqual(self.subsystem.calls, 1)

    def test_registered_verse_toolset_keeps_build_all_tool(self):
        FakeRegistry.registered.add("VerseToolset.VerseToolset")
        FakeRegistry.schemas.append({
            "name": "VerseToolset.VerseToolset",
            "version": "1.0",
            "tools": [{"name": "BuildAll", "inputSchema": {"type": "object"}}],
        })

        pending = server._start_local_tool_call("VerseToolset.VerseToolset", "BuildAll", {})

        self.assertNotIsInstance(pending, server._PendingVerseBuildAll)
        self.assertIsInstance(pending, server._PendingRegistryCall)
        self.assertEqual(self.subsystem.calls, 0)
        self.assertEqual(FakeRegistry.calls, [("VerseToolset.VerseToolset", "BuildAll", {})])
        self.assertEqual(pending.poll()["route"], "toolset_registry")

    def test_old_build_name_runs_the_44_subsystem_build_tool(self):
        FakeRegistry.registered.add("SolarisEditor.VerseSourceEditorSubsystem")
        FakeRegistry.schemas.append({
            "name": "SolarisEditor.VerseSourceEditorSubsystem",
            "version": "1.0",
            "tools": [{"name": "BuildAll", "inputSchema": {"type": "object"}}],
        })

        pending = server._start_local_tool_call("VerseToolset.VerseToolset", "BuildAll", {})

        self.assertIsInstance(pending, server._PendingRegistryCall)
        self.assertNotIsInstance(pending, server._PendingVerseBuildAll)
        self.assertEqual(self.subsystem.calls, 0)
        self.assertEqual(
            FakeRegistry.calls, [("SolarisEditor.VerseSourceEditorSubsystem", "BuildAll", {})]
        )


if __name__ == "__main__":
    unittest.main()
