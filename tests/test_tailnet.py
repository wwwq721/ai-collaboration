import json
import platform
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import AsyncExitStack
from ipaddress import IPv4Network
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from a2a_server import create_app
from chat_address import ORIGIN_HEADER, to_address
from device_receiver import Receiver
from managed_setup import enable_tailnet
from send import BridgeError, resolve_target, run
from tailnet import Authority, PEERS_PATH
from tailnet_client import PairedIPSyncTransport, backend_for, discover, probe, resolve_device


BASE = "https://desk.demo.ts.net:18444"
ADDRESS = ("127.0.0.1", 31120)


def state():
    return {"BackendState": "Running", "Self": {"ID": "nDesk", "DNSName": "desk.demo.ts.net."}, "Peer": {
        "phone": {"ID": "nPhone", "DNSName": "phone.demo.ts.net.", "Online": True},
        "other": {"ID": "nOther", "DNSName": "other.demo.ts.net.", "Online": True},
        "external": {"ID": "nShared", "DNSName": "foreign.other.ts.net.", "Online": True},
    }}


def ref(device, software, chat):
    return {"device_id": device, "software": software, "conversation_id": chat}


def settings():
    return {"machine_name": platform.node(), "device_id": "ts-nDesk",
            "network": {"mode": "tailnet"}, "a2a": {"native_chat_protocol": 2, "tokens": {}}}


def write_config(root, local):
    (root / "local.json").write_text(json.dumps(local), encoding="utf8")
    (root / "peers.json").write_text('{"version":1,"peers":{}}', encoding="utf8")


def fake_authority(local):
    def lookup(socket):
        if socket != f"{ADDRESS[0]}:{ADDRESS[1]}":
            raise BridgeError("no mapped connection")
        return {"Node": {"StableID": "nPhone", "Name": "phone.demo.ts.net."}}

    return Authority(local, reader=state, resolver=lookup)


