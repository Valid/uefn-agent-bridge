"""Deterministic routing metadata for the hybrid UEFN bridge.

Named bridge commands stay on the direct embedded-Python path. Commands in
``TOOLSET_ROUTES`` use Epic's Toolset Registry through embedded Python first,
then fall back to the official UEFN MCP Streamable HTTP endpoint only when the
local registry capability is unavailable.
"""

from __future__ import annotations

import json
from typing import Dict, List, NamedTuple, Optional, Tuple

try:
    from .uefn_tool_policy import (
        CREATOR_EXPOSED_TOOLSETS as UEFN_EXPOSED_TOOLSETS,
        is_tool_allowed,
        short_tool_name,
    )
except ImportError:  # Executed as loose scripts inside UEFN.
    from uefn_tool_policy import (  # type: ignore
        CREATOR_EXPOSED_TOOLSETS as UEFN_EXPOSED_TOOLSETS,
        is_tool_allowed,
        short_tool_name,
    )


ToolRoute = Tuple[str, str]


# The existing direct Python surface. Keeping this list in a module that can be
# imported outside UEFN lets clients explain routing without importing unreal.
PYTHON_COMMANDS = frozenset({
    "actors.delete",
    "actors.duplicate",
    "actors.list",
    "actors.properties",
    "actors.selected",
    "actors.set_color",
    "actors.set_property",
    "actors.spawn",
    "actors.transform",
    "assets.delete",
    "assets.duplicate",
    "assets.exists",
    "assets.import_task",
    "assets.info",
    "assets.list",
    "assets.rename",
    "assets.save",
    "assets.search",
    "assets.selected",
    "batch.exec",
    "bridge.check_update",
    "bridge.update",
    "exec",
    "fix_throttle",
    "history",
    "job.result",
    "level.info",
    "level.save",
    "log",
    "materials.create_instance",
    "redo",
    "reload",
    "shutdown",
    "status",
    "store.install",
    "undo",
    "verse.export_t3d",
    "verse.find_device",
    "verse.get_properties",
    "verse.set_property",
    "viewport.camera",
    "viewport.set_camera",
})


# UEFN 43.00 names. Epic renamed the Verse, session and device toolsets in
# 43.00; every route also reaches its 42.x name on an older editor (see
# LEGACY_TOOLSET_NAMES and route_candidates below).
_PYTHON_TOOLSET = "ValkyrieToolset.ValkyriePythonToolset"
_VERSE_TOOLSET = "VerseToolset.VerseToolset"
_SESSION_TOOLSET = "ValkyrieFortniteToolset.SessionToolset"
_DEVICE_TOOLSET = "ValkyrieFortniteToolset.DeviceToolset"
_ENTITY_TOOLSET = "ValkyrieToolset.EntityToolset"
_UMG_TOOLSET = "UMGToolSet.UMGToolSet"
_VERSE_FIELDS_TOOLSET = "VerseFieldsToolset.VerseFieldsToolset"
_INPUT_TOOLSET = "InputToolset.InputToolset"
_EDITOR_APP = "EditorToolset.EditorAppToolset"
_LOGS_TOOLSET = "ConsoleToolset.LogsToolset"
_MVVM_TOOLSET = "MVVMToolset.MVVMToolset"


# 43.00 toolset name -> the 42.x name of the same toolset. Only renames whose
# tool names and arguments stayed the same belong here, so a call can move
# between them unchanged. (editor_toolset.toolsets.* -> EditorToolset.* also
# renamed every tool to PascalCase, so callers must use the right build's
# names there.)
LEGACY_TOOLSET_NAMES: Dict[str, str] = {
    _VERSE_TOOLSET: "ValkyrieToolset.VerseToolset",
    _SESSION_TOOLSET: "ValkyrieToolset.SessionToolset",
    _DEVICE_TOOLSET: "ValkyrieToolset.DeviceToolset",
    _LOGS_TOOLSET: "EditorToolset.LogsToolset",
}

