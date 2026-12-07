"""Phone receiver safety, deduplication and reply forwarding tests."""
import asyncio
import json
import base64
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import uuid

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import device_receiver
from device_receiver import Receiver, _instance_lock, _is_running, proxy_url, remote_reply
from workbuddy import BridgeError


class Response:
    def __init__(self, value):
        self.data = json.dumps(value).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self, count=-1):
        return self.data if count < 0 else self.data[:count]


class FakeOpener:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.requests = []

    def open(self, request, timeout=0):
        self.requests.append((request, timeout))
        result = self.responses.pop(0) if self.responses else {"state": "accepted"}
        return Response(result)


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.local = {"device_id": "phone / 一号", "network": {
            "base_url": "https://pc.ts.net", "token": "secret-token"},
            "a2a": {"max_text_bytes": 64}}
        self.peers = [{"alias": "Minis", "software": "minis", "device_id": "phone / 一号",
                       "conversation_id": "registered-sid"}]
        self.now = 2000000000
        self.opener = FakeOpener()
        self.calls = []
        self.receiver = Receiver(self.root, self.local, self.peers, self.deliver,
                                 self.opener, clock=lambda: self.now)

    def deliver(self, local, peer, text, delivery_id):
        self.calls.append((local, peer, text, delivery_id))
        return {"state": "accepted", "scheduled_task_id": "task-17"}

    def message(self, **updates):
        value = {"state": "delivery", "delivery_id": str(uuid.uuid4()), "peer": "Minis",
                 "conversation_id": "registered-sid", "text": "请处理这项任务",
                 "reply_to": "A2A-abcdef012345", "expires_at": self.now + 60}
        value.update(updates)
        return value

    def test_delivery_calls_exact_registered_minis_and_ack_contains_metadata_only(self):
        delivery = self.message()
        result = self.receiver.process(delivery)
        self.assertEqual(result, {"state": "accepted", "scheduled_task_id": "task-17"})
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1]["conversation_id"], "registered-sid")
        ack = self.opener.requests[-1][0]
        self.assertTrue(ack.full_url.endswith("/ack"))
        self.assertEqual(json.loads(ack.data), {"delivery_id": delivery["delivery_id"],
                                                "state": "accepted", "scheduled_task_id": "task-17"})
        self.assertNotIn("请处理", ack.data.decode())
        self.assertEqual(ack.get_header("Authorization"), "Bearer secret-token")

    def test_duplicate_delivery_never_invokes_minis_twice(self):
        delivery = self.message()
        self.receiver.process(delivery)
        self.receiver.process(delivery)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.opener.requests), 1)

    def test_crash_marker_is_converted_to_uncertain_without_native_retry(self):
        delivery = self.message()
        with self.receiver._db() as db:
            db.execute("INSERT INTO receipts(delivery_id,state,created,updated,acked) VALUES(?,?,?,?,0)",
                       (delivery["delivery_id"], "dispatching", self.now, self.now,))
        result = self.receiver.process(delivery)
        self.assertEqual(result["state"], "uncertain")
        self.assertEqual(self.calls, [])
        self.assertEqual(json.loads(self.opener.requests[-1][0].data)["state"], "uncertain")

    def test_wrong_conversation_expired_and_oversized_messages_are_not_sent(self):
        for delivery in (self.message(conversation_id="another-sid"),
                         self.message(expires_at=self.now - 1),
                         self.message(text="字" * 3000)):
            with self.subTest(delivery=delivery):
                self.assertEqual(self.receiver.process(delivery)["state"], "not_sent")
        self.assertEqual(self.calls, [])

    def test_native_ambiguity_is_saved_and_not_retried(self):
        delivery = self.message()
        self.receiver.deliver_callback = mock.Mock(side_effect=BridgeError("unknown", "uncertain"))
        self.receiver.process(delivery)
        self.receiver.process(delivery)
        self.assertEqual(self.receiver.deliver_callback.call_count, 1)
        self.assertEqual(json.loads(self.opener.requests[-1][0].data)["state"], "uncertain")

    def test_ack_failure_keeps_receipt_for_safe_ack_retry(self):
        delivery = self.message()
        self.opener.responses = [{"state": "rejected"}, {"state": "accepted"}]
        with self.assertRaises(BridgeError):
            self.receiver.process(delivery)
        self.assertEqual(len(self.calls), 1)
        self.receiver.process(delivery)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.opener.requests), 2)

    def test_maintenance_retries_ack_even_without_server_redelivery(self):
        delivery = self.message()
        with self.receiver._db() as db:
            db.execute("""INSERT INTO receipts(delivery_id,state,scheduled_task_id,created,updated,acked,
                reply_to,peer,conversation_id,expires_at) VALUES(?,?,?,?,?,0,?,?,?,?)""",
                       (delivery["delivery_id"], "accepted", "task-17", self.now, self.now,
                        delivery["reply_to"], delivery["peer"], delivery["conversation_id"],
                        delivery["expires_at"]))
        result = self.receiver.maintenance(force=True)
        self.assertEqual(result["acks"], 1)
        self.assertEqual(json.loads(self.opener.requests[0][0].data), {
            "delivery_id": delivery["delivery_id"], "state": "accepted", "scheduled_task_id": "task-17"})
        row = self.receiver._receipt(delivery["delivery_id"])
        self.assertEqual(row["acked"], 1)

    def test_maintenance_cleans_exact_owned_task_only_after_reply_or_expiry(self):
        delivery = self.message()
        self.receiver.process(delivery)
        calls = []
        results = iter(({"state": "pending"}, {"state": "removed"}))
        class Minis:
            @staticmethod
            def cleanup_task(task_id, message_id, conversation_id, expired=False):
                calls.append((task_id, message_id, conversation_id))
                return next(results)
        with mock.patch.dict(sys.modules, {"minis": Minis}):
            self.receiver.maintenance(force=True)
            row = self.receiver._receipt(delivery["delivery_id"])
            self.assertEqual(row["cleanup_done"], 0)
            with self.receiver._db() as db:
                db.execute("UPDATE receipts SET reply_received=1 WHERE delivery_id=?", (delivery["delivery_id"],))
            self.receiver.maintenance(force=True)
            self.receiver.maintenance(force=True)
        row = self.receiver._receipt(delivery["delivery_id"])
        self.assertEqual(row["cleanup_done"], 1)
        self.assertEqual(calls, [("task-17", delivery["delivery_id"], "registered-sid")] * 2)

    def test_expired_task_cleanup_uses_expired_flag(self):
        delivery = self.message()
        self.receiver.process(delivery)
        self.now = delivery["expires_at"] + 1
        calls = []
        class Minis:
            @staticmethod
            def cleanup_task(task_id, message_id, conversation_id, expired=False):
                calls.append(expired)
                return {"state": "removed"}
        with mock.patch.dict(sys.modules, {"minis": Minis}):
            self.receiver.maintenance(force=True)
        self.assertEqual(calls, [True])
        self.assertEqual(self.receiver._receipt(delivery["delivery_id"])["cleanup_done"], 1)

    def test_legacy_database_migrates_and_uncertain_receipt_retains_server_ttl(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = root / "runtime"
            runtime.mkdir()
            import sqlite3
            db = sqlite3.connect(runtime / "device-receipts.db")
            db.execute("CREATE TABLE receipts(delivery_id TEXT PRIMARY KEY,state TEXT NOT NULL,"
                       "scheduled_task_id TEXT,created REAL NOT NULL,updated REAL NOT NULL,"
                       "acked INTEGER NOT NULL DEFAULT 0)")
            db.execute("INSERT INTO receipts VALUES(?,?,?,?,?,1)", ("migrated", "uncertain", None,
                                                                      self.now - 90000, self.now - 90000))
            db.commit()
            db.close()
            receiver = Receiver(root, self.local, self.peers, clock=lambda: self.now)
            conn = sqlite3.connect(receiver.db_path)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(receipts)")}
            conn.close()
            self.assertTrue({"reply_to", "peer", "conversation_id", "expires_at", "cleanup_done"} <= columns)
            with receiver._db() as conn:
                conn.execute("UPDATE receipts SET expires_at=? WHERE delivery_id='migrated'", (self.now - 3600,))
            receiver._prune_receipts()
            self.assertIsNotNone(receiver._receipt("migrated"))
            future = self.now + 86401
            receiver.clock = lambda: future
            receiver._prune_receipts()
            self.assertIsNone(receiver._receipt("migrated"))

    def test_capacity_refuses_claim_without_evicting_or_invoking(self):
        delivery = self.message()
        with mock.patch("device_receiver.MAX_RECEIPTS", 0):
            with self.assertRaises(BridgeError):
                self.receiver.process(delivery)
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.receiver._receipt(delivery["delivery_id"]))

    def test_single_instance_lock_is_released_on_scope_exit(self):
        with _instance_lock(self.root):
            self.assertTrue(_is_running(self.root))
        self.assertFalse(_is_running(self.root))

    def test_health_replace_permission_error_does_not_stop_later_polls(self):
        self.receiver.instance = "health-test"
        self.opener.responses = [{"state": "empty"}, {"state": "empty"}]
        with mock.patch("device_receiver.os.replace", side_effect=PermissionError("reader race")):
            self.assertEqual(self.receiver.run_once(wait=0)["state"], "empty")
            self.assertEqual(self.receiver.run_once(wait=0)["state"], "empty")
        self.assertEqual(len(self.opener.requests), 2)

    def test_immediate_empty_polls_are_throttled(self):
        iterations = [0]
        def should_stop():
            iterations[0] += 1
            return iterations[0] > 3
        self.receiver.poll = mock.Mock(return_value={"state": "empty"})
        with mock.patch("device_receiver.time.sleep") as sleep:
            self.receiver.run(wait=0, stop=should_stop)
        self.assertEqual(sleep.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.1, 0.1, 0.1])

    def test_once_mode_refuses_to_race_a_running_service(self):
        (self.root / "local.json").write_text(json.dumps(self.local), encoding="utf-8")
        (self.root / "peers.json").write_text(json.dumps({"version": 1, "peers": {}}), encoding="utf-8")
        stderr = io.StringIO()
        with _instance_lock(self.root), mock.patch.object(device_receiver.sys, "argv", [
            "device_receiver.py", "--root", str(self.root), "--once"]), redirect_stderr(stderr):
            self.assertEqual(device_receiver.main(), 2)
            self.assertTrue(_is_running(self.root))
        self.assertIn("已经运行", stderr.getvalue())

    def test_client_quotes_device_id_and_never_accepts_arbitrary_http_server(self):
        self.receiver.poll(0)
        request, _ = self.opener.requests[0]
        self.assertIn("phone%20%2F%20%E4%B8%80%E5%8F%B7", request.full_url)
        with self.assertRaises(BridgeError):
            Receiver(self.root, {**self.local, "network": {"base_url": "http://example.com", "token": "x"}},
                     self.peers, self.deliver)


class NativeReceiverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.local = {"platform": "minis", "device_id": "test-phone", "network": {
            "base_url": "https://test-server.example", "token": "test-token", "native_chat_protocol": 2}}
        self.source = {"device_id": "test-desktop", "software": "codex", "conversation_id": "test-new-source"}
        self.target = {"device_id": "test-phone", "software": "minis", "conversation_id": "test-new-target"}
        self.now = 2000000000
        self.opener = FakeOpener()
        self.receiver = Receiver(self.root, self.local, [], opener=self.opener, clock=lambda: self.now)
        self.adapter = mock.Mock()
        self.adapter.verify_target.return_value = {**self.target, "exists": True}
        self.adapter.deliver.return_value = {"state": "accepted", "route": "follow-up", "scheduled_task_id": "test-native-job"}
        self.adapter.current_chat.side_effect = AssertionError("receiver must not identify its resident environment")
        self.adapter_patch = mock.patch("host_adapters.get_adapter", return_value=self.adapter)
        self.adapter_patch.start()
        self.addCleanup(self.adapter_patch.stop)

    def message(self, **updates):
        from chat_address import to_address
        value = {"state": "delivery", "mode": "message", "native_chat_protocol": 2,
                 "delivery_id": str(uuid.uuid4()), "peer": to_address(self.target),
                 "conversation_id": self.target["conversation_id"], "source_ref": list(self.source.values()),
                 "target_ref": list(self.target.values()), "expires_at": self.now + 300,
                 "message": {"message": "test business", "source": "codex", "source_conversation": to_address(self.source)}}
        value.update(updates)
        return value

    def allow(self, **updates):
        permission = {"allowed": True, "allow_busy": False, "source_ref": list(self.source.values()),
                      "target_ref": list(self.target.values())}
        permission.update(updates)
        self.opener.responses = [permission, {"state": "accepted"}]

    def test_unregistered_source_and_target_use_central_refs_without_resident_identity(self):
        self.allow()
        delivery = self.message()
        with mock.patch.dict("os.environ", {"MINIS_CHAT_SESSION_ID": "unrelated-resident-chat"}):
            answer = self.receiver.process(delivery)
        self.assertEqual(answer["receipt"], {"state": "queued", "stage": "minis_scheduler", "native_id": "test-native-job"})
        self.adapter.verify_target.assert_called_once_with(self.target["conversation_id"])
        self.adapter.current_chat.assert_not_called()
        self.assertEqual(self.adapter.deliver.call_args.args[0], self.target["conversation_id"])
        self.assertEqual(self.adapter.deliver.call_args.kwargs, {"source": "A2A", "wait_idle": 0})
        self.assertEqual([req.full_url.rsplit("/", 1)[-1] for req, _ in self.opener.requests], ["authorize", "ack"])
        self.receiver.process(delivery)
        self.assertEqual(self.adapter.deliver.call_count, 1)

    def test_final_authorization_identity_mismatch_never_calls_native(self):
        self.allow(target_ref=["test-phone", "minis", "different-target"])
        self.assertEqual(self.receiver.process(self.message())["state"], "not_sent")
        self.adapter.deliver.assert_not_called()

    def test_wait_uses_original_chat_before_authorization(self):
        self.allow(wait_idle=20)

        def poll_until_idle(chat_id, wait_seconds):
            self.assertEqual((chat_id, wait_seconds), (self.target["conversation_id"], 8))
            self.assertEqual(self.opener.requests, [])
            self.adapter.deliver.assert_not_called()

        self.adapter.wait_for_idle.side_effect = poll_until_idle
        answer = self.receiver.process(self.message(wait_idle=20, expires_at=self.now + 8))
        self.assertEqual(answer["receipt"]["state"], "queued")
        self.assertEqual([req.full_url.rsplit("/", 1)[-1] for req, _ in self.opener.requests], ["authorize", "ack"])
        self.adapter.wait_for_idle.assert_called_once()

    def test_missing_wait_in_final_authorization_cannot_start_native_delivery(self):
        self.allow()
        self.assertEqual(self.receiver.process(self.message(wait_idle=20))["state"], "not_sent")
        self.adapter.deliver.assert_not_called()

    def test_spoofed_source_and_wrong_target_are_not_sent(self):
        from chat_address import to_address
        for delivery in (self.message(source_ref=["test-desktop", "codex", "different-source"]),
                         self.message(target_ref=["test-other-phone", "minis", "test-new-target"]),
                         self.message(peer=to_address({**self.target, "conversation_id": "different-target"})),
                         self.message(message={"message": "test", "source": "workbuddy", "source_conversation": to_address(self.source)})):
            with self.subTest(delivery=delivery["delivery_id"]):
                self.assertEqual(self.receiver.process(delivery)["state"], "not_sent")
        self.adapter.verify_target.assert_not_called()
        self.adapter.deliver.assert_not_called()

    def test_static_source_alias_only_matches_its_exact_ref(self):
        self.receiver.peers = [{**self.source, "alias": "TestSource"}]
        delivery = self.message(message={"message": "test", "source": "codex", "source_conversation": "TestSource"})
        self.allow()
        self.assertEqual(self.receiver.process(delivery)["state"], "accepted")
        forged = self.message(source_ref=["test-desktop", "codex", "different-source"],
                              message={"message": "test", "source": "codex", "source_conversation": "TestSource"})
        self.assertEqual(self.receiver.process(forged)["state"], "not_sent")
        self.assertEqual(self.adapter.deliver.call_count, 1)

    def test_failed_target_verification_preserves_not_sent_and_cannot_invoke(self):
        self.adapter.verify_target.return_value = {**self.target, "conversation_id": "wrong", "exists": True}
        self.assertEqual(self.receiver.process(self.message())["state"], "not_sent")
        self.adapter.deliver.assert_not_called()
        self.assertTrue(all(not req.full_url.endswith("/authorize") for req, _ in self.opener.requests))

    def test_v2_poll_announces_capability_without_chat_registration(self):
        self.receiver.poll(0)
        self.assertIn("native_chat_protocol=2", self.opener.requests[0][0].full_url)
        self.assertIn("wait_delivery=1", self.opener.requests[0][0].full_url)
        self.assertIn("status_query=1", self.opener.requests[0][0].full_url)

    def test_directory_control_uses_adapter_and_strips_history_without_business_invocation(self):
        async def find(query):
            self.assertEqual(query, "test title")
            return {"chats": [{**self.target, "title": "test title", "group": "test group", "preview": "private history"}], "complete": False}
        self.adapter.find_chats.side_effect = find
        request = {"state": "control", "control_id": str(uuid.uuid4()), "operation": "find_chats",
                   "data": {"software": "minis", "query": "test title"}, "expires_at": self.now + 30}
        answer = self.receiver.process_control(request)
        self.assertEqual(answer["state"], "control_done")
        payload = json.loads(self.opener.requests[-1][0].data)
        self.assertFalse(payload["result"]["complete"])
        self.assertNotIn("preview", payload["result"]["chats"][0])
        self.assertNotIn("private history", json.dumps(payload))
        self.adapter.deliver.assert_not_called()
        self.adapter.current_chat.assert_not_called()
        self.receiver.process_control(request)
        self.assertEqual(self.adapter.find_chats.call_count, 1)

    def test_control_rejects_arbitrary_module_and_operation_before_adapter(self):
        request = {"state": "control", "control_id": str(uuid.uuid4()), "operation": "find_chats",
                   "data": {"software": "minis", "module": "untrusted"}, "expires_at": self.now + 30}
        with self.assertRaises(BridgeError):
            self.receiver.process_control(request)
        self.adapter.find_chats.assert_not_called()
        self.adapter.deliver.assert_not_called()

    def test_capability_control_distinguishes_host_creation_from_network_path(self):
        self.adapter.create_via_receiver = None
        self.adapter.capabilities.return_value = {"software": "workbuddy", "create_chat_supported": True,
                                                   "network_create_chat_supported": True}
        request = {"state": "control", "control_id": str(uuid.uuid4()), "operation": "capabilities",
                   "data": {"software": "workbuddy"}, "expires_at": self.now + 30}
        self.receiver.process_control(request)
        result = json.loads(self.opener.requests[-1][0].data)["result"]
        self.assertIs(result["host_create_chat_supported"], True)
        self.assertIs(result["create_chat_supported"], False)
        self.assertIs(result["network_create_chat_supported"], False)
        self.assertIn("网络收件路径", result["create_chat_reason"])
        self.adapter.deliver.assert_not_called()

    def test_live_dispatch_is_excluded_from_maintenance_uncertain_conversion(self):
        delivery = self.message()
        self.receiver._claim(delivery["delivery_id"], delivery)
        self.receiver._processing.add(delivery["delivery_id"])
        self.receiver.maintenance(force=True)
        self.assertEqual(self.receiver._receipt(delivery["delivery_id"])["state"], "dispatching")
        self.assertFalse(self.opener.requests)

    def test_builtin_phone_public_deliver_does_not_consume_desktop_ticket(self):
        self.adapter_patch.stop()
        self.allow()
        calls = []
        def native(local, peer, mode, *args, root=None):
            self.assertEqual(root, self.root)
            calls.append((peer["conversation_id"], mode))
            return ({"state": "idle"} if mode == "status" else {
                "state": "accepted", "route": "follow-up", "scheduled_task_id": "test-builtin-job"})
        with mock.patch("minis.invoke", side_effect=native), mock.patch("delivery_ticket.consume_local") as consume:
            answer = self.receiver.process(self.message())
        self.assertEqual(answer["receipt"], {"state": "queued", "stage": "minis_scheduler", "native_id": "test-builtin-job"})
        consume.assert_not_called()
        self.assertEqual([chat_id for chat_id, _ in calls], [self.target["conversation_id"]] * len(calls))
        self.assertEqual([mode for _, mode in calls].count("send"), 1)

    def test_other_chat_progresses_while_first_native_call_is_waiting(self):
        from chat_address import to_address
        first = self.message()
        second_target = {**self.target, "conversation_id": "test-independent-target"}
        second = self.message(peer=to_address(second_target), conversation_id=second_target["conversation_id"],
                              target_ref=list(second_target.values()))
        deliveries = iter((first, second))
        first_started, second_done = threading.Event(), threading.Event()
        self.adapter.verify_target.side_effect = lambda chat_id: {**self.target, "conversation_id": chat_id, "exists": True}
        def poll(wait):
            delivery = next(deliveries, {"state": "empty"})
            if delivery is second:
                self.assertTrue(first_started.wait(2))
            return delivery
        def request(method, path, payload=None, timeout=35):
            if path == "/authorize":
                target = self.target if payload["delivery_id"] == first["delivery_id"] else second_target
                return {"allowed": True, "source_ref": list(self.source.values()), "target_ref": list(target.values())}
            return {"state": "accepted"}
        def deliver(local, peer, text, delivery_id):
            if peer["conversation_id"] == self.target["conversation_id"]:
                first_started.set()
                self.assertTrue(second_done.wait(2))
            else:
                second_done.set()
            return {"state": "accepted", "route": "follow-up", "scheduled_task_id": "test-native-" + delivery_id}
        self.receiver.poll = poll
        self.receiver._request = request
        self.receiver.deliver_callback = deliver
        deadline = time.monotonic() + 3
        self.receiver.run(wait=0, stop=lambda: second_done.is_set() or time.monotonic() > deadline)
        self.assertTrue(first_started.is_set())
        self.assertTrue(second_done.is_set())
        self.assertEqual(self.receiver._receipt(first["delivery_id"])["state"], "accepted")
        self.assertEqual(self.receiver._receipt(second["delivery_id"])["state"], "accepted")


