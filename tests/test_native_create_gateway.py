"""Explicit native creation is operation-bound and attempted once; fake hosts."""
import asyncio
import json
from pathlib import Path
import platform
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

import httpx

from a2a.helpers import new_text_message
from a2a.types import Role, SendMessageRequest
from google.protobuf.json_format import MessageToDict

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import test_native_gateway as fixtures
from access_policy import chat_ref
from chat_address import from_address, peer_from_ref, to_address, NATIVE_PATH, ORIGIN_HEADER
from a2a_server import create_app
from delivery_ticket import text_hash
from managed_bridge import owner_of
from message_delivery import request_hash
from result_watcher import PendingResults
from device_queue import DeviceQueue
from device_receiver import Receiver
from unittest.mock import Mock
from test_device_receiver import FakeOpener
from workbuddy import BridgeError


class NativeCreateGateway(unittest.IsolatedAsyncioTestCase):
    http = fixtures.NativeGateway.http
    sdk = fixtures.NativeGateway.sdk
    terminal = fixtures.NativeGateway.terminal

    async def asyncSetUp(self):
        self.created, self.prompts, self.permissions, self.attempts = [], [], [], []
        self.known, self.behavior = set(), "normal"
        self.codex_created_id = None
        await fixtures.NativeGateway.asyncSetUp(self)
        def adapter(local, software, *args):
            return type("Adapter", (), {"capabilities": lambda this: {
                "software": software, "create_chat_supported": (
                    software == "workbuddy" or software == "codex" and self.codex_created_id is not None
                ), "create_options": {"workspace": "project", "permission": ["read-only"], "model": True}
                if software == "codex" else {}}})()
        self.adapters = patch("host_adapters.get_adapter", side_effect=adapter)
        self.adapters.start()

    async def asyncTearDown(self):
        self.adapters.stop()
        await fixtures.NativeGateway.asyncTearDown(self)

    async def native(self, root, local, alias, text, task_id, wait_idle, *, permit):
        target = peer_from_ref(from_address(alias))
        operation = permit.get("operation", "deliver")
        self.attempts.append(operation)
        if operation == "deliver" and target["conversation_id"] not in self.known:
            raise BridgeError("synthetic unknown original chat", "not_sent")
        async with self.http() as http:
            proof = {**permit, "target": target, "message_id": task_id, "text_hash": text_hash(text)}
            # Arbitrary worker input cannot replace the durable ownership tag.
            proof["create_marker"] = "f" * 32
            response = await http.post("/collaboration/consume", json=proof)
            if response.status_code != 200:
                raise BridgeError("synthetic final permission denied", "not_sent")
            permission = response.json()
            self.permissions.append(permission)
            self.assertEqual((await http.post("/collaboration/consume", json=proof)).status_code, 403)
        if operation == "create_chat":
            self.assertEqual(permission["operation"], "create_chat")
            self.assertRegex(permission["create_marker"], r"^[0-9a-f]{32}$")
            self.created.append((target["conversation_id"], permission["create_marker"]))
            self.known.add(target["conversation_id"])
            if self.behavior == "uncertain_after_create":
                raise BridgeError("synthetic creation response lost", "uncertain")
            if target["software"] == "codex":
                self.known.add(self.codex_created_id)
                self.prompts.append((self.codex_created_id, json.loads(text)["message"]))
                return {"receipt": {"state": "accepted", "stage": "native_host",
                                    "created_conversation_id": self.codex_created_id}}
        self.prompts.append((target["conversation_id"], json.loads(text)["message"]))
        return self.native_result

    async def submit(self, sdk, target, *, create=None, message_id=None, body="first message", options=None):
        message = new_text_message(body, role=Role.ROLE_USER)
        if message_id is not None:
            message.message_id = message_id
        metadata = {"collaboration_mode": "message", "collaboration_target": target}
        if create is not None:
            metadata["collaboration_create"] = create
        if options is not None:
            metadata["collaboration_create_options"] = options
        message.metadata.update(metadata)
        events = [event async for event in sdk.send_message(SendMessageRequest(message=message))]
        tasks = [event.task for event in events if event.HasField("task")]
        return message.message_id, tasks[-1] if tasks else None

    def target(self, software="workbuddy", device="pc"):
        return fixtures.ref(device, software, str(uuid.uuid4()))

    async def test_options_are_bound_to_the_original_one_use_permit(self):
        source, target = fixtures.ref(conversation="option-owner"), self.target("codex")
        self.codex_created_id = str(uuid.uuid4())
        expected = {"workspace": "既有项目", "permission": "read-only", "model": "native-test-model"}
        async with self.sdk(source) as (sdk, _):
            message_id, task = await self.submit(sdk, target, create=True, options=expected)
            await self.terminal(sdk, task.id)
            self.assertEqual(self.permissions[0]["create_options"], expected)
            await self.submit(sdk, target, create=True, options=dict(reversed(list(expected.items()))),
                              message_id=message_id)
            with self.assertRaises(Exception):
                await self.submit(sdk, target, create=True, options={**expected, "model": "different-model"},
                                  message_id=message_id)
        self.assertEqual(self.attempts, ["create_chat"])

    async def test_ordinary_send_and_unsupported_creation_reject_new_options_before_dispatch(self):
        source, target = fixtures.ref(conversation="option-owner"), self.target()
        async with self.sdk(source) as (sdk, _):
            for creating in (None, True):
                with self.assertRaises(Exception):
                    await self.submit(sdk, target, create=creating, options={"model": "native-test-model"})
        self.assertEqual(self.attempts, [])

    def reserve(self, operation="deliver"):
        source, target = fixtures.ref(conversation="source"), self.target()
        task_id, message_id = str(uuid.uuid4()), str(uuid.uuid4())
        text = "synthetic operation-bound payload"
        peer = {**peer_from_ref(target), **({"create_chat": True} if operation == "create_chat" else {})}
        row, fresh = self.mailbox.claim_message(task_id, peer["alias"], target["conversation_id"], owner_of(source),
                                               message_id, "native-fixture", source, target,
                                               request_hash(peer, text), operation=operation)
        self.assertTrue(fresh)
        permit = self.app.app.state.bridge.issue(task_id, peer, text, task_id, "task", False, 1, operation=operation)
        proof = {**permit, "target": peer, "message_id": task_id, "text_hash": text_hash(text)}
        return row, permit, proof

    async def test_explicit_create_once_returns_bound_address_and_stable_ownership_marker(self):
        source, target = fixtures.ref(conversation="source"), self.target()
        async with self.sdk(source) as (sdk, _):
            message_id, task = await self.submit(sdk, target, create=True)
            done = await self.terminal(sdk, task.id)
            self.assertEqual(MessageToDict(done.metadata)["collaboration_receipt"]["state"], "accepted")
            await self.submit(sdk, target, create=True, message_id=message_id)
        row = self.mailbox.row(task.id)
        self.assertEqual(row["operation"], "create_chat")
        self.assertEqual(self.created, [(target["conversation_id"], row["create_marker"])])
        self.assertEqual(self.prompts, [(target["conversation_id"], "first message")])
        self.assertEqual(self.attempts, ["create_chat"])
        self.assertEqual(json.loads(row["target_ref"]), chat_ref(target))

    async def test_codex_create_keeps_request_binding_and_returns_actual_continuation_address(self):
        self.codex_created_id = str(uuid.uuid4())
        source, target = fixtures.ref(conversation="source"), self.target("codex")
        actual = {**target, "conversation_id": self.codex_created_id}
        async with self.sdk(source) as (sdk, _):
            message_id, task = await self.submit(sdk, target, create=True)
            done = await self.terminal(sdk, task.id)
            receipt = MessageToDict(done.metadata)["collaboration_receipt"]
            self.assertEqual(receipt["created_conversation_id"], actual["conversation_id"])
            self.assertEqual(receipt["target_ref"], chat_ref(target))
            await self.submit(sdk, target, create=True, message_id=message_id)
            _, follow = await self.submit(sdk, actual, body="follow-up")
            self.assertEqual(MessageToDict((await self.terminal(sdk, follow.id)).metadata)
                             ["collaboration_receipt"]["state"], "accepted")
        self.assertEqual(self.attempts, ["create_chat", "deliver"])
        self.assertEqual(self.prompts, [(actual["conversation_id"], "first message"),
                                       (actual["conversation_id"], "follow-up")])
        stored = PendingResults(self.root)
        peer = {**peer_from_ref(target), "create_chat": True}
        job_id = stored.prepare_message(source, peer, message_id, "first message")
        stored.record_receipt(job_id, receipt)
        self.assertEqual(stored.receipt_status(job_id)["to"], to_address(actual))
        self.assertEqual(stored.latest_message(source, peer_from_ref(actual), message_id)["id"], job_id)

    async def test_same_id_cannot_change_create_intent_or_initial_body(self):
        async with self.sdk(fixtures.ref(conversation="source")) as (sdk, _):
            target = self.target()
            message_id, task = await self.submit(sdk, target, create=True)
            await self.terminal(sdk, task.id)
            for create, body in ((False, "first message"), (True, "changed first message")):
                with self.assertRaises(Exception):
                    await self.submit(sdk, target, create=create, message_id=message_id, body=body)
        self.assertEqual(len(self.created), 1)
        self.assertEqual(len(self.prompts), 1)

    async def test_normal_unknown_address_never_creates_a_chat(self):
        async with self.sdk(fixtures.ref(conversation="source")) as (sdk, _):
            _, task = await self.submit(sdk, self.target())
            done = await self.terminal(sdk, task.id)
            self.assertEqual(MessageToDict(done.metadata)["collaboration_receipt"]["state"], "not_sent")
        self.assertEqual(self.created, [])
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.attempts, ["deliver"])

    async def test_uncertain_after_create_is_not_created_or_first_sent_again(self):
        self.behavior = "uncertain_after_create"
        async with self.sdk(fixtures.ref(conversation="source")) as (sdk, _):
            target = self.target()
            message_id, task = await self.submit(sdk, target, create=True)
            done = await self.terminal(sdk, task.id)
            self.assertEqual(MessageToDict(done.metadata)["collaboration_receipt"]["state"], "uncertain")
            await self.submit(sdk, target, create=True, message_id=message_id)
        self.assertEqual(len(self.created), 1)
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.attempts, ["create_chat"])

    async def test_old_static_endpoint_and_unsupported_software_cannot_create(self):
        source = fixtures.ref(conversation="source")
        async with self.sdk(source, path="/agents/OldLocal") as (sdk, _):
            with self.assertRaises(Exception):
                await self.submit(sdk, self.old_local, create=True)
        async with self.sdk(source) as (sdk, _):
            for target in (self.target("codex"), self.target("minis")):
                with self.assertRaises(Exception):
                    await self.submit(sdk, target, create=True)
        self.assertEqual(self.attempts, [])

    async def test_create_requires_explicit_bool_and_preallocated_canonical_uuid(self):
        async with self.sdk(fixtures.ref(conversation="source")) as (sdk, _):
            for flag, target in (("true", self.target()), (1, self.target()),
                                 (True, fixtures.ref(software="workbuddy", conversation="not-preallocated"))):
                with self.assertRaises(Exception):
                    await self.submit(sdk, target, create=flag)
        self.assertEqual(self.attempts, [])

    async def test_ordinary_permit_cannot_be_promoted_to_create(self):
        row, permit, proof = self.reserve()
        async with self.http() as http:
            self.assertEqual((await http.post("/collaboration/consume", json={**proof, "operation": "create_chat"})).status_code, 403)
            self.assertEqual((await http.post("/collaboration/consume", json=proof)).status_code, 403)
        self.assertIsNone(self.mailbox.row(row["task_id"])["issued_at"])
        self.assertNotIn("operation", permit)

    async def test_create_permit_cannot_be_downgraded_or_override_ownership_marker(self):
        row, permit, proof = self.reserve("create_chat")
        async with self.http() as http:
            downgraded = {key: value for key, value in proof.items() if key != "operation"}
            self.assertEqual((await http.post("/collaboration/consume", json=downgraded)).status_code, 403)
            self.assertEqual((await http.post("/collaboration/consume", json=proof)).status_code, 403)
        row, permit, proof = self.reserve("create_chat")
        async with self.http() as http:
            result = await http.post("/collaboration/consume", json={**proof, "create_marker": "f" * 32})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()["create_marker"], row["create_marker"])

    async def test_consumption_checks_persisted_operation_in_addition_to_ticket(self):
        row, permit, proof = self.reserve("create_chat")
        with self.mailbox.connect() as db:
            db.execute("UPDATE replies SET operation='deliver' WHERE task_id=?", (row["task_id"],))
        async with self.http() as http:
            self.assertEqual((await http.post("/collaboration/consume", json=proof)).status_code, 403)
        self.assertIsNone(self.mailbox.row(row["task_id"])["issued_at"])

    async def test_pending_send_preserves_creation_in_request_hash(self):
        source, target = fixtures.ref(conversation="source"), self.target()
        pending = PendingResults(self.root)
        peer = {**peer_from_ref(target), "create_chat": True}
        message_id = pending.prepare_message(source, peer, "test-prepared-create", "first message")
        job = pending.get(message_id)
        self.assertTrue(job["peer"]["create_chat"])
        self.assertEqual(job["request_hash"], request_hash(peer, "first message"))
        self.assertNotEqual(job["request_hash"], request_hash(peer_from_ref(target), "first message"))
        with self.assertRaises(BridgeError):
            pending.prepare_message(source, peer_from_ref(target), message_id, "first message")

    async def test_remote_minis_creation_is_refused_by_authenticated_capability_result(self):
        async with self.sdk(fixtures.ref(conversation="source")) as (sdk, _), self.http("phone", public=True) as phone:
            await phone.get("/devices/phone/next?wait=0&policy=2&native_chat_protocol=2")
            pending = asyncio.create_task(self.submit(sdk, self.target("minis", "phone"), create=True))
            offered = (await phone.get("/devices/phone/next?wait=2&policy=2&native_chat_protocol=2")).json()
            self.assertEqual(offered["state"], "control")
            self.assertEqual(offered["operation"], "capabilities")
            accepted = await phone.post("/devices/phone/control/result", json={
                "control_id": offered["control_id"], "operation": "capabilities", "result": {
                    "software": "minis", "create_chat_supported": False}})
            self.assertEqual(accepted.status_code, 200)
            with self.assertRaises(Exception):
                await pending
        self.assertEqual(self.created, [])
        self.assertEqual(self.attempts, [])

    async def test_device_queue_keeps_creation_operation_and_marker_in_final_authorization(self):
        target, source = self.target("minis", "phone"), fixtures.ref(conversation="source")
        queue = DeviceQueue(self.mailbox)
        queue.next("phone", native_chat_protocol=2, message_capable=True)
        task_id = str(uuid.uuid4())
        row, _ = self.mailbox.claim_message(task_id, to_address(target), target["conversation_id"], owner_of(source),
                                            "test-network-create", "native-fixture", source, target,
                                            request_hash({**target, "create_chat": True}, "first message"), operation="create_chat")
        queue.enqueue("phone", to_address(target), target["conversation_id"], {
            "message": "first message", "source": "codex", "source_conversation": to_address(source)},
            task_id, row["address"], 60)
        offered = queue.next("phone", native_chat_protocol=2, message_capable=True)
        self.assertEqual(offered["operation"], "create_chat")
        permission = queue.authorize("phone", task_id, "native-fixture", self.app.app.state.bridge.decision)
        self.assertTrue(permission["allowed"])
        self.assertEqual(permission["operation"], "create_chat")
        self.assertEqual(permission["create_marker"], row["create_marker"])

    async def test_minis_creation_ack_upgrades_only_its_own_schedule_to_a_real_address(self):
        source, target = fixtures.ref(conversation="source"), self.target("minis", "phone")
        queue = DeviceQueue(self.mailbox)
        queue.next("phone", native_chat_protocol=2, message_capable=True)
        task_id, message_id = str(uuid.uuid4()), str(uuid.uuid4())
        options = {"workspace": "既有分组"}
        body = {"message": "first message", "source": "codex", "source_conversation": to_address(source)}
        digest = request_hash({**target, "create_chat": True, "create_options": options}, body["message"])
        row, _ = self.mailbox.claim_message(task_id, to_address(target), target["conversation_id"], owner_of(source),
                                            message_id, "native-fixture", source, target, digest,
                                            operation="create_chat", create_options=options)
        queue.enqueue("phone", to_address(target), target["conversation_id"], body, task_id, row["address"], 60)
        self.assertEqual(queue.next("phone", native_chat_protocol=2, message_capable=True)["create_options"], options)
        auth = queue.authorize("phone", task_id, "native-fixture", self.app.app.state.bridge.decision)
        self.assertEqual(auth["create_options"], options)
        queued = {"state": "queued", "stage": "minis_scheduler", "native_id": "native-schedule"}
        final = {"state": "accepted", "stage": "native_host", "native_id": "native-schedule",
                 "created_conversation_id": "actual-minis-chat"}
        sender = PendingResults(self.root)
        sender.prepare_message(source, {**target, "alias": to_address(target), "create_chat": True}, message_id, body["message"])
        sender.record_receipt(message_id, queue.ack("phone", task_id, "accepted", "native-schedule", queued))
        self.assertEqual(sender.receipt_status(message_id), {"state": "queued", "message_id": message_id})
        with self.assertRaises(BridgeError):
            queue.ack("phone", task_id, "accepted", "other-schedule", {**final, "native_id": "other-schedule"})
        sender.record_receipt(message_id, queue.ack("phone", task_id, "accepted", "native-schedule", final))
        self.assertEqual(sender.receipt_status(message_id), {"state": "accepted", "stage": "native_host",
                         "to": "chat://phone/minis/actual-minis-chat"})
        self.assertEqual(queue.ack("phone", task_id, "accepted", "native-schedule", queued)["state"], "accepted")

    async def test_receiver_minis_create_never_degrades_to_ordinary_send(self):
        source, target = fixtures.ref(conversation="source"), self.target("minis", "phone")
        local = {"platform": "minis", "device_id": "phone", "network": {
            "base_url": "https://central.example.test", "token": "synthetic-device-token", "native_chat_protocol": 2}}
        callback, opener = Mock(), FakeOpener()
        receiver = Receiver(self.root, local, [], deliver=callback, opener=opener)
        delivery = {"state": "delivery", "mode": "message", "operation": "create_chat", "delivery_id": str(uuid.uuid4()),
                    "peer": to_address(target), "conversation_id": target["conversation_id"],
                    "source_ref": chat_ref(source), "target_ref": chat_ref(target), "expires_at": receiver.clock() + 60,
                    "message": {"message": "first message", "source": "codex", "source_conversation": to_address(source)}}
        with patch("host_adapters.get_adapter", return_value=Mock(create_via_receiver=None)):
            self.assertEqual(receiver.process(delivery)["state"], "not_sent")
        callback.assert_not_called()
        self.assertTrue(all(not request.full_url.endswith("/authorize") for request, _ in opener.requests))

    async def test_minis_receiver_restart_resolves_saved_task_without_recreating(self):
        source, target = fixtures.ref(conversation="source"), self.target("minis", "phone")
        local = {"platform": "minis", "device_id": "phone", "network": {
            "base_url": "https://central.example.test", "token": "synthetic-device-token", "native_chat_protocol": 2}}
        options = {"workspace": "既有分组", "model": "minis-model-id"}
        permission = {"allowed": True, "source_ref": chat_ref(source), "target_ref": chat_ref(target),
                      "operation": "create_chat", "create_marker": "a" * 32, "create_options": options}
        opener = FakeOpener([permission, {"state": "accepted"}, {"state": "accepted"}])
        receiver = Receiver(self.root, local, [], opener=opener)
        delivery_id = str(uuid.uuid4())
        delivery = {"state": "delivery", "mode": "message", "operation": "create_chat", "delivery_id": delivery_id,
                    "peer": to_address(target), "conversation_id": target["conversation_id"],
                    "source_ref": chat_ref(source), "target_ref": chat_ref(target), "expires_at": receiver.clock() + 60,
                    "message": {"message": "first message", "source": "codex", "source_conversation": to_address(source)},
                    "create_options": options}
        queued = {"state": "queued", "stage": "minis_scheduler", "native_id": "native-schedule"}
        final = {"state": "accepted", "stage": "native_host", "native_id": "native-schedule",
                 "created_conversation_id": "actual-minis-chat"}
        from host_adapters import NativeAdapter
        with patch("host_adapters.get_adapter", return_value=NativeAdapter(local, "minis", root=self.root)), \
             patch("minis.create_chat", return_value={"receipt": queued, "scheduled_task_id": "native-schedule"}) as create, \
             patch("minis.finish_create", return_value=final) as resume, \
             patch("minis.cleanup_task", return_value={"state": "removed"}):
            self.assertEqual(receiver.process(delivery)["receipt"], queued)
            restarted = Receiver(self.root, local, [], opener=opener)
            restarted.maintenance(force=True)
            self.assertEqual(restarted.process(delivery)["receipt"], final)
        self.assertEqual(create.call_count, 1)
        resume.assert_called_once_with("native-schedule", delivery_id, options, root=self.root)
        self.assertEqual(json.loads(opener.requests[-1][0].data)["receipt"], final)

    async def test_receiver_rejects_operation_changed_in_final_authorization(self):
        source, target = fixtures.ref(conversation="source"), self.target("minis", "phone")
        local = {"platform": "minis", "device_id": "phone", "network": {
            "base_url": "https://central.example.test", "token": "synthetic-device-token", "native_chat_protocol": 2}}
        opener = FakeOpener([{"allowed": True, "source_ref": chat_ref(source), "target_ref": chat_ref(target),
                              "operation": "create_chat"}, {"state": "accepted"}])
        callback = Mock()
        receiver = Receiver(self.root, local, [], deliver=callback, opener=opener)
        delivery = {"state": "delivery", "mode": "message", "operation": "deliver", "delivery_id": str(uuid.uuid4()),
                    "peer": to_address(target), "conversation_id": target["conversation_id"],
                    "source_ref": chat_ref(source), "target_ref": chat_ref(target), "expires_at": receiver.clock() + 60,
                    "message": {"message": "ordinary message", "source": "codex", "source_conversation": to_address(source)}}
        adapter = type("Adapter", (), {"verify_target": lambda this, chat_id: {**target, "exists": True}})()
        with patch("host_adapters.get_adapter", return_value=adapter):
            self.assertEqual(receiver.process(delivery)["state"], "not_sent")
        callback.assert_not_called()


