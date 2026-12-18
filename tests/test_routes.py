"""Tests for deterministic direct-Python and native-tool routing metadata."""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from unittest import mock

from bridge.routes import (
    ALIAS_ROUTES,
    PYTHON_COMMANDS,
    READ_ONLY_TOOL_ROUTES,
    RETIRED_ALIASES,
    TOOLSET_ROUTES,
    UEFN_EXPOSED_TOOLSETS,
    adapt_arguments,
    alias_candidates,
    default_deadline_s,
    is_tool_allowed,
    route_candidates,
    short_tool_name,
)
from bridge.uefn_tool_policy import (
    DENIED_TOOLS,
    DENIED_TOOLSETS,
    CREATOR_EXPOSED_TOOLSET_COUNT,
    CREATOR_EXPOSED_TOOL_COUNT,
    CREATOR_EXPOSED_TOOLS,
    POLICY_SNAPSHOT_COUNTS,
    POLICY_SNAPSHOTS,
    UEFN_TOOL_POLICY_REVISION,
    check_unscoped_save,
)

_ASSET_TOOLS = "editor_toolset.toolsets.asset.AssetTools"


class RouteTests(unittest.TestCase):
    def test_pinned_policy_counts_match_manifest(self):
        self.assertEqual(len(CREATOR_EXPOSED_TOOLS), CREATOR_EXPOSED_TOOLSET_COUNT)
        self.assertEqual(
            sum(len(tools) for tools in CREATOR_EXPOSED_TOOLS.values()),
            CREATOR_EXPOSED_TOOL_COUNT,
        )

    def test_direct_and_toolset_commands_do_not_collide(self):
        self.assertFalse(PYTHON_COMMANDS.intersection(TOOLSET_ROUTES))

    def test_every_alias_targets_creator_exposed_toolset(self):
        for alias, (toolset_name, tool_name) in TOOLSET_ROUTES.items():
            with self.subTest(alias=alias):
                self.assertIn(toolset_name, UEFN_EXPOSED_TOOLSETS)
                self.assertTrue(is_tool_allowed(toolset_name, tool_name))

    def test_read_only_classification_is_known_alias(self):
        self.assertTrue(READ_ONLY_TOOL_ROUTES.issubset(TOOLSET_ROUTES))
        self.assertNotIn("entities.create", READ_ONLY_TOOL_ROUTES)
        self.assertIn("entities.find", READ_ONLY_TOOL_ROUTES)

    def test_fully_qualified_tool_name_is_shortened(self):
        self.assertEqual(
            short_tool_name(
                "ValkyrieToolset.SessionToolset",
                "ValkyrieToolset.SessionToolset.GetSessionStatus",
            ),
            "GetSessionStatus",
        )

    def test_mismatched_qualified_tool_name_is_rejected(self):
        self.assertIsNone(
            short_tool_name(
                "ValkyrieToolset.SessionToolset",
                "ValkyrieToolset.EntityToolset.FindEntities",
            )
        )

    def test_widget_aliases_route_to_umg_verse_field_and_mvvm_tools(self):
        self.assertEqual(
            TOOLSET_ROUTES["widgets.add_verse_field"],
            ("VerseFieldsToolset.VerseFieldsToolset", "AddVerseField"),
        )
        self.assertEqual(
            TOOLSET_ROUTES["widgets.verse_field_types"],
            ("VerseFieldsToolset.VerseFieldsToolset", "GetSupportedVerseFieldTypes"),
        )
        self.assertEqual(
            TOOLSET_ROUTES["widgets.tree"], ("UMGEditor.WidgetBlueprintEditorSubsystem", "GetWidgets")
        )
        self.assertEqual(
            TOOLSET_ROUTES["widgets.view_bindings"],
            ("MVVMToolset.MVVMToolset", "ListWidgetViewBindings"),
        )
        for alias in ("widgets.tree", "widgets.verse_fields", "widgets.verse_field_types"):
            self.assertIn(alias, READ_ONLY_TOOL_ROUTES)
        for alias in ("widgets.add", "widgets.add_verse_field", "widgets.compile"):
            self.assertNotIn(alias, READ_ONLY_TOOL_ROUTES)

    def test_widget_compile_gets_a_longer_deadline(self):
        self.assertEqual(default_deadline_s("widgets.compile"), 120.0)

    def test_programmatic_script_toolset_stays_out_of_policy(self):
        self.assertFalse(
            is_tool_allowed(
                "editor_toolset.toolsets.programmatic.ProgrammaticToolset",
                "execute_tool_script",
            )
        )


