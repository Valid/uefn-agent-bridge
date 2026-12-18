"""Run through bridge exec to capture the unfiltered registry for pin_policy.py."""

import json
import tempfile
from pathlib import Path

import unreal

# Use the running server's parser. Importing server again can start a second bridge.
parse_schemas = find_actor.__globals__["_parse_toolset_schemas"]
dump = {
    "engine": unreal.SystemLibrary.get_engine_version(),
    "schemas": parse_schemas(unreal.ToolsetRegistry.get_all_toolset_json_schemas()),
}
path = Path(tempfile.gettempdir()) / "uefn_registry_dump.json"
path.write_text(json.dumps(dump), encoding="utf-8")
print(path)