class TailnetIdentity(unittest.TestCase):
    def test_requires_registered_socket_and_own_hostname(self):
        authority = fake_authority(settings())
        self.assertEqual(authority.authenticate(ADDRESS, "desk.demo.ts.net:18444"), "ts-nPhone")
        self.assertIsNone(authority.authenticate(("127.0.0.1", 31121), "desk.demo.ts.net:18444"))
        self.assertIsNone(authority.authenticate(ADDRESS, "other.demo.ts.net:18444"))
        self.assertFalse(authority.contains("ts-nShared"))

    def test_membership_refresh_removes_departed_device(self):
        now = [0]
        snapshot = state()
        authority = Authority(settings(), reader=lambda: snapshot, clock=lambda: now[0], resolver=lambda _: {
            "Node": {"StableID": "nPhone", "Name": "phone.demo.ts.net."}})
        self.assertEqual(authority.authenticate(ADDRESS, "desk.demo.ts.net:18444"), "ts-nPhone")
        del snapshot["Peer"]["phone"]
        now[0] = 6
        self.assertIsNone(authority.authenticate(ADDRESS, "desk.demo.ts.net:18444"))

    def test_setup_generates_own_id_and_keeps_verified_alias(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            local = settings()
            local["device_id"], local["network"] = "known-computer", {}
            local["a2a"]["port"] = 49185
            local["a2a"].update(tokens={"local": "l" * 32, "legacy": "x" * 32},
                                device_tokens={"old-phone": "d" * 32}, chat_tokens={"old": "c" * 32},
                                public_base_url="https://old.demo.ts.net")
            write_config(root, local)
            book = {"version": 1, "peers": {
                "old": {"device_id": "old-phone", "software": "minis", "conversation_id": "fixture"},
                "loopback": {"device_id": "known-computer", "software": "a2a", "url": "http://127.0.0.1:8788/agents/old"},
                "external": {"device_id": "service", "software": "a2a", "url": "https://example.test/agent"},
            }}
            (root / "peers.json").write_text(json.dumps(book), encoding="utf8")
            with patch("tailnet.read_status", side_effect=state):
                result = enable_tailnet(root)
                again = enable_tailnet(root)
            stored = json.loads((root / "local.json").read_text(encoding="utf8"))
            self.assertTrue(result["changed"])
            self.assertFalse(again["changed"])
            self.assertEqual(stored["device_id"], "ts-nDesk")
            self.assertEqual(stored["tailnet_alias"], "known-computer")
            self.assertEqual(stored["network"], {"mode": "tailnet", "tailnet_port": 18444})
            self.assertEqual(stored["a2a"]["tokens"], {"local": "l" * 32})
            self.assertTrue({"device_tokens", "chat_tokens", "public_base_url"}.isdisjoint(stored["a2a"]))
            self.assertEqual(json.loads((root / "peers.json").read_text(encoding="utf8"))["peers"],
                             {"external": book["peers"]["external"]})


class TailnetRouting(unittest.TestCase):
    def test_probe_accepts_backend_after_slow_tls_handshake(self):
        address = str(IPv4Network("100.64.0.0/10")[43])
        candidate = ("ts-nOther", "other.demo.ts.net", address, 18444)

        def slow_handshake(request):
            if request.extensions["timeout"]["connect"] < 6:
                raise httpx.ConnectTimeout("simulated TLS handshake timeout", request=request)
            return httpx.Response(200, json={"protocol": 2, "device_id": "ts-nOther",
                                            "caller_device_id": "ts-nDesk", "receivers": {}})

        def transport(name, port, ip):
            return PairedIPSyncTransport(name, port, ip, inner=httpx.MockTransport(slow_handshake))

        with patch("tailnet_client.PairedIPSyncTransport", side_effect=transport):
            backend = probe(candidate)
        self.assertIsNotNone(backend)
        self.assertEqual(backend["device_id"], "ts-nOther")

    def test_recipient_uses_its_backend_and_phone_uses_available_relay(self):
        local = settings()
        first = {"device_id": "ts-nOther", "caller": "ts-nDesk", "name": "other.demo.ts.net", "alias": "laptop",
                 "base_url": "https://other.demo.ts.net:18444", "receivers": {"ts-nPhone": "phone.demo.ts.net"}}
        second = {"device_id": "ts-nBackup", "caller": "ts-nDesk", "name": "backup.demo.ts.net", "alias": "backup",
                  "base_url": "https://backup.demo.ts.net:18444", "receivers": {"ts-nPhone": "phone.demo.ts.net",
                                                                                "ts-nOther": "other.demo.ts.net"}}
        local["_tailnet_backends"] = discover(local, candidates=lambda _: [first, second], query=lambda entry: entry)
        self.assertEqual(resolve_device(local, "laptop"), "ts-nOther")
        self.assertEqual(resolve_device(local, "phone"), "ts-nPhone")
        self.assertEqual(backend_for(local, "ts-nOther"), first)
        self.assertEqual(backend_for(local, "ts-nPhone"), first)
        local["_tailnet_backends"] = [second]
        self.assertEqual(backend_for(local, "ts-nPhone"), second)
        target = resolve_target(local, {}, to_address(ref("backup", "workbuddy", "existing")), None)
        self.assertEqual(target["device_id"], "ts-nBackup")
        self.assertEqual(target["conversation_id"], "existing")

    def test_list_reads_remote_software_without_registering_it(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            write_config(root, settings())
            backend = {"device_id": "ts-nOther", "caller": "ts-nDesk", "name": "other.demo.ts.net", "alias": "laptop",
                       "receivers": {"ts-nPhone": "phone.demo.ts.net"},
                       "software": {"ts-nOther": ["dsh"], "ts-nPhone": ["minis"]}}
            with patch("tailnet_client.discover", return_value=[backend]), \
                    patch("host_adapters.local_software_names", return_value=["codex"]):
                result = run({"mode": "list"}, root)
            self.assertEqual(result["peers"], [])
            self.assertEqual({entry["device"]: entry["software"] for entry in result["devices"]},
                             {"ts-nDesk": ["codex"], "ts-nOther": ["dsh"], "ts-nPhone": ["minis"]})
            self.assertEqual((root / "peers.json").read_text(encoding="utf8"), '{"version":1,"peers":{}}')


class TailnetGateway(unittest.IsolatedAsyncioTestCase):
    async def test_codex_desktop_registration_requires_local_service_credential(self):
        from codex_ipc import DESKTOP_ATTACH_PATH

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            local = settings()
            local["a2a"]["tokens"] = {"local": "l" * 32}
            write_config(root, local)
            with patch("tailnet.Authority", side_effect=fake_authority):
                app = create_app(root, "desktop-binding-fixture")
            payload = {"caller": str(uuid.uuid4()), "pipe": r"\\.\pipe\codex-app-tools-fixture"}
            headers = {"Authorization": "Bearer " + "l" * 32}
            transport = httpx.ASGITransport(app, client=ADDRESS)
            with patch("codex_ipc.verify_desktop_connection", return_value=True) as verify:
                async with httpx.AsyncClient(transport=transport, base_url=BASE) as phone:
                    self.assertEqual((await phone.post(DESKTOP_ATTACH_PATH, json=payload)).status_code, 401)
                    self.assertEqual((await phone.post(DESKTOP_ATTACH_PATH, headers=headers, json=payload)).status_code, 401)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8788") as desktop:
                    invalid = await desktop.post(DESKTOP_ATTACH_PATH, headers=headers,
                                                 json={**payload, "pipe": r"\\remote\pipe\codex-app-tools-fixture"})
                    self.assertEqual(invalid.status_code, 400)
                    verify.assert_not_called()
                    attached = await desktop.post(DESKTOP_ATTACH_PATH, headers=headers, json=payload)
                    self.assertEqual(attached.json(), {"attached": True})
                    verify.assert_called_once()

    async def test_matching_node_can_query_and_cannot_claim_another_device(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            local = settings()
            local["a2a"].update(tokens={"local": "l" * 32, "legacy": "x" * 32},
                                device_tokens={"old-phone": "d" * 32}, chat_tokens={"old": "c" * 32})
            write_config(root, local)
            with patch("tailnet.Authority", side_effect=fake_authority):
                app = create_app(root, "tailnet-fixture", deliver=None)
            async with AsyncExitStack() as stack:
                stack.enter_context(patch("host_adapters.local_software_names", return_value=["codex"]))
                await stack.enter_async_context(app.app.router.lifespan_context(app.app))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app, client=ADDRESS), base_url=BASE) as client:
                    hello = await client.get(PEERS_PATH)
                    self.assertEqual(hello.status_code, 200)
                    self.assertEqual(hello.json()["caller_device_id"], "ts-nPhone")
                    self.assertEqual(hello.json()["software"], {"ts-nDesk": ["codex"]})
                    impersonation = {ORIGIN_HEADER: to_address(ref("ts-nOther", "minis", "fake"))}
                    denied = await client.post("/collaboration/chats/find", headers=impersonation, json={})
                    self.assertEqual(denied.status_code, 403)
                    denied = await client.get("/devices/ts-nOther/next?wait=0&policy=2")
                    self.assertEqual(denied.status_code, 403)
                    old = await client.get("/devices/ts-nPhone/next?wait=0&policy=2")
                    self.assertEqual(old.status_code, 409)
                    query = {"wait": 0, "policy": 2, "native_chat_protocol": 2, "software": '["minis","minis"]'}
                    ok = await client.get("/devices/ts-nPhone/next", params=query)
                    self.assertEqual(ok.status_code, 200)
                    hello = await client.get(PEERS_PATH)
                    self.assertEqual(hello.json()["receivers"], {"ts-nPhone": "phone.demo.ts.net"})
                    self.assertEqual(hello.json()["software"], {"ts-nDesk": ["codex"], "ts-nPhone": ["minis"]})
                    invalid = await client.get("/devices/ts-nPhone/next", params={**query, "software": '["a2a"]'})
                    self.assertEqual(invalid.status_code, 400)
                    remote_local_token = await client.get("/collaboration/interfaces", headers={"Authorization": "Bearer " + "l" * 32})
                    self.assertEqual(remote_local_token.status_code, 401)
                plain = httpx.ASGITransport(app, client=("127.0.0.1", ADDRESS[1] + 1))
                async with httpx.AsyncClient(transport=plain, base_url=BASE) as client:
                    denied = await client.get(PEERS_PATH, headers={"X-Forwarded-For": "100.64.0.50"})
                    self.assertEqual(denied.status_code, 401)
                async with httpx.AsyncClient(transport=plain, base_url="http://127.0.0.1:8788") as client:
                    headers = {"Authorization": "Bearer " + "d" * 32}
                    denied = await client.get("/devices/old-phone/next", params=query, headers=headers)
                    self.assertEqual(denied.status_code, 401)
                    headers = {"Authorization": "Bearer " + "l" * 32}
                    health = await client.get("/health", headers=headers)
                    self.assertEqual(health.json()["agents"], ["/native/v2"])
                    self.assertFalse(health.json()["device_pairing_ready"])
                    origin = to_address(ref("ts-nDesk", "codex", "source"))
                    legacy = await client.post("/collaboration/reply", headers={**headers, ORIGIN_HEADER: origin})
                    self.assertEqual(legacy.status_code, 404)


class TailnetDelivery(unittest.TestCase):
    def test_same_message_via_two_relays_calls_adapter_once(self):
        source = ref("ts-nDesk", "codex", "source-chat")
        target = ref("ts-nPhone", "minis", "target-chat")
        local = {"device_id": "ts-nPhone", "platform": "minis",
                 "network": {"mode": "tailnet", "native_chat_protocol": 2}}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            first = Receiver(root, local=local, peers={}, relay={"base_url": BASE})
            second = Receiver(root, local=local, peers={}, relay={"base_url": "https://other.demo.ts.net:18444"})
            offer = {"state": "delivery", "message_id": "fixture-message", "mode": "message",
                     "peer": to_address(target), "conversation_id": target["conversation_id"],
                     "native_chat_protocol": 2, "expires_at": time.time()+60,
                     "source_ref": source, "target_ref": target,
                     "message": {"message": "one delivery", "source": "codex", "source_conversation": to_address(source)}}
            result = {"state": "accepted", "receipt": {"state": "queued", "stage": "minis_scheduler", "native_id": "one"}}
            with patch.object(first, "_invoke", return_value=result) as deliver, patch.object(first, "_ack"):
                initial = first.process({**offer, "delivery_id": str(uuid.uuid4())})
                self.assertEqual(initial["state"], "accepted")
                deliver.assert_called_once()
            with patch.object(second, "_invoke") as deliver, patch.object(second, "_native_permission") as authorize, patch.object(second, "_ack") as ack:
                duplicate = second.process({**offer, "delivery_id": str(uuid.uuid4())})
                self.assertEqual(duplicate["receipt"], initial["receipt"])
                authorize.assert_called_once()
                ack.assert_called_once()
                deliver.assert_not_called()
