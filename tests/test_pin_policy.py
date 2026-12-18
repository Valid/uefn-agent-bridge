"""Generate a small policy without a live editor."""

import json
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class PinPolicyTests(unittest.TestCase):
    def test_denied_names_removed_and_output_sorted(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "dump.json"
            target = Path(folder) / "pin.py"
            source.write_text(json.dumps({"engine": "test", "schemas": [
                {"name": "Forge.ForgeToolset", "tools": [{"name": "Ignored"}]},
                {"name": "Z", "tools": [{"name": "Z.X"}]},
                {"name": "EditorToolset.EditorAppToolset", "tools": [
                    {"name": "Zoom"}, {"name": "ExitEditor"}, {"name": "Add"},
                ]},
            ]}))
            script = Path(__file__).resolve().parents[1] / "tools/pin_policy.py"
            output = subprocess.check_output([
                sys.executable, str(script), str(source), "--revision", "rev", "--out", str(target)
            ], text=True)
            self.assertIn("ExitEditor", output)
            self.assertIn("Forge.ForgeToolset", output)
            pin = runpy.run_path(str(target))
            self.assertEqual(pin["REVISION"], "rev")
            self.assertEqual(pin["ENGINE"], "test")
            self.assertEqual(pin["COUNTS"], (2, 3))
            self.assertEqual(list(pin["TOOLS"]), ["EditorToolset.EditorAppToolset", "Z"])
            self.assertEqual(pin["TOOLS"]["Z"], {"X"})
            text = target.read_text()
            self.assertLess(text.index("Add"), text.index("Zoom"))
