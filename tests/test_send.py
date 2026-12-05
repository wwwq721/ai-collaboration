"""Routing and receipt checks without either real AI or network access."""
import contextlib
import io
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import send
import workbuddy
import codex_ipc


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.local = {"machine_name": platform.node(), "device_id": "here"}
        self.book = {"version": 1, "peers": {
            "Codex": {"software": "codex", "device_id": "here", "conversation_id": "cx"},
            "WorkBuddy": {"software": "workbuddy", "device_id": "here", "conversation_id": "wb"},
            "LaterPhone": {"software": "minis", "device_id": "phone", "conversation_id": "mobile"},
        }}
        self.save()
        self.env = mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "cx", "CODEBUDDY_SESSION_ID": ""})
        self.env.start()
        self.addCleanup(self.env.stop)

    def save(self):
        (self.root / "local.json").write_text(json.dumps(self.local), encoding="utf8")
        (self.root / "peers.json").write_text(json.dumps(self.book), encoding="utf8")

    def test_only_two_user_fields_and_correct_target(self):
        text = "中文\n引号\" ' $() ` %PATH%"
        with mock.patch.object(send, "invoke", return_value={"state": "accepted", "turn_id": "private"}) as api, \
             mock.patch.object(send, "check", side_effect=AssertionError("diagnosis is not a send gate")):
            result = send.run({"to": "workbuddy", "text": text}, self.root)
        self.assertEqual(result, {"state": "accepted", "to": "WorkBuddy"})
        args = api.call_args.args
        self.assertEqual(args[1]["conversation_id"], "wb")
        self.assertTrue(args[3].endswith(text))
        self.assertIn("回信给 Codex", args[3])
        self.assertEqual(api.call_args.kwargs["source"], "Codex")
        self.assertEqual(api.call_args.kwargs["root"], self.root)
        api.assert_called_once()

    def test_workbuddy_host_identity_needs_no_from_field(self):
        with mock.patch.dict(os.environ, {"CODEBUDDY_SESSION_ID": "wb", "CODEX_THREAD_ID": ""}), \
             mock.patch.object(send, "invoke", return_value={"state": "accepted"}) as api:
            send.run({"to": "Codex", "text": "回复"}, self.root)
        self.assertEqual(api.call_args.kwargs["source"], "WorkBuddy")
        self.assertEqual(api.call_args.args[1]["conversation_id"], "cx")

    def test_unknown_unsupported_or_disabled_peer_never_contacts_adapter(self):
        self.book["peers"]["Disabled"] = {
            "software": "codex", "device_id": "here", "conversation_id": "other", "enabled": False,
        }
        self.save()
        for alias in ("Unknown", "LaterPhone", "Disabled"):
            with self.subTest(alias=alias), mock.patch.object(send, "invoke") as api:
                with self.assertRaises(send.BridgeError):
                    send.run({"to": alias, "text": "不要发"}, self.root)
                api.assert_not_called()

    def test_new_chat_does_not_claim_original_chat_identity(self):
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "another-chat"}), mock.patch.object(send, "invoke") as api:
            with self.assertRaisesRegex(send.BridgeError, "未唯一登记"):
                send.run({"to": "WorkBuddy", "text": "消息"}, self.root)
            api.assert_not_called()

    def test_copying_local_config_to_different_computer_is_rejected(self):
        self.local["machine_name"] = "different-computer"
        self.save()
        with mock.patch.object(send, "invoke") as api:
            with self.assertRaisesRegex(send.BridgeError, "另一台电脑"):
                send.run({"to": "WorkBuddy", "text": "消息"}, self.root)
            api.assert_not_called()

    def test_ambiguous_receipt_not_retried_or_reported_as_not_sent(self):
        with mock.patch.object(send, "invoke", side_effect=send.BridgeError("超时", "uncertain")) as api:
            with self.assertRaises(send.BridgeError) as caught:
                send.run({"to": "WorkBuddy", "text": "消息"}, self.root)
        self.assertEqual(caught.exception.state, "uncertain")
        self.assertIn("本次消息号", str(caught.exception))
        api.assert_called_once()

    def test_unexpected_adapter_result_is_not_accepted(self):
        with mock.patch.object(send, "invoke", return_value={}) as api:
            with self.assertRaises(send.BridgeError) as caught:
                send.run({"to": "WorkBuddy", "text": "消息"}, self.root)
        self.assertEqual(caught.exception.state, "uncertain")
        api.assert_called_once()


class DependencyDiagnosticTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.python = self.root / "native-python.exe"
        self.python.write_bytes(b"fictional executable; never launched")
        self.local = {"device_id": "fictional-pc", "python": str(self.python)}

    def check(self, software=None, environ=None):
        return send.check(self.local, software, root=self.root, environ={} if environ is None else environ)

    def workbuddy(self):
        install = self.root / "fictional-workbuddy"
        resources = install / "resources/app.asar.unpacked/resources"
        for name in ("extensions/edge-sync/server/index.cjs",
                     "plugins/workbuddy-builtin/skills/library/workbuddy_ipc/__init__.py"):
            path = resources / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("public fixture", encoding="utf8")
        node = self.root / "node.exe"
        node.write_bytes(b"fictional executable; never launched")
        config = self.root / "fictional-config"
        config.mkdir()
        self.local.update(node=str(node), workbuddy_install=str(install), workbuddy_config=str(config))

    def sdk(self):
        python = self.root / (".a2a-env/Scripts/python.exe" if os.name == "nt" else ".a2a-env/bin/python")
        python.parent.mkdir(parents=True)
        python.write_bytes(b"fictional executable; never launched")
        return python

    def test_codex_only_does_not_require_node_or_workbuddy(self):
        with mock.patch.object(send.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as probe:
            result = self.check("codex")
        self.assertEqual(result["state"], "ready")
        self.assertEqual(set(result["checks"]["dependencies"]["items"]), {"python", "native_python", "pywin32"})
        self.assertEqual(probe.call_args.args[0][0], str(self.python))
        for stream in ("stdin", "stdout", "stderr"):
            self.assertEqual(probe.call_args.kwargs[stream], subprocess.DEVNULL)

    def test_workbuddy_only_does_not_probe_pywin32(self):
        self.workbuddy()
        with mock.patch.object(send.subprocess, "run", side_effect=AssertionError("not a Codex check")):
            result = self.check("workbuddy")
        self.assertEqual(result["state"], "ready")
        self.assertNotIn("pywin32", result["checks"]["dependencies"]["items"])

    def test_workbuddy_needs_both_public_interfaces_and_configured_node(self):
        self.workbuddy()
        Path(self.local["node"]).unlink()
        sdk = Path(self.local["workbuddy_install"]) / "resources/app.asar.unpacked/resources/extensions/edge-sync/server/index.cjs"
        sdk.unlink()
        with mock.patch.object(send.shutil, "which", return_value="/fictional/bin/node"), \
             mock.patch.object(send.subprocess, "run") as execute:
            result = self.check("workbuddy")
        dependencies = result["checks"]["dependencies"]
        self.assertEqual(result["state"], "not_ready")
        self.assertFalse(dependencies["items"]["node"])
        self.assertFalse(dependencies["items"]["workbuddy_sdk"])
        self.assertEqual(dependencies["discovered"], {"node": "/fictional/bin/node"})
        execute.assert_not_called()

    def test_minis_checks_its_own_cli_without_desktop_dependencies(self):
        self.local = {"device_id": "fictional-phone", "platform": "minis"}
        with mock.patch.object(send.shutil, "which", side_effect=lambda name: "/fictional/" + name), \
             mock.patch.object(send.subprocess, "run") as execute:
            result = self.check("minis")
        self.assertEqual(result["state"], "ready")
        self.assertEqual(set(result["checks"]["dependencies"]["items"]),
                         {"python", "minis-scheduled", "minis-sessions-cli"})
        execute.assert_not_called()

    def test_no_or_ambiguous_hint_checks_only_common_entry(self):
        for environ in ({}, {"CODEX_THREAD_ID": "cx", "CODEBUDDY_SESSION_ID": "wb"},
                        {"CODEX_THREAD_ID": "invalid\nidentity"}):
            with self.subTest(environ=environ), mock.patch.object(send.subprocess, "run") as execute:
                result = self.check(environ=environ)
            self.assertIsNone(result["software"])
            self.assertEqual(result["selection"], "common")
            self.assertEqual(result["checks"]["dependencies"]["items"], {"python": True})
            execute.assert_not_called()

    def test_hint_does_not_authenticate_or_register_a_chat(self):
        environ = {"CODEX_THREAD_ID": "never-registered-chat"}
        with mock.patch.object(send.subprocess, "run", return_value=SimpleNamespace(returncode=0)), \
             mock.patch("host_adapters.get_adapter", side_effect=AssertionError("no live host")), \
             mock.patch.object(send, "sender_at", side_effect=AssertionError("no source authentication")):
            result = self.check(environ=environ)
        self.assertEqual(result["software"], "codex")
        self.assertEqual(result["selection"], "host_hint")
        self.assertNotIn("never-registered-chat", json.dumps(result))
        self.assertEqual(environ, {"CODEX_THREAD_ID": "never-registered-chat"})

    def test_dependency_success_does_not_claim_live_connection_or_delivery(self):
        with mock.patch.object(send.subprocess, "run", return_value=SimpleNamespace(returncode=0)):
            result = self.check("codex")
        for name in ("connection", "conversation", "admission"):
            self.assertEqual(result["checks"][name], {"state": "not_checked"})
        self.assertEqual(result["scope"], "dependencies")
        self.assertIsNone(result["software_version"])

    def test_sdk_entry_uses_its_interpreter_without_remote_host_requirements(self):
        sdk_python = self.sdk()
        self.local.pop("python")
        with mock.patch.object(send.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as probe:
            result = self.check("a2a")
        self.assertEqual(result["state"], "ready")
        self.assertEqual(probe.call_args.args[0][0], str(sdk_python))
        self.assertEqual(set(result["checks"]["dependencies"]["items"]), {"python", "a2a_python", "a2a_sdk"})

    def test_message_entry_also_reports_missing_required_sdk(self):
        self.local["a2a"] = {"native_chat_protocol": 2}
        result = self.check()
        self.assertEqual(result["state"], "not_ready")
        items = result["checks"]["dependencies"]["items"]
        self.assertFalse(items["a2a_python"])
        self.assertIsNone(items["a2a_sdk"])
        self.assertNotIn("node", items)

    def test_fresh_check_observes_dependency_and_runtime_changes_without_storage(self):
        before = sorted(path.relative_to(self.root).as_posix() for path in self.root.rglob("*"))
        with mock.patch.object(send.subprocess, "run", return_value=SimpleNamespace(returncode=0)), \
             mock.patch.object(send.platform, "python_version", return_value="fictional-v1"):
            first = self.check("codex")
        self.assertEqual(sorted(path.relative_to(self.root).as_posix() for path in self.root.rglob("*")), before)
        self.python.unlink()
        with mock.patch.object(send.subprocess, "run") as probe, \
             mock.patch.object(send.platform, "python_version", return_value="fictional-v2"):
            second = self.check("codex")
        self.assertEqual(first["state"], "ready")
        self.assertEqual(second["state"], "not_ready")
        self.assertNotEqual(first["python_version"], second["python_version"])
        probe.assert_not_called()

    def test_interpreter_failure_or_timeout_is_reported_without_process_output(self):
        for outcome in (SimpleNamespace(returncode=1), subprocess.TimeoutExpired("fictional-python", 10)):
            kwargs = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
            with self.subTest(outcome=type(outcome).__name__), mock.patch.object(send.subprocess, "run", **kwargs):
                result = self.check("codex")
            self.assertEqual(result["state"], "not_ready")
            self.assertEqual(result["error"], "依赖不可用：pywin32")

    def test_dependency_probe_does_not_import_calling_project_or_pythonpath(self):
        marker = self.root / "must-not-run"
        module = self.root / "collaboration_project_canary_1116.py"
        module.write_text("from pathlib import Path\nPath(" + repr(str(marker)) + ").write_text('executed')\n",
                          encoding="utf8")
        previous = Path.cwd()
        try:
            os.chdir(self.root)
            with mock.patch.dict(os.environ, {"PYTHONPATH": str(self.root)}):
                available = send._python_has_modules(sys.executable, ("collaboration_project_canary_1116",))
        finally:
            os.chdir(previous)
        self.assertFalse(available)
        self.assertFalse(marker.exists())

    def test_future_software_can_offer_optional_dependency_hook(self):
        adapter = SimpleNamespace(check_dependencies=mock.Mock(return_value={"future_cli": True}))
        with mock.patch.object(send, "NATIVE_SOFTWARE", send.NATIVE_SOFTWARE | {"future-app"}), \
             mock.patch("host_adapters.get_adapter", return_value=adapter) as factory:
            result = self.check("future-app")
        self.assertEqual(result["state"], "ready")
        self.assertTrue(result["checks"]["dependencies"]["items"]["future_cli"])
        factory.assert_called_once_with(self.local, "future-app", root=self.root)
        adapter.check_dependencies.assert_called_once_with()

    def test_software_without_dependency_diagnostic_is_unknown_not_blocked(self):
        with mock.patch("host_adapters.get_adapter") as factory:
            result = self.check("future-remote-app")
        self.assertEqual(result["state"], "checked")
        self.assertEqual(result["checks"]["dependencies"]["state"], "unknown")
        factory.assert_not_called()

    def test_future_dependency_hook_error_never_exposes_its_message(self):
        adapter = SimpleNamespace(check_dependencies=mock.Mock(side_effect=send.BridgeError("fictional-private-detail")))
        with mock.patch.object(send, "NATIVE_SOFTWARE", send.NATIVE_SOFTWARE | {"future-app"}), \
             mock.patch("host_adapters.get_adapter", return_value=adapter):
            with self.assertRaises(send.BridgeError) as caught:
                self.check("future-app")
        self.assertNotIn("fictional-private-detail", str(caught.exception))
        self.assertIn("BridgeError", str(caught.exception))

    def test_check_cli_keeps_layer_report_and_returns_nonzero_for_missing_dependency(self):
        result = self.check("workbuddy")
        with mock.patch.object(send, "run", return_value=result) as run, \
             mock.patch.object(sys, "argv", ["send.py", "--check", "--software", "workbuddy"]), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            code = send.main()
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(output.getvalue()), result)
        self.assertEqual(run.call_args.args[0]["software"], "workbuddy")
        self.assertEqual(run.call_args.args[0]["mode"], "check")

    def test_explicit_software_does_not_override_send_identity(self):
        with mock.patch.object(send, "load_config", return_value=(self.local, {})), \
             mock.patch.object(send, "invoke") as invoke:
            with self.assertRaisesRegex(send.BridgeError, "仅用于依赖诊断"):
                send.run({"software": "workbuddy", "to": "other", "text": "body"}, self.root)
        invoke.assert_not_called()

    def test_check_never_consults_historical_status_and_accepts_no_message(self):
        with mock.patch.object(send, "load_config", return_value=(self.local, {})), \
             mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch("a2a_transport.invoke", return_value={"state": "accepted"}) as transport:
            result = send.run({"mode": "check"}, self.root)
            with self.assertRaisesRegex(send.BridgeError, "不接收聊天或正文"):
                send.run({"mode": "check", "to": "a-chat", "text": "body"}, self.root)
        self.assertEqual(result["checks"]["admission"]["state"], "not_checked")
        transport.assert_not_called()

    @unittest.skipUnless(os.name == "nt" and shutil.which("powershell.exe"), "PowerShell requires Windows")
    def test_setup_check_forwards_scope_without_unconditional_node(self):
        shutil.copyfile(SCRIPTS.parent / "setup.ps1", self.root / "setup.ps1")
        (self.root / "scripts").mkdir()
        (self.root / "scripts/send.py").write_text(
            "import json,sys\nprint(json.dumps({'args':sys.argv[1:]}))\n", encoding="utf8")
        (self.root / "local.json").write_text(json.dumps({"python": sys.executable}), encoding="utf8")
        process = subprocess.run(
            [shutil.which("powershell.exe"), "-NoProfile", "-File", str(self.root / "setup.ps1"),
             "-Mode", "Check", "-Software", "codex"],
            capture_output=True, text=True, encoding="utf8", timeout=20)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(json.loads(process.stdout), {"args": ["--check", "--software", "codex"]})


class MessageInputTests(unittest.TestCase):
    def cli(self, *args, stdin=b""):
        with io.TextIOWrapper(io.BytesIO(stdin), encoding="utf-8") as stream, \
             mock.patch.object(sys, "stdin", stream), \
             mock.patch.object(sys, "argv", ["send.py", *args]), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            code = send.main()
        return code, json.loads(output.getvalue())

    def test_long_utf8_text_passes_unchanged_through_file_and_pipe(self):
        body = ("中文长正文\r\n" * 1200) + "末尾"
        data = b"\xef\xbb\xbf" + body.encode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "body.txt"
            path.write_bytes(data)
            with mock.patch.object(send, "run", return_value={"state": "accepted"}) as run:
                for source, stdin in ((str(path), b""), ("-", data)):
                    with self.subTest(source=source):
                        code, result = self.cli("Minis", "--file", source, stdin=stdin)
                        self.assertEqual(code, 0)
                        self.assertEqual(result, {"state": "accepted"})
                        self.assertEqual(run.call_args.args[0]["text"], body)

    def test_oversize_read_is_rejected_without_a_send(self):
        body = "中".encode("utf-8") * 24000
        with mock.patch.object(send, "run") as run:
            code, result = self.cli("Minis", "--file", "-", stdin=body)
        self.assertEqual(code, 2)
        self.assertEqual(result["state"], "not_sent")
        self.assertIn("正文超过 64 KiB", result["error"])
        self.assertIn("Minis", result["error"])
        run.assert_not_called()

    def test_json_send_also_rejects_oversize_before_target_lookup(self):
        request = {"to": "Minis", "text": "中文" * 12000}
        local = {"device_id": "here", "a2a": {"message_delivery": True}}
        with mock.patch.object(send, "load_config", return_value=(local, {})), \
             mock.patch.object(send, "resolve_target") as resolve:
            code, result = self.cli("--stdin", stdin=json.dumps(request).encode("utf-8"))
        self.assertEqual(code, 2)
        self.assertEqual(result["state"], "not_sent")
        self.assertIn("正文超过 64 KiB", result["error"])
        resolve.assert_not_called()

    def test_pipe_and_json_options_do_not_compete_for_stdin(self):
        with mock.patch.object(send, "_read_body_file") as read, \
             mock.patch.object(send.json, "load") as load:
            code, result = self.cli("Minis", "--file", "-", "--stdin")
        self.assertEqual(code, 2)
        self.assertEqual(result["state"], "not_sent")
        self.assertIn("只能使用其中一个", result["error"])
        read.assert_not_called()
        load.assert_not_called()

    def test_windows_detects_near_limit_and_replacement_character(self):
        for body in ("x" * 8100, "疑似不完整\ufffd"):
            with self.subTest(body_length=len(body)), \
                 mock.patch.object(send.os, "name", "nt"), \
                 mock.patch.object(sys, "orig_argv", ["python.exe", "send.py", "Minis", body]), \
                 mock.patch.object(send, "run") as run:
                code, result = self.cli("Minis", body)
                self.assertEqual(code, 2)
                self.assertEqual(result["state"], "not_sent")
                self.assertIn("截断", result["error"])
                self.assertIn("--file -", result["error"])
                run.assert_not_called()

    def test_normal_positionals_preserve_text_on_both_platforms(self):
        for platform_name, body in (("nt", "收到"), ("posix", "x" * 8100)):
            with self.subTest(platform=platform_name), \
                 mock.patch.object(send.os, "name", platform_name), \
                 mock.patch.object(sys, "orig_argv", ["python", "send.py", "Minis", body]), \
                 mock.patch.object(send, "run", return_value={"state": "accepted"}) as run:
                code, result = self.cli("Minis", body)
                self.assertEqual(code, 0)
                self.assertEqual(result, {"state": "accepted"})
                self.assertEqual(run.call_args.args[0]["text"], body)


class ReceiptTests(unittest.TestCase):
    def test_malformed_or_duplicate_native_receipt_is_uncertain(self):
        for output in ('{"event":broken', "", '{"event":"result","result":{}}\n' * 2):
            with self.subTest(output=output), self.assertRaises(workbuddy.BridgeError) as caught:
                workbuddy.parse_native_output(output)
            self.assertEqual(caught.exception.state, "uncertain")

    @unittest.skipUnless(shutil.which("node"), "Node not available")
    def test_native_host_rejection_after_send_is_uncertain_and_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            counter = root / "send-count"
            fake = root / "fake-sdk.cjs"
            fake.write_text(
                "function init_lib() {}\n"
                "const lib_exports={handshake:async()=>({sdk:{close:async()=>{},request:async(ch,cmd)=>{"
                "if(cmd.type.endsWith(':get'))return {payload:{success:true,result:{info:{id:'wb',state:'idle'}}}};"
                "require('fs').appendFileSync(" + json.dumps(str(counter)) + ",'sent\\n');"
                "return {payload:{success:false,error:'rejected'}};"
                "}}})};", encoding="utf8",
            )
            request = {"sdkFile": str(fake), "userId": "test", "clientId": "client",
                       "credentials": {}, "deviceId": "device", "conversationId": "wb",
                       "waitIdle": 0, "mode": "send", "text": "test", "messageId": "unique"}
            process = subprocess.run(
                ["node", str(SCRIPTS / "workbuddy_sync.cjs")],
                input=json.dumps(request), text=True, capture_output=True, timeout=10,
            )
            self.assertNotEqual(process.returncode, 0)
            event = json.loads(process.stdout)
            self.assertEqual(event["state"], "uncertain")
            self.assertEqual(counter.read_text().splitlines(), ["sent"])


class CodexIdleRaceTests(unittest.TestCase):
    def setUp(self):
        self.local = {"device_id": "here"}
        self.peer = {"device_id": "here", "conversation_id": "cx"}
        self.clock = 0.0
        self.sleeps = []
        self.client = codex_ipc.CodexIpc()
        self.client.connect = mock.Mock()
        self.client.discover_owner = mock.Mock(return_value="owner")
        self.client.close = mock.Mock()
        self.client.owners["cx"] = {"id": "owner", "supportsUntrustedAppInput": True}
        self.client.request = mock.Mock(return_value={"resultType": "success", "result": {
            "result": {"turn": {"id": "new-turn"}}}})

    @staticmethod
    def snapshot(state):
        return {"conversationState": {
            "resumeState": "resumed", "cwd": "C:\\fixture",
            "threadRuntimeStatus": {"type": "idle" if state == "mismatch" else state},
            "turns": [{"turnId": "old-turn", "items": [],
                       "status": "completed" if state == "idle" else "inProgress"}],
        }}

    def states(self, *states):
        sequence = iter(states)
        last = [states[-1]]

        def follow(thread):
            last[0] = next(sequence, last[0])
            change = self.snapshot(last[0])
            self.client.states[thread] = change
            return change

        self.client.follow = mock.Mock(side_effect=follow)

    def invoke(self, wait_idle):
        def sleep(seconds):
            self.sleeps.append(seconds)
            self.clock += seconds

        with mock.patch.object(codex_ipc, "CodexIpc", return_value=self.client), \
             mock.patch.object(send.time, "monotonic", side_effect=lambda: self.clock), \
             mock.patch.object(send.time, "sleep", side_effect=sleep):
            return send.codex_invoke(self.local, self.peer, "send", "body", None, "fixture", wait_idle)

    def test_user_arrival_between_idle_reads_waits_then_sends_once(self):
        # Outer read is idle, preflight sees the newly active user turn. All
        # retries remain reads; only the final ready state produces one RPC.
        self.states("idle", "active", "active", "idle", "idle")
        result = self.invoke(5)
        self.assertEqual(result["state"], "accepted")
        self.assertEqual(result["route"], "start")
        self.client.request.assert_called_once()
        self.assertEqual(self.client.request.call_args.args[0], "thread-follower-start-turn")
        self.assertEqual(self.sleeps, [2, 2])
        self.client.close.assert_called_once()

    def test_preflight_race_deadline_does_not_send_or_claim_uncertainty(self):
        self.states("idle", "active")
        with self.assertRaises(send.BridgeError) as caught:
            self.invoke(3)
        self.assertEqual(caught.exception.state, "not_sent")
        self.assertEqual(self.clock, 3)
        self.client.request.assert_not_called()

    def test_without_wait_idle_an_inconsistent_snapshot_is_not_retried(self):
        self.states("idle", "mismatch")
        with self.assertRaises(send.BridgeError) as caught:
            self.invoke(0)
        self.assertEqual(caught.exception.state, "not_sent")
        self.assertEqual(self.sleeps, [])
        self.client.request.assert_not_called()

    def test_missing_capability_is_not_retried_even_with_wait_idle(self):
        self.states("idle")
        self.client.owners["cx"]["supportsUntrustedAppInput"] = False
        with self.assertRaises(send.BridgeError) as caught:
            self.invoke(5)
        self.assertEqual(caught.exception.state, "not_sent")
        self.assertEqual(self.sleeps, [])
        self.client.request.assert_not_called()

    def test_rpc_timeout_remains_uncertain_and_is_never_retried(self):
        self.states("idle")
        self.client.request.side_effect = TimeoutError("ambiguous native response")
        with self.assertRaises(send.BridgeError) as caught:
            self.invoke(5)
        self.assertEqual(caught.exception.state, "uncertain")
        self.assertEqual(self.sleeps, [])
        self.client.request.assert_called_once()

    def test_path_recording_failure_does_not_change_admission_or_resend(self):
        self.states("idle", "idle")
        self.client.server_executable = mock.Mock(return_value=sys.executable)
        with mock.patch("host_registry.record_software_path", side_effect=OSError("fictional metadata failure")):
            result = self.invoke(0)
        self.assertEqual(result["state"], "accepted")
        self.client.request.assert_called_once()


if __name__ == "__main__":
    unittest.main()