class RegistryReceiverTests(unittest.TestCase):
    def setUp(self):
        import host_registry as registry
        with registry._LOCK:
            adapters, software = dict(registry._ADAPTERS), set(registry.NATIVE_SOFTWARE)
        def restore():
            with registry._LOCK:
                registry._ADAPTERS.clear()
                registry._ADAPTERS.update(adapters)
                registry.NATIVE_SOFTWARE.clear()
                registry.NATIVE_SOFTWARE.update(software)
        self.addCleanup(restore)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def exercise(self, awaitable=False, lose_ack=False, body="test body"):
        import host_registry as registry
        from a2a_state import Limits, Mailbox
        from chat_address import to_address
        from device_queue import DeviceQueue
        from message_delivery import request_hash
        software = "fictional-receiver"
        target = {"device_id": "test-phone", "software": software, "conversation_id": "test-target"}
        source = {"device_id": "test-pc", "software": "codex", "conversation_id": "test-source"}
        local = {"platform": "minis", "device_id": target["device_id"], "network": {
            "base_url": "https://test-central.example", "token": "test-device-token", "native_chat_protocol": 2}}
        box, calls = Mailbox(self.root, Limits(native_chat_protocol=2)), []
        queue = DeviceQueue(box)
        queue.next(target["device_id"], native_chat_protocol=2, message_capable=True)
        task_id = str(uuid.uuid4())
        row, _ = box.claim_message(task_id, to_address(target), target["conversation_id"], "test-owner", "test-message", "test-instance",
                                   source, target, request_hash(target, body))
        queue.enqueue(target["device_id"], to_address(target), target["conversation_id"], {
            "message": body, "source": "codex", "source_conversation": to_address(source)},
            task_id, row["address"], 60)
        delivery = queue.next(target["device_id"], native_chat_protocol=2, message_capable=True)
        fixture = self
        receipt = {"state": "queued" if awaitable else "accepted", "stage": "host_queue" if awaitable else "native_host",
                   "native_id": "test-custom-native"}
        class ContractAdapter:
            def __init__(self, config, name, peers=None, root=None):
                fixture.assertEqual((config["device_id"], name), (target["device_id"], software))
            def current_chat(self, environ=None):
                raise AssertionError("receiver cannot identify its resident environment")
            async def find_chats(self, query=""):
                return {"chats": [], "complete": True}
            def verify_target(self, chat_id):
                fixture.assertEqual(chat_id, target["conversation_id"])
                return {**target, "exists": True}
            def capabilities(self):
                return {"software": software, "create_chat_supported": False}
            def deliver(self, chat_id, text, message_id, source="", wait_idle=300, permit=None):
                fixture.assertEqual((chat_id, message_id), (target["conversation_id"], task_id))
                fixture.assertEqual((source, wait_idle, permit), ("A2A", 0, None))
                fixture.assertEqual(json.loads(text)["message"], body)
                fixture.assertEqual(receiver._receipt(task_id)["state"], "dispatching")
                fixture.assertIsNotNone(box.row(task_id)["issued_at"])
                calls.append(message_id)
                return {"state": "accepted", "receipt": receipt}
        class AsyncAdapter(ContractAdapter):
            async def deliver(self, *args, **kwargs):
                await asyncio.sleep(0)
                return super().deliver(*args, **kwargs)
        factory = AsyncAdapter if awaitable else ContractAdapter
        registry.register_adapter(software, factory, ["FICTIONAL_RECEIVER_CHAT_ID"])
        self.assertFalse(hasattr(factory, "invoke"))
        from message_delivery import native_receipt_allowed
        for unsupported_stage in ("minis_scheduler", "external_service"):
            self.assertFalse(native_receipt_allowed(software, {"state": "queued", "stage": unsupported_stage}))
        from access_policy import Policy
        from managed_bridge import ManagedBridge
        central = {"device_id": source["device_id"], "a2a": {"native_chat_protocol": 2,
                   "device_tokens": {target["device_id"]: local["network"]["token"]}}}
        bridge = ManagedBridge(self.root, central, {}, Policy(self.root, central, {}), box, "test-instance")
        class QueueOpener:
            def __init__(self):
                self.requests, self.acks = [], 0
            def open(self, request, timeout=0):
                fixture.assertEqual(request.get_header("Authorization"), "Bearer test-device-token")
                fixture.assertIn("/devices/test-phone/", request.full_url)
                self.requests.append(request)
                body = json.loads(request.data)
                if request.full_url.endswith("/authorize"):
                    return Response(queue.authorize(target["device_id"], body["delivery_id"], "test-instance",
                                                    bridge.decision))
                fixture.assertTrue(request.full_url.endswith("/ack"))
                queue.ack(target["device_id"], body["delivery_id"], body["state"],
                          body.get("scheduled_task_id"), body.get("receipt"))
                self.acks += 1
                return Response({"state": "rejected" if lose_ack and self.acks == 1 else "accepted"})
        opener = QueueOpener()
        receiver = Receiver(self.root, local, [], opener=opener)
        with mock.patch.dict("os.environ", {"FICTIONAL_RECEIVER_CHAT_ID": "unrelated-resident-chat"}):
            if lose_ack:
                with self.assertRaises(BridgeError):
                    receiver.process(delivery)
            answer = receiver.process(delivery)
            receiver.process(delivery)
        self.assertEqual(answer["receipt"], receipt)
        self.assertEqual(calls, [task_id])
        self.assertEqual(box.receipt_for("test-owner", "test-message")["state"], receipt["state"])
        self.assertEqual(queue.state(task_id), "accepted")
        with box.connect() as db:
            self.assertIsNone(db.execute("SELECT text FROM device_deliveries WHERE delivery_id=?", (task_id,)).fetchone()[0])

    def test_five_interface_sync_adapter_has_no_invoke_and_gets_central_ack(self):
        self.exercise(body=("跨设备长正文\n" * 1100) + "末行")

    def test_five_interface_async_adapter_retries_only_lost_ack(self):
        self.exercise(awaitable=True, lose_ack=True)