class LegacyCredentialCompatibility(unittest.IsolatedAsyncioTestCase):
    def config(self, *, legacy_bad=False, native=True):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        tokens = {name: (name + "-synthetic-v2-") * 5 for name in ("local", "phone", "obsolete")}
        a2a = {"tokens": {"local": tokens["local"]}, "device_tokens": {"phone": tokens["phone"]},
               "message_delivery": True, "native_chat_protocol": 2 if native else 1,
               "public_base_url": "https://central.example.test"}
        if legacy_bad:
            a2a.update(chat_tokens={"Obsolete": tokens["obsolete"]}, chat_bindings={"Obsolete": {
                "device_id": "phone", "software": "minis", "conversation_id": "obsolete-chat"}})
        local = {"machine_name": platform.node(), "device_id": "pc", "a2a": a2a}
        (root / "local.json").write_text(json.dumps(local), encoding="utf8")
        peers = {} if native else {"Known": {**fixtures.ref(conversation="known-chat"), "verified": True}}
        (root / "peers.json").write_text(json.dumps({"version": 1, "peers": peers}), encoding="utf8")
        return root, tokens

    async def test_v2_device_source_needs_no_static_chat_registration_or_binding(self):
        root, tokens = self.config()
        app = create_app(root, "fixture-no-static")
        async with app.app.router.lifespan_context(app.app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://central.example.test") as client:
                response = await client.get(NATIVE_PATH + "/.well-known/agent-card.json", headers={
                    "Authorization": "Bearer " + tokens["phone"], ORIGIN_HEADER: to_address(fixtures.ref("phone", "minis", "new-source"))})
                self.assertEqual(response.status_code, 200)

    async def test_v2_invalid_legacy_chat_binding_cannot_block_or_adopt_device_source(self):
        root, tokens = self.config(legacy_bad=True)
        app = create_app(root, "fixture-obsolete-chat")
        async with app.app.router.lifespan_context(app.app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://central.example.test") as client:
                path, origin = NATIVE_PATH + "/.well-known/agent-card.json", to_address(fixtures.ref("phone", "minis", "new-source"))
                self.assertEqual((await client.get(path, headers={"Authorization": "Bearer " + tokens["phone"], ORIGIN_HEADER: origin})).status_code, 200)
                for extra in ({}, {ORIGIN_HEADER: origin}):
                    self.assertEqual((await client.get(path, headers={"Authorization": "Bearer " + tokens["obsolete"], **extra})).status_code, 403)
                self.assertEqual(app.app.state.bridge.token_peers, {})

    async def test_legacy_v1_still_rejects_invalid_static_chat_binding(self):
        root, _ = self.config(legacy_bad=True, native=False)
        with self.assertRaisesRegex(ValueError, "身份绑定"):
            create_app(root, "fixture-legacy-invalid")


if __name__ == "__main__":
    unittest.main()
