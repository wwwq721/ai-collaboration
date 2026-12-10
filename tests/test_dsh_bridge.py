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

    def test_one_chat_may_be_named_bare_or_prefixed(self):
        # The desktop ledger registers both spellings, and a delivery must reach
        # the same chat whichever one the caller used.
        self.assertIn("function twins(", self.source)
        self.assertIn("twins(item.sessionId, sessionId)", self.source)
        self.assertIn("body.registeredSession", self.source)

    def test_sender_address_is_stated_only_when_the_host_knows_it(self):
        # A name that matches no registration would be a dead reply address.
        self.assertIn("function knownSessions(", self.source)
        self.assertIn("来源　dsh\\n来源对话　", self.source)
        self.assertIn("未确认是原聊天，不回信也可以", self.source)
        self.assertIn("dsh-sessions.json", self.source)

    def test_the_package_envelope_is_a_four_part_address(self):
        # Receivers reject a bare id as the source of a dsh letter, so the
        # envelope the plugin hands the package must be a full address.
        self.assertIn("'chat://' + identity.deviceId + '/dsh/'", self.source)

    def test_a_new_chat_can_name_its_project_from_the_tool(self):
        # The command line learned `--workspace`/`--reuse`; a DSH session that
        # only has the tool must be able to ask for the same two things.
        self.assertIn("workspace: {", self.source)
        self.assertIn("reuse: {", self.source)
        # `--stdin` keeps the options in the body; a body file must use flags,
        # because the package refuses to mix `--stdin` with creation flags.
        self.assertIn("payload.create_options = request.createOptions", self.source)
        self.assertIn("extra.push('--workspace', options.workspace)", self.source)
        self.assertIn("extra.push('--reuse')", self.source)
        self.assertIn("reuse 需要同时给出 workspace 项目名", self.source)

    def test_the_tool_surface_covers_the_sending_command(self):
        # A session with no shell reads the package only through these tools, so
        # a package capability missing here is missing for that session entirely.
        for name in ("a2a_send", "a2a_start", "a2a_list", "a2a_status", "a2a_check"):
            self.assertIn("name: '%s'" % name, self.source, name)
        self.assertIn("['--list']", self.source)
        self.assertIn("['--status', '--message-id', messageId]", self.source)
        self.assertIn("'--check'", self.source)
        # Same sending-command surface: long body, delivery choice, new-chat options.
        for flag in ("'--file'", "'--delivery'", "'--model'", "'--permission'", "'--queue'"):
            self.assertIn(flag, self.source, flag)

    def test_the_center_is_started_by_the_package_script_not_by_the_bridge(self):
        # Starting is the package's own script: a state file written here would
        # leave a process that `a2a.ps1 -Mode Stop` cannot recognise.
        self.assertIn("async function startCenter(", self.source)
        self.assertIn("'-Mode', 'Start'", self.source)
        self.assertIn("'a2a-service.json'", self.source)
        self.assertIn("name: 'a2a_start'", self.source)
        self.assertNotIn("writeFileSync(path.join(root, 'runtime', 'a2a-service.json')", self.source)

    def test_skill_does_not_send_people_to_widen_permissions(self):
        skill = (BRIDGE / "skill" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("不要为了发信去改会话权限", skill)
        self.assertIn("a2a_send", skill)
        self.assertIn("a2a_start", skill)


if __name__ == "__main__":
    unittest.main()