_ONLY_44 = {
    "verse.diagnostics", "verse.project_info", "verse.search", "session.list_clients",
    "input.apply", "input.is_applied", "editor.show_object",
    "entities.describe_world", "entities.list_prefabs",
}


class Uefn43RenameTests(unittest.TestCase):
    """UEFN 43.00 (CL 59596594) renamed the creator toolsets."""

    def test_each_pinned_snapshot_matches_its_recorded_counts(self):
        self.assertEqual(set(POLICY_SNAPSHOTS), set(POLICY_SNAPSHOT_COUNTS))
        for revision, snapshot in POLICY_SNAPSHOTS.items():
            with self.subTest(revision=revision):
                self.assertEqual(
                    (len(snapshot), sum(len(tools) for tools in snapshot.values())),
                    POLICY_SNAPSHOT_COUNTS[revision],
                )
        self.assertEqual(UEFN_TOOL_POLICY_REVISION, "UEFN-v44.10-CL-61568780")

    def test_aliases_reach_the_43_toolsets(self):
        self.assertEqual(
            [c[:2] for c in alias_candidates("verse.build")],
            [("SolarisEditor.VerseSourceEditorSubsystem", "BuildAll"),
             ("VerseToolset.VerseToolset", "BuildAll"),
             ("ValkyrieToolset.VerseToolset", "BuildAll")],
        )
        self.assertEqual(
            TOOLSET_ROUTES["session.status"],
            ("ValkyrieFortniteToolset.SessionToolset", "GetSessionStatus"),
        )
        self.assertEqual(
            TOOLSET_ROUTES["devices.place"],
            ("ValkyrieFortniteToolset.DeviceToolset", "PlaceDevice"),
        )
        self.assertEqual(
            TOOLSET_ROUTES["session.verse_output"],
            ("ValkyrieFortniteToolset.SessionToolset", "GetVerseOutput"),
        )
        self.assertIn("session.verse_output", READ_ONLY_TOOL_ROUTES)
        self.assertNotIn("devices.set_classic_option", READ_ONLY_TOOL_ROUTES)

    def test_every_alias_also_reaches_a_42_name_when_one_existed(self):
        legacy = POLICY_SNAPSHOTS["UEFN-v42.40-CL-59247843"]
        current = POLICY_SNAPSHOTS["UEFN-v43.00-CL-59596594"]
        for alias, route in TOOLSET_ROUTES.items():
            with self.subTest(alias=alias):
                candidates = [c[:2] for c in alias_candidates(alias)]
                self.assertEqual(candidates[0], route)
                in_43 = any(tool in current.get(toolset, ()) for toolset, tool in candidates)
                in_42 = any(tool in legacy.get(toolset, ()) for toolset, tool in candidates)
                # Only the new 44.x capabilities are absent from both older builds.
                self.assertEqual(in_43 or in_42, alias not in _ONLY_44)

    def test_candidates_go_both_ways(self):
        self.assertEqual(
            route_candidates("VerseToolset.VerseToolset", "BuildAll"),
            [("VerseToolset.VerseToolset", "BuildAll"), ("ValkyrieToolset.VerseToolset", "BuildAll")],
        )
        self.assertEqual(
            route_candidates("ValkyrieToolset.SessionToolset", "GetSessionStatus"),
            [("ValkyrieToolset.SessionToolset", "GetSessionStatus"),
             ("ValkyrieFortniteToolset.SessionToolset", "GetSessionStatus")],
        )
        python = "ValkyrieToolset.ValkyriePythonToolset"
        self.assertEqual(
            route_candidates(python, "IsPythonReadyForMainProject"),
            [(python, "IsPythonReadyForMainProject"), (python, "IsPythonEnabledInUEFN")],
        )
        self.assertEqual(
            route_candidates("EditorToolset.ObjectToolset", "GetProperties"),
            [("EditorToolset.ObjectToolset", "GetProperties")],
        )

    def test_legacy_slow_tool_keeps_its_deadline(self):
        legacy_build = {"toolset_name": "ValkyrieToolset.VerseToolset", "tool_name": "BuildAll"}
        self.assertEqual(default_deadline_s("toolsets.call", legacy_build), 600.0)
        self.assertEqual(default_deadline_s("verse.build"), 600.0)

    def test_scripting_toolsets_stay_out_of_43_policy(self):
        self.assertNotIn(
            "editor_toolset.toolsets.python_scripting.PythonScriptingTools",
            POLICY_SNAPSHOTS["UEFN-v43.00-CL-59596594"],
        )
        self.assertNotIn("editor_toolset.toolsets.programmatic.ProgrammaticToolset", CREATOR_EXPOSED_TOOLS)


