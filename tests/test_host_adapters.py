"""Registered native identities, helper isolation and uncertain-delivery checks."""
import asyncio
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import host_adapters as hosts
import host_registry as registry
import workbuddy
from workbuddy import BridgeError


def codex_process(*results):
    process = mock.Mock()
    process.stdin.drain = mock.AsyncMock()
    process.stdout.readline = mock.AsyncMock(side_effect=[json.dumps(value).encode() + b"\n" for value in results])
    process.wait = mock.AsyncMock(return_value=0)
    return process


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.local = {"device_id": "pc", "python": "native-python"}
        self.peers = {"codex": {"alias": "Codex", "software": "codex", "device_id": "pc",
                                "conversation_id": "same-chat"},
                      "phone": {"alias": "Phone", "software": "minis", "device_id": "phone",
                                "conversation_id": "same-chat"}}

    def test_complete_chat_ref_roundtrip_and_bad_fields(self):
        ref = hosts.ChatRef.from_peer(self.peers["codex"])
        self.assertEqual(ref.to_dict(), {"device_id": "pc", "software": "codex",
                                         "conversation_id": "same-chat"})
        for value in (None, "", "x" * 201):
            with self.subTest(value=value), self.assertRaises(BridgeError):
                hosts.ChatRef(value, "codex", "same-chat")

    def test_unknown_software_never_becomes_module_name(self):
        for software in ("a2a", "os", "custom.module", "Codex"):
            with self.subTest(software=software), self.assertRaises(BridgeError):
                hosts.get_adapter(self.local, software, self.peers)

    def test_current_chat_is_host_context_and_must_be_registered(self):
        adapter = hosts.get_adapter(self.local, "codex", self.peers)
        self.assertIsNone(adapter.current_chat({}))
        self.assertEqual(adapter.current_chat({"CODEX_THREAD_ID": "same-chat"}), "same-chat")
        with self.assertRaises(BridgeError):
            adapter.current_chat({"CODEX_THREAD_ID": "unregistered"})

    def test_minis_resolves_parent_using_native_host(self):
        local = {"device_id": "phone", "platform": "minis"}
        adapter = hosts.get_adapter(local, "minis", self.peers)
        with mock.patch("minis.resolve_conversation", return_value="same-chat") as resolver:
            self.assertEqual(adapter.current_chat({"MINIS_CHAT_SESSION_ID": "child"}), "same-chat")
        resolver.assert_called_once_with({"MINIS_CHAT_SESSION_ID": "child"}, root=adapter.root)

    def test_ambiguous_or_disabled_chat_is_rejected(self):
        adapter = hosts.get_adapter(self.local, "codex", self.peers)
        self.peers["duplicate"] = {**self.peers["codex"], "alias": "Copy"}
        with self.assertRaises(BridgeError):
            adapter.current_chat({"CODEX_THREAD_ID": "same-chat"})
        del self.peers["duplicate"]
        self.peers["codex"]["enabled"] = False
        with self.assertRaises(BridgeError):
            adapter.current_chat({"CODEX_THREAD_ID": "same-chat"})

    def test_native_invoke_reuses_tested_functions_and_checks_device(self):
        adapter = hosts.get_adapter(self.local, "codex", self.peers)
        with mock.patch("send.codex_invoke", return_value={"state": "accepted"}) as native:
            adapter.invoke(self.peers["codex"], "send", "text", "id", "source", 8)
            native.assert_called_once_with(self.local, self.peers["codex"], "send", "text", "id", "source", 8,
                                           root=adapter.root)
        with mock.patch("send.codex_invoke") as native:
            with self.assertRaises(BridgeError):
                adapter.invoke({**self.peers["codex"], "device_id": "other"}, "status")
            native.assert_not_called()

    def test_persisted_book_shape_and_live_unknown_capabilities(self):
        book = {"version": 1, "peers": {"Codex": self.peers["codex"]}}
        adapter = hosts.get_adapter(self.local, "codex", book)
        self.assertEqual(adapter.current_chat({"CODEX_THREAD_ID": "same-chat"}), "same-chat")
        caps = adapter.capabilities()
        for name in ("available", "native_idempotency", "software_version", "verified_at"):
            self.assertIsNone(caps[name])
        self.assertTrue(caps["target_original_chat"])


class SoftwarePathUseTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Codex desktop extracts its CLI on Windows")
    def test_codex_desktop_cli_discovery_without_background_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            appdata = Path(tmp).resolve()
            install = appdata / "OpenAI" / "Codex" / "bin"
            previous = install / "1111111111111111" / "codex.exe"
            current = install / "2222222222222222" / "codex.exe"
            unrelated = install / "unverified" / "codex.exe"
            for index, executable in enumerate((previous, current, unrelated), 1):
                executable.parent.mkdir(parents=True)
                executable.touch()
                os.utime(executable.parent, (index, index))
            adapter = hosts.get_adapter({"device_id": "fictional-pc"}, "codex", {}, appdata)
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(appdata)}), \
                 mock.patch.object(shutil, "which", return_value=None):
                self.assertEqual(adapter._codex_executable(), str(current))
                current.unlink()
                self.assertEqual(adapter._codex_executable(), str(previous))
                previous.unlink()
                self.assertIsNone(adapter._codex_executable())

    def test_workbuddy_success_records_install_directory_once_across_chats(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = root / "first-install"
            install.mkdir()
            local = {"device_id": "fictional-pc", "workbuddy_install": str(install)}
            adapter = hosts.get_adapter(local, "workbuddy", {}, root)
            peer = {"software": "workbuddy", "device_id": "fictional-pc", "conversation_id": "first-chat"}
            with mock.patch("workbuddy.invoke", return_value={"state": "idle"}) as native:
                self.assertEqual(adapter.invoke(peer, "status"), {"state": "idle"})
                second = root / "second-install"
                second.mkdir()
                local["workbuddy_install"] = str(second)
                adapter.invoke({**peer, "conversation_id": "another-chat"}, "status")
            self.assertEqual(native.call_count, 2)
            record = registry.software_paths(root, "workbuddy")
            self.assertEqual(set(record), {"install_dir"})
            self.assertEqual(record["install_dir"]["path"], str(install.resolve()))

    def test_metadata_error_does_not_turn_accepted_message_into_failure(self):
        local = {"device_id": "fictional-pc", "workbuddy_install": str(Path(__file__).resolve().parents[1])}
        peer = {"software": "workbuddy", "device_id": "fictional-pc", "conversation_id": "chat"}
        adapter = hosts.get_adapter(local, "workbuddy", {})
        with mock.patch("workbuddy.invoke", return_value={"state": "accepted"}) as native, \
             mock.patch.object(registry, "record_software_path", side_effect=OSError("fictional metadata failure")):
            self.assertEqual(adapter.invoke(peer, "send", "body", "one", "origin"), {"state": "accepted"})
        native.assert_called_once()


class RegistryAdapterTests(unittest.TestCase):
    class FictionalAdapter:
        def __init__(self, local, software, peers=None, root=None):
            self.arguments = local, software, peers, root

        def capabilities(self):
            return {"software": "fictional-host"}

        def current_chat(self, environ=None):
            return "fictional-current"

        async def find_chats(self, query=""):
            return {"chats": [], "complete": True}

        def verify_target(self, chat_id):
            return {"exists": True}

        async def deliver(self, *args, **kwargs):
            return {"state": "not_sent"}

    def setUp(self):
        with registry._LOCK:
            adapters, software = dict(registry._ADAPTERS), set(registry.NATIVE_SOFTWARE)

        def restore():
            with registry._LOCK:
                registry._ADAPTERS.clear()
                registry._ADAPTERS.update(adapters)
                registry.NATIVE_SOFTWARE.clear()
                registry.NATIVE_SOFTWARE.update(software)
        self.addCleanup(restore)

    def test_trusted_factory_and_software_set_are_shared_without_replacing_builtins(self):
        registry.register_adapter("fictional-host", self.FictionalAdapter, ["FICTIONAL_CHAT_ID"])
        self.assertIs(hosts.NATIVE_SOFTWARE, registry.NATIVE_SOFTWARE)
        self.assertIn("fictional-host", hosts.NATIVE_SOFTWARE)
        local, peers, root = {"device_id": "fictional-pc"}, {}, Path("fictional-root")
        adapter = hosts.get_adapter(local, "fictional-host", peers=peers, root=root)
        self.assertEqual(adapter.arguments, (local, "fictional-host", peers, root))
        self.assertIsInstance(hosts.get_adapter(local, "codex", {}), hosts.NativeAdapter)
        with self.assertRaises(BridgeError):
            hosts.NativeAdapter(local, "fictional-host", {})

    def test_factory_result_is_checked_and_registered_sources_remain_ambiguous(self):
        class BrokenReturn(self.FictionalAdapter):
            def __new__(cls, *args, **kwargs):
                return object()
        registry.register_adapter("fictional-host", BrokenReturn, ["FICTIONAL_CHAT_ID"])
        local = {"device_id": "fictional-pc", "a2a": {"native_chat_protocol": 2}}
        with self.assertRaises(BridgeError):
            hosts.get_adapter(local, "fictional-host", {})
        adapter = hosts.get_adapter(local, "codex", {})
        with mock.patch.object(adapter, "_worker_sync") as native:
            with self.assertRaises(BridgeError):
                adapter.current_chat({"CODEX_THREAD_ID": "codex-chat", "FICTIONAL_CHAT_ID": "other-chat"})
        native.assert_not_called()


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path("candidate")
        self.local = {"device_id": "pc", "python": "native-python"}
        self.peer = {"alias": "Codex", "software": "codex", "device_id": "pc", "conversation_id": "chat"}
        self.peers = {"codex": self.peer}

    def process(self, output, code=0):
        process = mock.Mock(returncode=code)
        process.communicate = mock.AsyncMock(return_value=(output, b"secret native stderr"))
        process.wait = mock.AsyncMock()
        return process

    async def test_windows_uses_native_interpreter_and_receipt_preserves_route(self):
        process = self.process(b'{"state":"accepted","route":"start","turn_id":"turn"}')
        with mock.patch.object(asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=process)) as launch:
            result = await hosts.deliver_local(self.root, self.local, self.peers,
                hosts.ChatRef("pc", "codex", "chat"), "result", "notice-1", wait_idle=10)
        self.assertEqual(launch.call_args.args[:5], ("native-python", "-X", "utf8", "-B",
                                                   str(self.root / "scripts/send.py")))
        payload = json.loads(process.communicate.call_args.args[0])
        self.assertEqual(payload, {"mode": "native-deliver", "to": "Codex", "text": "result",
                                  "message_id": "notice-1", "source": "A2A结果", "wait_idle": 10,
                                  "target_ref": hosts.ChatRef.from_peer(self.peer).to_dict()})
        self.assertEqual(result["route"], "start")
        process.communicate.assert_awaited_once()

    async def test_different_device_or_software_with_same_chat_cannot_receive_notice(self):
        for origin in (hosts.ChatRef("other", "codex", "chat"),
                       hosts.ChatRef("pc", "minis", "chat"), {"device_id": "pc"}):
            with self.subTest(origin=origin), mock.patch.object(asyncio, "create_subprocess_exec") as launch:
                with self.assertRaises(BridgeError):
                    await hosts.deliver_local(self.root, self.local, self.peers, origin, "result", "id")
                launch.assert_not_called()

    async def test_bad_payload_rejected_before_native_process(self):
        for text, message_id in (("", "id"), ("x" * 70000, "id"), ("text", "id/path")):
            with self.subTest(text=len(text), message_id=message_id), \
                 mock.patch.object(asyncio, "create_subprocess_exec") as launch:
                with self.assertRaises(BridgeError):
                    await hosts.deliver_local(self.root, self.local, self.peers,
                        self.peer, text, message_id)
                launch.assert_not_called()

    async def test_uncertain_or_invalid_receipt_never_resends_or_leaks_output(self):
        for output, code, expected in ((b'{"state":"uncertain","error":"secret"}', 2, "uncertain"),
                                       (b'{"state":"not_sent","error":"secret"}', 2, "not_sent"),
                                       (b"secret", 0, "uncertain"), (b"[]", 0, "uncertain"),
                                       (b'{"state":"completed"}', 0, "uncertain")):
            with self.subTest(output=output):
                process = self.process(output, code)
                with mock.patch.object(asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=process)) as launch:
                    with self.assertRaises(BridgeError) as caught:
                        await hosts.deliver_local(self.root, self.local, self.peers,
                            self.peer, "result", "notice")
                self.assertEqual(caught.exception.state, expected)
                self.assertNotIn("secret", str(caught.exception))
                launch.assert_awaited_once()
                process.communicate.assert_awaited_once()

    async def test_timeout_is_uncertain_and_kills_only_started_helper(self):
        process = self.process(b"")
        process.communicate.side_effect = TimeoutError()
        with mock.patch.object(asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=process)) as launch:
            with self.assertRaises(BridgeError) as caught:
                await hosts.deliver_local(self.root, self.local, self.peers, self.peer, "result", "id")
        self.assertEqual(caught.exception.state, "uncertain")
        process.kill.assert_called_once()
        process.wait.assert_awaited_once()
        launch.assert_awaited_once()

    async def test_minis_uses_existing_native_without_sdk_in_system_python(self):
        local = {"device_id": "phone", "platform": "minis"}
        peer = {"alias": "Minis", "device_id": "phone", "software": "minis", "conversation_id": "session"}
        receipt = {"state": "accepted", "route": "follow-up", "scheduled_task_id": "schedule"}
        with mock.patch("minis.invoke", return_value=receipt) as native, \
             mock.patch.object(asyncio, "create_subprocess_exec") as launch:
            result = await hosts.deliver_local(self.root, local, {"minis": peer}, peer, "result", "notice")
        self.assertEqual(result, receipt)
        native.assert_called_once_with(local, peer, "send", "result", "notice", "A2A结果", 300, root=self.root)
        launch.assert_not_called()

    async def test_status_uses_read_only_worker_request(self):
        process = self.process(b'{"state":"idle"}')
        adapter = hosts.get_adapter(self.local, "codex", self.peers, self.root)
        with mock.patch.object(asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=process)):
            self.assertEqual(await adapter.status("chat"), {"state": "idle"})
        payload = json.loads(process.communicate.call_args.args[0])
        self.assertEqual(payload["mode"], "native-status")
        self.assertEqual(payload["target_ref"], hosts.ChatRef.from_peer(self.peer).to_dict())


