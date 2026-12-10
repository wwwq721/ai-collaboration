"""The bridge must expose every command-line capability, for every software.

A hand-kept list of "capability -> tool" goes stale the moment somebody adds a
flag, and the two ways it goes stale are both silent: the new flag exists but no
tool has it (a session with no shell can never use it), or a tool advertises a
parameter the command line never reads. So the comparison is mechanical:

* `send.py`'s own `add_argument` calls say what the command line can do;
* `surface.json` says which tool carries each of those, or why none should;
* `index.js` says what the tools actually declare.

Add a flag and this file fails until the flag is placed. Add a software and its
declared creation options are checked against the same tool surface.
"""
import ast
import json
import re
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

SEND = ROOT / "scripts" / "send.py"
BRIDGE = ROOT / "dsh-bridge" / "index.js"
SURFACE = ROOT / "dsh-bridge" / "surface.json"


def command_line_flags():
    tree = ast.parse(SEND.read_text(encoding="utf-8"))
    flags = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "add_argument":
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) \
                        and arg.value.startswith("--"):
                    flags.add(arg.value)
    return flags


def surface():
    return json.loads(SURFACE.read_text(encoding="utf-8"))


class SurfaceTests(unittest.TestCase):
    def setUp(self):
        self.flags = command_line_flags()
        self.surface = surface()
        self.source = BRIDGE.read_text(encoding="utf-8")
        self.tools = self.surface["tools"]
        self.excluded = self.surface.get("excluded", {})

    def test_every_command_line_capability_has_a_place(self):
        placed = set()
        for entry in self.tools.values():
            placed.update(entry["cli"])
        missing = self.flags - placed - set(self.excluded)
        self.assertEqual(missing, set(),
                         "新增的命令行参数还没有决定由哪个工具承载：" + ", ".join(sorted(missing)))

    def test_every_placement_names_a_real_flag(self):
        declared = set(self.excluded)
        for name, entry in self.tools.items():
            declared.update(entry["cli"])
        unknown = declared - self.flags
        self.assertEqual(unknown, set(),
                         "surface.json 引用了命令行没有的参数：" + ", ".join(sorted(unknown)))

    def test_leaving_a_capability_out_needs_a_reason(self):
        for flag, reason in self.excluded.items():
            self.assertTrue(reason.strip(), flag)

    def test_each_tool_is_registered_and_declares_its_parameters(self):
        for name, entry in self.tools.items():
            self.assertIn("name: '%s'" % name, self.source, name)
            for param in entry["params"]:
                self.assertRegex(self.source, r"%s: \{" % re.escape(param),
                                 "%s 没有声明参数 %s" % (name, param))

    def test_each_flag_is_really_used_by_the_bridge(self):
        # A placement that never reaches the child process would be a claim, not
        # a capability: require the flag to appear in the plugin's own argv.
        for name, entry in self.tools.items():
            for flag in entry["cli"]:
                self.assertIn("'%s'" % flag, self.source,
                              "%s 声称承载 %s，但插件没有把它传给命令" % (name, flag))

    def test_new_chat_options_stay_expressible_for_every_software(self):
        # Whatever an adapter declares for create_options must be something the
        # tool can ask for; otherwise that software's option is unreachable from
        # a session that only has tools.
        import host_adapters
        expressible = set(self.tools["a2a_send"]["params"])
        self.assertTrue(host_adapters.CREATION_OPTIONS, "没有登记任何软件的新建选项")
        for software, options in host_adapters.CREATION_OPTIONS.items():
            for option in options:
                self.assertIn(option, expressible,
                              "%s 声明的新建选项 %s 没有对应的工具参数" % (software, option))


class SurfaceDocumentationTests(unittest.TestCase):
    def test_the_requirement_points_at_the_manifest_not_a_hand_list(self):
        notes = (ROOT / "程序修改说明.md").read_text(encoding="utf-8")
        self.assertIn("dsh-bridge/surface.json", notes)
        self.assertIn("tests/test_bridge_surface.py", notes)


if __name__ == "__main__":
    unittest.main()