class UnscopedSaveGuardTests(unittest.TestCase):
    def test_empty_missing_or_blank_paths_are_refused(self):
        for arguments in ({"asset_paths": []}, {}, None, {"asset_paths": [""]},
                          {"asset_paths": "/Game/A"}):
            with self.subTest(arguments=arguments):
                with self.assertRaises(ValueError):
                    check_unscoped_save(_ASSET_TOOLS, "save_assets", arguments)

    def test_qualified_tool_name_is_guarded_too(self):
        with self.assertRaises(ValueError):
            check_unscoped_save(
                _ASSET_TOOLS, _ASSET_TOOLS + ".save_assets", {"asset_paths": []}
            )

    def test_named_paths_or_explicit_opt_in_pass(self):
        check_unscoped_save(_ASSET_TOOLS, "save_assets", {"asset_paths": ["/Game/UI/UW_Menu"]})
        check_unscoped_save(_ASSET_TOOLS, "save_assets", {"asset_paths": []}, allow_save_all=True)

    def test_other_tools_are_untouched(self):
        check_unscoped_save(_ASSET_TOOLS, "is_dirty", {})
        check_unscoped_save("UMGToolSet.UMGToolSet", "CompileWidgetBlueprint", {})


# Resolved at ab6e5fb, before the 44.x routes.
_RESOLVED_42 = set("""
devices.add_event_binding devices.get_binding_options devices.get_properties
devices.list_assets devices.list_event_bindings devices.list_properties
devices.place devices.remove_event_binding devices.set_property
entities.add_component entities.create entities.delete
entities.find entities.get_component_property entities.get_components
entities.get_transform entities.list_classes entities.list_component_classes
entities.list_component_properties entities.remove_component entities.set_component_property
entities.set_transform session.client_log session.game_state
session.push_changes session.start session.start_game
session.status session.stop session.stop_game
uefn.enable_python uefn.python_enabled verse.build
verse.copy verse.create_directory verse.delete
verse.grep verse.list_files verse.move
verse.read_file verse.replace verse.write_file
widgets.add widgets.add_verse_field widgets.bind_verse_field
widgets.bindable_properties widgets.class_info widgets.compile
widgets.conversion_functions widgets.create_blueprint widgets.create_view_binding
widgets.create_view_event_binding widgets.describe widgets.duplicate_verse_field
widgets.edit_verse_field widgets.list_blueprints widgets.list_classes
widgets.move widgets.named_slots widgets.remove
widgets.remove_verse_field widgets.remove_view_binding widgets.rename
widgets.replace_with_template widgets.set_named_slot_content widgets.tree
widgets.verse_field_types widgets.verse_fields widgets.view_bindings
widgets.view_events widgets.wrap
""".split())
_REPO = Path(__file__).resolve().parents[1]
_DUMP = Path(os.environ.get(
    "UEFN_4410_DUMP",
    _REPO.parent.parent.parent / "Pandora-Agent/tasks" / _REPO.name / "artifacts/bridge-plan/probe_4410_full.json",
))


