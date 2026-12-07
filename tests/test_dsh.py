"""DSH adapter contract: frames, directory, wake semantics, receipts, permits."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import dsh
import host_adapters
import send  # noqa: F401 - registers the dsh adapter in this process
from workbuddy import BridgeError


class FakeTransport:
    def __init__(self, sessions=None, state="accepted", running=False, fail=None):
        self.sessions_data = sessions or [{"sessionId": "session-a", "title": "甲", "running": running}]
        self.state = state
        self.running = running
        self.fail = fail
        self.sent = []
        self.set_running = None

    def session(self, session_id):
        if self.fail is not None:
            raise self.fail
        info = {"sessionId": session_id, "exists": True, "title": "甲", "origin": None,
                "running": self.running}
        if session_id not in {item["sessionId"] for item in self.sessions_data}:
            raise BridgeError("DSH 原聊天不存在或已归档，未发送")
        return info

    def sessions(self, query=""):
        if self.fail is not None:
            raise self.fail
        chats = [item for item in self.sessions_data
                 if query.casefold() in item.get("title", "").casefold()]
        return {"chats": chats, "complete": True}

    def send(self, message_id, session_id, text, source, mode="queue"):
        if self.fail is not None:
            raise self.fail
        self.sent.append({"message_id": message_id, "session_id": session_id, "text": text,
                          "source": source, "mode": mode})
        return {"state": self.state, "nativeId": message_id, "running": self.running}


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "dsh-bridge").mkdir()
        (self.root / "dsh-bridge" / "package.json").write_text('{"version":"test"}', encoding="utf-8")
        self.local = {"device_id": "device-test"}
        self.adapter = dsh.DSHAdapter(self.local, "dsh", root=self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def use(self, transport):
        self.adapter._bridge = lambda: transport
        return transport

    def test_capabilities_are_mechanism_only(self):
        caps = self.adapter.capabilities()
        self.assertEqual(caps["software"], "dsh")
        self.assertIsNone(caps["available"])
        self.assertIsNone(caps["verified_at"])
        self.assertTrue(caps["idle_wake"])
        self.assertTrue(caps["safe_native_queue"])
        self.assertFalse(caps["busy_insert_supported"])
        self.assertTrue(caps["create_chat_supported"])
        self.assertIsNone(caps["create_chat_reason"])

    def test_current_chat_reads_session_identity_and_rejects_missing(self):
        self.use(FakeTransport())
        self.assertEqual(self.adapter.current_chat({"DSH_SESSION_ID": "session-a"}), "session-a")
        with self.assertRaises(BridgeError):
            self.adapter.current_chat({})

    def test_subagent_session_is_not_an_original_chat(self):
        transport = FakeTransport()
        transport.session = lambda session_id: {"sessionId": session_id, "exists": True,
                                                "origin": "subagent", "running": False}
        self.use(transport)
        with self.assertRaises(BridgeError):
            self.adapter.verify_target("session-child")

    def test_find_chats_maps_titles_to_complete_addresses(self):
        transport = self.use(FakeTransport(sessions=[
            {"sessionId": "session-a", "title": "甲", "running": False},
            {"sessionId": "session-b", "title": "乙", "running": True}]))
        result = self.adapter.find_chats("乙")
        self.assertTrue(result["complete"])
        self.assertEqual(result["chats"], [{"device_id": "device-test", "software": "dsh",
                                            "conversation_id": "session-b", "title": "乙"}])
        self.assertEqual(transport.sessions_data[1]["sessionId"], "session-b")

    def test_frame_carries_source_and_reply_address(self):
        transport = self.use(FakeTransport())
        payload = json.dumps({"message": "正文", "source": "codex",
                              "source_conversation": "chat://pc/codex/abc"}, ensure_ascii=False)
        receipt = asyncio.run(self.adapter.deliver("session-a", payload, "msg-1"))
        self.assertEqual(receipt["receipt"]["state"], "accepted")
        self.assertEqual(receipt["receipt"]["stage"], "native_host")
        text = transport.sent[0]["text"]
        self.assertIn("【A2A 来信，来自 codex / chat://pc/codex/abc，回信给 chat://pc/codex/abc】", text)
        self.assertIn("正文", text)
        self.assertIn("send.", text)

    def test_running_target_reports_queued(self):
        transport = self.use(FakeTransport(state="queued", running=True))
        payload = json.dumps({"message": "补充", "source": "codex",
                              "source_conversation": "chat://pc/codex/abc"}, ensure_ascii=False)
        receipt = asyncio.run(self.adapter.deliver("session-a", payload, "msg-2", wait_idle=0))
        self.assertEqual(receipt["receipt"], {"state": "queued", "stage": "host_queue",
                                              "native_id": "msg-2"})
        self.assertEqual(transport.sent[0]["mode"], "queue")

    def test_missing_target_is_not_sent(self):
        self.use(FakeTransport(sessions=[{"sessionId": "other", "title": "甲", "running": False}]))
        with self.assertRaises(BridgeError) as raised:
            asyncio.run(self.adapter.deliver("session-a", "正文", "msg-3"))
        self.assertEqual(raised.exception.state, "not_sent")

    def test_ambiguous_bridge_failure_stays_uncertain(self):
        transport = self.use(FakeTransport())
        transport.session = lambda session_id: {"sessionId": session_id, "exists": True, "running": False}
        transport.send = mock.Mock(side_effect=BridgeError("DSH 桥不可达，未确认本次投递", "uncertain"))
        with self.assertRaises(BridgeError) as raised:
            asyncio.run(self.adapter.deliver("session-a", "正文", "msg-4"))
        self.assertEqual(raised.exception.state, "uncertain")

    def test_invalid_message_id_is_rejected_before_bridge(self):
        self.use(FakeTransport())
        with self.assertRaises(BridgeError):
            asyncio.run(self.adapter.deliver("session-a", "正文", "bad id"))

    def test_payload_must_have_exact_fields(self):
        self.use(FakeTransport())
        with self.assertRaises(BridgeError):
            asyncio.run(self.adapter.deliver("session-a", '{"message":"x"}', "msg-5"))

    def test_permit_is_consumed_only_when_present(self):
        transport = self.use(FakeTransport())
        payload = json.dumps({"message": "x", "source": "codex",
                              "source_conversation": "chat://pc/codex/abc"}, ensure_ascii=False)
        with mock.patch("delivery_ticket.consume_local", return_value={"action": "task"}) as consume:
            asyncio.run(self.adapter.deliver("session-a", payload, "msg-6"))
            consume.assert_not_called()
            asyncio.run(self.adapter.deliver("session-a", payload, "msg-7",
                                             permit={"ticket": "opaque"}))
            consume.assert_called_once()
        self.assertEqual(len(transport.sent), 2)

    def test_create_chat_spends_the_create_permit_and_returns_the_new_address(self):
        transport = self.use(FakeTransport())
        transport.created = []
        transport.create = lambda message_id, text, source, cwd=None, agent_preset=None: (
            transport.created.append({"message_id": message_id, "text": text, "source": source})
            or {"sessionId": "session-11111111-2222-3333-4444-555555555555",
                "state": "accepted", "nativeId": message_id})
        payload = json.dumps({"message": "首信", "source": "codex",
                              "source_conversation": "chat://pc/codex/abc"}, ensure_ascii=False)
        fresh = "00000000-0000-4000-8000-000000000000"
        with mock.patch("delivery_ticket.consume_local",
                        return_value={"action": "task", "operation": "create_chat",
                                      "create_marker": "a" * 32}) as consume:
            receipt = asyncio.run(self.adapter.deliver(
                fresh, payload, "msg-create",
                permit={"ticket": "opaque", "operation": "create_chat"}))
        self.assertEqual(consume.call_args.kwargs["operation"], "create_chat")
        self.assertNotIn("session_id", transport.created[0])
        self.assertEqual(receipt["receipt"], {
            "state": "accepted", "stage": "native_host", "native_id": "msg-create",
            "created_conversation_id": "session-11111111-2222-3333-4444-555555555555"})
        self.assertIn("【A2A 来信", transport.created[0]["text"])
        # Creation must not probe or wait on an address that does not exist yet.
        self.assertEqual(transport.sent, [])

    def test_create_receipt_accepts_a_dsh_prefixed_session_id(self):
        from message_delivery import normalize_receipt
        receipt = normalize_receipt({"state": "accepted", "stage": "native_host",
                                     "created_conversation_id": "session-11111111-2222-3333-4444-555555555555"})
        self.assertEqual(receipt["created_conversation_id"],
                         "session-11111111-2222-3333-4444-555555555555")
        with self.assertRaises(BridgeError):
            normalize_receipt({"state": "accepted", "stage": "native_host",
                               "created_conversation_id": "session-not-a-uuid"})

    def test_permit_for_another_action_is_rejected(self):
        self.use(FakeTransport())
        payload = json.dumps({"message": "x", "source": "codex",
                              "source_conversation": "chat://pc/codex/abc"}, ensure_ascii=False)
        with mock.patch("delivery_ticket.consume_local", return_value={"action": "notification"}):
            with self.assertRaises(BridgeError):
                asyncio.run(self.adapter.deliver("session-a", payload, "msg-8",
                                                 permit={"ticket": "opaque"}))

    def test_wait_for_idle_polls_until_idle(self):
        transport = self.use(FakeTransport())
        calls = {"count": 0}

        def session(session_id):
            calls["count"] += 1
            return {"sessionId": session_id, "exists": True,
                    "running": calls["count"] < 2}

        transport.session = session
        self.assertTrue(self.adapter.wait_for_idle("session-a", 5))
        self.assertGreaterEqual(calls["count"], 2)

    def test_wait_for_idle_times_out(self):
        transport = self.use(FakeTransport())
        transport.session = lambda session_id: {"sessionId": session_id, "exists": True, "running": True}
        self.assertFalse(self.adapter.wait_for_idle("session-a", 0))

    def test_check_dependencies_is_local_only(self):
        import dsh_transport
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        token = Path(directory.name) / "token"
        token.write_text("secret\n", encoding="utf-8")

        def published(document):
            return mock.patch.object(dsh_transport, "published_state", lambda path=None: document)

        with mock.patch.object(dsh_transport, "default_token_file", lambda: token), \
                published({"protocol": 1, "base_url": "http://127.0.0.1:49785"}):
            result = self.adapter.check_dependencies()
            self.assertTrue(result["dsh_bridge_address"])
            self.assertTrue(result["dsh_bridge_token"])
            self.assertTrue(result["dsh_bridge_bundle"])
        with mock.patch.object(dsh_transport, "default_token_file", lambda: token), \
                published({"protocol": 1, "base_url": "http://example.com"}):
            self.assertFalse(self.adapter.check_dependencies()["dsh_bridge_address"])
        with mock.patch.object(dsh_transport, "default_token_file", lambda: token), published(None):
            self.assertFalse(self.adapter.check_dependencies()["dsh_bridge_address"])

    def test_registration_exposes_dsh(self):
        self.assertIn("dsh", host_adapters.NATIVE_SOFTWARE)
        adapter = host_adapters.get_adapter({"device_id": "device-test"}, "dsh", root=self.root)
        self.assertIsInstance(adapter, dsh.DSHAdapter)


if __name__ == "__main__":
    unittest.main()