class NativeV2IdentityTests(unittest.TestCase):
    def setUp(self):
        self.local = {"device_id": "fictional-pc", "python": "native-python",
                      "a2a": {"native_chat_protocol": 2}}
        self.adapter = hosts.get_adapter(self.local, "codex", {}, Path("fictional-candidate"))

    def test_source_uses_this_host_context_and_native_read_without_registration(self):
        status = SimpleNamespace(stdout='{"state":"idle"}', returncode=0)
        with mock.patch.object(hosts.subprocess, "run", return_value=status) as worker, \
             mock.patch.object(self.adapter, "_registered_peer", side_effect=AssertionError("registration")):
            self.assertEqual(self.adapter.current_chat({"CODEX_THREAD_ID": "fictional-new-chat"}),
                             "fictional-new-chat")
        request = json.loads(worker.call_args.kwargs["input"])
        self.assertEqual(request["mode"], "native-status")
        self.assertEqual(request["target_ref"], {"device_id": "fictional-pc", "software": "codex",
                                                   "conversation_id": "fictional-new-chat"})
        self.assertNotIn("environ", request)
        self.assertTrue(request["to"].startswith("chat://"))

    def test_missing_or_conflicting_host_context_is_rejected_before_any_read(self):
        for environ in ({}, {"MINIS_CHAT_SESSION_ID": "phone"},
                        {"CODEX_THREAD_ID": "one", "CODEBUDDY_SESSION_ID": "two"},
                        {"CODEX_THREAD_ID": "bad\nidentity"}):
            with self.subTest(environ=environ), mock.patch.object(self.adapter, "_worker_sync") as probe:
                with self.assertRaises((BridgeError, ValueError)):
                    self.adapter.current_chat(environ)
                probe.assert_not_called()

    def test_codex_side_chat_fallback_reads_exact_source_without_taking_a_chat_writer(self):
        side = "fictional-side"
        adapter = hosts.get_adapter({**self.local, "codex_cli": "fictional-codex"}, "codex", {})
        process = codex_process({"id": 1, "result": {}}, {"id": 2, "result": {"thread": {
            "id": side, "attachedToThreadId": "fictional-parent", "turns": [], "preview": "private",
        }}})
        with mock.patch.object(adapter, "_worker_sync", side_effect=BridgeError("legacy pipe unavailable")), \
             mock.patch.object(adapter, "_remember_path"), \
             mock.patch.object(asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=process)) as launch:
            self.assertEqual(adapter.current_chat({"CODEX_THREAD_ID": side}), side)
            with self.assertRaisesRegex(BridgeError, "legacy pipe"):
                adapter.verify_target(side)
        launch.assert_awaited_once()
        requests = [json.loads(call.args[0]) for call in process.stdin.write.call_args_list]
        self.assertEqual([request["method"] for request in requests], ["initialize", "initialized", "thread/read"])
        self.assertEqual(requests[-1]["params"], {"threadId": side, "includeTurns": False})
        process.stdin.close.assert_called_once()
        process.wait.assert_awaited_once()

    def test_codex_source_refuses_missing_or_different_thread_and_unrequested_history(self):
        adapter = hosts.get_adapter({**self.local, "codex_cli": "fictional-codex"}, "codex", {})
        for result in ({"error": {"code": -32600}},
                       {"result": {"thread": {"id": "fictional-parent", "turns": []}}},
                       {"result": {"thread": {"id": "fictional-side", "turns": ["private"]}}}):
            process = codex_process({"id": 1, "result": {}}, {"id": 2, **result})
            with self.subTest(result=result), \
                 mock.patch.object(adapter, "_worker_sync", side_effect=BridgeError("legacy pipe unavailable")), \
                 mock.patch.object(adapter, "_remember_path") as remember, \
                 mock.patch.object(asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=process)):
                with self.assertRaisesRegex(BridgeError, "未获只读核验"):
                    adapter.current_chat({"CODEX_THREAD_ID": "fictional-side"})
                remember.assert_not_called()
                process.stdin.close.assert_called_once()

    def test_syntactic_address_does_not_prove_native_target_exists(self):
        response = SimpleNamespace(stdout='{"state":"not_sent"}', returncode=1)
        with mock.patch.object(hosts.subprocess, "run", return_value=response) as worker:
            with self.assertRaises(BridgeError):
                self.adapter._registered_peer("fictional-well-formed-missing")
        worker.assert_called_once()

    def test_verify_target_returns_only_exact_ref_exists_and_optional_title(self):
        with mock.patch.object(self.adapter, "_worker_sync", return_value={
                "state": "idle", "title": "Calculus", "preview": "private body"}):
            result = self.adapter.verify_target("fictional-chat")
        self.assertEqual(result, {"device_id": "fictional-pc", "software": "codex",
                                  "conversation_id": "fictional-chat", "exists": True, "title": "Calculus"})

    def test_minis_source_resolves_native_parent_and_needs_no_book(self):
        local = {"device_id": "fictional-phone", "platform": "minis",
                 "network": {"native_chat_protocol": 2}}
        adapter = hosts.get_adapter(local, "minis", {})
        with mock.patch("minis.resolve_conversation", return_value="fictional-root") as resolve, \
             mock.patch.object(adapter, "_registered_peer", side_effect=AssertionError("registration")):
            self.assertEqual(adapter.current_chat({"MINIS_CHAT_SESSION_ID": "fictional-child"}),
                             "fictional-root")
        resolve.assert_called_once_with({"MINIS_CHAT_SESSION_ID": "fictional-child"}, root=adapter.root)

    def test_workbuddy_native_address_uses_only_device_software_and_original(self):
        old_route = {"native_device_id": "fictional-old-native", "account_id": "fictional-old-account"}
        local = {**self.local, "workbuddy": old_route}
        book = {"old": {"device_id": "fictional-pc", "software": "workbuddy", **old_route}}
        adapter = hosts.get_adapter(local, "workbuddy", book)
        target = adapter._addressed_peer("brand-new")
        self.assertEqual(hosts.ChatRef.from_peer(target).to_dict(), {
            "device_id": "fictional-pc", "software": "workbuddy", "conversation_id": "brand-new",
        })
        self.assertTrue(set(old_route).isdisjoint(target))

    def test_v2_workbuddy_send_still_requires_once_permission_before_loading_broker(self):
        with mock.patch.object(workbuddy.importlib, "import_module") as load:
            with self.assertRaisesRegex(BridgeError, "一次性许可"):
                workbuddy.invoke(self.local, {}, "send", "fictional message", "fictional-id")
        load.assert_not_called()

    def test_old_per_chat_disabled_flag_does_not_gate_v2_native_target(self):
        peer = {"device_id": "fictional-pc", "software": "codex", "conversation_id": "chat", "enabled": False}
        with mock.patch("send.codex_invoke", return_value={"state": "idle"}) as native:
            self.assertEqual(self.adapter.invoke(peer, "status"), {"state": "idle"})
        native.assert_called_once()

    def test_codex_metadata_schema_is_checked_using_temporary_public_types(self):
        def generate(argv, **kwargs):
            schema = Path(argv[-1]) / "v2/ThreadListParams.ts"
            schema.parent.mkdir()
            schema.write_text("export type ThreadListParams = {useStateDbOnly?: boolean};", encoding="utf8")
            return SimpleNamespace(returncode=0)
        with mock.patch.object(hosts.subprocess, "run", side_effect=generate) as worker:
            self.assertTrue(self.adapter._codex_metadata_supported("fictional-codex"))
        self.assertEqual(worker.call_args.args[0][:4], ["fictional-codex", "app-server", "generate-ts", "--out"])
        with mock.patch.object(hosts.subprocess, "run", return_value=SimpleNamespace(returncode=1)):
            self.assertFalse(self.adapter._codex_metadata_supported("fictional-codex"))

    def test_minis_network_authorization_is_not_a_desktop_local_ticket(self):
        local = {"device_id": "fictional-phone", "platform": "minis",
                 "network": {"native_chat_protocol": 2}}
        adapter = hosts.get_adapter(local, "minis", {})
        peer = {"device_id": "fictional-phone", "software": "minis", "conversation_id": "root"}
        with mock.patch("minis.invoke", return_value={"state": "accepted"}) as native, \
             mock.patch("delivery_ticket.consume_local") as consume:
            self.assertEqual(adapter.invoke(peer, "send", "body", "id"), {"state": "accepted"})
        native.assert_called_once()
        consume.assert_not_called()


class CodexBackgroundDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.chat, self.message_id, self.turn = (str(uuid.uuid4()) for _ in range(3))
        self.body = json.dumps({"message": "probe", "source": "minis",
                                "source_conversation": "chat://phone/minis/test"})
        self.permit = {"ticket": "fixture", "task_id": self.message_id, "action": "task", "allow_busy": True}
        self.server = SimpleNamespace(ready=mock.AsyncMock(), request=mock.AsyncMock(), desktop_context=None)
        self.adapter = hosts.get_adapter({"device_id": "pc", "a2a": {"native_chat_protocol": 2}},
                                         "codex", {}, codex_server=self.server)
        for patcher in (mock.patch.object(self.adapter, "_codex_executable", return_value="fixture-codex"),
                        mock.patch("send._codex_app_tools", return_value=None)):
            self.addCleanup(patcher.stop)
            patcher.start()
        claim = mock.patch("delivery_ticket.consume_local", return_value=self.permit)
        self.addCleanup(claim.stop)
        self.claim = claim.start()

    def thread(self, status):
        return {"thread": {"id": self.chat, "status": {"type": status}, "ephemeral": False}}

    def requested(self):
        return [call.args[0] for call in self.server.request.await_args_list]

    async def test_resumes_exact_unloaded_original_with_three_fields(self):
        self.server.request.side_effect = [self.thread("notLoaded"), self.thread("idle"),
                                           {"turn": {"id": self.turn}}, {}]
        result = await self.adapter.deliver(self.chat, self.body, self.message_id, wait_idle=0, permit=self.permit)
        self.assertEqual(result["receipt"]["native_id"], self.turn)
        self.assertEqual(self.requested(), ["thread/read", "thread/resume", "turn/start", "thread/unsubscribe"])
        resume = self.server.request.await_args_list[1].args[1]
        self.assertEqual(resume, {"threadId": self.chat, "excludeTurns": True})
        first = self.server.request.await_args_list[2].args[1]
        self.assertEqual(first["threadId"], self.chat)
        self.assertEqual(first["input"], [])
        self.assertEqual(json.loads(first["toolOutput"]["output"]), json.loads(self.body))
        self.claim.assert_called_once()

    async def test_active_inserts_without_resuming_or_waiting(self):
        self.server.request.side_effect = [self.thread("active"), {"turn": {"id": self.turn}}, {}]
        result = await self.adapter.deliver(self.chat, self.body, self.message_id, wait_idle=0, permit=self.permit)
        self.assertEqual(self.requested(), ["thread/read", "turn/start", "thread/unsubscribe"])
        self.assertEqual(result["receipt"]["state"], "accepted")

    async def test_existing_desktop_entry_does_not_start_another_writer(self):
        receipt = {"state": "accepted", "stage": "native_host"}
        with mock.patch("send._codex_app_tools", return_value={"receipt": receipt}):
            result = await self.adapter.deliver(self.chat, self.body, self.message_id, wait_idle=0, permit=self.permit)
        self.assertEqual(result["receipt"], receipt)
        self.server.ready.assert_not_awaited()
        self.claim.assert_not_called()

    async def test_detached_background_reuses_registered_desktop_for_busy_delivery(self):
        from codex_ipc import CodexDesktopContext

        context = CodexDesktopContext(str(uuid.uuid4()), r"\\.\pipe\codex-app-tools-fixture")
        self.server.desktop_context = context
        receipt = {"state": "accepted", "stage": "native_host"}
        with mock.patch("send._codex_app_tools", side_effect=[None, {"receipt": receipt}]) as deliver:
            result = await self.adapter.deliver(self.chat, self.body, self.message_id, wait_idle=0, permit=self.permit)
        self.assertEqual(result["receipt"], receipt)
        self.assertEqual(deliver.call_args.kwargs, {"desktop_context": context})
        self.assertEqual(deliver.call_args.args[1]["conversation_id"], self.chat)
        self.server.ready.assert_not_awaited()

    async def test_explicit_wait_checks_idle_before_submitting(self):
        self.server.request.side_effect = [self.thread("active"), self.thread("idle"),
                                           {"turn": {"id": self.turn}}, {}]
        permit = {**self.permit, "allow_busy": False}
        with mock.patch("host_adapters.asyncio.sleep", new=mock.AsyncMock()):
            await self.adapter.deliver(self.chat, self.body, self.message_id, wait_idle=3, permit=permit)
        self.assertEqual(self.requested(), ["thread/read", "thread/read", "turn/start", "thread/unsubscribe"])

    async def test_writer_refusal_does_not_submit_or_consume(self):
        self.server.request.side_effect = [self.thread("notLoaded"), RuntimeError("writer busy")]
        with self.assertRaises(BridgeError) as caught:
            await self.adapter.deliver(self.chat, self.body, self.message_id, wait_idle=0, permit=self.permit)
        self.assertEqual(caught.exception.state, "not_sent")
        self.assertEqual(self.requested(), ["thread/read", "thread/resume"])
        self.claim.assert_not_called()

    async def test_create_returns_host_address_even_if_first_delivery_uncertain(self):
        allocated = str(uuid.uuid4())
        self.server.request.side_effect = [self.thread("idle"), TimeoutError(), {}]
        permit = {**self.permit, "operation": "create_chat"}
        result = await self.adapter.create_chat(allocated, self.body, self.message_id, wait_idle=0, permit=permit)
        self.assertEqual(self.requested(), ["thread/start", "turn/start", "thread/unsubscribe"])
        self.assertEqual(self.server.request.await_args_list[1].args[1]["threadId"], self.chat)
        self.assertEqual(result["receipt"], {"state": "uncertain", "stage": "relay",
                                             "created_conversation_id": self.chat})
        self.claim.assert_called_once()


