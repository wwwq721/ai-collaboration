"""V2 native routing through one real SDK/ASGI endpoint and synthetic devices."""
import asyncio
from contextlib import asynccontextmanager, contextmanager
import json
import logging
from pathlib import Path
import platform
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from a2a.client import A2ACardResolver, ClientConfig, ClientFactory
from a2a.helpers import new_text_message
from a2a.types import GetTaskRequest, Role, SendMessageRequest, TaskState
from google.protobuf.json_format import MessageToDict

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from access_policy import Policy, chat_ref
from a2a_server import create_app
from a2a_state import Mailbox
from a2a_runtime import TemporaryTaskStore
from chat_address import NATIVE_PATH, NATIVE_SKILL_ID, ORIGIN_HEADER, from_address, peer_from_ref, to_address
from delivery_ticket import text_hash
from device_pairing import PairingError, decode_key, issue
from device_queue import DeviceQueue
from managed_bridge import ManagedBridge, notice_id_for, owner_of
from message_delivery import DELIVERY_TIMING_SKILL_ID
from workbuddy import BridgeError


def ref(device="pc", software="codex", conversation="new-original"):
    return {"device_id": device, "software": software, "conversation_id": conversation}


class SourceBindings(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.peers = {
            "oldlocal": {**ref(conversation="old-local"), "alias": "OldLocal", "verified": True},
            "oldphone": {**ref("phone", "minis", "old-phone"), "alias": "OldPhone", "verified": True},
        }
        self.local = {"device_id": "pc", "a2a": {
            "native_chat_protocol": 2, "device_tokens": {"phone": "fixture-phone-token"},
            "chat_tokens": {"OldLocal": "fixture-chat-token"},
            "chat_bindings": {"OldLocal": ref(conversation="old-local")},
        }}
        self.policy = Policy(self.root, self.local, self.peers)
        self.bridge = ManagedBridge(self.root, self.local, self.peers, self.policy, Mailbox(self.root), "fixture")

    def test_device_key_accepts_own_new_sources_without_mutating_address_book(self):
        for conversation in ("existing-unregistered", "new-conversation"):
            declared = ref("phone", "minis", conversation)
            source = self.bridge.source("device:phone", to_address(declared))
            self.assertEqual(chat_ref(source), chat_ref(declared))
        self.assertEqual(len(self.peers), 2)
        for declared in (ref(), ref("unknown", "minis"), ref("phone", "module.command")):
            self.assertIsNone(self.bridge.source("device:phone", to_address(declared)))

    def test_local_key_requires_direct_loopback_and_own_device(self):
        address = to_address(ref())
        self.assertIsNone(self.bridge.source("local", address))
        self.assertEqual(chat_ref(self.bridge.source("local", address, direct_loopback=True)), chat_ref(ref()))
        self.assertIsNone(self.bridge.source("other-local-key", address, direct_loopback=True))
        self.assertIsNone(self.bridge.source("local", to_address(ref("phone")), direct_loopback=True))

    def test_remote_opaque_software_does_not_need_central_adapter(self):
        from host_registry import NATIVE_SOFTWARE
        software = "fictional-only-on-phone"
        self.assertNotIn(software, NATIVE_SOFTWARE)
        remote = ref("phone", software, "remote-source")
        self.assertEqual(chat_ref(self.bridge.source("device:phone", to_address(remote))), chat_ref(remote))
        self.assertIsNone(self.bridge.source("device:phone", to_address(ref("pc", software))))
        self.assertIsNone(self.bridge.source("local", to_address(ref("pc", software)), direct_loopback=True))
        self.assertIsNone(self.bridge.source("chat:OldLocal", to_address(remote)))

    def test_historical_chat_key_cannot_expand_to_a_sibling(self):
        old = self.peers["oldlocal"]
        self.assertIs(self.bridge.source("chat:OldLocal", to_address(old)), old)
        self.assertIsNone(self.bridge.source("chat:OldLocal", to_address(ref())))
        self.assertIsNone(self.bridge.source("device:phone", "chat://phone/minis/not%2fcanonical"))

    def test_no_header_fallback_keeps_original_static_binding(self):
        old = self.peers["oldphone"]
        self.assertIs(self.bridge.source("device:phone"), old)
        new = {**ref("phone", "minis", "new-chat"), "alias": "NewPhone", "verified": True}
        self.peers["newphone"] = new
        self.assertIs(self.bridge.source("device:phone"), old)
        self.peers.pop("oldphone")
        self.assertIsNone(self.bridge.source("device:phone"))

    def test_initial_ambiguity_never_reselects_a_later_source(self):
        self.peers["sibling"] = {**ref("phone", "minis", "sibling"), "alias": "Sibling", "verified": True}
        bridge = ManagedBridge(self.root, self.local, self.peers, self.policy, Mailbox(self.root), "fixture")
        self.peers.pop("oldphone")
        self.assertIsNone(bridge.source("device:phone"))
        self.assertIsNotNone(bridge.source("device:phone", to_address(self.peers["sibling"])))


class NativeGateway(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        logging.getLogger("a2a.server.agent_execution.active_task").setLevel(logging.CRITICAL)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.url = "http://127.0.0.1:8788"
        self.public = "https://central.example.test:18443"
        self.tokens = {name: (name + "-synthetic-fixture-") * 4 for name in ("local", "phone", "tablet", "chat")}
        self.old_local = ref(conversation="registered-local")
        self.old_phone = ref("phone", "minis", "registered-phone")
        self.local = {"machine_name": platform.node(), "device_id": "pc", "a2a": {
            "tokens": {"local": self.tokens["local"]},
            "device_tokens": {name: self.tokens[name] for name in ("phone", "tablet")},
            "chat_tokens": {"OldLocal": self.tokens["chat"]}, "chat_bindings": {"OldLocal": self.old_local},
            "native_chat_protocol": 2, "public_base_url": self.public,
            "idle_wait_seconds": 2, "delivery_timeout": 3, "task_timeout": 3,
        }}
        peers = {"OldLocal": {**self.old_local, "verified": True}, "OldPhone": {**self.old_phone, "verified": True}}
        (self.root / "local.json").write_text(json.dumps(self.local), encoding="utf8")
        (self.root / "peers.json").write_text(json.dumps({"version": 1, "peers": peers}), encoding="utf8")
        self.calls, self.entries, self.gates = [], [], {}
        self.timings = []
        self.native_result = {"state": "accepted", "receipt": {"state": "accepted", "stage": "native_host", "native_id": "fixture-native"}}
        self.mailbox = Mailbox(self.root)
        self.app = create_app(self.root, "native-fixture", self.native)
        self.life = self.app.app.router.lifespan_context(self.app.app)
        await self.life.__aenter__()

    async def asyncTearDown(self):
        for _, release in self.gates.values():
            release.set()
        await self.life.__aexit__(None, None, None)

    def http(self, token=None, origin=None, *, public=False, remote=False, extra=None):
        headers = {"Authorization": "Bearer " + self.tokens[token]} if token else {}
        if origin is not None:
            headers[ORIGIN_HEADER] = to_address(origin) if isinstance(origin, dict) else origin
        headers.update(extra or {})
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=("198.51.100.8" if remote else "127.0.0.1", 12345)),
            base_url=self.public if public else self.url, headers=headers,
        )

    async def native(self, root, local, alias, text, task_id, wait_idle, *, permit):
        target = peer_from_ref(from_address(alias))
        self.entries.append((alias, json.loads(text)["message"]))
        gate = self.gates.get(alias)
        if gate:
            entered, release = gate
            entered.set()
            await release.wait()
        async with self.http() as http:
            proof = {**permit, "target": target, "message_id": task_id, "text_hash": text_hash(text)}
            response = await http.post("/collaboration/consume", json=proof)
            if response.status_code != 200:
                raise BridgeError("synthetic final handoff denied")
            self.assertEqual((await http.post("/collaboration/consume", json=proof)).status_code, 403)
        self.timings.append((target["software"], wait_idle, response.json()["allow_busy"]))
        self.calls.append((target, json.loads(text), task_id))
        return self.native_result

    @asynccontextmanager
    async def sdk(self, source=None, token="local", *, path=NATIVE_PATH, public=False):
        async with self.http(token, source, public=public) as http:
            base = self.public if public else self.url
            card = await A2ACardResolver(http, base + path).get_agent_card()
            sdk = ClientFactory(ClientConfig(httpx_client=http, streaming=False, polling=True,
                                            supported_protocol_bindings=["JSONRPC"])).create(card)
            yield sdk, card

    async def submit(self, sdk, target, body="fixture message", *, message_id=None, claimed=None,
                     delivery=None, wait_idle=None):
        message = new_text_message(body, role=Role.ROLE_USER)
        if message_id:
            message.message_id = message_id
        metadata = {"collaboration_mode": "message", "collaboration_target": target}
        if claimed is not None:
            metadata["collaboration_origin"] = claimed
        if delivery is not None:
            metadata["collaboration_delivery"] = delivery
        if wait_idle is not None:
            metadata["collaboration_wait_idle"] = wait_idle
        message.metadata.update(metadata)
        events = [event async for event in sdk.send_message(SendMessageRequest(message=message))]
        tasks = [event.task for event in events if event.HasField("task")]
        return message.message_id, tasks[-1] if tasks else None

    async def terminal(self, sdk, task_id):
        async with asyncio.timeout(5):
            while True:
                task = await sdk.get_task(GetTaskRequest(id=task_id))
                if task.status.state in {TaskState.TASK_STATE_COMPLETED, TaskState.TASK_STATE_FAILED, TaskState.TASK_STATE_REJECTED}:
                    return task
                await asyncio.sleep(.02)

    async def test_one_endpoint_accepts_new_targets_without_new_routes_or_second_switch(self):
        count = len(self.app.app.routes)
        source = ref(conversation="unregistered-source")
        async with self.sdk(source) as (sdk, card):
            self.assertTrue({NATIVE_SKILL_ID, "conversation-message-v1"}.issubset({skill.id for skill in card.skills}))
            for conversation in ("old-unregistered", "newly-created"):
                target = ref(conversation=conversation)
                _, task = await self.submit(sdk, target)
                self.assertEqual((await self.terminal(sdk, task.id)).status.state, TaskState.TASK_STATE_COMPLETED)
        self.assertEqual([call[0]["conversation_id"] for call in self.calls], ["old-unregistered", "newly-created"])
        self.assertTrue(all(call[1]["source_conversation"] == to_address(source) for call in self.calls))
        self.assertEqual(len(self.app.app.routes), count)
        self.assertEqual(self.app.app.state.delivery_locks, {})

    async def test_codex_connection_recovery_retires_the_unused_permit_and_retries_once(self):
        from codex_ipc import CodexAppServer
        from host_adapters import CodexDesktopUnavailable
        import a2a_server

        first_permit = []
        recovery = CodexAppServer()
        recovery.recover_desktop = AsyncMock(return_value=True)

        async def deliver(root, local, alias, text, task_id, wait_idle, *, permit, codex_server):
            self.assertIs(codex_server, recovery)
            if not first_permit:
                first_permit.append(permit["ticket"])
                raise CodexDesktopUnavailable("fixture-codex")
            self.assertNotEqual(permit["ticket"], first_permit[0])
            self.assertNotIn(first_permit[0], self.app.app.state.bridge.tickets._tickets)
            return await self.native(root, local, alias, text, task_id, wait_idle, permit=permit)

        await self.life.__aexit__(None, None, None)
        with patch.object(a2a_server, "native_deliver", deliver), patch("codex_ipc.CodexAppServer", return_value=recovery):
            self.app = create_app(self.root, "fixture-reconnect", deliver=deliver)
        self.life = self.app.app.router.lifespan_context(self.app.app)
        await self.life.__aenter__()

        async with self.sdk(ref(conversation="source")) as (sdk, _):
            _, task = await self.submit(sdk, ref(conversation="original"))
            self.assertEqual((await self.terminal(sdk, task.id)).status.state, TaskState.TASK_STATE_COMPLETED)
        recovery.recover_desktop.assert_awaited_once_with(self.root, "fixture-codex")
        self.assertEqual(len(self.calls), 1)

    async def test_concurrent_targets_share_handler_but_keep_independent_peers(self):
        targets = [ref(conversation=conversation) for conversation in ("first-target", "second-target")]
        for target in targets:
            self.gates[to_address(target)] = (asyncio.Event(), asyncio.Event())
        async with self.sdk(ref(conversation="source")) as (sdk, _):
            records = await asyncio.gather(*(self.submit(sdk, target, target["conversation_id"]) for target in targets))
            await asyncio.wait_for(asyncio.gather(*(gate[0].wait() for gate in self.gates.values())), 2)
            for _, release in self.gates.values():
                release.set()
            await asyncio.gather(*(self.terminal(sdk, task.id) for _, task in records))
        self.assertCountEqual([(call[0]["conversation_id"], call[1]["message"]) for call in self.calls],
                              [(target["conversation_id"], target["conversation_id"]) for target in targets])
        self.assertEqual(self.app.app.state.delivery_locks, {})

    async def test_sources_on_same_device_have_distinct_task_and_receipt_owners(self):
        source = ref("phone", "minis", "source-one")
        sibling = ref("phone", "minis", "source-two")
        async with self.sdk(source, "phone", public=True) as (sdk, card):
            self.assertEqual(card.supported_interfaces[0].url, self.public + NATIVE_PATH + "/")
            message_id, task = await self.submit(sdk, ref(conversation="local-target"))
            await self.terminal(sdk, task.id)
            async with self.sdk(sibling, "phone", public=True) as (other, _):
                with self.assertRaises(Exception):
                    await other.get_task(GetTaskRequest(id=task.id))
        path = "/collaboration/receipts/" + message_id
        async with self.http("phone", source, public=True) as owner, self.http("phone", sibling, public=True) as other:
            self.assertEqual((await owner.get(path)).status_code, 200)
            self.assertEqual((await other.get(path + "?include_result=1")).status_code, 404)

    async def test_zero_wait_is_accepted_as_the_queue_choice(self):
        """A sender queues into a busy chat by naming wait 0, not by omitting it."""
        source = ref(conversation="queue-source")
        target = ref(conversation="queue-target")
        async with self.sdk(source) as (sdk, _):
            message_id, task = await self.submit(sdk, target, "queue please", wait_idle=0)
            await self.terminal(sdk, task.id)
        self.assertEqual(self.timings, [(target["software"], 0, True)])
        self.assertEqual([call[1]["message"] for call in self.calls], ["queue please"])

    async def test_same_target_waits_while_another_chat_remains_independent(self):
        target = ref(conversation="busy-target")
        entered, release = self.gates[to_address(target)] = asyncio.Event(), asyncio.Event()
        async with self.sdk(ref(conversation="source")) as (sdk, _):
            _, first = await self.submit(sdk, target, "first", delivery="wait")
            await asyncio.wait_for(entered.wait(), 2)
            _, second = await self.submit(sdk, target, "second")
            _, other = await self.submit(sdk, ref(conversation="independent"), "other")
            self.assertEqual((await self.terminal(sdk, other.id)).status.state, TaskState.TASK_STATE_COMPLETED)
            self.assertEqual(self.entries.count((to_address(target), "first")), 1)
            self.assertNotIn((to_address(target), "second"), self.entries)
            release.set()
            await asyncio.gather(self.terminal(sdk, first.id), self.terminal(sdk, second.id))
        self.assertEqual(self.entries.count((to_address(target), "second")), 1)
        self.assertEqual(self.app.app.state.delivery_locks, {})

    async def test_delivery_timing_only_allows_busy_handoff_for_supported_insert(self):
        codex = ref(conversation="timing-target")
        workbuddy = ref(software="workbuddy", conversation="workbuddy-timing")
        async with self.sdk(ref(conversation="timing-source")) as (sdk, card):
            self.assertIn(DELIVERY_TIMING_SKILL_ID, [skill.id for skill in card.skills])
            for target, options in ((codex, {}), (codex, {"delivery": "wait"}),
                                    (codex, {"wait_idle": 1}), (workbuddy, {"delivery": "insert"})):
                _, task = await self.submit(sdk, target, **options)
                self.assertEqual((await self.terminal(sdk, task.id)).status.state, TaskState.TASK_STATE_COMPLETED)
        self.assertEqual(self.timings, [("codex", 0, True), ("codex", 2, False),
                                       ("codex", 1, False), ("workbuddy", 2, False)])
        self.assertTrue(all(set(payload) == {"source", "source_conversation", "message"}
                            for _, payload, _ in self.calls))

    async def test_wait_selection_crosses_v2_device_channel_and_old_receivers_cannot_use_it(self):
        source = ref(conversation="origin")
        target = ref("phone", "minis", "destination")
        path = "/devices/phone/next?wait=2&policy=2&native_chat_protocol=2"
        async with self.sdk(source) as (sdk, _), self.http("phone", public=True) as device:
            _, old_task = await self.submit(sdk, target, delivery="wait")
            old_poll = await device.get(path)
            self.assertEqual(old_poll.json()["state"], "empty")
            old_receipt = MessageToDict((await self.terminal(sdk, old_task.id)).metadata)["collaboration_receipt"]
            self.assertEqual(old_receipt["state"], "not_sent")
            denied = await device.post("/devices/phone/authorize", json={"delivery_id": old_task.id})
            self.assertEqual(denied.status_code, 403)

            _, task = await self.submit(sdk, target, delivery="wait")
            offered = (await device.get(path + "&wait_delivery=1")).json()
            self.assertEqual((offered["delivery_id"], offered["wait_idle"]), (task.id, 2))
            self.assertEqual(set(offered["message"]), {"source", "source_conversation", "message"})
            allowed = await device.post("/devices/phone/authorize", json={"delivery_id": task.id})
            self.assertEqual(allowed.status_code, 200)
            self.assertEqual(allowed.json()["wait_idle"], 2)
            acknowledged = await device.post("/devices/phone/ack", json={
                "delivery_id": task.id, "state": "accepted", "scheduled_task_id": "fixture-job",
                "receipt": {"state": "queued", "stage": "minis_scheduler", "native_id": "fixture-job"},
            })
            self.assertEqual(acknowledged.status_code, 200)
            receipt = MessageToDict((await self.terminal(sdk, task.id)).metadata)["collaboration_receipt"]
            self.assertEqual(receipt["state"], "queued")

    async def test_body_and_sdk_metadata_cannot_replace_authenticated_source(self):
        source = ref("phone", "minis", "source-one")
        async with self.sdk(source, "phone", public=True) as (sdk, _):
            with self.assertRaises(Exception):
                await self.submit(sdk, ref(conversation="target"), claimed=ref("phone", "minis", "sibling"))
        async with self.sdk(None, "phone", public=True) as (sdk, _):
            with self.assertRaises(Exception):
                await self.submit(sdk, ref(conversation="target"), claimed=source)
        self.assertEqual(self.calls, [])

    async def test_device_local_and_old_chat_credentials_keep_separate_scopes(self):
        path = NATIVE_PATH + "/.well-known/agent-card.json"
        for token, origin, options in (
            ("phone", ref(), {"public": True}),
            ("phone", ref("phone", "unsupported.host"), {"public": True}),
            ("local", ref(), {"remote": True}),
            ("local", ref(), {"extra": {"X-Forwarded-Proto": "https"}}),
            ("chat", ref(conversation="sibling"), {}),
        ):
            async with self.http(token, origin, **options) as http:
                self.assertEqual((await http.get(path)).status_code, 403)
        async with self.http("chat", self.old_local) as http:
            self.assertEqual((await http.get(path)).status_code, 200)
        async with self.http() as http:
            self.assertEqual((await http.get(path)).status_code, 401)

    async def test_native_endpoint_rejects_external_connectors_and_extra_execution_fields(self):
        async with self.sdk(ref(conversation="source")) as (sdk, _):
            for target in (ref("unpaired"), ref(software="a2a"), ref(software="arbitrary.module"),
                           {**ref(conversation="target"), "url": "https://untrusted.example/agent"},
                           {**ref(conversation="target"), "command": "ignored"}):
                with self.assertRaises(Exception):
                    await self.submit(sdk, target)
        self.assertEqual(self.calls, [])

    async def test_final_handoff_rechecks_pairing_and_consumes_permit_once(self):
        source = ref("phone", "minis", "source")
        target = ref(conversation="target")
        entered, release = self.gates[to_address(target)] = asyncio.Event(), asyncio.Event()
        async with self.sdk(source, "phone", public=True) as (sdk, _):
            _, task = await self.submit(sdk, target)
            await asyncio.wait_for(entered.wait(), 2)
            self.app.app.state.policy.local["a2a"]["device_tokens"].pop("phone")
            release.set()
            with self.assertRaises(Exception):
                await sdk.get_task(GetTaskRequest(id=task.id))
            async with asyncio.timeout(3):
                while self.mailbox.row(task.id)["receipt_state"] == "waiting":
                    await asyncio.sleep(.01)
            self.app.app.state.policy.local["a2a"]["device_tokens"]["phone"] = self.tokens["phone"]
            done = await self.terminal(sdk, task.id)
            receipt = MessageToDict(done.metadata)["collaboration_receipt"]
            self.assertEqual(receipt["state"], "not_sent")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.app.app.state.delivery_locks, {})

    async def test_duplicate_message_id_is_bound_to_source_target_and_body(self):
        source, target = ref(conversation="source"), ref(conversation="target")
        async with self.sdk(source) as (sdk, _):
            message_id, task = await self.submit(sdk, target)
            await self.terminal(sdk, task.id)
            await self.submit(sdk, target, message_id=message_id)
            for changed, body in ((ref(conversation="sibling-target"), "fixture message"), (target, "modified")):
                with self.assertRaises(Exception):
                    await self.submit(sdk, changed, body, message_id=message_id)
            with self.assertRaises(Exception):
                await self.submit(sdk, target, message_id=message_id, delivery="wait")
        self.assertEqual(len(self.calls), 1)

    async def test_directory_query_is_authenticated_native_and_strips_previews(self):
        source = ref(conversation="source")
        found = {**ref(conversation="matching-target"), "title": "math", "preview": "private body"}
        adapter = type("Adapter", (), {"find_chats": AsyncMock(return_value={"chats": [found], "complete": True})})()
        with patch("host_adapters.get_adapter", return_value=adapter):
            async with self.http("local", source) as http:
                response = await http.post("/collaboration/chats/find", json={"device_id": "pc", "software": "codex", "query": "math"})
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("preview", response.json()["chats"][0])
                adapter.find_chats.assert_awaited_once_with("math")
                response = await http.post("/collaboration/chats/find", json={"device_id": "pc", "software": "codex", "query": "math", "command": "ignored"})
                self.assertEqual(response.status_code, 400)
            async with self.http() as http:
                self.assertEqual((await http.post("/collaboration/chats/find", json={})).status_code, 401)

    async def test_remote_directory_uses_authenticated_device_control_channel(self):
        async with self.http("phone", public=True) as device:
            self.assertEqual((await device.get("/devices/phone/next?wait=0&policy=2&native_chat_protocol=2")).json()["state"], "empty")
            async with self.http("local", ref(conversation="source")) as origin:
                pending = asyncio.create_task(origin.post("/collaboration/chats/find", json={"device_id": "phone", "software": "minis", "query": "math"}))
                offered = (await device.get("/devices/phone/next?wait=2&policy=2&native_chat_protocol=2")).json()
                self.assertEqual(offered["state"], "control")
                self.assertEqual(offered["operation"], "find_chats")
                body = {"control_id": offered["control_id"], "operation": offered["operation"],
                        "result": {"chats": [{**ref("phone", "minis", "found"), "title": "math"}], "complete": False}}
                async with self.http("tablet", public=True) as other:
                    self.assertEqual((await other.post("/devices/phone/control/result", json=body)).status_code, 403)
                self.assertEqual((await device.post("/devices/phone/control/result", json=body)).status_code, 200)
                result = await asyncio.wait_for(pending, 3)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json()["chats"][0]["conversation_id"], "found")
                self.assertFalse(result.json()["complete"])

    async def test_new_pairing_key_authenticates_without_restart_and_preserves_existing_device(self):
        prepared = []
        device_id = issue(self.root, prepared.append, ready=lambda config: None)
        key = decode_key(prepared[0])
        self.assertEqual(key["base_url"], self.public)
        self.assertEqual(key["device_id"], device_id)
        self.tokens["new-device"] = key["token"]
        query = "?wait=0&policy=2&native_chat_protocol=2"
        async with self.http("new-device", public=True) as device, self.http("phone", public=True) as old:
            self.assertEqual((await device.get(f"/devices/{device_id}/next" + query)).json()["state"], "empty")
            self.assertEqual((await device.get("/devices/phone/next" + query)).status_code, 403)
            self.assertEqual((await old.get("/devices/phone/next" + query)).json()["state"], "empty")
            self.assertEqual((await device.get("/health")).json(), {"service": "ai-collaboration-a2a"})
            async with self.http("new-device", ref("phone", "minis", "spoofed"), public=True) as forged:
                reply = await forged.post("/collaboration/capabilities", json={"device_id": "pc", "software": "codex"})
                self.assertEqual(reply.status_code, 403)
            path = self.root / "local.json"
            path.write_text(json.dumps(self.local), encoding="utf8")
            self.assertEqual((await device.get(f"/devices/{device_id}/next" + query)).status_code, 401)
            self.assertEqual((await old.get("/devices/phone/next" + query)).status_code, 200)
        async with self.http("local") as manager:
            self.assertIs((await manager.get("/health")).json()["device_pairing_ready"], True)

    async def test_failed_key_copy_restores_device_configuration(self):
        config = self.root / "local.json"
        original = config.read_bytes()

        def copy_fails(_):
            raise OSError("fake clipboard failure")

        with self.assertRaises(PairingError):
            issue(self.root, copy_fails, ready=lambda current: None)
        self.assertEqual(config.read_bytes(), original)

    async def test_device_reply_and_notification_reuse_request_origin(self):
        target = ref("phone", "minis", "actual-receiver")
        sibling = ref("phone", "minis", "other-receiver")
        source = ref(conversation="original-sender")
        queue = DeviceQueue(self.mailbox)
        async with self.http("phone", public=True) as device:
            await device.get("/devices/phone/next?wait=0&policy=2&native_chat_protocol=2")
            address = self.mailbox.claim("legacy-task", to_address(target), target["conversation_id"],
                                         owner_of(source), "legacy-message", "native-fixture",
                                         source_ref=chat_ref(source), target_ref=chat_ref(target))
            queue.enqueue("phone", to_address(target), target["conversation_id"], "fixture legacy", "legacy-task", address, 30)
            offered = (await device.get("/devices/phone/next?wait=0&policy=2&native_chat_protocol=2")).json()
            self.assertEqual(offered["delivery_id"], "legacy-task")
            self.assertEqual((await device.post("/devices/phone/authorize", json={"delivery_id": "legacy-task"})).status_code, 200)
            body = {"address": address, "text": "result", "sender": target}
            self.assertEqual((await device.post("/devices/phone/reply", json=body)).status_code, 403)
        async with self.http("phone", sibling, public=True) as other, self.http("phone", target, public=True) as receiver:
            self.assertEqual((await other.post("/devices/phone/reply", json=body)).status_code, 403)
            self.assertEqual((await receiver.post("/devices/phone/reply", json=body)).status_code, 200)
        self.assertEqual(self.mailbox.row("legacy-task")["result"], "result")

        origin = ref("phone", "minis", "notification-origin")
        self.mailbox.claim("notice-task", to_address(source), source["conversation_id"], owner_of(origin),
                           "notice-message", "native-fixture", source_ref=chat_ref(origin), target_ref=chat_ref(source))
        self.mailbox.finish("notice-task", "done")
        notice = {"task_id": "notice-task", "notification_id": notice_id_for(origin, "notice-message"), "state": "accepted"}
        async with self.http("phone", sibling, public=True) as other, self.http("phone", origin, public=True) as owner:
            self.assertEqual((await other.post("/devices/phone/notification", json=notice)).status_code, 403)
            self.assertEqual((await owner.post("/devices/phone/notification", json=notice)).status_code, 200)

    async def test_restart_recovers_dynamic_tasks_from_the_shared_native_store(self):
        saved, finished = TemporaryTaskStore.save, asyncio.Event()

        async def interrupt_terminal_write(store, task, context):
            if task.status.state == TaskState.TASK_STATE_REJECTED:
                finished.set()
                return
            return await saved(store, task, context)

        self.native_result = {"state": "not_sent"}
        source = ref(conversation="dynamic-source")
        async with self.sdk(source) as (sdk, _):
            with patch.object(TemporaryTaskStore, "save", interrupt_terminal_write):
                _, task = await self.submit(sdk, ref(conversation="dynamic-target"))
                await asyncio.wait_for(finished.wait(), 3)
                self.assertEqual((await sdk.get_task(GetTaskRequest(id=task.id))).status.state, TaskState.TASK_STATE_WORKING)
        await self.life.__aexit__(None, None, None)
        self.app = create_app(self.root, "next-native-fixture", self.native)
        self.life = self.app.app.router.lifespan_context(self.app.app)
        await self.life.__aenter__()
        async with self.sdk(source) as (sdk, _):
            recovered = await self.terminal(sdk, task.id)
            self.assertEqual(recovered.status.state, TaskState.TASK_STATE_REJECTED)
            self.assertEqual(MessageToDict(recovered.metadata)["collaboration_receipt"]["state"], "not_sent")
        self.assertEqual(len(self.calls), 1)

    async def test_remote_opaque_source_can_send_only_as_its_own_device_and_receipts(self):
        from host_registry import NATIVE_SOFTWARE
        source = ref("phone", "fictional-only-on-phone", "source")
        self.assertNotIn(source["software"], NATIVE_SOFTWARE)
        async with self.sdk(source, "phone", public=True) as (sdk, _):
            message_id, task = await self.submit(sdk, ref(conversation="local-target"))
            done = await self.terminal(sdk, task.id)
            self.assertEqual(MessageToDict(done.metadata)["collaboration_receipt"]["state"], "accepted")
        self.assertEqual(self.calls[0][1]["source"], source["software"])
        self.assertEqual(self.calls[0][1]["source_conversation"], to_address(source))
        path = "/collaboration/receipts/" + message_id
        async with self.http("phone", source, public=True) as caller:
            self.assertEqual((await caller.get(path)).status_code, 200)
        async with self.http("phone", {**source, "conversation_id": "sibling"}, public=True) as caller:
            self.assertEqual((await caller.get(path)).status_code, 404)
        async with self.http("phone", ref(conversation="claimed-local"), public=True) as forged:
            self.assertEqual((await forged.get(NATIVE_PATH + "/.well-known/agent-card.json")).status_code, 403)
        async with self.http("local", ref(software=source["software"])) as local_unknown:
            self.assertEqual((await local_unknown.get(NATIVE_PATH + "/.well-known/agent-card.json")).status_code, 403)

    async def test_live_processing_is_optional_and_owned_by_the_original_sender(self):
        source = ref("phone", "minis", "progress-origin")
        target = ref(software="workbuddy", conversation="progress-target")
        async with self.sdk(source, "phone", public=True) as (sdk, _):
            message_id, task = await self.submit(sdk, target)
            await self.terminal(sdk, task.id)
        path = "/collaboration/receipts/" + message_id
        query = path + "?include_progress=1"
        check = AsyncMock(side_effect=[{"chat_state": "running", "progress": "processing"},
                                       {"chat_state": "running", "progress": "completed"},
                                       BridgeError("not available")])
        adapter = type("Adapter", (), {"observe_status": check})()
        with patch("host_adapters.get_adapter", return_value=adapter):
            async with self.http("phone", {**source, "conversation_id": "sibling"}, public=True) as other:
                self.assertEqual((await other.get(query)).status_code, 404)
            async with self.http("phone", source, public=True) as caller:
                original = (await caller.get(path)).json()
                self.assertEqual(original["state"], "accepted")
                check.assert_not_awaited()
                progress = (await caller.get(query)).json()
                self.assertEqual(progress, {**original, "chat_state": "running", "progress": "processing"})
                check.assert_awaited_once_with("progress-target", {"native_id": "fixture-native", "stage": "native_host",
                                                                  "delivery_id": task.id})
                self.assertEqual((await caller.get(query)).json(), {**original, "chat_state": "running", "progress": "completed"})
                self.assertEqual((await caller.get(query)).json(), original)
                self.assertEqual((await caller.get(path)).json(), original)
        self.assertEqual(len(self.calls), 1)

    async def test_capabilities_and_interface_schema_are_source_authenticated_and_public_only(self):
        source = ref(conversation="source")
        adapter = type("Adapter", (), {"capabilities": lambda this: {
            "software": "codex", "create_chat_supported": False, "current_chat_supported": True,
            "private_config": {"token": "synthetic-private-value"}}})()
        async with self.http("local", source) as caller:
            with patch("host_adapters.get_adapter", return_value=adapter):
                response = await caller.post("/collaboration/capabilities", json={"device_id": "pc", "software": "codex"})
            self.assertEqual(response.status_code, 200)
            self.assertIs(response.json()["create_chat_supported"], False)
            self.assertNotIn("private_config", response.json())
            schema = (await caller.get("/collaboration/interfaces")).json()
            self.assertEqual(schema["native_chat_protocol"], 2)
            self.assertEqual(schema["paths"]["capabilities"], "/collaboration/capabilities")
            for value in self.tokens.values():
                self.assertNotIn(value, json.dumps(schema))
            for data in ({"device_id": "unpaired", "software": "codex"},
                         {"device_id": "pc", "software": "module.command"},
                         {"device_id": "pc", "software": "a2a"},
                         {"device_id": "pc", "software": "codex", "command": "untrusted"}):
                self.assertEqual((await caller.post("/collaboration/capabilities", json=data)).status_code, 400)
            self.assertEqual((await caller.post("/collaboration/capabilities", json={"device_id": "pc", "software": "fictional-not-local"})).status_code, 409)
        for token, expected in ((None, 401), ("local", 403), ("tablet", 403)):
            async with self.http(token) as caller:
                self.assertEqual((await caller.post("/collaboration/capabilities", json={"device_id": "pc", "software": "codex"})).status_code, expected)
                self.assertEqual((await caller.get("/collaboration/interfaces")).status_code, expected)

    async def test_remote_only_registry_directory_capabilities_delivery_and_ack(self):
        import host_registry as registry
        import test_device_receiver as receiver_fixtures
        from device_receiver import Receiver
        software = "fictional-only-on-phone"
        target, source = ref("phone", software, "remote-target"), ref(conversation="source")
        remote_local = {"platform": "minis", "device_id": "phone", "network": {
            "base_url": self.public, "token": self.tokens["phone"], "native_chat_protocol": 2}}
        native_calls = []
        class RemoteAdapter:
            def __init__(self, local, name, peers=None, root=None):
                if local["device_id"] != "phone" or name != software:
                    raise AssertionError("only the remote device has this adapter")
            def current_chat(self, environ=None):
                raise AssertionError("receiver cannot infer its resident source")
            async def find_chats(self, query=""):
                return {"chats": [{**target, "title": "math", "preview": "synthetic-private-history"}], "complete": True}
            def verify_target(self, chat_id):
                return {**target, "conversation_id": chat_id, "exists": True}
            def capabilities(self):
                return {"software": software, "create_chat_supported": False, "find_chats_supported": True,
                        "private_config": {"token": "synthetic-private-value"}}
            def deliver(self, chat_id, text, message_id, source="", wait_idle=0, permit=None):
                native_calls.append((chat_id, message_id))
                return {"state": "accepted", "receipt": {"state": "accepted", "stage": "native_host", "native_id": "remote-native"}}
            def observe_status(self, chat_id, tracking):
                if chat_id != target["conversation_id"] or tracking.get("native_id") != "remote-native":
                    raise AssertionError("must observe the accepted native request")
                return {"chat_state": "running", "progress": "completed", "preview": "synthetic-private-history"}
        @contextmanager
        def remote_registry():
            with registry._LOCK:
                adapters, names = dict(registry._ADAPTERS), set(registry.NATIVE_SOFTWARE)
            try:
                registry.register_adapter(software, RemoteAdapter, ["FICTIONAL_REMOTE_SESSION_ID"])
                yield
            finally:
                with registry._LOCK:
                    registry._ADAPTERS.clear()
                    registry._ADAPTERS.update(adapters)
                    registry.NATIVE_SOFTWARE.clear()
                    registry.NATIVE_SOFTWARE.update(names)
        self.assertNotIn(software, registry.NATIVE_SOFTWARE)
        opener = receiver_fixtures.FakeOpener()
        remote = Receiver(self.root / "remote", remote_local, [], opener=opener)
        blocked = AssertionError("central must never load a remote software adapter")
        async with self.http("phone", public=True) as phone, self.http("local", source) as caller:
            await phone.get("/devices/phone/next?wait=0&policy=2&native_chat_protocol=2")
            async def query(path, data):
                self.assertNotIn(software, registry.NATIVE_SOFTWARE)
                with patch("host_adapters.get_adapter", side_effect=blocked):
                    pending = asyncio.create_task(caller.post(path, json=data))
                    request = (await phone.get("/devices/phone/next?wait=2&policy=2&native_chat_protocol=2")).json()
                self.assertEqual(request["state"], "control")
                with remote_registry():
                    await asyncio.to_thread(remote.process_control, request)
                self.assertNotIn(software, registry.NATIVE_SOFTWARE)
                body = json.loads(opener.requests[-1][0].data)
                with patch("host_adapters.get_adapter", side_effect=blocked):
                    self.assertEqual((await phone.post("/devices/phone/control/result", json=body)).status_code, 200)
                    return await pending
            directory = await query("/collaboration/chats/find", {"device_id": "phone", "software": software, "query": "math"})
            self.assertEqual(directory.status_code, 200)
            self.assertEqual(directory.json()["chats"][0]["conversation_id"], target["conversation_id"])
            self.assertNotIn("preview", directory.json()["chats"][0])
            capabilities = await query("/collaboration/capabilities", {"device_id": "phone", "software": software})
            self.assertEqual(capabilities.status_code, 200)
            self.assertEqual(capabilities.json()["software"], software)
            self.assertIs(capabilities.json()["create_chat_supported"], False)
            self.assertNotIn("private_config", capabilities.json())
            async with self.sdk(source) as (sdk, _):
                with patch("host_adapters.get_adapter", side_effect=blocked):
                    message_id, task = await self.submit(sdk, target)
                    delivery = (await phone.get("/devices/phone/next?wait=2&policy=2&native_chat_protocol=2")).json()
                    authorization = await phone.post("/devices/phone/authorize", json={"delivery_id": delivery["delivery_id"]})
                self.assertEqual(authorization.status_code, 200)
                opener.responses = [authorization.json(), {"state": "accepted"}]
                with remote_registry():
                    self.assertEqual((await asyncio.to_thread(remote.process, delivery))["state"], "accepted")
                self.assertNotIn(software, registry.NATIVE_SOFTWARE)
                acknowledgement = json.loads(opener.requests[-1][0].data)
                with patch("host_adapters.get_adapter", side_effect=blocked):
                    self.assertEqual((await phone.post("/devices/phone/ack", json=acknowledgement)).status_code, 200)
                    done = await self.terminal(sdk, task.id)
                self.assertEqual(MessageToDict(done.metadata)["collaboration_receipt"]["state"], "accepted")
                path = "/collaboration/receipts/" + message_id + "?include_progress=1"
                original = (await caller.get(path)).json()  # The old poll did not offer status queries.
                self.assertEqual(original["state"], "accepted")
                self.assertNotIn("chat_state", original)
                poll = "/devices/phone/next?policy=2&native_chat_protocol=2&status_query=1"
                await phone.get(poll + "&wait=0")
                with patch("host_adapters.get_adapter", side_effect=blocked):
                    pending = asyncio.create_task(caller.get(path))
                    observation = (await phone.get(poll + "&wait=2")).json()
                self.assertEqual(observation["operation"], "observe_status")
                with remote_registry():
                    await asyncio.to_thread(remote.process_control, observation)
                body = json.loads(opener.requests[-1][0].data)
                self.assertNotIn("preview", body["result"])
                self.assertEqual((await phone.post("/devices/phone/control/result", json=body)).status_code, 200)
                self.assertEqual((await pending).json(), {**original, "chat_state": "running", "progress": "completed"})
            self.assertEqual(native_calls, [(target["conversation_id"], task.id)])
        self.assertNotIn(software, registry.NATIVE_SOFTWARE)


if __name__ == "__main__":
    unittest.main()