# 43.00 tool -> the 42.x tool it replaced, where the name changed.
LEGACY_TOOL_ROUTES: Dict[ToolRoute, ToolRoute] = {
    (_PYTHON_TOOLSET, "IsPythonReadyForMainProject"): (_PYTHON_TOOLSET, "IsPythonEnabledInUEFN"),
    (_PYTHON_TOOLSET, "EnablePythonForMainProject"): (_PYTHON_TOOLSET, "EnablePythonInUEFN"),
}


class RouteCandidate(NamedTuple):
    toolset: str
    tool: str
    adapter: Optional[str] = None


CDS = "CreativeDeviceTools.CreativeDeviceSubsystem"
OBJ = "EditorToolset.ObjectToolset"
LVL = "EditorToolset.LevelToolset"
SG = "EntityEditor.SceneGraphEditorSubsystem"
VS = "SolarisEditor.VerseSourceEditorSubsystem"
WB = "UMGEditor.WidgetBlueprintEditorSubsystem"

RETIRED_ALIASES: Dict[str, str] = {
    "widgets.describe": "UEFN 43 and 44 have no GetWidgetDescription. Use widgets.tree "
                        "or EditorToolset.ObjectToolset ListProperties on the widget.",
}


def _rename(args: dict, old: str, new: str) -> None:
    if old in args and new not in args:
        args[new] = args.pop(old)


def _device_path(tool: str, args: dict) -> None:
    for key in ("device", "sourceDevice", "targetDevice"):
        _rename(args, key, key + "Path")


def _object_instance(tool: str, args: dict) -> None:
    for key in ("device", "component", "object"):
        _rename(args, key, "instance")


def _object_get(tool: str, args: dict) -> None:
    _object_instance(tool, args)
    _rename(args, "propertyNames", "properties")
    if "properties" not in args and isinstance(args.get("propertyName"), str):
        args["properties"] = [args.pop("propertyName")]


def _object_set(tool: str, args: dict) -> None:
    _object_instance(tool, args)
    if "values" not in args and "propertyName" in args and "value" in args:
        value = args.pop("value")
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                pass  # Plain text is a property value too.
        args["values"] = {args.pop("propertyName"): value}
    if isinstance(args.get("values"), (dict, list)):
        args["values"] = json.dumps(args["values"], allow_nan=False)


_VERSE_DEFAULTS = {
    "WriteFile": {"bCreateIfMissing": True},
    "ListFiles": {"bRecursive": False},
    "Delete": {"bRecursive": False},
    "Copy": {"bRecursive": False},
    "SearchFiles": {"bRegex": False, "bCaseSensitive": False, "pathGlob": "**/*.verse"},
}


def _verse_defaults(tool: str, args: dict) -> None:
    if tool == "SearchFiles":
        _rename(args, "query", "pattern")
    for key, value in _VERSE_DEFAULTS.get(tool, {}).items():
        args.setdefault(key, value)


ARGUMENT_ADAPTERS = {
    "device_path": _device_path,
    "object_instance": _object_instance,
    "object_get": _object_get,
    "object_set": _object_set,
    "verse_defaults": _verse_defaults,
}


def adapt_arguments(name: Optional[str], tool: str, args: dict) -> dict:
    adapted = args.copy()
    if name is not None:
        if name not in ARGUMENT_ADAPTERS:
            raise ValueError(f"Unknown argument adapter: {name}")
        ARGUMENT_ADAPTERS[name](tool, adapted)
    return adapted