class NativeV2DirectoryTests(unittest.IsolatedAsyncioTestCase):
    def local(self, **fields):
        return {"device_id": "fictional-pc", "a2a": {"native_chat_protocol": 2}, **fields}

    async def test_minis_directory_and_workbuddy_directory_share_metadata_contract(self):
        expected = {"chats": [], "complete": False, "reason": "native limit"}
        local = {"device_id": "fictional-phone", "platform": "minis",
                 "network": {"native_chat_protocol": 2}}
        adapter = hosts.get_adapter(local, "minis", {})
        with mock.patch("minis.find_chats", return_value=expected) as native:
            self.assertEqual(await adapter.find_chats("Algebra"), expected)
        native.assert_called_once_with(local, "Algebra", root=adapter.root)
        local = self.local()
        with mock.patch("workbuddy.find_chats", return_value=expected) as native:
            self.assertEqual(await hosts.get_adapter(local, "workbuddy", {}).find_chats("Algebra"), expected)
        native.assert_called_once_with(local, "Algebra")

    async def test_delivery_uses_incoming_target_and_never_receiver_startup_context(self):
        local = self.local(python="native-python")
        adapter = hosts.get_adapter(local, "codex", {}, Path("fictional-candidate"))
        process = mock.Mock(returncode=0)
        process.communicate = mock.AsyncMock(return_value=(b'{"state":"accepted"}', b"private"))
        with mock.patch.dict(hosts.os.environ, {"CODEX_THREAD_ID": "wrong-startup-chat"}, clear=True), \
             mock.patch.object(adapter, "_worker_sync", return_value={"state": "idle"}) as verify, \
             mock.patch.object(adapter, "current_chat", side_effect=AssertionError("receiver context")), \
             mock.patch.object(asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=process)):
            self.assertEqual(await adapter.deliver("incoming-target", "body", "fictional-id"),
                             {"state": "accepted"})
        self.assertEqual(verify.call_args.args[0]["conversation_id"], "incoming-target")
        payload = json.loads(process.communicate.call_args.args[0])
        self.assertEqual(payload["target_ref"]["conversation_id"], "incoming-target")
        self.assertNotIn("wrong-startup-chat", json.dumps(payload))

    async def test_codex_directory_uses_only_indexed_native_list_pages_and_strips_preview(self):
        process = codex_process(
            {"id": 1, "result": {}},
            {"id": 2, "result": {"data": [
                {"id": "one", "name": "Calculus", "preview": "private body", "turns": ["private"]},
                {"id": "child", "parentThreadId": "one", "name": "Calculus child"},
            ], "nextCursor": "next"}},
            {"id": 3, "result": {"data": [
                {"id": "two", "name": "Calculus II", "section": {"name": "Courses"}, "preview": "secret"},
                {"id": "untitled", "preview": "Calculus private first message"},
            ], "nextCursor": None}},
            {"id": 4, "result": {"data": [{"id": "old", "name": "Old Algebra"}], "nextCursor": None}},
        )
        local = self.local(codex_cli="fictional-codex")
        adapter = hosts.get_adapter(local, "codex", {})
        with mock.patch.object(adapter, "_codex_metadata_supported", return_value=True), \
             mock.patch.object(asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=process)) as launch:
            result = await adapter.find_chats("Calculus")
        self.assertEqual(launch.call_args.args[:2], (str(Path("fictional-codex").resolve()), "app-server"))
        self.assertEqual(result["chats"], [
            {"device_id": "fictional-pc", "software": "codex", "conversation_id": "one", "title": "Calculus"},
            {"device_id": "fictional-pc", "software": "codex", "conversation_id": "two", "title": "Calculus II", "group": "Courses"},
        ])
        self.assertFalse(result["complete"])
        requests = [json.loads(call.args[0]) for call in process.stdin.write.call_args_list]
        self.assertEqual([request["method"] for request in requests],
                         ["initialize", "initialized", "thread/list", "thread/list", "thread/list"])
        self.assertTrue(all(request["params"]["useStateDbOnly"] for request in requests[2:]))
        self.assertEqual(requests[3]["params"]["cursor"], "next")
        self.assertTrue(requests[4]["params"]["archived"])
        process.stdin.close.assert_called_once()

    async def test_codex_repeated_cursor_fails_closed_and_releases_reader(self):
        process = codex_process({"id": 1, "result": {}},
            {"id": 2, "result": {"data": [], "nextCursor": "repeat"}},
            {"id": 3, "result": {"data": [], "nextCursor": "repeat"}})
        adapter = hosts.get_adapter(self.local(codex_cli="fictional-codex"), "codex", {})
        with mock.patch.object(adapter, "_codex_metadata_supported", return_value=True), \
             mock.patch.object(asyncio, "create_subprocess_exec", new=mock.AsyncMock(return_value=process)):
            with self.assertRaises(BridgeError):
                await adapter.find_chats()
        process.stdin.close.assert_called_once()
        process.wait.assert_awaited_once()

    async def test_codex_missing_reader_path_is_explicitly_incomplete(self):
        adapter = hosts.get_adapter(self.local(), "codex", {})
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": ""}), \
             mock.patch.object(hosts.shutil, "which", return_value=None), \
             mock.patch.object(asyncio, "create_subprocess_exec") as launch:
            result = await adapter.find_chats()
        self.assertEqual(result["chats"], [])
        self.assertFalse(result["complete"])
        self.assertIn("codex_cli", result["reason"])
        launch.assert_not_called()

    async def test_codex_cli_without_only_index_schema_never_starts_reader(self):
        adapter = hosts.get_adapter(self.local(codex_cli="fictional-old-codex"), "codex", {})
        with mock.patch.object(adapter, "_codex_metadata_supported", return_value=False), \
             mock.patch.object(asyncio, "create_subprocess_exec") as launch:
            result = await adapter.find_chats()
        self.assertFalse(result["complete"])
        self.assertIn("仅索引", result["reason"])
        launch.assert_not_called()

    async def test_create_does_not_mislabel_scheduler_id_as_chat_id(self):
        for software in hosts.BUILTIN_SOFTWARE:
            adapter = hosts.get_adapter(self.local(), software, {})
            self.assertEqual(adapter.capabilities()["create_chat_supported"], software == "workbuddy")
            with self.assertRaises(BridgeError):
                await adapter.create_chat("New chat")


