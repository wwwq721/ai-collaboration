"""Trusted native registration updates source discovery and adapter selection."""
from pathlib import Path
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import host_registry as registry
import send
from workbuddy import BridgeError


class FictionalAdapter:
    def __init__(self, *args, **kwargs):
        raise AssertionError("registration must never construct an adapter")

    def current_chat(self, environ=None):
        return "fictional-current"

    async def find_chats(self, query=""):
        return {"chats": [], "complete": True}

    def verify_target(self, chat_id):
        return {"exists": True}

    async def deliver(self, chat_id, text, message_id, **kwargs):
        return {"state": "not_sent"}

    def capabilities(self):
        return {"software": "fictional"}


class HostRegistryTests(unittest.TestCase):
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

    def test_builtin_sources_and_factories_keep_their_existing_names(self):
        expected = {"codex": "CODEX_THREAD_ID", "workbuddy": "CODEBUDDY_SESSION_ID", "minis": "MINIS_CHAT_SESSION_ID"}
        self.assertEqual(registry.BUILTIN_SOFTWARE, frozenset(expected))
        self.assertIn("dsh", registry.NATIVE_SOFTWARE)
        for software, key in expected.items():
            self.assertIsNone(registry.adapter_factory(software))
            self.assertIn(software, registry.NATIVE_SOFTWARE)
            self.assertEqual(registry.current_sources({key: "fictional-chat"}), [(software, "fictional-chat")])
            registry.register_adapter(software, None, [key])
        self.assertEqual(registry.identity_keys(),
                         frozenset(expected.values()) | {"DSH_SESSION_ID", "A2A_SOURCE_CONVERSATION"})

    def test_new_adapter_updates_the_shared_set_keys_and_factory_together(self):
        shared = registry.NATIVE_SOFTWARE
        registry.register_adapter("fictional-host", FictionalAdapter, ["FICTIONAL_CHAT_ID"])
        self.assertIs(shared, registry.NATIVE_SOFTWARE)
        self.assertIn("fictional-host", shared)
        self.assertIs(registry.adapter_factory("fictional-host"), FictionalAdapter)
        self.assertIn("FICTIONAL_CHAT_ID", registry.identity_keys())
        self.assertEqual(registry.current_sources({"FICTIONAL_CHAT_ID": "existing-unregistered-chat"}),
                         [("fictional-host", "existing-unregistered-chat")])
        registry.register_adapter("fictional-host", FictionalAdapter, ("FICTIONAL_CHAT_ID",))

    def test_local_delivery_supports_a_registered_synchronous_adapter(self):
        from host_adapters import deliver_local

        class SynchronousAdapter(FictionalAdapter):
            def __init__(self, *args, **kwargs):
                pass

            def deliver(self, chat_id, text, message_id, source="", wait_idle=300, permit=None):
                return {"state": "accepted", "receipt": {
                    "state": "accepted", "stage": "native_host", "native_id": message_id}}

        registry.register_adapter("fictional-sync", SynchronousAdapter, ["FICTIONAL_SYNC_CHAT_ID"])
        result = asyncio.run(deliver_local(Path("."), {"device_id": "fixture-device"}, {},
                            {"device_id": "fixture-device", "software": "fictional-sync",
                             "conversation_id": "unregistered-chat"}, "body", "fixture-native-id"))
        self.assertEqual(result["receipt"]["state"], "accepted")
        self.assertEqual(result["receipt"]["native_id"], "fixture-native-id")

    def test_all_conflicting_sources_are_returned_without_priority(self):
        registry.register_adapter("fictional-host", FictionalAdapter, ["FICTIONAL_CHAT_ID", "FICTIONAL_SESSION_ID"])
        environ = {"CODEX_THREAD_ID": "same-id", "CODEBUDDY_SESSION_ID": "same-id",
                   "FICTIONAL_CHAT_ID": "first", "FICTIONAL_SESSION_ID": "second"}
        self.assertCountEqual(registry.current_sources(environ),
                              [("codex", "same-id"), ("workbuddy", "same-id"),
                               ("fictional-host", "first"), ("fictional-host", "second")])
        environ["FICTIONAL_SESSION_ID"] = "first"
        self.assertEqual(registry.current_sources(environ).count(("fictional-host", "first")), 1)
        self.assertEqual(registry.current_sources({"UNKNOWN_CHAT_ID": "ignored", "CODEX_THREAD_ID": ""}), [])

    def test_invalid_names_and_system_fields_cannot_register_code(self):
        initial = set(registry.NATIVE_SOFTWARE)
        for name in ("", None, 42, "MixedCase", "module.name", "../module", "software/path", "a2a", "x" * 65):
            with self.subTest(name=name), self.assertRaises(ValueError):
                registry.register_adapter(name, FictionalAdapter, ["FICTIONAL_CHAT_ID"])
        for key in ("HOME", "USERPROFILE", "PATH", "CODEX_HOME", "PYTHONPATH", "SYSTEMROOT", "HTTP_PROXY", "TMP",
                    "lower_case_id", "WITH SPACE", "A;B", "", "A" * 129):
            with self.subTest(key=key), self.assertRaises(ValueError):
                registry.register_adapter("fictional-host", FictionalAdapter, [key])
        for keys in (None, [], "FICTIONAL_CHAT_ID", ["FICTIONAL_CHAT_ID", "FICTIONAL_CHAT_ID"], [42]):
            with self.subTest(keys=keys), self.assertRaises(ValueError):
                registry.register_adapter("fictional-host", FictionalAdapter, keys)
        self.assertEqual(registry.NATIVE_SOFTWARE, initial)
        self.assertNotIn("FICTIONAL_CHAT_ID", registry.identity_keys())

    def test_bad_or_conflicting_factories_do_not_partially_change_registry(self):
        class MissingInterface:
            pass

        for factory in (None, object(), MissingInterface, lambda *args: FictionalAdapter):
            with self.subTest(factory=factory), self.assertRaises(ValueError):
                registry.register_adapter("fictional-host", factory, ["FICTIONAL_CHAT_ID"])
        registry.register_adapter("fictional-host", FictionalAdapter, ["FICTIONAL_CHAT_ID"])
        keys = registry.identity_keys()
        with self.assertRaises(ValueError):
            registry.register_adapter("second-host", FictionalAdapter, ["FICTIONAL_CHAT_ID", "SECOND_CHAT_ID"])
        self.assertNotIn("second-host", registry.NATIVE_SOFTWARE)
        self.assertEqual(registry.identity_keys(), keys)
        with self.assertRaises(ValueError):
            registry.register_adapter("fictional-host", FictionalAdapter, ["CHANGED_CHAT_ID"])
        with self.assertRaises(ValueError):
            registry.register_adapter("codex", FictionalAdapter, ["CODEX_THREAD_ID"])
        self.assertEqual(registry.identity_keys(), keys)
        self.assertIsNone(registry.adapter_factory("codex"))

    def test_unknown_factories_and_malformed_source_context_are_rejected(self):
        for name in ("unknown-host", "", "../../module", "a2a"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                registry.adapter_factory(name)
        for environ in (None, [], "CODEX_THREAD_ID", {"CODEX_THREAD_ID": "   "}, {"CODEX_THREAD_ID": 42},
                        {"CODEX_THREAD_ID": "bad\nchat"}, {"CODEX_THREAD_ID": "bad\x7fchat"},
                        {"CODEX_THREAD_ID": "x" * 513}):
            with self.subTest(environ=environ), self.assertRaises(ValueError):
                registry.current_sources(environ)

    def test_sender_rejects_distinct_identity_aliases_before_calling_future_adapter(self):
        registry.register_adapter("fictional-host", FictionalAdapter, ["FICTIONAL_CHAT_ID", "FICTIONAL_SESSION_ID"])
        local = {"device_id": "fictional-pc", "a2a": {"native_chat_protocol": 2}}
        with mock.patch("host_adapters.get_adapter") as factory:
            with self.assertRaises(BridgeError):
                send.sender_at(local, {}, environ={"FICTIONAL_CHAT_ID": "first-chat", "FICTIONAL_SESSION_ID": "second-chat"})
        factory.assert_not_called()

    def test_sender_accepts_same_identity_from_declared_aliases_once(self):
        registry.register_adapter("fictional-host", FictionalAdapter, ["FICTIONAL_CHAT_ID", "FICTIONAL_SESSION_ID"])
        local = {"device_id": "fictional-pc", "a2a": {"native_chat_protocol": 2}}
        context = {"FICTIONAL_CHAT_ID": "same-chat", "FICTIONAL_SESSION_ID": "same-chat"}
        adapter = mock.Mock()
        adapter.current_chat.return_value = "same-chat"
        with mock.patch("host_adapters.get_adapter", return_value=adapter) as factory:
            source = send.sender_at(local, {}, environ=context)
        factory.assert_called_once()
        adapter.current_chat.assert_called_once_with(context)
        self.assertEqual((source["device_id"], source["software"], source["conversation_id"]),
                         ("fictional-pc", "fictional-host", "same-chat"))
        self.assertTrue(source["verified"])

    def test_sender_tries_the_other_dsh_spelling_before_refusing(self):
        # A host may register a chat under one spelling and hand its tool the
        # other; refusing there would make every such chat unable to send.
        local = {"device_id": "fictional-pc", "a2a": {"native_chat_protocol": 2}}
        bare = "6d4ef0e5-dc9c-486e-af00-3ff69af1fb4f"
        context = {"DSH_SESSION_ID": bare, "A2A_SOURCE_CONVERSATION": ""}
        adapter = mock.Mock()

        def current_chat(environ):
            named = environ.get("A2A_SOURCE_CONVERSATION") or environ.get("DSH_SESSION_ID")
            if not named.startswith("session-"):
                raise BridgeError("DSH 原聊天不存在")
            return named

        adapter.current_chat.side_effect = current_chat
        with mock.patch("host_adapters.get_adapter", return_value=adapter):
            source = send.sender_at(local, {}, environ=context)
        self.assertEqual(source["conversation_id"], "session-" + bare)
        self.assertEqual(source["software"], "dsh")
        self.assertTrue(source["verified"])

    def test_sender_says_a_subagent_is_not_an_original_chat(self):
        # A subagent is outside the chat directory; the refusal should name that
        # instead of reading like a missing registration.
        local = {"device_id": "fictional-pc", "a2a": {"native_chat_protocol": 2}}
        context = {"DSH_SESSION_ID": "fictional-subagent-chat", "A2A_SOURCE_CONVERSATION": ""}
        adapter = mock.Mock()
        adapter.current_chat.side_effect = BridgeError("DSH 原聊天不存在")
        with mock.patch("host_adapters.get_adapter", return_value=adapter):
            with self.assertRaises(BridgeError) as caught:
                send.sender_at(local, {}, environ=context)
        self.assertIn("子代理", str(caught.exception))

    def test_sender_still_refuses_when_neither_spelling_is_registered(self):
        local = {"device_id": "fictional-pc", "a2a": {"native_chat_protocol": 2}}
        context = {"DSH_SESSION_ID": "fictional-absent-chat", "A2A_SOURCE_CONVERSATION": ""}
        adapter = mock.Mock()
        adapter.current_chat.side_effect = BridgeError("DSH 原聊天不存在")
        with mock.patch("host_adapters.get_adapter", return_value=adapter):
            with self.assertRaises(BridgeError):
                send.sender_at(local, {}, environ=context)


class SoftwarePathTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.root = self.base / "package"
        self.root.mkdir()
        self.first = self.base / "fictional-first.exe"
        self.second = self.base / "fictional-second.exe"
        self.first.write_bytes(b"fictional program one")
        self.second.write_bytes(b"fictional program two")
        self.record = self.root / "runtime" / "software-paths.json"
        self.lock = self.record.with_suffix(".lock")

    def remember(self, **changes):
        arguments = {"root": self.root, "software": "codex", "purpose": "desktop",
                     "path": self.first, "evidence": "native_pipe"}
        arguments.update(changes)
        return registry.record_software_path(**arguments)

    def test_read_only_does_not_create_runtime_or_lock(self):
        self.assertEqual(registry.software_paths(self.root), {})
        self.assertEqual(registry.software_paths(self.root, "codex"), {})
        self.assertEqual(registry.software_paths(self.root, "../invalid"), {})
        self.assertFalse((self.root / "runtime").exists())
        self.assertEqual(registry.software_paths(self.base / "missing"), {})
        self.assertFalse((self.base / "missing").exists())

    def test_first_record_contains_only_the_resolved_path_time_and_evidence(self):
        intermediate = self.base / "existing-directory"
        intermediate.mkdir()
        self.assertTrue(self.remember(path=intermediate / ".." / self.first.name))
        record = registry.software_paths(self.root, "codex")["desktop"]
        self.assertEqual(set(record), {"path", "first_used", "evidence"})
        self.assertEqual(record["path"], str(self.first.resolve()))
        self.assertEqual(record["evidence"], "native_pipe")
        self.assertTrue(record["first_used"].endswith("+00:00"))
        self.assertEqual(set(self.root.joinpath("runtime").iterdir()), {self.record, self.lock})
        record["path"] = "caller cannot mutate storage"
        self.assertEqual(registry.software_paths(self.root)["codex"]["desktop"]["path"], str(self.first))

    def test_cwd_path_and_a_new_candidate_do_not_overwrite_first_value(self):
        self.assertTrue(self.remember())
        original = self.record.read_bytes()
        modified = self.record.stat().st_mtime_ns
        previous = Path.cwd()
        try:
            os.chdir(self.base)
            with mock.patch.dict(os.environ, {"PATH": str(self.second.parent)}), \
                    mock.patch.object(registry.os, "replace", side_effect=AssertionError("must not rewrite")):
                self.assertTrue(self.remember(path=self.second, evidence="native_cli"))
        finally:
            os.chdir(previous)
        self.assertEqual(self.record.read_bytes(), original)
        self.assertEqual(self.record.stat().st_mtime_ns, modified)

    def test_existing_first_value_remains_a_success_after_the_original_program_moves(self):
        self.assertTrue(self.remember())
        original = self.record.read_bytes()
        self.first.unlink()
        with mock.patch.object(registry.os, "replace", side_effect=AssertionError("must not rewrite")):
            self.assertTrue(self.remember())
        self.assertEqual(self.record.read_bytes(), original)

    def test_two_purposes_and_another_software_are_merged(self):
        self.assertTrue(self.remember())
        self.assertTrue(self.remember(purpose="directory_cli", path=self.second, evidence="native_cli"))
        self.assertTrue(self.remember(software="minis", purpose="sessions_cli", evidence="native_cli"))
        records = registry.software_paths(self.root)
        self.assertEqual(set(records), {"codex", "minis"})
        self.assertEqual(set(records["codex"]), {"desktop", "directory_cli"})
        self.assertEqual(records["codex"]["directory_cli"]["path"], str(self.second))

    def test_only_registered_software_valid_purpose_evidence_and_existing_absolute_paths(self):
        cases = [
            {"software": "unregistered"}, {"software": "a2a"}, {"software": "module.name"},
            {"purpose": "../desktop"}, {"purpose": "MixedCase"}, {"purpose": ""},
            {"purpose": "p" * 65}, {"purpose": None},
            {"path": Path("relative.exe")}, {"path": self.base / "missing.exe"},
            {"path": None}, {"evidence": "PATH"}, {"evidence": {"secret": "fixture"}},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                self.assertFalse(self.remember(**changes))
        self.assertFalse((self.root / "runtime").exists())
        self.assertTrue(self.remember(software="workbuddy", purpose="installation",
                                      path=self.base, evidence="native_sdk"))

    def test_registered_future_software_does_not_construct_its_adapter(self):
        with registry._LOCK:
            adapters, software = dict(registry._ADAPTERS), set(registry.NATIVE_SOFTWARE)
        try:
            registry.register_adapter("fictional-path", FictionalAdapter, ["FICTIONAL_PATH_CHAT_ID"])
            self.assertTrue(self.remember(software="fictional-path", purpose="sdk", evidence="native_sdk"))
            self.assertIn("sdk", registry.software_paths(self.root, "fictional-path"))
        finally:
            with registry._LOCK:
                registry._ADAPTERS.clear()
                registry._ADAPTERS.update(adapters)
                registry.NATIVE_SOFTWARE.clear()
                registry.NATIVE_SOFTWARE.update(software)

    def test_corrupt_or_unexpected_documents_are_not_overwritten(self):
        self.record.parent.mkdir()
        for raw in (b"{broken", b"[]", b'{"codex":{},"codex":{}}',
                    b'{"codex":{"desktop":{"path":"fixture","first_used":"now","evidence":"native_pipe"}}}',
                    b'{"token":"fictional-secret-must-not-be-returned"}'):
            with self.subTest(raw=raw[:12]):
                self.record.write_bytes(raw)
                self.assertEqual(registry.software_paths(self.root), {})
                self.assertFalse(self.remember())
                self.assertEqual(self.record.read_bytes(), raw)

    def test_no_private_configuration_or_environment_is_copied(self):
        (self.root / "local.json").write_text('{"token":"fictional-local-secret"}', encoding="utf-8")
        with mock.patch.dict(os.environ, {"FICTIONAL_CREDENTIAL": "fictional-env-secret"}):
            self.assertTrue(self.remember())
        raw = self.record.read_text(encoding="utf-8")
        self.assertNotIn("fictional-local-secret", raw)
        self.assertNotIn("fictional-env-secret", raw)
        self.assertNotIn("token", raw)
        self.assertNotIn("credential", raw)

    def test_read_and_atomic_replace_errors_do_not_escape_or_change_existing_bytes(self):
        self.assertTrue(self.remember())
        original = self.record.read_bytes()
        with mock.patch.object(registry, "_path_open", side_effect=PermissionError("fictional")):
            self.assertEqual(registry.software_paths(self.root), {})
            self.assertFalse(self.remember(purpose="directory_cli"))
        with mock.patch.object(registry.os, "replace", side_effect=PermissionError("fictional")):
            self.assertFalse(self.remember(purpose="directory_cli"))
        self.assertEqual(self.record.read_bytes(), original)
        self.assertEqual(set(self.record.parent.iterdir()), {self.record, self.lock})

    def test_missing_root_is_not_created_on_write(self):
        missing = self.base / "missing-package"
        self.assertFalse(self.remember(root=missing))
        self.assertFalse(missing.exists())

    def test_hardlinked_record_and_lock_are_rejected_without_changing_their_target(self):
        self.record.parent.mkdir()
        target = self.base / "fictional-private.json"
        target.write_bytes(b"fictional private bytes")
        original = target.read_bytes()
        for path in (self.record, self.lock):
            with self.subTest(path=path.name):
                try:
                    os.link(target, path)
                except OSError as error:
                    self.skipTest("hard links unavailable: " + type(error).__name__)
                try:
                    self.assertFalse(self.remember())
                    self.assertEqual(registry.software_paths(self.root), {})
                    self.assertEqual(target.read_bytes(), original)
                finally:
                    path.unlink()

    def test_symlinked_storage_is_rejected_without_touching_targets(self):
        target = self.base / "outside"
        target.mkdir()
        private = target / "fictional-private.json"
        private.write_bytes(b"fictional private bytes")
        runtime = self.root / "runtime"
        for link, destination, directory in ((runtime, target, True),
                                              (self.record, private, False), (self.lock, private, False)):
            if link != runtime:
                runtime.mkdir(exist_ok=True)
            try:
                link.symlink_to(destination, target_is_directory=directory)
            except OSError as error:
                self.skipTest("symlinks unavailable: " + type(error).__name__)
            try:
                self.assertFalse(self.remember())
                self.assertEqual(registry.software_paths(self.root), {})
                self.assertEqual(private.read_bytes(), b"fictional private bytes")
            finally:
                link.unlink()
        self.assertEqual(list(target.iterdir()), [private])

    def test_reparse_point_attribute_is_rejected(self):
        original = Path.lstat

        def marked(path, *args, **kwargs):
            value = original(path, *args, **kwargs)
            if path == self.root:
                return mock.Mock(st_mode=value.st_mode, st_file_attributes=0x400)
            return value

        with mock.patch.object(Path, "lstat", marked):
            self.assertFalse(self.remember())
            self.assertEqual(registry.software_paths(self.root), {})
        self.assertFalse((self.root / "runtime").exists())

    def test_threads_merge_distinct_purposes_and_keep_a_single_first_value(self):
        def record(index):
            return self.remember(purpose="thread_" + str(index), path=self.first if index % 2 else self.second)

        with ThreadPoolExecutor(max_workers=6) as executor:
            self.assertTrue(all(executor.map(record, range(12))))
        self.assertEqual(len(registry.software_paths(self.root, "codex")), 12)
        with ThreadPoolExecutor(max_workers=6) as executor:
            results = list(executor.map(lambda index: self.remember(
                purpose="shared", path=self.first if index % 2 else self.second), range(12)))
        self.assertTrue(all(results))
        self.assertIn(registry.software_paths(self.root, "codex")["shared"]["path"],
                      {str(self.first), str(self.second)})

    def child(self, code, *arguments, **kwargs):
        return subprocess.Popen([sys.executable, "-X", "utf8", "-B", "-c", code,
                                 str(Path(registry.__file__).parent), *map(str, arguments)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **kwargs)

    def test_processes_merge_without_losing_software_or_purposes(self):
        start = self.base / "start"
        code = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from host_registry import record_software_path
while not Path(sys.argv[6]).exists():
    time.sleep(0.01)
ok = record_software_path(sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5], 'native_cli')
raise SystemExit(0 if ok else 2)
"""
        children = [self.child(code, self.root, "codex" if index % 2 else "minis", "process_" + str(index),
                               self.first, start) for index in range(6)]
        try:
            start.touch()
            for child in children:
                stdout, stderr = child.communicate(timeout=10)
                self.assertEqual(child.returncode, 0, stdout + stderr)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.communicate(timeout=5)
        records = registry.software_paths(self.root)
        self.assertEqual(set(records), {"codex", "minis"})
        self.assertEqual(sum(len(purposes) for purposes in records.values()), 6)

    def test_process_lock_times_out_and_is_released_by_process_exit(self):
        code = """
import sys
sys.path.insert(0, sys.argv[1])
from host_registry import _software_paths_lock
with _software_paths_lock(sys.argv[2]):
    print('locked', flush=True)
    sys.stdin.read()
"""
        child = self.child(code, self.root, stdin=subprocess.PIPE)
        try:
            self.assertEqual(child.stdout.readline().strip(), "locked")
            started = time.monotonic()
            self.assertFalse(self.remember())
            self.assertLess(time.monotonic() - started, 1.2)
            self.assertFalse(self.record.exists())
        finally:
            child.kill()
            child.communicate(timeout=5)
        self.assertTrue(self.lock.is_file())
        self.assertTrue(self.remember())


if __name__ == "__main__":
    unittest.main()
