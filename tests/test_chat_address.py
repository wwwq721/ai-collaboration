"""Original chat addresses remain usable without an address-book entry."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import chat_address as address


class ChatAddressTests(unittest.TestCase):
    def test_address_roundtrip_does_not_need_any_registration(self):
        ref = {"device_id": "fixture phone", "software": "minis",
               "conversation_id": "native/id:中文%value"}
        encoded = address.to_address(ref)
        self.assertEqual(address.from_address(encoded), ref)
        self.assertEqual(address.peer_from_ref(list(ref.values()))["alias"], encoded)

    def test_wrapped_a2a_transport_preserves_native_software_identity(self):
        wrapped = {"device_id": "fixture-pc", "software": "a2a",
                   "host_software": "codex", "conversation_id": "fixture-chat"}
        self.assertEqual(address.from_address(address.to_address(wrapped))["software"], "codex")

    def test_reply_address_cannot_claim_a_different_source(self):
        ref = ["fixture-pc", "codex", "first"]
        encoded = address.to_address(ref)
        self.assertEqual(address.conversation_label(encoded, ref), encoded)
        with self.assertRaises(ValueError):
            address.conversation_label(encoded, ["fixture-pc", "codex", "second"])

    def test_malformed_or_ambiguous_addresses_are_rejected(self):
        invalid = ("chat://pc/codex", "chat://pc/codex/id/extra", "chat://pc/codex/%ZZ",
                   "chat://pc/codex/%ff", "chat://pc/codex/id?other", "chat://pc/codex/id\n",
                   "chat://pc/codex/%2fid", "chat://pc/codex/%0A")
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                address.from_address(value)

    def test_device_protocol_has_no_per_chat_or_per_software_switch(self):
        self.assertTrue(address.enabled({"a2a": {"native_chat_protocol": 2}}))
        self.assertTrue(address.enabled({"platform": "minis", "network": {"native_chat_protocol": 2}}))
        self.assertFalse(address.enabled({"a2a": {"native_chat_protocol": True}}))
        self.assertFalse(address.enabled({"a2a": {"native_chat_protocol": 1}}))

    def test_upstream_role_comes_from_configured_url_independently_of_platform(self):
        for platform in (None, "windows", "linux", "minis"):
            local = {"platform": platform, "network": {"base_url": "https://fixture.example.test:18443", "native_chat_protocol": 2},
                     "a2a": {"native_chat_protocol": 1, "port": 9898}}
            with self.subTest(platform=platform):
                self.assertTrue(address.uses_upstream(local))
                self.assertTrue(address.enabled(local))
                self.assertEqual(address.native_url(local), "https://fixture.example.test:18443/native/v2")
        for network in ({}, {"base_url": ""}, {"base_url": "   "}, {"base_url": None}):
            with self.subTest(network=network):
                self.assertFalse(address.uses_upstream({"network": network}))

    def test_unpaired_network_version_is_ready_but_has_no_invented_loopback_route(self):
        local = {"platform": "windows", "network": {"native_chat_protocol": 2}}
        self.assertTrue(address.enabled(local))
        self.assertFalse(address.uses_upstream(local))
        with self.assertRaises(ValueError):
            address.native_url(local)
        self.assertFalse(address.enabled({**local, "a2a": {"native_chat_protocol": 1}}))
        central = {**local, "a2a": {"native_chat_protocol": 2, "port": 9898}}
        self.assertTrue(address.enabled(central))
        self.assertEqual(address.native_url(central), "http://127.0.0.1:9898/native/v2")

    def test_network_v2_without_complete_pairing_cannot_select_a_source_credential(self):
        from collaboration_client import source_token
        from workbuddy import BridgeError
        origin = {"device_id": "fixture-secondary", "software": "codex", "conversation_id": "source"}
        for network in ({"native_chat_protocol": 2},
                        {"native_chat_protocol": 2, "token": "fictional-key-without-upstream"},
                        {"native_chat_protocol": 2, "base_url": "https://fixture.example.test"},
                        {"native_chat_protocol": 2, "base_url": "http://fixture.example.test", "token": "fictional-key"}):
            with self.subTest(network=network), self.assertRaises(BridgeError):
                source_token({"device_id": "fixture-secondary", "platform": "windows", "network": network}, {}, origin)

    def test_source_context_is_only_added_for_the_new_protocol(self):
        ref = ["fixture-pc", "codex", "first"]
        self.assertEqual(address.source_headers({}, ref), {})
        self.assertEqual(address.source_headers({"a2a": {"native_chat_protocol": 2}}, ref),
                         {address.ORIGIN_HEADER: address.to_address(ref)})

    def test_mobile_central_route_is_fixed_and_has_no_credentials_in_url(self):
        local = {"platform": "minis", "network": {"base_url": "https://fixture.example.test:18443"}}
        self.assertEqual(address.native_url(local), "https://fixture.example.test:18443/native/v2")
        local["network"]["base_url"] = "https://user:password@fixture.example.test"
        with self.assertRaises(ValueError):
            address.native_url(local)


if __name__ == "__main__":
    unittest.main()