class WorkBuddyDirectoryTests(unittest.TestCase):
    def test_live_account_and_device_replace_stale_route_without_changing_permission(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "resources/app.asar.unpacked/resources/extensions/edge-sync/server/index.cjs"
            library = root / "resources/app.asar.unpacked/resources/plugins/workbuddy-builtin/skills/library"
            sdk.parent.mkdir(parents=True)
            sdk.write_text("fictional sdk", encoding="utf8")
            (library / "workbuddy_ipc").mkdir(parents=True)
            (library / "workbuddy_ipc/__init__.py").write_text("", encoding="utf8")
            config = root / "fictional-config"
            config.mkdir()
            old_route = {"account_id": "fictional-old-user", "native_device_id": "fictional-old-device"}
            local = {"device_id": "fictional-pc", "a2a": {"native_chat_protocol": 2},
                     "workbuddy_install": str(root), "workbuddy_config": str(config), "node": "fictional-node",
                     "workbuddy": old_route}
            peer = {"device_id": "fictional-pc", "software": "workbuddy", "conversation_id": "fictional-chat",
                    **old_route}
            ipc = mock.MagicMock()
            pipe = ipc.connect.return_value.__enter__.return_value.get_pipe.return_value
            process = SimpleNamespace(returncode=0, stdout='{"event":"result","result":{"state":"accepted"}}')
            for account, device in (("new-login", "new-device"), ("next-login", "next-device")):
                with self.subTest(account=account):
                    (config / "device-id").write_text(device, encoding="utf8")
                    data = [
                        {"accounts": [{"uid": account}]},
                        {"devices": [
                            {"deviceId": old_route["native_device_id"], "onlineFlag": True, "remoteViewFlag": 1},
                            {"deviceId": device, "onlineFlag": True, "remoteViewFlag": 1},
                        ]},
                        {"fictional": "credentials-never-output"},
                    ]
                    pipe.reset_mock()
                    pipe.invoke.side_effect = [{"status": 200, "body_b64": base64.b64encode(
                        json.dumps({"code": 0, "data": value}).encode()).decode()} for value in data]
                    permit = {"ticket": "fictional-once-" + account}
                    with mock.patch.object(workbuddy.importlib, "import_module", return_value=ipc), \
                         mock.patch.object(workbuddy.subprocess, "run", return_value=process) as native, \
                         mock.patch.dict(workbuddy.os.environ, {}), mock.patch.object(workbuddy.sys, "path", list(sys.path)):
                        workbuddy.invoke(local, peer, "send", "body", "message", permit=permit)
                    native.assert_called_once()
                    credential_request = json.loads(base64.b64decode(pipe.invoke.call_args.args[1]["body_b64"]))
                    self.assertEqual(credential_request["userId"], account)
                    self.assertEqual(credential_request["scopes"], ["executor:" + device])
                    request = json.loads(native.call_args.kwargs["input"])
                    self.assertEqual((request["userId"], request["deviceId"]), (account, device))
                    self.assertTrue(request["confirmDelivery"])
                    self.assertTrue(request["managed"])
                    self.assertEqual(request["target"], hosts.ChatRef.from_peer(peer).to_dict())
                    self.assertEqual(request["permit"], permit)

    def test_python_projection_keeps_only_native_metadata(self):
        local = {"device_id": "fictional-pc"}
        with mock.patch.object(workbuddy, "invoke", return_value={"chats": [
                {"id": "chat", "title": "Algebra", "preview": "private body", "requests": ["private"]}],
                "complete": True}):
            self.assertEqual(workbuddy.find_chats(local, "algebra"), {"chats": [
                {"device_id": "fictional-pc", "software": "workbuddy", "conversation_id": "chat", "title": "Algebra"}],
                "complete": True})

    def test_expired_login_reports_status_instead_of_failing_on_body(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sdk = root / "resources/app.asar.unpacked/resources/extensions/edge-sync/server/index.cjs"
            library = root / "resources/app.asar.unpacked/resources/plugins/workbuddy-builtin/skills/library"
            sdk.parent.mkdir(parents=True)
            sdk.write_text("fictional sdk", encoding="utf8")
            (library / "workbuddy_ipc").mkdir(parents=True)
            (library / "workbuddy_ipc/__init__.py").write_text("", encoding="utf8")
            config = root / "fictional-config"
            config.mkdir()
            (config / "device-id").write_text("fictional-device", encoding="utf8")
            local = {"device_id": "fictional-pc", "a2a": {"native_chat_protocol": 2},
                     "workbuddy_install": str(root), "workbuddy_config": str(config), "node": "fictional-node"}
            ipc = mock.MagicMock()
            pipe = ipc.connect.return_value.__enter__.return_value.get_pipe.return_value
            for status, body, expected in ((401, "", "HTTP 401"),
                                           (200, base64.b64encode(b"<html>proxy</html>").decode(), "无法解析")):
                with self.subTest(status=status):
                    pipe.invoke.return_value = {"status": status, "body_b64": body}
                    with mock.patch.object(workbuddy.importlib, "import_module", return_value=ipc), \
                         mock.patch.dict(workbuddy.os.environ, {}), mock.patch.object(workbuddy.sys, "path", list(sys.path)):
                        with self.assertRaises(workbuddy.BridgeError) as caught:
                            workbuddy.invoke(local, {}, "find_chats", query="")
                    self.assertIn(expected, str(caught.exception))

    def test_versioned_install_is_resolved_to_the_newest_complete_version(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, complete in (("5.9.0", True), ("5.12.3", True), ("5.13.0", False)):
                (root / "versions" / name / ("resources" if complete else "stale")).mkdir(parents=True)
            self.assertEqual(workbuddy.install_root({"workbuddy_install": str(root)}),
                             root / "versions" / "5.12.3")
            flat = root / "flat"
            (flat / "resources").mkdir(parents=True)
            self.assertEqual(workbuddy.install_root({"workbuddy_install": str(flat)}), flat)
            missing = root / "missing"
            self.assertEqual(workbuddy.install_root({"workbuddy_install": str(missing)}), missing)

    def test_late_abnormal_exit_keeps_published_native_result(self):
        local = {"node": "fictional-node"}
        published = SimpleNamespace(returncode=1,
                                    stdout='{"event":"result","result":{"chats":[],"complete":true}}')
        with mock.patch.object(workbuddy.subprocess, "run", return_value=published):
            self.assertEqual(workbuddy._run_native(local, {"waitIdle": 0}), {"chats": [], "complete": True})
        with mock.patch.object(workbuddy.subprocess, "run",
                               return_value=SimpleNamespace(returncode=1, stdout="")):
            with self.assertRaises(workbuddy.BridgeError) as caught:
                workbuddy._run_native(local, {"waitIdle": 0})
        self.assertEqual(caught.exception.state, "uncertain")

    @unittest.skipUnless(shutil.which("node"), "Node not available")
    def test_native_catalog_pages_without_history_and_reports_partial(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            record = root / "methods.jsonl"
            fake = root / "fictional-sdk.cjs"
            script = """
function init_lib() {}
const fs = require('node:fs');
const lib_exports = {handshake:async()=>({sdk:{close:async()=>{},request:async(channel, cmd)=>{
  fs.appendFileSync(RECORD, JSON.stringify(cmd)+'\\n');
  if(cmd.type!=='wb:conversations:list') throw new Error('history must never be read');
  const page=cmd.args[0].page;
  const items=page===1?Array.from({length:100},(_,i)=>({id:'chat-'+i,title:i===0?'Algebra':'Other',preview:'private'})):
    [{id:'chat-100',title:'Algebra II',preview:'private',requests:['private']}];
  return {payload:{success:true,result:{items,total:101,hasMore:page===1,partial:PARTIAL}}};
}}})};
""".replace("RECORD", json.dumps(str(record)))
            for partial in (False, True):
                with self.subTest(partial=partial):
                    if record.exists():
                        record.unlink()
                    fake.write_text(script.replace("PARTIAL", json.dumps(partial)), encoding="utf8")
                    request = {"sdkFile": str(fake), "userId": "fictional-user", "clientId": "fictional-client",
                               "credentials": {}, "deviceId": "fictional-native", "mode": "find_chats", "query": "algebra"}
                    process = subprocess.run(["node", str(Path(workbuddy.__file__).with_name("workbuddy_sync.cjs"))],
                        input=json.dumps(request), text=True, capture_output=True, encoding="utf8", timeout=10)
                    self.assertEqual(process.returncode, 0, process.stderr)
                    result = workbuddy.parse_native_output(process.stdout)
                    self.assertEqual(result, {"chats": [{"id": "chat-0", "title": "Algebra"}] +
                        ([] if partial else [{"id": "chat-100", "title": "Algebra II"}]), "complete": not partial})
                    calls = [json.loads(line) for line in record.read_text().splitlines()]
                    self.assertEqual([call["args"][0]["page"] for call in calls], [1] if partial else [1, 2])


if __name__ == "__main__":
    unittest.main()
