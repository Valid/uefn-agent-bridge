"""Client-side interface to the UEFN Agent Bridge."""

from __future__ import annotations

import json
from importlib import resources, util
from pathlib import Path

# In a checkout, bridge/ is a sibling of this package. In an installed wheel,
# setuptools places it under uefn_agent_bridge/ instead.
_repo_root = Path(__file__).resolve().parent.parent
if util.find_spec("uefn_agent_bridge.bridge") is None and (_repo_root / "bridge" / "release.json").is_file():
    __path__.append(str(_repo_root))

from .bridge.client import BridgeError, ConnectionFailed, UEFNBridge

__version__ = json.loads(
    resources.files("uefn_agent_bridge.bridge").joinpath("release.json").read_text(encoding="utf-8")
)["version"]

__all__ = ["UEFNBridge", "BridgeError", "ConnectionFailed", "__version__"]