# Prefer 44.x subsystems. Generic object and level tools come last because
# older editors also expose them but handle Verse fields better via dedicated tools.
ALIAS_ROUTES: Dict[str, Tuple[RouteCandidate, ...]] = {
    "uefn.python_enabled": (RouteCandidate(_PYTHON_TOOLSET, "IsPythonReadyForMainProject"),),
    "uefn.enable_python": (RouteCandidate(_PYTHON_TOOLSET, "EnablePythonForMainProject"),),

    "verse.write_file": (
        RouteCandidate(VS, "WriteFile", "verse_defaults"),
        RouteCandidate(_VERSE_TOOLSET, "WriteFile"),
    ),
    "verse.replace": (
        RouteCandidate(VS, "Replace", "verse_defaults"),
        RouteCandidate(_VERSE_TOOLSET, "Replace"),
    ),
    "verse.read_file": (
        RouteCandidate(VS, "ReadFile", "verse_defaults"),
        RouteCandidate(_VERSE_TOOLSET, "ReadFile"),
    ),
    "verse.move": (
        RouteCandidate(VS, "Move", "verse_defaults"),
        RouteCandidate(_VERSE_TOOLSET, "Move"),
    ),
    "verse.list_files": (
        RouteCandidate(VS, "ListFiles", "verse_defaults"),
        RouteCandidate(_VERSE_TOOLSET, "ListFiles"),
    ),
    "verse.grep": (
        RouteCandidate(VS, "SearchFiles", "verse_defaults"),
        RouteCandidate(_VERSE_TOOLSET, "Grep"),
    ),
    "verse.delete": (
        RouteCandidate(VS, "Delete", "verse_defaults"),
        RouteCandidate(_VERSE_TOOLSET, "Delete"),
    ),
    "verse.create_directory": (
        RouteCandidate(VS, "CreateDirectory", "verse_defaults"),
        RouteCandidate(_VERSE_TOOLSET, "CreateDirectory"),
    ),
    "verse.copy": (
        RouteCandidate(VS, "Copy", "verse_defaults"),
        RouteCandidate(_VERSE_TOOLSET, "Copy"),
    ),
    "verse.file_tree": (
        RouteCandidate(VS, "FileTree", "verse_defaults"),
        RouteCandidate(_VERSE_TOOLSET, "FileTree"),
    ),
    "verse.diagnostics": (RouteCandidate(VS, "GetLastBuildDiagnostics"),),
    "verse.project_info": (RouteCandidate(VS, "GetProjectInfo"),),
    "verse.search": (RouteCandidate(VS, "SearchFiles", "verse_defaults"),),
    "verse.build": (
        RouteCandidate(VS, "BuildAll", "verse_defaults"),
        RouteCandidate(_VERSE_TOOLSET, "BuildAll"),
    ),

    "session.list_clients": (RouteCandidate(_SESSION_TOOLSET, "ListClients"),),
    "session.stop": (RouteCandidate(_SESSION_TOOLSET, "StopSession"),),
    "session.stop_game": (RouteCandidate(_SESSION_TOOLSET, "StopGame"),),
    "session.start": (RouteCandidate(_SESSION_TOOLSET, "StartSession"),),
    "session.start_game": (RouteCandidate(_SESSION_TOOLSET, "StartGame"),),
    "session.push_changes": (RouteCandidate(_SESSION_TOOLSET, "PushChanges"),),
    "session.status": (RouteCandidate(_SESSION_TOOLSET, "GetSessionStatus"),),
    "session.game_state": (RouteCandidate(_SESSION_TOOLSET, "GetGameState"),),
    "session.client_log": (RouteCandidate(_SESSION_TOOLSET, "GetClientLogEntries"),),
    "session.verse_output": (RouteCandidate(_SESSION_TOOLSET, "GetVerseOutput"),),

    "input.apply": (RouteCandidate(_INPUT_TOOLSET, "ApplyInput"),),
    "input.is_applied": (RouteCandidate(_INPUT_TOOLSET, "IsInputApplied"),),
    "editor.capture": (RouteCandidate(_EDITOR_APP, "CaptureEditorImage"),),
    "editor.show_object": (RouteCandidate(_EDITOR_APP, "ShowObject"),),
    "assets.capture": (RouteCandidate(_EDITOR_APP, "CaptureAssetImage"),),
    "logs.entries": (
        RouteCandidate("Engine.LogSubsystem", "GetLogEntries"),
        RouteCandidate(_LOGS_TOOLSET, "GetLogEntries"),
    ),
    "logs.categories": (
        RouteCandidate("Engine.LogSubsystem", "GetLogCategories"),
        RouteCandidate(_LOGS_TOOLSET, "GetLogCategories"),
    ),
    "logs.get_verbosity": (
        RouteCandidate("Engine.LogSubsystem", "GetVerbosity"),
        RouteCandidate(_LOGS_TOOLSET, "GetVerbosity"),
    ),
    "logs.set_verbosity": (
        RouteCandidate("Engine.LogSubsystem", "SetVerbosity"),
        RouteCandidate(_LOGS_TOOLSET, "SetVerbosity"),
    ),

    "devices.set_property": (
        RouteCandidate(_DEVICE_TOOLSET, "SetDeviceProperty"),
        RouteCandidate(OBJ, "SetProperties", "object_set"),
    ),
    "devices.remove_event_binding": (
        RouteCandidate(CDS, "RemoveEventBinding", "device_path"),
        RouteCandidate(_DEVICE_TOOLSET, "RemoveEventBinding"),
    ),
    "devices.place": (
        RouteCandidate(_DEVICE_TOOLSET, "PlaceDevice"),
        RouteCandidate(LVL, "AddToSceneFromAsset"),
    ),
    "devices.list_event_bindings": (
        RouteCandidate(CDS, "ListEventBindings", "device_path"),
        RouteCandidate(_DEVICE_TOOLSET, "ListEventBindings"),
    ),
    "devices.list_properties": (
        RouteCandidate(_DEVICE_TOOLSET, "ListDeviceProperties"),
        RouteCandidate(OBJ, "ListProperties", "object_instance"),
    ),
    "devices.list_assets": (
        RouteCandidate(CDS, "ListDeviceAssets"),
        RouteCandidate(_DEVICE_TOOLSET, "ListDeviceAssets"),
    ),
    "devices.get_properties": (
        RouteCandidate(_DEVICE_TOOLSET, "GetDeviceProperties"),
        RouteCandidate(OBJ, "GetProperties", "object_get"),
    ),
    "devices.get_binding_options": (
        RouteCandidate(CDS, "GetBindingOptions", "device_path"),
        RouteCandidate(_DEVICE_TOOLSET, "GetBindingOptions"),
    ),
    "devices.add_event_binding": (
        RouteCandidate(CDS, "AddEventBinding", "device_path"),
        RouteCandidate(_DEVICE_TOOLSET, "AddEventBinding"),
    ),
    "devices.list_classic_options": (
        RouteCandidate(CDS, "ListClassicDeviceOptions", "device_path"),
        RouteCandidate(_DEVICE_TOOLSET, "ListClassicDeviceOptions"),
    ),
    "devices.get_classic_option_values": (
        RouteCandidate(CDS, "GetClassicDeviceOptionValues", "device_path"),
        RouteCandidate(_DEVICE_TOOLSET, "GetClassicDeviceOptionValues"),
    ),
    "devices.set_classic_option": (
        RouteCandidate(CDS, "SetClassicDeviceOption", "device_path"),
        RouteCandidate(_DEVICE_TOOLSET, "SetClassicDeviceOption"),
    ),

    "entities.set_transform": (
        RouteCandidate(SG, "SetEntityTransform"),
        RouteCandidate(_ENTITY_TOOLSET, "SetEntityTransform"),
    ),
    "entities.set_component_property": (
        RouteCandidate(_ENTITY_TOOLSET, "SetComponentProperty"),
        RouteCandidate(OBJ, "SetProperties", "object_set"),
    ),
    "entities.remove_component": (
        RouteCandidate(SG, "RemoveComponent"),
        RouteCandidate(_ENTITY_TOOLSET, "RemoveComponent"),
    ),
    "entities.list_classes": (
        RouteCandidate(SG, "ListEntityClasses"),
        RouteCandidate(_ENTITY_TOOLSET, "ListEntityClasses"),
    ),
    "entities.list_component_properties": (
        RouteCandidate(_ENTITY_TOOLSET, "ListComponentProperties"),
        RouteCandidate(OBJ, "ListProperties", "object_instance"),
    ),
    "entities.list_component_classes": (
        RouteCandidate(SG, "ListComponentClasses"),
        RouteCandidate(_ENTITY_TOOLSET, "ListComponentClasses"),
    ),
    "entities.get_transform": (
        RouteCandidate(SG, "GetEntityTransform"),
        RouteCandidate(_ENTITY_TOOLSET, "GetEntityTransform"),
    ),
    "entities.get_components": (
        RouteCandidate(SG, "GetComponents"),
        RouteCandidate(_ENTITY_TOOLSET, "GetComponents"),
    ),
    "entities.get_component_property": (
        RouteCandidate(_ENTITY_TOOLSET, "GetComponentProperty"),
        RouteCandidate(OBJ, "GetProperties", "object_get"),
    ),
    "entities.describe_world": (RouteCandidate(SG, "DescribeWorld"),),
    "entities.list_prefabs": (RouteCandidate(SG, "ListPrefabs"),),
    "entities.find": (
        RouteCandidate(SG, "ListEntities"),
        RouteCandidate(_ENTITY_TOOLSET, "FindEntities"),
    ),
    "entities.delete": (
        RouteCandidate(SG, "DeleteEntity"),
        RouteCandidate(_ENTITY_TOOLSET, "DeleteEntity"),
    ),
    "entities.create": (
        RouteCandidate(SG, "CreateEntity"),
        RouteCandidate(_ENTITY_TOOLSET, "CreateEntity"),
    ),
    "entities.add_component": (
        RouteCandidate(SG, "AddComponent"),
        RouteCandidate(_ENTITY_TOOLSET, "AddComponent"),
    ),

    "widgets.list_blueprints": (
        RouteCandidate(WB, "ListWidgetBlueprints"),
        RouteCandidate(_UMG_TOOLSET, "ListWidgetBlueprints"),
    ),
    "widgets.list_classes": (
        RouteCandidate(WB, "ListWidgetClasses"),
        RouteCandidate(_UMG_TOOLSET, "ListWidgetClasses"),
    ),
    "widgets.class_info": (
        RouteCandidate(WB, "GetWidgetClassInfo"),
        RouteCandidate(_UMG_TOOLSET, "GetWidgetClassInfo"),
    ),
    "widgets.describe": (RouteCandidate(_UMG_TOOLSET, "GetWidgetDescription"),),
    "widgets.tree": (
        RouteCandidate(WB, "GetWidgets"),
        RouteCandidate(_UMG_TOOLSET, "GetWidgets"),
    ),
    "widgets.named_slots": (
        RouteCandidate(WB, "GetNamedSlots"),
        RouteCandidate(_UMG_TOOLSET, "GetNamedSlots"),
    ),
    "widgets.create_blueprint": (
        RouteCandidate(WB, "CreateWidgetBlueprint"),
        RouteCandidate(_UMG_TOOLSET, "CreateWidgetBlueprint"),
    ),
    "widgets.compile": (
        RouteCandidate(WB, "CompileWidgetBlueprint"),
        RouteCandidate(_UMG_TOOLSET, "CompileWidgetBlueprint"),
    ),
    "widgets.add": (
        RouteCandidate(WB, "CreateAndAddWidget"),
        RouteCandidate(_UMG_TOOLSET, "AddWidget"),
    ),
    "widgets.remove": (
        RouteCandidate(WB, "RemoveWidget"),
        RouteCandidate(_UMG_TOOLSET, "RemoveWidget"),
    ),
    "widgets.rename": (
        RouteCandidate(WB, "RenameWidget"),
        RouteCandidate(_UMG_TOOLSET, "RenameWidget"),
    ),
    "widgets.move": (
        RouteCandidate(WB, "MoveWidget"),
        RouteCandidate(_UMG_TOOLSET, "MoveWidget"),
    ),
    "widgets.wrap": (
        RouteCandidate(WB, "WrapWidgets"),
        RouteCandidate(_UMG_TOOLSET, "WrapWidgets"),
    ),
    "widgets.replace_with_template": (
        RouteCandidate(WB, "ReplaceWidgetWithTemplate"),
        RouteCandidate(_UMG_TOOLSET, "ReplaceWidgetWithTemplate"),
    ),
    "widgets.set_named_slot_content": (
        RouteCandidate(WB, "SetNamedSlotContent"),
        RouteCandidate(_UMG_TOOLSET, "SetNamedSlotContent"),
    ),

    "widgets.verse_field_types": (RouteCandidate(_VERSE_FIELDS_TOOLSET, "GetSupportedVerseFieldTypes"),),
    "widgets.verse_fields": (RouteCandidate(_VERSE_FIELDS_TOOLSET, "ListVerseFields"),),
    "widgets.add_verse_field": (RouteCandidate(_VERSE_FIELDS_TOOLSET, "AddVerseField"),),
    "widgets.duplicate_verse_field": (RouteCandidate(_VERSE_FIELDS_TOOLSET, "DuplicateVerseField"),),
    "widgets.edit_verse_field": (RouteCandidate(_VERSE_FIELDS_TOOLSET, "EditVerseField"),),
    "widgets.remove_verse_field": (RouteCandidate(_VERSE_FIELDS_TOOLSET, "RemoveVerseField"),),
    "widgets.bind_verse_field": (RouteCandidate(_VERSE_FIELDS_TOOLSET, "BindWidgetPropertyToVerseField"),),

    "widgets.view_bindings": (RouteCandidate(_MVVM_TOOLSET, "ListWidgetViewBindings"),),
    "widgets.view_events": (RouteCandidate(_MVVM_TOOLSET, "ListWidgetViewEvents"),),
    "widgets.bindable_properties": (RouteCandidate(_MVVM_TOOLSET, "ListBindableWidgetProperties"),),
    "widgets.conversion_functions": (RouteCandidate(_MVVM_TOOLSET, "ListConversionFunctions"),),
    "widgets.create_view_binding": (RouteCandidate(_MVVM_TOOLSET, "CreateViewBinding"),),
    "widgets.create_view_event_binding": (RouteCandidate(_MVVM_TOOLSET, "CreateViewEventBinding"),),
    "widgets.remove_view_binding": (RouteCandidate(_MVVM_TOOLSET, "RemoveWidgetViewBinding"),),
}


