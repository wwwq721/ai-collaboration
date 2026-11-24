"""Native v2 admission, scheduling and authenticated control; no real hosts."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from a2a_state import Limits, Mailbox
from chat_address import peer_from_ref, to_address
from device_queue import DeviceQueue
from result_watcher import PendingResults
from workbuddy import BridgeError


SOURCE = {"device_id": "test-desktop", "software": "codex", "conversation_id": "test-source"}
TARGET = {"device_id": "test-phone", "software": "minis", "conversation_id": "test-target"}


def claim(box, index, target=None, source=None):
    target, source = target or TARGET, source or SOURCE
    from message_delivery import request_hash
    task_id = str(uuid.uuid4())
    box.claim_message(task_id, to_address(target), target["conversation_id"], "test-owner-" + str(index),
                      "test-message-" + str(index), "test-instance", source, target,
                      request_hash(target, "test message"))
    return task_id


def enqueue(queue, index, target=None, body="test message"):
    target = target or TARGET
    task_id = claim(queue.mailbox, index, target)
    queue.enqueue(target["device_id"], to_address(target), target["conversation_id"],
                  {"message": body, "source": SOURCE["software"], "source_conversation": to_address(SOURCE)},
                  task_id, "MSG-" + task_id, 300)
    return task_id


class NativeAdmissionTests(unittest.TestCase):
    def test_protocol_selection_is_device_wide_and_old_defaults_remain_legacy(self):
        self.assertTrue(Limits.from_local({"a2a": {"native_chat_protocol": 2}}).native_v2)
        self.assertTrue(Limits.from_local({"platform": "minis", "network": {"native_chat_protocol": 2}}).native_v2)
        for local in ({}, {"a2a": {"native_chat_protocol": True}}, {"a2a": {"native_chat_protocol": 3}}):
            self.assertFalse(Limits.from_local(local).native_v2)

    def test_forty_small_messages_and_pending_receipts_ignore_old_count_caps(self):
        with tempfile.TemporaryDirectory() as tmp:
            limits = Limits(native_chat_protocol=2, max_active_tasks=1, max_metadata=1)
            box, pending = Mailbox(tmp, limits), PendingResults(tmp, limits)
            queue = DeviceQueue(box)
            queue.next(TARGET["device_id"], native_chat_protocol=2, message_capable=True)
            for index in range(40):
                target = {**TARGET, "conversation_id": "test-target-" + str(index)}
                enqueue(queue, index, target)
                pending.prepare_message(SOURCE, peer_from_ref(target), "test-outgoing-" + str(index), "small")
            with box.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM replies WHERE state='waiting'").fetchone()[0], 40)
                self.assertEqual(db.execute("SELECT count(*) FROM device_deliveries WHERE state='queued'").fetchone()[0], 40)
            with pending.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM pending_results").fetchone()[0], 40)

    def test_legacy_sixteen_cap_and_deduplication_remain(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = Mailbox(tmp, Limits(max_active_tasks=2))
            first = claim(box, 1)
            claim(box, 2)
            with self.assertRaises(BridgeError):
                claim(box, 3)
            row = box.row(first)
            old, created = box.claim_message(first, row["agent"], row["conversation"], row["owner"], row["message_id"],
                                             row["instance"], SOURCE, TARGET, row["request_hash"])
            self.assertFalse(created)
            self.assertEqual(old["task_id"], first)

    def test_new_address_requires_receiver_v2_capability_over_poll(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = DeviceQueue(Mailbox(tmp, Limits(native_chat_protocol=2)))
            queue.next(TARGET["device_id"], native_chat_protocol=1, message_capable=True)
            with self.assertRaisesRegex(BridgeError, "升级"):
                enqueue(queue, 1)
            with queue.mailbox.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM device_deliveries").fetchone()[0], 0)

    def test_generic_ack_proofs_do_not_relax_builtins_or_unregistered_software(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = DeviceQueue(Mailbox(tmp, Limits(native_chat_protocol=2)))
            queue.next(TARGET["device_id"], native_chat_protocol=2, message_capable=True)
            invalid = (("minis", "accepted", "native_host"), ("minis", "queued", "host_queue"),
                       ("codex", "queued", "host_queue"), ("workbuddy", "queued", "minis_scheduler"),
                       ("fictional-unregistered", "accepted", "native_host"))
            for index, (software, state, stage) in enumerate(invalid):
                target = {**TARGET, "software": software, "conversation_id": "test-proof-" + str(index)}
                task_id = enqueue(queue, index, target)
                offered = queue.next(TARGET["device_id"], native_chat_protocol=2, message_capable=True)
                self.assertEqual(offered["delivery_id"], task_id)
                queue.authorize(TARGET["device_id"], task_id, "test-instance", lambda row: {"contact": True, "busy": False})
                with self.assertRaises(BridgeError):
                    queue.ack(TARGET["device_id"], task_id, "accepted", receipt={"state": state, "stage": stage})
                self.assertEqual(queue.mailbox.row(task_id)["receipt_state"], "waiting")

    def test_remote_opaque_ack_still_requires_poll_and_final_authorization(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = DeviceQueue(Mailbox(tmp, Limits(native_chat_protocol=2)))
            target = {**TARGET, "software": "fictional-only-on-device"}
            queue.next(TARGET["device_id"], native_chat_protocol=2, message_capable=True)
            task_id = enqueue(queue, 1, target)
            receipt = {"state": "accepted", "stage": "native_host"}
            with self.assertRaises(BridgeError):
                queue.ack(target["device_id"], task_id, "accepted", receipt=receipt, authenticated_remote=True)
            queue.next(target["device_id"], native_chat_protocol=2, message_capable=True)
            with self.assertRaises(BridgeError):
                queue.ack(target["device_id"], task_id, "accepted", receipt=receipt, authenticated_remote=True)
            queue.authorize(target["device_id"], task_id, "test-instance", lambda row: {"contact": True, "busy": False})
            with self.assertRaises(BridgeError):
                queue.ack("test-wrong-device", task_id, "accepted", receipt=receipt, authenticated_remote=True)
            self.assertEqual(queue.ack(target["device_id"], task_id, "accepted", receipt=receipt,
                                       authenticated_remote=True)["state"], "accepted")

    def test_same_target_order_different_target_progress_and_no_reoffer_after_authorize(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = DeviceQueue(Mailbox(tmp, Limits(native_chat_protocol=2)))
            poll = lambda **kw: queue.next(TARGET["device_id"], native_chat_protocol=2, message_capable=True, **kw)
            poll()
            first, second = enqueue(queue, 1), enqueue(queue, 2)
            other = enqueue(queue, 3, {**TARGET, "conversation_id": "test-independent"})
            self.assertEqual(poll()["delivery_id"], first)
            self.assertEqual(poll()["delivery_id"], other)
            self.assertEqual(poll()["state"], "empty")
            authorized = queue.authorize(TARGET["device_id"], first, "test-instance", lambda row: {"contact": True, "busy": False})
            self.assertEqual(authorized["target_ref"], list(TARGET.values()))
            self.assertEqual(poll(now=time.time() + 61)["state"], "delivery")  # only the unattempted other target may be reoffered
            self.assertNotEqual(poll()["state"], "delivery")
            queue.ack(TARGET["device_id"], first, "accepted", "test-native", {
                "state": "queued", "stage": "minis_scheduler", "native_id": "test-native"})
            self.assertEqual(poll()["delivery_id"], second)

    def test_reconstructed_queue_never_reoffers_attempted_or_uncertain_business(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = Mailbox(tmp, Limits(native_chat_protocol=2))
            queue = DeviceQueue(box)
            queue.next(TARGET["device_id"], native_chat_protocol=2, message_capable=True)
            task_id = enqueue(queue, 1)
            queue.next(TARGET["device_id"], native_chat_protocol=2, message_capable=True)
            queue.authorize(TARGET["device_id"], task_id, "test-instance", lambda row: {"contact": True, "busy": False})
            self.assertEqual(DeviceQueue(box).next(TARGET["device_id"], now=time.time() + 61,
                                                  native_chat_protocol=2, message_capable=True)["state"], "empty")
            queue.ack(TARGET["device_id"], task_id, "uncertain", receipt={"state": "uncertain", "stage": "relay"})
            self.assertEqual(queue.next(TARGET["device_id"], native_chat_protocol=2, message_capable=True)["state"], "empty")

    def test_alias_and_uri_for_one_target_share_the_same_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = DeviceQueue(Mailbox(tmp, Limits(native_chat_protocol=2)))
            queue.next(TARGET["device_id"], native_chat_protocol=2, message_capable=True)
            first = enqueue(queue, 1)
            second = claim(queue.mailbox, 2)
            queue.enqueue(TARGET["device_id"], "TestTarget", TARGET["conversation_id"], {
                "message": "test message", "source": "codex", "source_conversation": "TestSource"},
                second, "MSG-" + second, 300)
            self.assertEqual(queue.next(TARGET["device_id"], native_chat_protocol=2, message_capable=True)["delivery_id"], first)
            self.assertEqual(queue.next(TARGET["device_id"], native_chat_protocol=2, message_capable=True)["state"], "empty")
            self.assertFalse(queue.authorize(TARGET["device_id"], second, "test-instance", lambda row: {"contact": True, "busy": False})["allowed"])
            self.assertEqual(queue.next(TARGET["device_id"], native_chat_protocol=1, message_capable=True)["state"], "empty")
            queue.authorize(TARGET["device_id"], first, "test-instance", lambda row: {"contact": True, "busy": False})
            queue.ack(TARGET["device_id"], first, "accepted", "test-native", {
                "state": "queued", "stage": "minis_scheduler", "native_id": "test-native"})
            self.assertEqual(queue.next(TARGET["device_id"], native_chat_protocol=1, message_capable=True)["delivery_id"], second)
            queue.authorize(TARGET["device_id"], second, "test-instance", lambda row: {"contact": True, "busy": False})
            # Even an old receiver poll cannot reoffer a v2-server record that
            # already obtained one-time authorization through a static alias.
            self.assertEqual(queue.next(TARGET["device_id"], native_chat_protocol=1, message_capable=True)["state"], "empty")

    def test_byte_budget_refuses_unstored_body_and_parallel_admission_is_atomic(self):
        with tempfile.TemporaryDirectory() as tmp:
            limits = Limits(native_chat_protocol=2, max_queue_bytes=9000)
            box, rejected = Mailbox(tmp, limits), []
            def reserve(index):
                try:
                    return claim(box, index)
                except BridgeError as error:
                    rejected.append(error.state)
            with ThreadPoolExecutor(max_workers=8) as workers:
                accepted = [value for value in workers.map(reserve, range(30)) if value]
            self.assertTrue(accepted)
            self.assertTrue(rejected)
            self.assertEqual(set(rejected), {"not_sent"})
            with box.connect() as db:
                limits.check_storage(db, box.path.parent)
                self.assertEqual(db.execute("SELECT count(*) FROM replies").fetchone()[0], len(accepted))
        with tempfile.TemporaryDirectory() as tmp:
            queue = DeviceQueue(Mailbox(tmp, Limits(native_chat_protocol=2, max_queue_bytes=12000)))
            queue.next(TARGET["device_id"], native_chat_protocol=2, message_capable=True)
            enqueue(queue, 1, body="x" * 5000)
            with self.assertRaises(BridgeError) as raised:
                enqueue(queue, 2, body="y" * 5000)
            self.assertEqual(raised.exception.state, "not_sent")
            with queue.mailbox.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM device_deliveries").fetchone()[0], 1)

    def test_disk_exhaustion_does_not_create_a_waiting_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = Mailbox(tmp, Limits(native_chat_protocol=2))
            with mock.patch("a2a_state.shutil.disk_usage", return_value=type("Space", (), {"free": 0})()):
                with self.assertRaises(BridgeError):
                    claim(box, 1)
            with box.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM replies").fetchone()[0], 0)

    def test_completed_messages_keep_dedup_through_ttl_beyond_old_metadata_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            limits = Limits(native_chat_protocol=2, max_metadata=1)
            box, pending = Mailbox(tmp, limits), PendingResults(tmp, limits)
            queue = DeviceQueue(box)
            queue.next(TARGET["device_id"], native_chat_protocol=2, message_capable=True)
            tasks = []
            for index in range(20):
                task_id = enqueue(queue, index)
                tasks.append(task_id)
                queue.next(TARGET["device_id"], native_chat_protocol=2, message_capable=True)
                queue.authorize(TARGET["device_id"], task_id, "test-instance", lambda row: {"contact": True, "busy": False})
                queue.ack(TARGET["device_id"], task_id, "accepted", "test-native", {
                    "state": "queued", "stage": "minis_scheduler", "native_id": "test-native"})
                pending.prepare_message(SOURCE, peer_from_ref(TARGET), "test-outgoing-" + str(index), "small")
                pending.record_receipt("test-outgoing-" + str(index), {"state": "queued", "stage": "minis_scheduler", "native_id": "test-native"})
            queue.cleanup()
            box.cleanup()
            pending.cleanup()
            first = box.row(tasks[0])
            duplicate, created = box.claim_message(tasks[0], first["agent"], first["conversation"], first["owner"],
                                                   first["message_id"], first["instance"], SOURCE, TARGET, first["request_hash"])
            self.assertFalse(created)
            self.assertEqual(duplicate["receipt_state"], "queued")
            self.assertEqual(pending.prepare_message(SOURCE, peer_from_ref(TARGET), "test-outgoing-0", "small"), "test-outgoing-0")
            self.assertEqual(pending.get("test-outgoing-0")["receipt"]["state"], "queued")
            with box.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM replies").fetchone()[0], 20)
                self.assertEqual(db.execute("SELECT count(*) FROM device_deliveries WHERE text IS NOT NULL").fetchone()[0], 0)
            queue.cleanup(now=time.time() + limits.metadata_ttl_seconds + 1)
            box.cleanup(now=time.time() + limits.metadata_ttl_seconds + 1)
            self.assertIsNone(box.row(tasks[0]))


class NativeControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_control_uses_device_poll_and_owned_result_with_no_business_body(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = DeviceQueue(Mailbox(tmp, Limits(native_chat_protocol=2)))
            queue.next(TARGET["device_id"], native_chat_protocol=2)
            job = asyncio.create_task(queue.control(TARGET["device_id"], "find_chats", {"software": "minis", "query": "test"}, timeout=10))
            await asyncio.sleep(.01)
            self.assertEqual(queue.next("test-other-device", native_chat_protocol=2)["state"], "empty")
            request = queue.next(TARGET["device_id"], native_chat_protocol=2)
            self.assertEqual(request["state"], "control")
            self.assertNotIn("text", request)
            self.assertNotIn("message", request)
            result = {"chats": [{**TARGET, "title": "test title", "preview": "must never escape"}], "complete": True}
            body = {"control_id": request["control_id"], "operation": "find_chats", "result": result}
            with self.assertRaises(BridgeError):
                queue.control_result("test-other-device", body)
            with self.assertRaises(BridgeError):
                queue.control_result(TARGET["device_id"], {**body, "operation": "capabilities"})
            self.assertEqual(queue.control_result(TARGET["device_id"], body), {"state": "accepted"})
            answer = await job
            self.assertEqual(answer["chats"][0]["id"], TARGET["conversation_id"])
            self.assertNotIn("preview", answer["chats"][0])
            with queue.mailbox.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM replies").fetchone()[0], 0)

    async def test_control_whitelist_and_old_receiver_fail_without_enqueue(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = DeviceQueue(Mailbox(tmp, Limits(native_chat_protocol=2)))
            for operation, data in (("shell", {"software": "minis"}),
                                    ("find_chats", {"software": "minis", "module": "untrusted"}),
                                    ("find_chats", {"software": "unknown", "query": ""})):
                with self.assertRaises(BridgeError):
                    await queue.control(TARGET["device_id"], operation, data)
            with self.assertRaisesRegex(BridgeError, "升级"):
                await queue.control(TARGET["device_id"], "capabilities", {"software": "minis"})
            with queue.mailbox.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM device_controls").fetchone()[0], 0)

    async def test_timed_out_control_rejects_late_or_unclaimed_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = DeviceQueue(Mailbox(tmp, Limits(native_chat_protocol=2)))
            queue.next(TARGET["device_id"], native_chat_protocol=2)
            job = asyncio.create_task(queue.control(TARGET["device_id"], "verify_target", {
                "software": "minis", "conversation_id": TARGET["conversation_id"]}, timeout=.1))
            await asyncio.sleep(.01)
            with queue.mailbox.connect() as db:
                control_id = db.execute("SELECT control_id FROM device_controls").fetchone()[0]
            body = {"control_id": control_id, "operation": "verify_target", "result": {**TARGET, "exists": True}}
            with self.assertRaises(BridgeError):
                queue.control_result(TARGET["device_id"], body)
            queue.next(TARGET["device_id"], native_chat_protocol=2)
            with self.assertRaises(BridgeError):
                await job
            with self.assertRaises(BridgeError):
                queue.control_result(TARGET["device_id"], body)
            with queue.mailbox.connect() as db:
                row = db.execute("SELECT state,data FROM device_controls WHERE control_id=?", (control_id,)).fetchone()
                self.assertEqual((row["state"], row["data"]), ("failed", None))


if __name__ == "__main__":
    unittest.main()
