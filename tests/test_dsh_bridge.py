"""Static checks on the DSH bridge plugin.

The plugin runs inside the DSH Host, which these tests cannot start, so the
values it writes into letters and the shapes it accepts are checked by reading
the source. Behaviour that the package can observe lives in test_dsh.py.
"""
import json
import re
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parent.parent
BRIDGE = ROOT / "dsh-bridge"


class BridgeSourceTests(unittest.TestCase):
    def setUp(self):
        self.source = (BRIDGE / "index.js").read_text(encoding="utf-8")

    def test_version_matches_the_manifest(self):
        manifest = json.loads((BRIDGE / "package.json").read_text(encoding="utf-8"))
        constant = re.search(r"const VERSION = '([^']+)'", self.source).group(1)
        self.assertEqual("2026.12.9-dsh-bridge", constant)
        self.assertIn("2026.12.9-dsh-bridge", manifest["version"])

    def test_skill_does_not_send_people_to_widen_permissions(self):
        skill = (BRIDGE / "skill" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("会话命令行受限时直接调用 `a2a_send`", skill)
        self.assertIn("a2a_send", skill)

    def test_background_start_uses_the_normal_execution_policy(self):
        self.assertIn("'-File', script, '-Mode', 'Start'", self.source)
        self.assertNotIn("-ExecutionPolicy", self.source)


if __name__ == "__main__":
    unittest.main()