TOOLSET_ROUTES: Dict[str, ToolRoute] = {
    alias: (routes[0].toolset, routes[0].tool) for alias, routes in ALIAS_ROUTES.items()
}


# This classification is deliberately conservative. It is useful for clients
# deciding whether a failed request is safe to retry. Anything not listed here
# is mutating, control-plane, build-related, or otherwise outcome-sensitive.
READ_ONLY_TOOL_ROUTES = frozenset({
    "uefn.python_enabled",
    "verse.read_file",
    "verse.list_files",
    "verse.grep",
    "verse.file_tree",
    "verse.diagnostics",
    "verse.project_info",
    "verse.search",
    "session.list_clients",
    "input.is_applied",
    "editor.capture",
    "assets.capture",
    "logs.entries",
    "logs.categories",
    "logs.get_verbosity",
    "entities.describe_world",
    "entities.list_prefabs",
    "session.status",
    "session.game_state",
    "session.client_log",
    "session.verse_output",
    "devices.list_event_bindings",
    "devices.list_properties",
    "devices.list_assets",
    "devices.get_properties",
    "devices.get_binding_options",
    "devices.list_classic_options",
    "devices.get_classic_option_values",
    "entities.list_classes",
    "entities.list_component_properties",
    "entities.list_component_classes",
    "entities.get_transform",
    "entities.get_components",
    "entities.get_component_property",
    "entities.find",
    "widgets.list_blueprints",
    "widgets.list_classes",
    "widgets.class_info",
    "widgets.describe",
    "widgets.tree",
    "widgets.named_slots",
    "widgets.verse_field_types",
    "widgets.verse_fields",
    "widgets.view_bindings",
    "widgets.view_events",
    "widgets.bindable_properties",
    "widgets.conversion_functions",
})


