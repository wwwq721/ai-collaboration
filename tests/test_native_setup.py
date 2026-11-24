"""Device-level v2 setup using only synthetic configs, queues and local locks."""
from contextlib import closing, redirect_stdout
import copy
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import managed_setup
import setup_mobile
from device_receiver import _instance_lock


class NativeSetupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            self.port = listener.getsockname()[1]
        self.source = {"device_id": "fixture-pc", "software": "codex", "conversation_id": "legacy-source"}
        self.local = {"device_id": "fixture-pc", "unrelated": {"keep": "exact-value"}, "a2a": {
            "host": "127.0.0.1", "port": self.port,
            "tokens": {"local": "synthetic-private-local-" * 3},
            "device_tokens": {"fixture-phone": "synthetic-private-device-" * 3},
            "chat_tokens": {"Legacy": "synthetic-private-chat-" * 3},
            "chat_bindings": {"Legacy": self.source},
        }, "network": {"untouched": "synthetic-private-network"}}
        self.book = {"version": 1, "peers": {"Legacy": {**self.source, "verified": True}}, "other": "unchanged"}
        self.write(self.root)

    def write(self, root, local=None, book=None):
        root.mkdir(parents=True, exist_ok=True)
        (root / "local.json").write_text(json.dumps(self.local if local is None else local), encoding="utf8")
        # A BOM and unusual formatting make rewriting the address book visible.
        (root / "peers.json").write_bytes(b"\xef\xbb\xbf" + json.dumps(self.book if book is None else book, separators=(", ", ": ")).encode("utf8"))

    def phone(self):
        local = copy.deepcopy(self.local)
        local.update(platform="minis", device_id="fixture-phone")
        local["network"] = {"base_url": "https://central.example.test:18443", "token": "synthetic-private-phone-" * 3,
                            "mode": "paired_ip", "paired_ip": "198.51.100.8"}
        return local

    def originals(self, root=None):
        root = root or self.root
        return {name: (root / name).read_bytes() for name in ("local.json", "peers.json")}

    def backups(self):
        path = self.root / "runtime" / "managed-backups"
        return sorted(path.iterdir()) if path.exists() else []

    def test_desktop_upgrade_changes_only_protocol_and_preserves_private_values(self):
        original = self.originals()
        with patch.object(managed_setup.secrets, "token_urlsafe", side_effect=AssertionError("must not create credentials")):
            result = managed_setup.enable_native(self.root)
        expected = copy.deepcopy(self.local)
        expected["a2a"]["native_chat_protocol"] = 2
        self.assertEqual(json.loads((self.root / "local.json").read_text(encoding="utf8")), expected)
        self.assertEqual((self.root / "peers.json").read_bytes(), original["peers.json"])
        backup = self.root / result["backup"]
        self.assertEqual((backup / "local.json").read_bytes(), original["local.json"])
        self.assertFalse((backup / "peers.json").exists())
        self.assertTrue(result["changed"])
        self.assertTrue(result["restart_required"])
        self.assertNotIn("synthetic-private", json.dumps(result))
        inspected = managed_setup.inspect(self.root)
        self.assertEqual(inspected["native_chat_protocol"], 2)
        self.assertFalse(inspected["per_chat_registration_required"])
        self.assertTrue(inspected["message_delivery"])
        self.assertNotIn("synthetic-private", json.dumps(inspected))

    def test_empty_address_book_can_upgrade_without_per_chat_credentials(self):
        local = copy.deepcopy(self.local)
        local["a2a"].pop("chat_tokens")
        local["a2a"].pop("chat_bindings")
        self.write(self.root, local, {"version": 1, "peers": {}})
        original_book = (self.root / "peers.json").read_bytes()
        self.assertTrue(managed_setup.enable_native(self.root)["changed"])
        changed = json.loads((self.root / "local.json").read_text(encoding="utf8"))
        self.assertNotIn("chat_tokens", changed["a2a"])
        self.assertNotIn("chat_bindings", changed["a2a"])
        self.assertEqual((self.root / "peers.json").read_bytes(), original_book)

    def test_second_enable_is_a_byte_preserving_noop_without_another_backup(self):
        managed_setup.enable_native(self.root)
        original, backups = self.originals(), self.backups()
        with patch.object(managed_setup, "_transaction", side_effect=AssertionError("no extra transaction")):
            result = managed_setup.enable_native(self.root)
        self.assertFalse(result["changed"])
        self.assertFalse(result["restart_required"])
        self.assertIsNone(result["backup"])
        self.assertEqual(self.originals(), original)
        self.assertEqual(self.backups(), backups)

    def test_phone_upgrade_changes_only_network_protocol_and_keeps_pairing(self):
        local = self.phone()
        self.write(self.root, local)
        original = self.originals()
        result = managed_setup.enable_native(self.root)
        expected = copy.deepcopy(local)
        expected["network"]["native_chat_protocol"] = 2
        self.assertEqual(json.loads((self.root / "local.json").read_text(encoding="utf8")), expected)
        self.assertEqual((self.root / "peers.json").read_bytes(), original["peers.json"])
        self.assertNotIn("synthetic-private", json.dumps(result))
        no_op = managed_setup.bind_phone_sources(self.root, [])
        self.assertEqual(no_op["phone_sources_updated"], 0)
        self.assertIsNone(no_op["backup"])

    def test_running_desktop_port_and_recorded_process_refuse_upgrade(self):
        original = self.originals()
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", self.port))
            listener.listen(1)
            with self.assertRaises(managed_setup.SetupError):
                managed_setup.enable_native(self.root)
        self.assertEqual(self.originals(), original)
        (self.root / "runtime").mkdir(exist_ok=True)
        (self.root / "runtime" / "a2a-service.json").write_text(json.dumps({"pid": os.getpid(), "port": self.port + 1}), encoding="utf8")
        with self.assertRaises(managed_setup.SetupError):
            managed_setup.enable_native(self.root)
        self.assertEqual(self.originals(), original)
        self.assertEqual(self.backups(), [])

    def test_running_phone_receiver_lock_refuses_upgrade_without_stopping_it(self):
        self.write(self.root, self.phone())
        original = self.originals()
        with _instance_lock(self.root):
            with self.assertRaises(managed_setup.SetupError):
                managed_setup.enable_native(self.root)
        self.assertEqual(self.originals(), original)
        self.assertEqual(self.backups(), [])

    def test_secondary_desktop_uses_network_protocol_without_a_local_service_key(self):
        local = copy.deepcopy(self.local)
        local.update(platform="windows", device_id="fixture-secondary-desktop")
        local["a2a"].pop("tokens")
        local["a2a"]["native_chat_protocol"] = 1
        local["network"] = self.phone()["network"]
        self.write(self.root, local)
        original = self.originals()
        runtime = self.root / "runtime"
        runtime.mkdir()
        # An upstream client does not manage a local central-service record.
        (runtime / "a2a-service.json").write_text(json.dumps({"pid": os.getpid()}), encoding="utf8")
        result = managed_setup.enable_native(self.root)
        expected = copy.deepcopy(local)
        expected["network"]["native_chat_protocol"] = 2
        self.assertTrue(result["changed"])
        self.assertEqual(json.loads((self.root / "local.json").read_text(encoding="utf8")), expected)
        self.assertEqual((self.root / "peers.json").read_bytes(), original["peers.json"])
        self.assertNotIn("synthetic-private", json.dumps(result))

    def test_secondary_desktop_upgrade_requires_its_receiver_to_be_stopped(self):
        local = copy.deepcopy(self.local)
        local.update(platform="windows", device_id="fixture-secondary-desktop")
        local["a2a"].pop("tokens")
        local["network"] = self.phone()["network"]
        self.write(self.root, local)
        original = self.originals()
        with _instance_lock(self.root):
            with self.assertRaises(managed_setup.SetupError):
                managed_setup.enable_native(self.root)
        self.assertEqual(self.originals(), original)
        self.assertEqual(self.backups(), [])

    def test_all_pending_business_and_control_records_block_upgrade(self):
        cases = {
            "reply": ("a2a-mailbox.db", "CREATE TABLE replies(state TEXT,result TEXT)", "INSERT INTO replies VALUES('waiting','synthetic-secret-body')"),
            "network": ("a2a-mailbox.db", "CREATE TABLE replies(state TEXT,result TEXT); CREATE TABLE device_deliveries(state TEXT,finished REAL)", "INSERT INTO device_deliveries VALUES('queued',NULL)"),
            "control": ("a2a-mailbox.db", "CREATE TABLE replies(state TEXT,result TEXT); CREATE TABLE device_controls(state TEXT)", "INSERT INTO device_controls VALUES('offered')"),
            "outgoing": ("pending-results.db", "CREATE TABLE pending_results(state TEXT)", "INSERT INTO pending_results VALUES('dispatching')"),
            "phone": ("device-receipts.db", "CREATE TABLE receipts(state TEXT,acked INTEGER,reply_received INTEGER)", "INSERT INTO receipts VALUES('prepared',0,0)"),
            "phone-control": ("device-receipts.db", "CREATE TABLE receipts(state TEXT,acked INTEGER,reply_received INTEGER); CREATE TABLE control_receipts(state TEXT,acked INTEGER)", "INSERT INTO control_receipts VALUES('dispatching',0)"),
            "sdk": ("a2a-tasks.db", "CREATE TABLE tasks(status TEXT)", "INSERT INTO tasks VALUES('{\"state\":\"working\"}')"),
        }
        for name, (filename, schema, insert) in cases.items():
            with self.subTest(name=name):
                root = self.root / name
                self.write(root)
                runtime = root / "runtime"
                runtime.mkdir()
                with closing(sqlite3.connect(runtime / filename)) as db, db:
                    db.executescript(schema)
                    db.execute(insert)
                original = self.originals(root)
                self.assertGreater(managed_setup.inspect(root)["queues"]["active"], 0)
                with self.assertRaises(managed_setup.SetupError) as caught:
                    managed_setup.enable_native(root)
                self.assertNotIn("synthetic-secret-body", str(caught.exception))
                self.assertEqual(self.originals(root), original)

    def test_unknown_queue_database_refuses_without_reading_or_echoing_contents(self):
        runtime = self.root / "runtime"
        runtime.mkdir()
        (runtime / "pending-results.db").write_bytes(b"synthetic-private-corrupt-database")
        original = self.originals()
        with self.assertRaises(managed_setup.SetupError) as caught:
            managed_setup.enable_native(self.root)
        self.assertNotIn("synthetic-private", str(caught.exception))
        self.assertEqual(self.originals(), original)

    def test_invalid_device_or_pairing_never_generates_credentials(self):
        cases = []
        for token in (None, "short", "contains newline\n" + "x" * 32, "私密" * 32):
            local = copy.deepcopy(self.local)
            local["a2a"]["tokens"]["local"] = token
            cases.append(local)
        for url in ("http://central.example.test", "https://user:password@central.example.test", "https://central.example.test/path", "https://central.example.test/?query=1"):
            local = self.phone()
            local["network"]["base_url"] = url
            cases.append(local)
        for device in ("", "bad\ndevice"):
            local = copy.deepcopy(self.local)
            local["device_id"] = device
            cases.append(local)
        for local in cases:
            with self.subTest(local_type=local.get("platform", "desktop")):
                self.write(self.root, local)
                original = self.originals()
                with patch.object(managed_setup.secrets, "token_urlsafe", side_effect=AssertionError("no credential creation")), self.assertRaises(managed_setup.SetupError):
                    managed_setup.enable_native(self.root)
                self.assertEqual(self.originals(), original)
        self.assertEqual(self.backups(), [])

    def test_legacy_prepare_stays_compatible_and_native_empty_prepare_is_noop(self):
        self.assertTrue(managed_setup.inspect(self.root)["per_chat_registration_required"])
        with self.assertRaises(managed_setup.SetupError):
            managed_setup.prepare(self.root, [])
        result = managed_setup.prepare(self.root, [list(self.source.values())])
        self.assertEqual(result["verified_count"], 1)
        managed_setup.enable_native(self.root)
        original, backups = self.originals(), self.backups()
        result = managed_setup.prepare(self.root, [])
        self.assertEqual(result["verified_count"], 0)
        self.assertFalse(result["per_chat_registration_required"])
        self.assertEqual(self.originals(), original)
        self.assertEqual(self.backups(), backups)

    def test_enable_native_cli_outputs_only_nonsecret_status_and_backup_location(self):
        output = io.StringIO()
        with patch.object(sys, "argv", ["managed_setup.py", "enable-native", "--root", str(self.root)]), redirect_stdout(output):
            status = managed_setup.main()
        self.assertEqual(status, 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["native_chat_protocol"], 2)
        self.assertTrue((self.root / result["backup"] / "local.json").is_file())
        self.assertNotIn("synthetic-private", output.getvalue())

    def test_mobile_default_initialization_needs_no_current_chat_or_host_probe(self):
        root = self.root / "fresh-phone"
        with patch("minis.resolve_conversation", side_effect=AssertionError("installation must not query a chat")), \
             patch("host_adapters.NativeAdapter.status", side_effect=AssertionError("no native status during install")), \
             patch.object(setup_mobile.platform, "node", return_value="fictional-mobile-host"), \
             patch("setup_mobile.subprocess.run", side_effect=AssertionError("no installation subprocess")):
            result = setup_mobile.initialize(root, device_id="new-phone")
        local = json.loads((root / "local.json").read_text(encoding="utf8"))
        self.assertEqual(local["network"], {"native_chat_protocol": 2})
        self.assertEqual(json.loads((root / "peers.json").read_text(encoding="utf8")), {"version": 1, "peers": {}})
        self.assertTrue(result["config_ready"])
        self.assertFalse(result["network_paired"])
        with patch.object(setup_mobile, "_sdk_status", return_value=False):
            checked = setup_mobile.check(root)
        self.assertTrue(checked["config_ready"])
        self.assertFalse(checked["network_paired"])

    @unittest.skipUnless(os.name == "nt", "PowerShell installation defaults")
    def test_powershell_fresh_settings_default_to_v2_without_running_install(self):
        # Parse the public script and evaluate only its settings object. No venv,
        # pip, service process, real config or network command is executed.
        helper = self.root / "check-install-defaults.ps1"
        helper.write_text(r'''$ErrorActionPreference='Stop'
$tokens=$null; $errors=$null
$ast=[Management.Automation.Language.Parser]::ParseFile($args[0],[ref]$tokens,[ref]$errors)
if ($errors.Count) { throw 'Script parse failed' }
$node=$ast.Find({param($item) $item -is [Management.Automation.Language.AssignmentStatementAst] -and $item.Left.Extent.Text -eq '$settings'},$true)
$fresh=$false; $install=$false; $parent=$node.Parent
while ($null -ne $parent) {
    if ($parent -is [Management.Automation.Language.IfStatementAst]) {
        foreach ($clause in $parent.Clauses) {
            if ($clause.Item1.Extent.Text.Contains('!$local.a2a')) { $fresh=$true }
            if ($clause.Item1.Extent.Text.Contains('$Mode') -and $clause.Item1.Extent.Text.Contains('Install')) { $install=$true }
        }
    }
    $parent=$parent.Parent
}
$bytes=New-Object byte[] 32
$settings=Invoke-Expression $node.Right.Extent.Text
@{protocol=$settings.native_chat_protocol;fresh_only=$fresh;install_only=$install} | ConvertTo-Json -Compress
''', encoding="utf8")
        script = Path(__file__).resolve().parents[1] / "a2a.ps1"
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(helper), str(script)],
                                capture_output=True, text=True, encoding="utf8", timeout=30, check=True)
        self.assertEqual(json.loads(result.stdout), {"protocol": 2, "fresh_only": True, "install_only": True})


if __name__ == "__main__":
    unittest.main()
