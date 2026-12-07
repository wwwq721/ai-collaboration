"""Real native-v2 clients and SDK against ASGI, with synthetic host boundaries."""
import asyncio
from contextlib import contextmanager, redirect_stdout
import copy
import io
import json
import logging
import os
from pathlib import Path
import platform
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from urllib.error import HTTPError
import uuid

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import a2a_client
import send
from a2a_server import create_app
from a2a_state import Mailbox
from chat_address import NATIVE_PATH, ORIGIN_HEADER, from_address, peer_from_ref, ref_dict, to_address
from collaboration_client import central_peer
from delivery_ticket import text_hash
from host_adapters import NativeAdapter
from managed_bridge import owner_of
from message_delivery import DELIVERY_TIMING_SKILL_ID
from result_watcher import PendingResults, ResultWatcher
from workbuddy import BridgeError


REAL_HTTP = httpx.AsyncClient
IDENTITY_FIELDS = ("CODEX_THREAD_ID", "CODEBUDDY_SESSION_ID", "MINIS_CHAT_SESSION_ID")


def chat(conversation, device="fixture-pc", software="codex"):
    return {"device_id": device, "software": software, "conversation_id": conversation}


def metadata_on_wire(value):
    """Read actual serialized SDK metadata, independent of RPC envelope version."""
    if isinstance(value, dict):
        metadata = value.get("metadata")
        if isinstance(metadata, dict) and "collaboration_target" in metadata:
            return metadata
        for child in value.values():
            found = metadata_on_wire(child)
            if found is not None:
                return found
    elif isinstance(value, list):
        for child in value:
            found = metadata_on_wire(child)
            if found is not None:
                return found
    return None


class NativeClientIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        logging.getLogger("a2a.server.agent_execution.active_task").setLevel(logging.CRITICAL)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.token = "native-client-synthetic-local-key-" * 3
        self.local = {"machine_name": platform.node(), "device_id": "fixture-pc", "a2a": {
            "tokens": {"local": self.token}, "device_tokens": {}, "native_chat_protocol": 2,
            "idle_wait_seconds": 1, "delivery_timeout": 1, "task_timeout": 2, "port": 8788,
        }}
        (self.root / "local.json").write_text(json.dumps(self.local), encoding="utf8")
        self.book_path = self.root / "peers.json"
        self.book_path.write_text(json.dumps({"version": 1, "peers": {}}), encoding="utf8")
        self.original_book = self.book_path.read_bytes()
        self.calls, self.wire, self.native_reads, self.launches = [], [], [], []
        self.codex_created_id = None

        # Keep current_chat and verify_target real. Only the final native read
        # is substituted, so the test never reads a real host or real config.
        def native_status(adapter, peer, mode):
            self.assertEqual(mode, "status")
            self.native_reads.append(ref_dict(peer))
            return {"state": "idle", "exists": True}

        self.enterContext(patch.object(NativeAdapter, "_worker_sync", autospec=True, side_effect=native_status))
        self.app = create_app(self.root, "native-client-fixture", self.native)
        self.life = self.app.app.router.lifespan_context(self.app.app)
        await self.life.__aenter__()
        self.mailbox, self.pending = Mailbox(self.root), PendingResults(self.root)
        self.enterContext(patch("a2a_client.httpx.AsyncClient", side_effect=self.http_factory))

    async def asyncTearDown(self):
        await self.life.__aexit__(None, None, None)

    @contextmanager
    def host(self, source):
        values = dict.fromkeys(IDENTITY_FIELDS, "")
        values["CODEX_THREAD_ID"] = source["conversation_id"]
        with patch.dict(os.environ, values):
            yield

    async def capture(self, request):
        body = await request.aread()
        self.wire.append({"method": request.method, "path": request.url.path, "url": str(request.url),
                          "origin": request.headers.get(ORIGIN_HEADER),
                          "authorization": request.headers.get("Authorization"),
                          "body": json.loads(body) if body else None})

    def http_factory(self, **options):
        options["transport"] = httpx.ASGITransport(app=self.app)
        options["event_hooks"] = {"request": [self.capture]}
        return REAL_HTTP(**options)

    async def native(self, root, local, alias, text, task_id, wait, *, permit):
        target = peer_from_ref(from_address(alias))
        proof = {**permit, "target": target, "message_id": task_id, "text_hash": text_hash(text)}
        async with REAL_HTTP(transport=httpx.ASGITransport(app=self.app), base_url="http://127.0.0.1:8788") as client:
            if (await client.post("/collaboration/consume", json=proof)).status_code != 200:
                raise BridgeError("synthetic native handoff rejected")
        self.calls.append({"target": ref_dict(target), "payload": json.loads(text), "task_id": task_id})
        receipt = {"state": "accepted", "stage": "native_host", "native_id": "synthetic-native"}
        if permit.get("operation") == "create_chat" and target["software"] == "codex":
            await asyncio.sleep(.1)
            receipt["created_conversation_id"] = self.codex_created_id
        return {"state": "accepted", "receipt": receipt}

    def request(self, source, target, *, mode="send", body="fixture message", message_id=None, task_id=None):
        return {"root": str(self.root), "local": self.local,
                "peer": central_peer(self.local, peer_from_ref(target)),
                "origin": peer_from_ref(source), "source": source["conversation_id"],
                "mode": mode, "text": body, "message_id": message_id or str(uuid.uuid4()),
                "task_id": task_id, "token": "", "timeout": 0, "proxy_url": None,
                "background": mode == "send", "message_mode": True}

    async def settled(self, request):
        async with asyncio.timeout(5):
            while True:
                job = self.pending.get(request["message_id"])
                receipt = await a2a_client.query_receipt(request, job)
                if receipt["state"] != "waiting":
                    self.pending.record_receipt(job["id"], receipt)
                    return job, receipt
                await asyncio.sleep(.02)

    def sends_on_wire(self):
        return [(entry, metadata_on_wire(entry["body"])) for entry in self.wire
                if metadata_on_wire(entry["body"]) is not None]

    async def test_explicit_queue_survives_cli_and_native_protocol(self):
        source, target = chat("queue-source"), chat("queue-target")
        with self.host(source), self.bridge_subprocess():
            await asyncio.to_thread(send.run, {"to": to_address(target), "text": "queue", "queue": True}, self.root)
            _, receipt = await self.settled(self.launches[0]["request"])
        self.assertEqual(receipt["state"], "accepted")
        self.assertEqual(len(self.sends_on_wire()), 1)
        self.assertEqual(self.sends_on_wire()[0][1]["collaboration_wait_idle"], 0)

    def bridge_subprocess(self, root=None):
        """Run the actual child payload in this test's ASGI-capable event loop."""
        loop = asyncio.get_running_loop()
        sdk_path = (Path(root) if root is not None else self.root) / ".a2a-env" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        sdk_path.parent.mkdir(parents=True)
        sdk_path.write_bytes(b"synthetic test placeholder; never executed")

        def execute(command, **options):
            self.assertEqual(Path(command[0]), sdk_path)
            request = json.loads(options["input"])
            self.launches.append({"request": request, "env": options.get("env")})

            async def child():
                if options.get("env") is None:
                    return await a2a_client.exchange(request)
                with patch.dict(os.environ, options["env"], clear=True):
                    return await a2a_client.exchange(request)

            result = asyncio.run_coroutine_threadsafe(child(), loop).result(10)
            return SimpleNamespace(returncode=0, stdout=json.dumps(result), stderr="")

        return patch("a2a_transport.subprocess.run", side_effect=execute)

    def bridge_directory(self):
        """Carry the real urllib discovery request through the real ASGI route."""
        loop = asyncio.get_running_loop()

        async def query(request):
            async with REAL_HTTP(transport=httpx.ASGITransport(app=self.app), event_hooks={"request": [self.capture]}) as client:
                return await client.request(request.get_method(), request.full_url,
                                            headers=dict(request.header_items()), content=request.data)

        class Opener:
            def open(opener, request, timeout):
                response = asyncio.run_coroutine_threadsafe(query(request), loop).result(10)
                if response.status_code >= 400:
                    raise HTTPError(request.full_url, response.status_code, "synthetic HTTP refusal", {}, None)
                return io.BytesIO(response.content)

        return patch("collaboration_client.build_opener", return_value=Opener())

    async def test_two_field_send_works_with_empty_peers_and_real_source_verification(self):
        source, target = chat("new-unregistered-source"), chat("existing-unregistered-target")
        self.assertEqual(send.load_config(self.root)[1], {})
        body = "  literal body\r\n\"quoted\" \\ 数学  "
        with self.host(source), self.bridge_subprocess():
            result = await asyncio.to_thread(send.run, {"to": to_address(target), "text": body}, self.root)
            request = self.launches[0]["request"]
            _, receipt = await self.settled(request)
        self.assertIn(result["state"], {"waiting", "accepted"})
        self.assertEqual(receipt["state"], "accepted")
        self.assertEqual(ref_dict(request["origin"]), source)
        self.assertEqual(request["peer"]["url"], "http://127.0.0.1:8788" + NATIVE_PATH)
        self.assertTrue(request["peer"]["native_chat"])
        self.assertIn(source, self.native_reads)
        self.assertEqual(self.calls[0]["target"], target)
        self.assertEqual(self.calls[0]["payload"]["message"], body)
        self.assertEqual(self.calls[0]["payload"]["source_conversation"], to_address(source))
        self.assertEqual(self.book_path.read_bytes(), self.original_book)
        wire = self.sends_on_wire()
        self.assertEqual(len(wire), 1)
        self.assertEqual(wire[0][0]["origin"], to_address(source))
        self.assertEqual(wire[0][0]["authorization"], "Bearer " + self.token)
        self.assertEqual(wire[0][1]["collaboration_target"], target)
        self.assertEqual(wire[0][1]["collaboration_mode"], "message")

    async def test_cli_wait_reaches_server_as_metadata_and_preserves_three_business_fields(self):
        source, target = chat("wait-cli-source"), chat("wait-cli-target")
        real_run = send.run
        output = io.StringIO()
        argv = ["send.py", to_address(target), "body", "--delivery", "wait"]
        with self.host(source), self.bridge_subprocess(), \
             patch("send.run", side_effect=lambda request: real_run(request, self.root)), \
             patch.object(sys, "argv", argv), redirect_stdout(output):
            self.assertEqual(await asyncio.to_thread(send.main), 0)
            _, receipt = await self.settled(self.launches[0]["request"])
        self.assertEqual(receipt["state"], "accepted")
        self.assertEqual(self.sends_on_wire()[0][1]["collaboration_delivery"], "wait")
        self.assertEqual(set(self.calls[0]["payload"]), {"source", "source_conversation", "message"})

    async def test_two_field_side_chat_send_reverifies_its_origin_in_the_sdk_client(self):
        source, target = chat("saved-side-source"), chat("other-original-chat")

        def read_native_status(adapter, peer, mode):
            if ref_dict(peer) == source:
                raise BridgeError("legacy Codex pipe unavailable")
            return {"state": "idle"}

        with self.host(source), self.bridge_subprocess(), \
             patch.object(NativeAdapter, "_worker_sync", new=read_native_status), \
             patch.object(NativeAdapter, "_verified_codex_cli", autospec=True) as verify:
            await asyncio.to_thread(send.run, {"to": to_address(target), "text": "side chat message"}, self.root)
            _, receipt = await self.settled(self.launches[0]["request"])
        self.assertEqual(receipt["state"], "accepted")
        self.assertEqual([call.args[-1] for call in verify.await_args_list], [source["conversation_id"]] * 2)
        self.assertEqual(self.calls[0]["payload"]["source_conversation"], to_address(source))

    async def test_timing_option_refused_before_send_when_server_lacks_support(self):
        source, target = chat("wait-source"), chat("old-server-target")
        request = {**self.request(source, target), "delivery": "wait"}
        original = a2a_client.A2ACardResolver.get_agent_card

        async def old_card(resolver):
            card = await original(resolver)
            for index, skill in enumerate(card.skills):
                if skill.id == DELIVERY_TIMING_SKILL_ID:
                    del card.skills[index]
                    break
            return card

        with self.host(source), patch.object(a2a_client.A2ACardResolver, "get_agent_card", old_card):
            with self.assertRaisesRegex(ValueError, "尚未接入可选投递方式"):
                await a2a_client.exchange(request)
        self.assertEqual(self.sends_on_wire(), [])
        self.assertEqual(self.calls, [])

    async def test_actual_client_reverifies_host_and_refuses_a_prepared_sibling(self):
        prepared, actual = chat("prepared-source"), chat("actual-source")
        request = self.request(prepared, chat("target"))
        with self.host(actual), self.assertRaises(ValueError):
            await a2a_client.exchange(request)
        self.assertIn(actual, self.native_reads)
        self.assertEqual(self.sends_on_wire(), [])
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.pending.get(request["message_id"]))

    async def test_per_call_context_reaches_client_child_without_using_parent_chat(self):
        source, parent_source, target = chat("per-call-source"), chat("different-parent-source"), chat("target")
        with self.host(parent_source), self.bridge_subprocess():
            await asyncio.to_thread(send.run, {"to": to_address(target), "text": "per-call body"}, self.root,
                                    sender_context={"CODEX_THREAD_ID": source["conversation_id"]})
            self.assertEqual(os.environ["CODEX_THREAD_ID"], parent_source["conversation_id"])
            launch = self.launches[0]
            await self.settled(launch["request"])
        self.assertEqual(launch["env"]["CODEX_THREAD_ID"], source["conversation_id"])
        self.assertEqual(ref_dict(launch["request"]["origin"]), source)
        self.assertEqual(self.calls[0]["payload"]["source_conversation"], to_address(source))
        self.assertNotIn(parent_source, self.native_reads)
        self.assertEqual(self.sends_on_wire()[0][0]["origin"], to_address(source))

    async def test_same_endpoint_keeps_source_and_target_task_owners_distinct(self):
        first_source, second_source = chat("source-one"), chat("source-two")
        first_target, second_target = chat("target-one"), chat("target-two")
        first, second = self.request(first_source, first_target), self.request(second_source, second_target)
        for source, request in ((first_source, first), (second_source, second)):
            with self.host(source):
                await a2a_client.exchange(request)
                _, receipt = await self.settled(request)
            self.assertEqual(receipt["state"], "accepted")
        first_job, second_job = self.pending.get(first["message_id"]), self.pending.get(second["message_id"])
        self.assertNotEqual(first_job["task_id"], second_job["task_id"])
        self.assertEqual(first["peer"]["url"], second["peer"]["url"])
        own = self.request(first_source, second_target, mode="task-status", task_id=first_job["task_id"])
        foreign = self.request(second_source, first_target, mode="task-status", task_id=first_job["task_id"])
        with self.host(first_source):
            self.assertEqual((await a2a_client.exchange(own))["state"], "completed")
        with self.host(second_source):
            self.assertEqual((await a2a_client.exchange(foreign))["state"], "expired")
        self.assertCountEqual([(call["payload"]["source_conversation"], call["target"]["conversation_id"]) for call in self.calls],
                              [(to_address(first_source), first_target["conversation_id"]),
                               (to_address(second_source), second_target["conversation_id"])])
        self.assertEqual(self.mailbox.row(first_job["task_id"])["owner"], owner_of(first_source))

    async def test_status_queries_only_this_source_latest_message_without_new_send(self):
        first_source, second_source, target = chat("first-source"), chat("second-source"), chat("shared-target")
        first, second = self.request(first_source, target), self.request(second_source, target)
        for source, request in ((first_source, first), (second_source, second)):
            with self.host(source):
                await a2a_client.exchange(request)
                await self.settled(request)
        before = len(self.calls)
        self.wire.clear()
        with self.host(first_source):
            result = await a2a_client.exchange(self.request(first_source, target, mode="status"))
        self.assertEqual(result["state"], "accepted")
        reads = [entry for entry in self.wire if entry["path"].startswith("/collaboration/receipts/")]
        self.assertEqual([(entry["path"], entry["origin"]) for entry in reads],
                         [("/collaboration/receipts/" + first["message_id"], to_address(first_source))])
        self.assertEqual(self.sends_on_wire(), [])
        self.wire.clear()
        with self.host(chat("never-sent-source")):
            ready = await a2a_client.exchange(self.request(chat("never-sent-source"), target, mode="status"))
        self.assertEqual(ready["state"], "ready")
        self.assertFalse(any(entry["path"].startswith("/collaboration/receipts/") for entry in self.wire))
        self.assertEqual(len(self.calls), before)

    async def test_background_dynamic_receipt_uses_saved_origin_with_empty_snapshot(self):
        source, target = chat("saved-origin"), chat("dynamic-target")
        request = self.request(source, target)
        with self.host(source):
            await a2a_client.exchange(request)
            job, _ = await self.settled(request)
        self.assertTrue(job["peer"]["native_chat"])
        watcher = ResultWatcher(self.root, self.local, {}, deliver=AsyncMock())
        self.wire.clear()
        self.native_reads.clear()
        before = len(self.calls)
        with self.host(chat("unrelated-current-host")):
            receipt = await watcher._query_message(job)
        self.assertEqual(receipt["state"], "accepted")
        reads = [entry for entry in self.wire if entry["path"].startswith("/collaboration/receipts/")]
        self.assertEqual(len(reads), 1)
        self.assertEqual(reads[0]["origin"], to_address(source))
        self.assertEqual(reads[0]["authorization"], "Bearer " + self.token)
        self.assertEqual(self.native_reads, [])
        self.assertEqual(len(self.calls), before)
        watcher.deliver.assert_not_called()
        self.assertEqual(self.book_path.read_bytes(), self.original_book)

    async def test_ambiguous_or_incomplete_directory_returns_addresses_without_sending(self):
        source = chat("directory-source")
        candidates = [{**chat("match-one"), "title": "math", "preview": "not returned"},
                      {**chat("match-two"), "title": "math"}]
        results = [{"chats": candidates, "complete": True}, {"chats": candidates[:1], "complete": False}]
        finder = AsyncMock(side_effect=copy.deepcopy(results))
        with self.host(source), self.bridge_directory(), patch.object(NativeAdapter, "find_chats", finder), \
             patch("a2a_transport.invoke") as transport:
            for expected, count in (("ambiguous_target", 2), ("directory_incomplete", 1)):
                with self.assertRaises(send.TargetChoice) as caught:
                    await asyncio.to_thread(send.run, {"to": "fixture-pc/codex/math", "text": "do not send"}, self.root)
                self.assertEqual(caught.exception.code, expected)
                self.assertEqual(len(caught.exception.choices), count)
                self.assertTrue(all(from_address(choice["target"])["device_id"] == "fixture-pc"
                                    for choice in caught.exception.choices))
            transport.assert_not_called()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.sends_on_wire(), [])
        self.assertEqual(self.book_path.read_bytes(), self.original_book)
        queries = [entry for entry in self.wire if entry["path"] == "/collaboration/chats/find"]
        self.assertEqual(len(queries), 2)
        self.assertTrue(all(entry["origin"] == to_address(source) for entry in queries))
        with self.mailbox.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM replies").fetchone()[0], 0)
        with self.pending.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM pending_results").fetchone()[0], 0)

    async def test_cli_preserves_directory_choices_and_error_code(self):
        source = chat("cli-directory-source")
        candidates = [{**chat("same-title-one"), "title": "math"}, {**chat("same-title-two"), "title": "math"}]
        finder = AsyncMock(return_value={"chats": candidates, "complete": True})
        real_run = send.run
        output = io.StringIO()
        with self.host(source), self.bridge_directory(), patch.object(NativeAdapter, "find_chats", finder), \
             patch("send.run", side_effect=lambda request: real_run(request, self.root)), \
             patch.object(sys, "argv", ["send.py", "fixture-pc/codex/math", "do not send"]), redirect_stdout(output):
            status = await asyncio.to_thread(send.main)
        self.assertEqual(status, 2)
        result = json.loads(output.getvalue())
        self.assertEqual(result["state"], "not_sent")
        self.assertEqual(result["code"], "ambiguous_target")
        self.assertEqual({choice["target"] for choice in result["choices"]}, {to_address(candidate) for candidate in candidates})
        self.assertEqual(self.calls, [])
        self.assertEqual(self.book_path.read_bytes(), self.original_book)


    async def test_software_title_with_empty_book_uses_native_directory(self):
        source, target = chat("directory-empty-source"), chat("never-registered-chat")
        finder = AsyncMock(return_value={"chats": [{**target, "title": "math"}], "complete": True})
        with self.host(source), self.bridge_directory(), self.bridge_subprocess(), \
             patch.object(NativeAdapter, "find_chats", finder):
            await asyncio.to_thread(send.run, {"to": "codex/math", "text": "title route body"}, self.root)
            _, receipt = await self.settled(self.launches[0]["request"])
        self.assertEqual(receipt["state"], "accepted")
        self.assertEqual(self.calls[0]["target"], target)
        self.assertEqual(self.book_path.read_bytes(), self.original_book)

    async def test_explicit_create_queries_target_capability_before_one_sdk_send(self):
        source = chat("create-source")
        with self.host(source), self.bridge_directory(), self.bridge_subprocess():
            await asyncio.to_thread(send.run, {"to": "new:workbuddy", "text": "first message"}, self.root)
            request = self.launches[0]["request"]
            _, receipt = await self.settled(request)
        self.assertEqual(receipt["state"], "accepted")
        target = ref_dict(request["peer"])
        self.assertEqual((target["device_id"], target["software"]), ("fixture-pc", "workbuddy"))
        self.assertTrue(request["peer"]["create_chat"])
        self.assertEqual(self.calls[0]["target"], target)
        caps = [entry for entry in self.wire if entry["path"] == "/collaboration/capabilities"]
        self.assertEqual(len(caps), 1)
        self.assertEqual(caps[0]["origin"], to_address(source))
        self.assertEqual(len(self.sends_on_wire()), 1)
        self.assertTrue(self.sends_on_wire()[0][1]["collaboration_create"])
        self.assertEqual(self.book_path.read_bytes(), self.original_book)

    async def test_codex_create_waits_for_host_address_and_status_can_use_only_message_id(self):
        source = chat("codex-create-source")
        self.codex_created_id = str(uuid.uuid4())
        expected_address = to_address(chat(self.codex_created_id))
        with self.host(source), self.bridge_directory(), self.bridge_subprocess(), \
             patch.object(NativeAdapter, "capabilities", return_value={
                 "software": "codex", "create_chat_supported": True,
                 "create_options": {"workspace": "project", "permission": ["read-only"], "model": True},
             }):
            result = await asyncio.to_thread(send.run, {
                "to": "new:codex", "text": "first message", "debug": True,
                "create_options": {"workspace": "Existing Project", "permission": "read-only",
                                   "model": "native-model"},
            }, self.root)
            status = await asyncio.to_thread(send.run, {
                "mode": "status", "lookup_id": result["message_id"],
            }, self.root)
        self.assertEqual(result["state"], "accepted")
        self.assertEqual(result["to"], expected_address)
        self.assertEqual(status["to"], expected_address)
        self.assertNotEqual(self.calls[0]["target"]["conversation_id"], self.codex_created_id)
        self.assertEqual(len(self.sends_on_wire()), 1)
        self.assertEqual(self.sends_on_wire()[0][1]["collaboration_create_options"],
                         {"workspace": "Existing Project", "permission": "read-only", "model": "native-model"})
        with self.host(chat("different-sender")):
            other = await asyncio.to_thread(send.run, {
                "mode": "status", "lookup_id": result["message_id"],
            }, self.root)
        self.assertEqual(other, {"state": "not_found"})

    async def test_unsupported_create_does_not_register_or_submit_a_message(self):
        source = chat("unsupported-create-source")
        with self.host(source), self.bridge_directory(), patch("a2a_transport.invoke") as transport:
            with self.assertRaises(send.TargetChoice) as caught:
                await asyncio.to_thread(send.run, {"to": "new:本机/minis", "text": "do not send"}, self.root)
        self.assertEqual(caught.exception.code, "create_unsupported")
        transport.assert_not_called()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.sends_on_wire(), [])
        self.assertEqual(self.book_path.read_bytes(), self.original_book)

    async def test_remote_create_preflight_needs_no_target_adapter_at_sender(self):
        source = chat("remote-create-source")
        capability = {"software": "future_app", "create_chat_supported": True,
                      "create_options": {"workspace": "project", "permission": ["read-only"]}}
        with patch("collaboration_client.native_request", return_value=capability) as query, \
             patch("host_adapters.get_adapter", side_effect=AssertionError("sender loaded remote adapter")):
            target = send.resolve_target(self.local, {}, "new:fixture-remote/future_app", peer_from_ref(source),
                                         create_options={"workspace": "Fixture", "permission": "read-only"})
        self.assertEqual(ref_dict(target)["software"], "future_app")
        self.assertEqual(ref_dict(target)["device_id"], "fixture-remote")
        self.assertTrue(target["create_chat"])
        self.assertEqual(target["create_options"], {"workspace": "Fixture", "permission": "read-only"})
        self.assertEqual(query.call_args.args[-2:], ("/collaboration/capabilities",
                                                    {"device_id": "fixture-remote", "software": "future_app"}))

    async def test_secondary_desktop_uses_network_v2_for_https_send_directory_and_saved_receipt(self):
        upstream = "https://fixture-upstream.example.test:18443"
        secondary_device = "fixture-secondary-desktop"
        device_key = "synthetic-secondary-device-key-" * 3
        # Rebuild only this fictional upstream with one device pairing. No
        # secondary host listener or local native receiving bridge is created.
        await self.life.__aexit__(None, None, None)
        self.local["a2a"]["device_tokens"][secondary_device] = device_key
        self.local["a2a"]["public_base_url"] = upstream
        (self.root / "local.json").write_text(json.dumps(self.local), encoding="utf8")
        self.app = create_app(self.root, "native-secondary-fixture", self.native)
        self.life = self.app.app.router.lifespan_context(self.app.app)
        await self.life.__aenter__()
        secondary_root = self.root / "fictional-secondary"
        secondary_root.mkdir()
        secondary = {"machine_name": platform.node(), "device_id": secondary_device, "platform": "windows",
                     "network": {"base_url": upstream, "token": device_key, "native_chat_protocol": 2}}
        (secondary_root / "local.json").write_text(json.dumps(secondary), encoding="utf8")
        (secondary_root / "peers.json").write_text(json.dumps({"version": 1, "peers": {}}), encoding="utf8")
        source = chat("secondary-source", device=secondary_device)
        target = chat("upstream-target")
        pending = PendingResults(secondary_root)
        finder = AsyncMock(return_value={"chats": [{**target, "title": "upstream math"}], "complete": True})
        with self.host(source), self.bridge_directory() as directory_builder, \
             patch("device_receiver.network_opener", return_value=directory_builder.return_value) as network, \
             self.bridge_subprocess(secondary_root), patch.object(NativeAdapter, "find_chats", finder):
            result = await asyncio.to_thread(send.run, {"to": "fixture-pc/codex/upstream math", "text": "secondary body"}, secondary_root)
            request = self.launches[0]["request"]
            async with asyncio.timeout(5):
                while True:
                    job = pending.get(request["message_id"])
                    receipt = await a2a_client.query_receipt(request, job)
                    if receipt["state"] != "waiting":
                        pending.record_receipt(job["id"], receipt)
                        break
                    await asyncio.sleep(.02)
        self.assertIn(result["state"], {"accepted", "queued", "waiting"})
        self.assertEqual(receipt["state"], "accepted")
        self.assertEqual(request["peer"]["url"], upstream + NATIVE_PATH)
        self.assertEqual(request["token"], device_key)
        self.assertEqual(ref_dict(request["origin"]), source)
        self.assertEqual(self.calls[0]["payload"]["source_conversation"], to_address(source))
        network.assert_called_once_with(secondary)
        directory = [entry for entry in self.wire if entry["path"] == "/collaboration/chats/find"]
        self.assertEqual(len(directory), 1)
        self.assertEqual(directory[0]["origin"], to_address(source))
        self.assertEqual(directory[0]["authorization"], "Bearer " + device_key)
        self.assertEqual(directory[0]["url"], upstream + "/collaboration/chats/find")
        watcher = ResultWatcher(secondary_root, secondary, {}, deliver=AsyncMock())
        self.native_reads.clear()
        self.wire.clear()
        with self.host(chat("unrelated-host")):
            self.assertEqual((await watcher._query_message(pending.get(request["message_id"]))) ["state"], "accepted")
        self.assertEqual(self.native_reads, [])
        reads = [entry for entry in self.wire if entry["path"].startswith("/collaboration/receipts/")]
        self.assertEqual(len(reads), 1)
        self.assertTrue(reads[0]["url"].startswith(upstream + "/collaboration/receipts/"))
        self.assertEqual(reads[0]["authorization"], "Bearer " + device_key)
        self.assertEqual(reads[0]["origin"], to_address(source))
        watcher.deliver.assert_not_called()


if __name__ == "__main__":
    unittest.main()