# Native tools that routinely run longer than the bridge's 30 s default
# deadline. The bridge applies these when a request sets no ``timeout_s``, and
# the bundled client waits at least as long. Starting a session cooks and
# uploads content; building and pushing compile Verse.
SLOW_TOOL_DEADLINES_S: Dict[ToolRoute, float] = {
    (_SESSION_TOOLSET, "StartSession"): 600.0,
    (_SESSION_TOOLSET, "StopSession"): 180.0,
    (_SESSION_TOOLSET, "StartGame"): 180.0,
    (_SESSION_TOOLSET, "StopGame"): 120.0,
    (_SESSION_TOOLSET, "PushChanges"): 600.0,
    (_INPUT_TOOLSET, "ApplyInput"): 120.0,
    (VS, "BuildAll"): 600.0,
    (WB, "CompileWidgetBlueprint"): 120.0,
    (_VERSE_TOOLSET, "BuildAll"): 600.0,
    (_UMG_TOOLSET, "CompileWidgetBlueprint"): 120.0,
}


def default_deadline_s(command: str, params: Optional[dict] = None, fallback: float = 30.0) -> float:
    """Deadline for a request that sets no ``timeout_s``.

    Friendly aliases and ``toolsets.call``/``mcp.call`` naming a slow native
    tool get that tool's deadline; everything else gets ``fallback``.
    """
    for candidate in alias_candidates(command):
        route = (candidate.toolset, candidate.tool)
        if route in SLOW_TOOL_DEADLINES_S:
            return SLOW_TOOL_DEADLINES_S[route]
    route = None
    if command in ("toolsets.call", "mcp.call") and isinstance(params, dict):
        toolset = params.get("toolset_name")
        # Qualified names ("Toolset.Tool") are accepted like short ones.
        tool = short_tool_name(toolset, params.get("tool_name"))
        if tool:
            route = (toolset, tool)
    if not route:
        return fallback
    for candidate in route_candidates(*route):
        if candidate in SLOW_TOOL_DEADLINES_S:
            return SLOW_TOOL_DEADLINES_S[candidate]
    return fallback