class ReplyForwardingTests(unittest.TestCase):
    def test_reply_uses_device_endpoint_and_keeps_credentials_in_header(self):
        opener = FakeOpener([{"state": "accepted"}])
        result = remote_reply(Path("unused"), {
            "device_id": "phone", "network": {"base_url": "https://pc.ts.net", "token": "t"}},
            "A2A-abcdef012345", "完成", {"alias": "Minis", "conversation_id": "sid"}, opener)
        request = opener.requests[0][0]
        self.assertEqual(result["state"], "accepted")
        self.assertTrue(request.full_url.endswith("/devices/phone/reply"))
        self.assertEqual(request.get_header("Authorization"), "Bearer t")
        self.assertEqual(json.loads(request.data)["text"], "完成")

    def test_accepted_remote_reply_marks_receipt_for_task_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = {"device_id": "phone", "network": {
                "base_url": "https://pc.ts.net", "token": "t"}}
            receiver = Receiver(Path(tmp), local, [])
            delivery_id = str(uuid.uuid4())
            delivery = {"reply_to": "A2A-abcdef012345", "peer": "Minis",
                        "conversation_id": "sid", "expires_at": 2000000000}
            receiver._claim(delivery_id, delivery)
            receiver._save_state(delivery_id, "accepted", "task-id")
            result = remote_reply(Path(tmp), local, delivery["reply_to"], "完成",
                                  {"alias": "Minis", "conversation_id": "sid"},
                                  FakeOpener([{"state": "accepted"}]))
            self.assertEqual(result["state"], "accepted")
            self.assertEqual(receiver._receipt(delivery_id)["reply_received"], 1)

    def test_proxy_requires_explicit_opt_in_and_loopback_address(self):
        env = {"HTTPS_PROXY": "http://tag:secret@127.0.0.1:43210"}
        self.assertIsNone(proxy_url({"network": {}}, env))
        self.assertIsNone(proxy_url({"network": {"proxy_from_env": True}}, {"HTTPS_PROXY": ""}))
        self.assertEqual(proxy_url({"network": {"proxy_from_env": True}}, env), env["HTTPS_PROXY"])
        self.assertEqual(proxy_url({"network": {"proxy_url": "http://127.0.0.1:3210"}}, {}),
                         "http://127.0.0.1:3210")
        with self.assertRaises(BridgeError):
            proxy_url({"network": {"proxy_url": "http://proxy.example:3210"}}, {})
        with self.assertRaises(BridgeError):
            proxy_url({"network": {"proxy_url": "socks5://127.0.0.1:3210"}}, {})
        minis_env = {"MINIS_MCP_PROXY": "http://tag:secret@127.0.0.1:43211",
                     "HTTPS_PROXY": "", "https_proxy": "", "http_proxy": ""}
        self.assertEqual(proxy_url({"platform": "minis", "network": {"proxy_from_env": True}}, minis_env),
                         minis_env["MINIS_MCP_PROXY"])
        self.assertIsNone(proxy_url({"platform": "windows", "network": {"proxy_from_env": True}}, minis_env))

    def test_urllib_sends_proxy_credentials_only_in_local_connect_header(self):
        seen = []
        connected = threading.Event()

        class ProxyHandler(BaseHTTPRequestHandler):
            def do_CONNECT(self):
                seen.append(self.headers.get("Proxy-Authorization"))
                connected.set()
                self.send_response(200)
                self.end_headers()
                self.close_connection = True

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), ProxyHandler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        local = {"device_id": "phone", "network": {
            "base_url": "https://pc.ts.net", "token": "device-secret",
            "proxy_url": "http://tag:proxy-secret@127.0.0.1:" + str(server.server_port)}}
        with tempfile.TemporaryDirectory() as tmp:
            receiver = Receiver(Path(tmp), local, [], opener=None)
            try:
                with self.assertRaises(BridgeError):
                    receiver.poll(0)
                self.assertTrue(connected.wait(2))
                expected = "Basic " + base64.b64encode(b"tag:proxy-secret").decode("ascii")
                self.assertEqual(seen, [expected])
            finally:
                receiver.db_path.unlink(missing_ok=True)
                receiver.db_path.parent.rmdir()


if __name__ == "__main__":
    unittest.main()
