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
import dsh_transport
import host_adapters
import send  # noqa: F401 - registers the dsh adapter in this process
from workbuddy import BridgeError


class FakeTransport:
    def __init__(self, sessions=None, state="accepted", running=False, fail=None, *, create_feature=True):
        self.sessions_data = sessions or [{"sessionId": "session-a", "title": "甲", "running": running}]
        self.state = state
        self.running = running
        self.fail = fail
        self.sent = []
        self.created = []
        self.create_feature = create_feature
        self.created_id = self.sessions_data[0]["sessionId"]
        self.set_running = None

    def session(self, session_id):
        if self.fail is not None:
            raise self.fail
        info = {"sessionId": session_id, "exists": True, "title": "甲", "origin": None,
                "running": self.running, "queue": 0}
        if session_id not in {item["sessionId"] for item in self.sessions_data}:
            raise BridgeError("DSH 原聊天不存在或已归档，未发送")
        return info

    def sessions(self, query=""):
        if self.fail is not None:
            raise self.fail
        chats = [item for item in self.sessions_data
                 if query.casefold() in item.get("title", "").casefold()]
        return {"chats": chats, "complete": True}

    def health(self):
        return {"protocol": 1, "features": {"create": self.create_feature}}

    def create(self, message_id, text, source, cwd=None, agent_preset=None):
        if self.fail is not None:
            raise self.fail
        self.created.append({"message_id": message_id, "text": text, "source": source, "cwd": cwd})
        return {"sessionId": self.created_id, "state": "accepted", "nativeId": message_id}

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
        with mock.patch.object(self.adapter, "is_installed", return_value=True):
            caps = self.adapter.capabilities()
        self.assertEqual(caps["software"], "dsh")
        self.assertIsNone(caps["available"])
        self.assertIsNone(caps["verified_at"])
        self.assertTrue(caps["idle_wake"])
        self.assertTrue(caps["safe_native_queue"])
        self.assertFalse(caps["busy_insert_supported"])
        self.assertTrue(caps["create_chat_supported"])
        self.assertIsNone(caps["create_chat_reason"])

    def test_acp_creation_uses_only_allowlisted_cwd_then_sends_to_the_real_dsh_chat(self):
        from uuid import uuid4
        assigned = str(uuid4())
        transport = self.use(FakeTransport([{"sessionId": assigned, "title": "", "cwd": str(self.root.resolve())}]))
        self.local["dsh_workspaces"] = {"研究": str(self.root)}
        permit = {"operation": "create_chat", "ticket": "fixture-ticket"}
        authorized = {"action": "task", "task_id": "creation-message", "create_options": {"workspace": "研究"}}
        with mock.patch.object(self.adapter, "_cli", return_value="fixture-dsh"), \
             mock.patch("delivery_ticket.consume_local", return_value=authorized) as consume, \
             mock.patch("dsh._acp_create", new=mock.AsyncMock(return_value=(assigned, None))) as create:
            result = asyncio.run(self.adapter.create_chat("temporary-ref", "hello", "creation-message",
                                                          permit=permit))
        create.assert_awaited_once_with("fixture-dsh", str(self.root.resolve()))
        self.assertEqual(consume.call_args.args[-1], "create_chat")
        self.assertEqual([item["session_id"] for item in transport.sent], [assigned])
        self.assertEqual(result["receipt"]["created_conversation_id"], assigned)
        self.assertEqual(result["receipt"]["state"], "accepted")

    def test_workspace_needs_no_acp_command_line_when_the_host_can_create(self):
        from uuid import uuid4
        assigned = "session-" + str(uuid4())
        transport = self.use(FakeTransport([{"sessionId": assigned, "title": "", "cwd": str(self.root.resolve())}]))
        transport.created_id = assigned
        self.local["dsh_workspaces"] = {"研究": str(self.root)}
        permit = {"operation": "create_chat", "ticket": "fixture-ticket"}
        authorized = {"action": "task", "task_id": "creation-message",
                      "create_options": {"workspace": "研究"}}
        with mock.patch.object(self.adapter, "_cli", return_value=None), \
             mock.patch("delivery_ticket.consume_local", return_value=authorized), \
             mock.patch("dsh._acp_create", new=mock.AsyncMock()) as create:
            result = asyncio.run(self.adapter.create_chat("temporary-ref", "hello", "creation-message",
                                                          permit=permit))
        create.assert_not_awaited()
        self.assertEqual(transport.created[0]["cwd"], str(self.root.resolve()))
        self.assertEqual(result["receipt"]["state"], "accepted")
        self.assertEqual(result["receipt"]["created_conversation_id"], assigned)

    def test_workspace_that_the_desktop_did_not_open_stays_uncertain(self):
        from uuid import uuid4
        assigned = "session-" + str(uuid4())
        elsewhere = self.root / "other"
        elsewhere.mkdir()
        transport = self.use(FakeTransport([{"sessionId": assigned, "title": "", "cwd": str(elsewhere)}]))
        transport.created_id = assigned
        self.local["dsh_workspaces"] = {"研究": str(self.root)}
        permit = {"operation": "create_chat", "ticket": "fixture-ticket"}
        authorized = {"action": "task", "task_id": "creation-message",
                      "create_options": {"workspace": "研究"}}
        with mock.patch.object(self.adapter, "_cli", return_value=None), \
             mock.patch("delivery_ticket.consume_local", return_value=authorized):
            result = asyncio.run(self.adapter.create_chat("temporary-ref", "hello", "creation-message",
                                                          permit=permit))
        self.assertEqual(result["receipt"], {"state": "uncertain", "stage": "relay",
                                             "created_conversation_id": assigned,
                                             "new_chat": {"started": "idle",
                                                          "note": "已建成并收到首信，但还没有开始处理；请在桌面打开这条会话或给它发一条消息触发"}})

    def test_model_route_is_taken_from_its_native_option_and_must_be_restored(self):
        from uuid import uuid4
        assigned = str(uuid4())
        configured = {"provider": "provider-a", "model": "common-model"}
        catalog = {"configOptions": [{"id": "model", "type": "select", "options": [
            {"group": provider, "options": [{"value": json.dumps([provider, "common-model"])}]}
            for provider in ("provider-a", "provider-b")
        ]}]}
        with self.assertRaises(ValueError):
            dsh._choose_model(catalog, "common-model")
        value, route = dsh._choose_model(catalog, "provider-a/common-model")
        self.assertEqual(json.loads(value), ["provider-a", "common-model"])
        self.assertEqual(route, configured)
        self.local["dsh_workspaces"] = {"default": str(self.root)}
        permit = {"operation": "create_chat", "ticket": "fixture-ticket"}
        authorized = {"action": "task", "task_id": "creation-message", "create_options": {"model": "provider-a/common-model"}}
        for selection, state in ((configured, "accepted"), (None, "uncertain")):
            with self.subTest(selection=selection):
                bridge = self.use(FakeTransport([{"sessionId": assigned, "title": "", "cwd": str(self.root.resolve())}]))
                with mock.patch.object(self.adapter, "_cli", return_value="fixture-dsh"), \
                     mock.patch("delivery_ticket.consume_local", return_value=authorized), \
                     mock.patch("dsh._acp_create", new=mock.AsyncMock(return_value=(assigned, selection))) as create:
                    result = asyncio.run(self.adapter.create_chat("temporary-ref", "hello", "creation-message",
                                                                  permit=permit))
                create.assert_awaited_once_with("fixture-dsh", str(self.root.resolve()), model="provider-a/common-model")
                self.assertEqual(result["receipt"]["state"], state)
                self.assertEqual(result["receipt"]["created_conversation_id"], assigned)
                self.assertEqual(len(bridge.sent), int(state == "accepted"))

    def test_acp_saves_and_closes_the_selected_session_before_returning(self):
        from uuid import uuid4
        assigned = str(uuid4())
        model_value = '["provider","fixture-model"]'
        option = {"id": "model", "type": "select", "options": [{"value": model_value}]}
        replies = [
            {"protocolVersion": 1, "agentCapabilities": {"sessionCapabilities": {"resume": {}, "close": {}}}},
            {"sessionId": assigned, "configOptions": [option]},
            {"configOptions": [{**option, "currentValue": model_value}]},
            {},
            {"configOptions": [{**option, "currentValue": model_value}]},
            {},
        ]
        process = mock.Mock()
        process.stdin.drain = mock.AsyncMock()
        process.stdout.readline = mock.AsyncMock(side_effect=[
            json.dumps({"id": ident, "jsonrpc": "2.0", "result": result}).encode() + b"\n"
            for ident, result in enumerate(replies, 1)
        ])
        process.wait = mock.AsyncMock(return_value=0)
        with mock.patch("dsh.asyncio.create_subprocess_exec", new=mock.AsyncMock(return_value=process)):
            result = asyncio.run(dsh._acp_create("fixture-dsh", str(self.root), model="provider/fixture-model"))
        self.assertEqual(result, (assigned, {"provider": "provider", "model": "fixture-model"}))
        requests = [json.loads(call.args[0]) for call in process.stdin.write.call_args_list]
        self.assertEqual([event["method"] for event in requests],
                         ["initialize", "session/new", "session/set_config_option", "session/close",
                          "session/resume", "session/close"])
        self.assertEqual(requests[2]["params"], {"sessionId": assigned, "configId": "model", "value": model_value})
        self.assertEqual(requests[3]["params"], {"sessionId": assigned})
        self.assertEqual(requests[4]["params"], {"sessionId": assigned, "cwd": str(self.root), "mcpServers": []})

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
        self.assertEqual(text, "来源　codex\n来源对话　chat://pc/codex/abc\n\n正文")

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
        transport.health = lambda: {"protocol": 1, "features": {"create": True}}
        transport.create = lambda message_id, text, source, cwd=None, agent_preset=None: (
            transport.created.append({"message_id": message_id, "text": text, "source": source})
            or {"sessionId": "session-11111111-2222-3333-4444-555555555555",
                "state": "accepted", "nativeId": message_id})
        payload = json.dumps({"message": "首信", "source": "codex",
                              "source_conversation": "chat://pc/codex/abc"}, ensure_ascii=False)
        fresh = "00000000-0000-4000-8000-000000000000"
        with mock.patch("delivery_ticket.consume_local",
                        return_value={"action": "task", "operation": "create_chat",
                                      "task_id": "msg-create", "create_marker": "a" * 32}) as consume:
            receipt = asyncio.run(self.adapter.deliver(
                fresh, payload, "msg-create",
                permit={"ticket": "opaque", "operation": "create_chat"}))
        self.assertEqual(consume.call_args.args[-1], "create_chat")
        self.assertNotIn("session_id", transport.created[0])
        self.assertEqual(receipt["receipt"]["state"], "accepted")
        self.assertEqual(receipt["receipt"]["stage"], "native_host")
        self.assertEqual(receipt["receipt"]["native_id"], "msg-create")
        self.assertEqual(receipt["receipt"]["created_conversation_id"],
                         "session-11111111-2222-3333-4444-555555555555")
        # Creation must not probe or wait on an address that does not exist yet.
        self.assertEqual(transport.sent, [])
        # The host reported the first letter queued, so the new chat has not run yet.
        # A session that is missing from the directory cannot confirm where it ran.
        self.assertEqual(receipt["receipt"]["new_chat"], {})
        self.assertEqual(transport.created[0]["text"], "来源　codex\n来源对话　chat://pc/codex/abc\n\n首信")
        # Creation must not probe or wait on an address that does not exist yet.
        self.assertEqual(transport.sent, [])

    def test_create_receipt_says_where_the_new_chat_landed_and_whether_it_started(self):
        transport = self.use(FakeTransport([{"sessionId": "session-11111111-2222-3333-4444-555555555555",
                                             "title": "", "cwd": str(self.root.resolve())}]))
        transport.session = lambda session_id: {"sessionId": session_id, "exists": True, "origin": None,
                                                "running": False, "queue": 1,
                                                "cwd": str(self.root.resolve())}
        transport.create = lambda message_id, text, source, cwd=None, agent_preset=None: {
            "sessionId": "session-11111111-2222-3333-4444-555555555555",
            "state": "queued", "nativeId": message_id}
        self.local["dsh_workspaces"] = {"研究": str(self.root)}
        permit = {"operation": "create_chat", "ticket": "fixture-ticket"}
        authorized = {"action": "task", "task_id": "creation-message",
                      "create_options": {"workspace": "研究"}}
        with mock.patch.object(self.adapter, "_cli", return_value=None), \
             mock.patch("delivery_ticket.consume_local", return_value=authorized):
            result = asyncio.run(self.adapter.create_chat("temporary-ref", "hello", "creation-message",
                                                          permit=permit))
        summary = result["receipt"]["new_chat"]
        self.assertEqual(summary["started"], "queued")
        self.assertEqual(summary["cwd"], str(self.root.resolve()))
        self.assertIn("还没有开始处理", summary["note"])

    def test_create_receipt_accepts_a_dsh_prefixed_session_id(self):
        from message_delivery import normalize_receipt
        receipt = normalize_receipt({"state": "accepted", "stage": "native_host",
                                     "created_conversation_id": "session-11111111-2222-3333-4444-555555555555"})
        self.assertEqual(receipt["created_conversation_id"],
                         "session-11111111-2222-3333-4444-555555555555")
        transport = object.__new__(dsh_transport.DshTransport)
        with mock.patch.object(transport, "_request", return_value={
                "sessionId": "session-not-a-uuid", "state": "accepted"}):
            with self.assertRaises(BridgeError) as error:
                transport.create("msg", "hello", "codex")
        self.assertEqual(error.exception.state, "uncertain")

    def test_failed_bridge_creation_never_submits_a_second_creation_to_acp(self):
        transport = self.use(FakeTransport())
        transport.health = lambda: {"protocol": 1, "features": {"create": True}}
        transport.create = mock.Mock(side_effect=BridgeError("link lost", "uncertain"))
        permit = {"operation": "create_chat", "ticket": "fixture-ticket"}
        authorized = {"action": "task", "task_id": "creation-message"}
        with mock.patch("delivery_ticket.consume_local", return_value=authorized), \
             mock.patch("dsh._acp_create", new=mock.AsyncMock()) as create:
            with self.assertRaises(BridgeError) as error:
                asyncio.run(self.adapter.create_chat("temporary-ref", "hello", "creation-message", permit=permit))
        self.assertEqual(error.exception.state, "uncertain")
        transport.create.assert_called_once()
        create.assert_not_called()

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

