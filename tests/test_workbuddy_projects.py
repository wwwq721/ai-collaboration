"""Explicit reuse resolves an existing WorkBuddy address before sending."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import send
from workbuddy import BridgeError


class ProjectReuseTests(unittest.TestCase):
    def setUp(self):
        self.local = {"device_id": "fixture-pc", "a2a": {"native_chat_protocol": 2}}
        self.target = "new:本机/workbuddy"
        self.options = {"workspace": "测试分区"}

    def test_explicit_reuse_returns_the_original_address(self):
        original = {"device_id": "fixture-pc", "software": "workbuddy", "conversation_id": "existing-chat"}
        with patch("workbuddy.find_chats", return_value={"complete": True, "chats": [original]}) as find, \
                patch("collaboration_client.native_request", side_effect=AssertionError("must not create")):
            target = send.resolve_target(self.local, {}, self.target, {}, create_options=self.options, reuse=True)
        find.assert_called_once_with(self.local, workspace="测试分区")
        self.assertEqual(target["conversation_id"], "existing-chat")
        self.assertNotIn("create_chat", target)

    def test_empty_or_partial_directory_does_not_fall_back_to_creation(self):
        with patch("collaboration_client.native_request", side_effect=AssertionError("must not create")), \
                patch("workbuddy.find_chats") as find:
            for complete in (False, True):
                with self.subTest(complete=complete):
                    find.return_value = {"complete": complete, "chats": []}
                    with self.assertRaises(BridgeError):
                        send.resolve_target(self.local, {}, self.target, {}, create_options=self.options, reuse=True)

    def test_reuse_rejects_remote_or_creation_only_settings_before_lookup(self):
        with patch("workbuddy.find_chats", side_effect=AssertionError("must not look up")):
            for target, options in (("new:other-pc/workbuddy", self.options), ("new:本机/codex", self.options),
                                    (self.target, {"workspace": "new:更名"}),
                                    (self.target, {**self.options, "model": "fictional-model"})):
                with self.subTest(target=target, options=options), self.assertRaises(BridgeError):
                    send.resolve_target(self.local, {}, target, {}, create_options=options, reuse=True)

    def test_default_still_creates_in_the_verified_workspace(self):
        capabilities = {"software": "workbuddy", "create_chat_supported": True,
                        "create_options": {"workspace": "group"}}
        with patch("collaboration_client.native_request", return_value=capabilities), \
                patch("workbuddy.find_chats", side_effect=AssertionError("must not reuse")):
            result = send.resolve_target(self.local, {}, self.target, {}, create_options=self.options)
        self.assertTrue(result["create_chat"])
        self.assertEqual(result["create_options"], self.options)


if __name__ == "__main__":
    unittest.main()