class CapabilityTests(unittest.TestCase):
    def test_new_commands(self):
        snapshot = POLICY_SNAPSHOTS["UEFN-v44.10-CL-61568780"]
        commands = {
            "verse.diagnostics": "GetLastBuildDiagnostics", "verse.project_info": "GetProjectInfo",
            "verse.search": "SearchFiles", "session.list_clients": "ListClients",
            "input.apply": "ApplyInput", "input.is_applied": "IsInputApplied",
            "editor.capture": "CaptureEditorImage", "editor.show_object": "ShowObject",
            "assets.capture": "CaptureAssetImage", "logs.entries": "GetLogEntries",
            "logs.categories": "GetLogCategories", "logs.get_verbosity": "GetVerbosity",
            "logs.set_verbosity": "SetVerbosity", "entities.describe_world": "DescribeWorld",
            "entities.list_prefabs": "ListPrefabs",
        }
        for alias, tool in commands.items():
            with self.subTest(alias=alias):
                route = ALIAS_ROUTES[alias][0]
                self.assertEqual(route.tool, tool)
                self.assertIn(tool, snapshot[route.toolset])
                self.assertEqual(alias in READ_ONLY_TOOL_ROUTES, alias not in {
                    "input.apply", "logs.set_verbosity", "editor.show_object",
                })
                if alias.startswith("logs."):
                    self.assertEqual(route.toolset, "Engine.LogSubsystem")
                    self.assertEqual(ALIAS_ROUTES[alias][1][:2], ("ConsoleToolset.LogsToolset", tool))
        self.assertEqual(ALIAS_ROUTES["verse.search"][0].adapter, "verse_defaults")
        self.assertEqual(default_deadline_s("input.apply"), 120.0)

    def test_snapshot_coverage(self):
        self.assertEqual(len(ALIAS_ROUTES), 91)
        self.assertEqual(set(RETIRED_ALIASES), {"widgets.describe"})
        for revision, snapshot in POLICY_SNAPSHOTS.items():
            resolved = {
                alias for alias in ALIAS_ROUTES
                if any(c.tool in snapshot.get(c.toolset, ()) for c in alias_candidates(alias))
            }
            if "42.40" in revision:
                self.assertLessEqual(_RESOLVED_42, resolved)
            elif "43.00" in revision:
                self.assertEqual(set(ALIAS_ROUTES) - resolved, set(RETIRED_ALIASES) | _ONLY_44)
            else:
                self.assertEqual(set(ALIAS_ROUTES) - resolved, set(RETIRED_ALIASES))

    @unittest.skipUnless(_DUMP.exists(), "44.10 live registry dump unavailable")
    def test_live_schema_accepts_adapted_keys(self):
        tools = {
            (s["name"], short_tool_name(s["name"], t["name"])): t
            for s in json.loads(_DUMP.read_text(encoding="utf-8"))["schemas"] for t in s["tools"]
        }
        for alias, candidates in ALIAS_ROUTES.items():
            if alias in RETIRED_ALIASES:
                continue
            with self.subTest(alias=alias):
                c = next(c for c in candidates if c[:2] in tools)
                args = {}
                if c.adapter == "device_path":
                    args = ({"sourceDevice": "/a", "targetDevice": "/b"}
                            if c.tool in ("AddEventBinding", "RemoveEventBinding") else {"device": "/a"})
                elif c.adapter and c.adapter.startswith("object_"):
                    args["component" if alias.startswith("entities.") else "device"] = {"refPath": "/a"}
                    if c.adapter == "object_get":
                        args["propertyNames"] = ["A"]
                    if c.adapter == "object_set":
                        args.update(propertyName="A", value="true")
                elif alias == "verse.grep":
                    args["query"] = "foo"
                adapted = adapt_arguments(c.adapter, c.tool, args)
                self.assertLessEqual(adapted.keys(), tools[c[:2]]["inputSchema"].get("properties", {}).keys())

    def test_renames_and_collisions(self):
        for adapter, pairs in (
            ("device_path", {"device": "devicePath", "sourceDevice": "sourceDevicePath",
                             "targetDevice": "targetDevicePath"}),
            ("object_instance", dict.fromkeys(["device", "component", "object"], "instance")),
            ("object_get", {"propertyNames": "properties"}),
            ("verse_defaults", {"query": "pattern"}),
        ):
            for old, new in pairs.items():
                args = {old: "a"}
                result = adapt_arguments(adapter, "SearchFiles", args)
                self.assertEqual(result[new], "a")
                self.assertNotIn(old, result)
                self.assertEqual(args, {old: "a"})
                args[new] = "b"
                self.assertLessEqual(args.items(), adapt_arguments(adapter, "SearchFiles", args).items())
        self.assertEqual(adapt_arguments("object_get", "", {"propertyName": "A"}), {"properties": ["A"]})
        with self.assertRaises(ValueError):
            adapt_arguments("missing", "", {})

    def test_set_properties_encodes_nested_values(self):
        for value, expected in (("true", True), ("text", "text"), (3, 3), ('{"x":1}', {"x": 1})):
            result = adapt_arguments("object_set", "", {"propertyName": "LogJumps", "value": value})
            self.assertEqual(result, {"values": json.dumps({"LogJumps": expected})})
        for values in ({"A": 1}, [2]):
            args = {"values": values, "propertyName": "B", "value": 3}
            self.assertEqual(adapt_arguments("object_set", "", args), dict(args, values=json.dumps(values)))

    def test_verse_defaults(self):
        for tool, defaults in {
            "WriteFile": {"bCreateIfMissing": True},
            "ListFiles": {"bRecursive": False},
            "Copy": {"bRecursive": False},
            "Delete": {"bRecursive": False},
            "SearchFiles": {"bRegex": False, "bCaseSensitive": False, "pathGlob": "**/*.verse"},
            "BuildAll": {},
        }.items():
            self.assertEqual(adapt_arguments("verse_defaults", tool, {}), defaults)
            explicit = dict.fromkeys(defaults, "explicit")
            self.assertEqual(adapt_arguments("verse_defaults", tool, explicit), explicit)

    def test_denials_override_snapshot(self):
        python = "editor_toolset.toolsets.python_scripting.PythonScriptingTools"
        self.assertFalse(is_tool_allowed(python, "execute_python"))
        for tool in ("get_symbol", "search_symbols", "read_me"):
            self.assertTrue(is_tool_allowed(python, tool))
        for name, tool in list(DENIED_TOOLS) + [(n, "Example") for n in DENIED_TOOLSETS]:
            with mock.patch.dict(CREATOR_EXPOSED_TOOLS, {name: {tool}}):
                self.assertFalse(is_tool_allowed(name, name + "." + tool))

    def test_save_asset_requires_path(self):
        name = "EditorToolset.AssetToolset"
        for args in (None, {}, {"assetPath": " "}, {"assetPath": []}):
            with self.assertRaises(ValueError):
                check_unscoped_save(name, name + ".SaveAsset", args)
        check_unscoped_save(name, "SaveAsset", {"assetPath": "/Game/A"})
        check_unscoped_save(name, "SaveAsset", {}, allow_save_all=True)


if __name__ == "__main__":
    unittest.main()