def resolve_tool_route(command: str) -> Optional[ToolRoute]:
    """Return the native toolset route for a friendly bridge command."""
    return TOOLSET_ROUTES.get(command)


_CURRENT_TOOLSET_NAMES = {legacy: current for current, legacy in LEGACY_TOOLSET_NAMES.items()}
_CURRENT_TOOL_ROUTES = {legacy: current for current, legacy in LEGACY_TOOL_ROUTES.items()}


def route_candidates(toolset_name: str, tool_name: str) -> List[ToolRoute]:
    """The same tool under every UEFN build's names, the given route first.

    A route named for 43.00 also yields its 42.x name, and a 42.x route yields
    its 43.00 name, so callers can use either and the bridge picks the one the
    running editor exposes.
    """
    route = (toolset_name, tool_name)
    candidates = [route]
    for other in (LEGACY_TOOL_ROUTES.get(route), _CURRENT_TOOL_ROUTES.get(route)):
        if other and other not in candidates:
            candidates.append(other)
    for name in (LEGACY_TOOLSET_NAMES.get(toolset_name), _CURRENT_TOOLSET_NAMES.get(toolset_name)):
        if name and (name, tool_name) not in candidates:
            candidates.append((name, tool_name))
    return candidates


def alias_candidates(alias: str) -> List[RouteCandidate]:
    """Expand each ordered capability to its equivalent names on older builds."""
    result = []
    for candidate in ALIAS_ROUTES.get(alias, ()):
        for toolset, tool in route_candidates(candidate.toolset, candidate.tool):
            expanded = RouteCandidate(toolset, tool, candidate.adapter)
            if expanded not in result:
                result.append(expanded)
    return result
