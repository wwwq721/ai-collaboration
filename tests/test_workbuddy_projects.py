"""WorkBuddy cannot place a new chat in a project, so a project send reuses one.

WorkBuddy records a project only as the folder of a chat. Its create call takes
no folder -- measured: a create with `cwd` still produced a chat in the app's own
throwaway workspace -- so a task meant for a project must go to a chat that
project already has instead of a fresh chat somewhere else.
"""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import workbuddy
from workbuddy import BridgeError


class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Path(self.tmp.name) / ".workbuddy"
        self.config.mkdir()
        self.local = {"workbuddy_config": str(self.config)}
        self.database = self.config / "workbuddy.db"
        db = sqlite3.connect(str(self.database))
        db.executescript("""
            create table workspaces (path text, last_opened_at text);
            create table sessions (id text, title text, cwd text, status text,
                                   deleted_at text, created_at integer, last_activity_at integer);
        """)
        db.executemany("insert into workspaces values (?, ?)", [
            ("D:/work/哥德巴赫猜想", "30"),
            ("E:/scratch/2026-12-08-13-55-47", "20"),
            ("C:/elsewhere/哥德巴赫猜想", "10"),
        ])
        db.executemany("insert into sessions values (?, ?, ?, ?, ?, ?, ?)", [
            ("chat-old", "旧对话", "D:/work/哥德巴赫猜想", "active", None, 1, 10),
            ("chat-new", "新对话", "D:/work/哥德巴赫猜想", "active", None, 2, 20),
            ("chat-gone", "已删", "D:/work/哥德巴赫猜想", "active", "x", 3, 30),
            ("chat-other", "别处", "E:/scratch/2026-12-08-13-55-47", "active", None, 4, 40),
        ])
        db.commit()
        db.close()

    def test_a_project_is_named_by_its_folder(self):
        self.assertEqual(workbuddy.resolve_project(self.local, "E:/scratch/2026-12-08-13-55-47"),
                         str(Path("E:/scratch/2026-12-08-13-55-47")))

    def test_a_duplicated_name_asks_for_the_full_path(self):
        with self.assertRaises(BridgeError) as caught:
            workbuddy.resolve_project(self.local, "哥德巴赫猜想")
        self.assertIn("完整路径", str(caught.exception))

    def test_an_unknown_name_lists_what_exists(self):
        with self.assertRaises(BridgeError) as caught:
            workbuddy.resolve_project(self.local, "不存在的项目")
        self.assertIn("没有名为", str(caught.exception))

    def test_reuse_takes_the_newest_live_chat_in_the_project(self):
        folder = workbuddy.resolve_project(self.local, "D:/work/哥德巴赫猜想")
        chats = workbuddy.project_chats(self.local, folder)
        # Newest first; a deleted chat and another project's chat never appear.
        self.assertEqual(chats, [("chat-new", "新对话"), ("chat-old", "旧对话")])
        self.assertEqual(chats[0][0], "chat-new")

    def test_a_missing_database_does_not_invent_projects(self):
        self.database.unlink()
        self.assertEqual(workbuddy.projects(self.local), [])
        with self.assertRaises(BridgeError):
            workbuddy.resolve_project(self.local, "哥德巴赫猜想")


class CreatePlacementTests(unittest.TestCase):
    def test_creation_offers_the_project_as_the_new_chat_folder(self):
        source = (ROOT / "scripts" / "workbuddy_sync.cjs").read_text(encoding="utf-8")
        self.assertIn("cwd: input.workspacePath", source)

    def test_the_adapter_advertises_a_project_choice(self):
        source = (ROOT / "scripts" / "host_adapters.py").read_text(encoding="utf-8")
        self.assertIn('"workbuddy": {"workspace": "project", "model": True}', source)

    def test_a_project_send_reuses_a_chat_instead_of_creating_one(self):
        source = (ROOT / "scripts" / "send.py").read_text(encoding="utf-8")
        self.assertIn("workbuddy.project_chats(local, folder)", source)
        self.assertIn('"reused_chat"', source)

    def test_reuse_is_a_choice_and_creating_stays_the_default(self):
        # `new:` says it creates. Reuse happens only when the caller asks for it,
        # so a fresh chat is never silently replaced by an old one.
        source = (ROOT / "scripts" / "send.py").read_text(encoding="utf-8")
        self.assertIn('"--reuse"', source)
        reuse_line = next(line for line in source.splitlines() if "and reuse:" in line)
        self.assertIn("options.get(\"workspace\")", reuse_line)
        default_create = next(line for line in source.splitlines() if '"create_chat": True' in line)
        self.assertIn('"create_chat": True', default_create)
        # A project without any chat must refuse reuse instead of creating anyway.
        self.assertIn("无法复用", source)


if __name__ == "__main__":
    unittest.main()
