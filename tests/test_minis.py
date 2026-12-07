import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import minis
from workbuddy import BridgeError


class MinisCreateTests(unittest.TestCase):
    def test_explicit_new_minis_group_uses_the_existing_group_update_command_once(self):
        options = {"workspace": "new:验收分组"}
        empty = {"groups": []}
        task = {"id": "task-new", "label": "a2a-msg-new", "target": "NEW_SESSION", "trigger": "once"}
        created = {"created": task, "deliveryTarget": {"target": "new", "defaulted": False}}
        schedule = Runner(completed(empty), completed(created))
        self.assertEqual(minis.create_chat("new body", "msg-new", options, schedule)["receipt"]["state"], "queued")
        fired = {**task, "enabled": False, "firedCount": 1, "lastFiredAt": 1, "lastResultSessionId": "actual-chat"}
        resolve = Runner(completed({"tasks": [fired]}), completed(status("actual-chat", group="")),
                         completed(empty), completed({"ok": True}), completed(status("actual-chat", group="验收分组")))
        self.assertEqual(minis.finish_create("task-new", "msg-new", options, resolve)["state"], "accepted")
        self.assertEqual(resolve.calls[3][0][:6],
                         ["minis-sessions-cli", "update", "--id", "actual-chat", "--group", "验收分组"])
        again = Runner(completed({"tasks": [fired]}), completed(status("actual-chat", group="验收分组")))
        self.assertEqual(minis.finish_create("task-new", "msg-new", options, again)["state"], "accepted")
        self.assertEqual(len(again.calls), 2)

    def test_native_new_returns_only_schedule_then_reads_the_original_chat_and_places_it(self):
        group = {"groups": [{"name": "测试组", "session_count": 1}]}
        task = {"id": "task-new", "label": "a2a-msg-new", "target": "NEW_SESSION", "trigger": "once"}
        created = {"created": task, "deliveryTarget": {"target": "new", "defaulted": False}}
        schedule = Runner(completed(group), completed(created))
        options = {"workspace": "测试组"}
        queued = minis.create_chat("new body", "msg-new", options, schedule)
        self.assertEqual(queued["receipt"], {"state": "queued", "stage": "minis_scheduler", "native_id": "task-new"})
        self.assertEqual(schedule.calls[1][0][:6], ["minis-scheduled", "create", "--target", "new", "--after", "1s"])
        pending = Runner(completed({"tasks": [{**task, "enabled": True, "firedCount": 0}]}))
        self.assertIsNone(minis.finish_create("task-new", "msg-new", options, pending))
        fired = {**task, "enabled": False, "firedCount": 1, "lastFiredAt": 1, "lastResultSessionId": "actual-chat"}
        resolve = Runner(completed({"tasks": [fired]}), completed(status("actual-chat", group="")),
                         completed(group), completed({"ok": True}), completed(status("actual-chat", group="测试组")))
        self.assertEqual(minis.finish_create("task-new", "msg-new", options, resolve), {
            "state": "accepted", "stage": "native_host", "native_id": "task-new",
            "created_conversation_id": "actual-chat"})
        self.assertEqual(resolve.calls[3][0][:6],
                         ["minis-sessions-cli", "update", "--id", "actual-chat", "--group", "测试组"])

    def test_explicit_model_is_forwarded_to_scheduler_and_checked_on_the_actual_new_chat(self):
        task = {"id": "task-new", "label": "a2a-msg-new", "target": "NEW_SESSION",
                "trigger": "once", "model": "entry:fixture"}
        runner = Runner(completed({"created": task, "deliveryTarget": {"target": "new", "defaulted": False}}))
        options = {"model": "minis-model-id"}
        self.assertEqual(minis.create_chat("new body", "msg-new", options, runner)["receipt"]["state"], "queued")
        args = runner.calls[0][0]
        self.assertEqual(args[args.index("--model") + 1], "minis-model-id")
        fired = {**task, "enabled": False, "firedCount": 1, "lastFiredAt": 1, "lastResultSessionId": "actual-chat"}
        for effective, expected in (("minis-model-id", "accepted"), ("unrequested-default", "uncertain")):
            with self.subTest(effective=effective):
                resolve = Runner(completed({"tasks": [fired]}), completed(status("actual-chat", model_name=effective)))
                receipt = minis.finish_create("task-new", "msg-new", options, resolve)
                self.assertEqual(receipt["state"], expected)
                self.assertEqual(receipt["created_conversation_id"], "actual-chat")

    def test_unknown_group_is_rejected_before_scheduling(self):
        runner = Runner(completed({"groups": []}))
        with self.assertRaisesRegex(BridgeError, "分组不存在"):
            minis.create_chat("new body", "msg-new", {"workspace": "不存在"}, runner)
        self.assertEqual(len(runner.calls), 1)

    def test_explicit_native_model_rejection_is_not_retried(self):
        error = completed({}, returncode=2)
        error.stdout = "minis-scheduled: --model: no matching model"
        error.stderr = ""
        runner = Runner(error)
        with self.assertRaises(BridgeError) as caught:
            minis.create_chat("new body", "msg-new", {"model": "nonexistent-model"}, runner)
        self.assertEqual(caught.exception.state, "not_sent")
        self.assertEqual(len(runner.calls), 1)


class FirstUsePathTests(unittest.TestCase):
    def test_public_entries_record_only_inside_the_explicit_temporary_root(self):
        from host_registry import software_paths

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            fallback = base / "unused-module-root"
            fallback.mkdir()
            paths = {name: str(base / name) for name in ("minis-sessions-cli", "minis-scheduled")}
            for path in paths.values():
                Path(path).write_text("fictional CLI; never executed", encoding="utf8")
            cases = (
                ("resolve", [completed(status("child", parent_session_id="root")), completed(status("root"))],
                 {"sessions_cli"}),
                ("find", [completed(directory({"session_id": "child"}, {"session_id": "other"})),
                          completed(status("child", parent_session_id="root")),
                          completed(status("root", title="First")), completed(status("other", title="Second"))],
                 {"sessions_cli"}),
                ("cleanup", [completed(status("root", is_running=False)), completed(listed_task()),
                             completed({"deleted": "task-123"})], {"sessions_cli", "scheduled_cli"}),
                ("invoke", [completed(status("root")), completed(created_task("task-123", "a2a-m-123", "root"))],
                 {"sessions_cli", "scheduled_cli"}),
            )
            for operation, outputs, purposes in cases:
                package = base / operation
                package.mkdir()
                with self.subTest(operation=operation), mock.patch.object(minis, "ROOT", fallback), \
                     mock.patch.object(minis.shutil, "which", side_effect=paths.get), \
                     mock.patch.object(minis.subprocess, "run", side_effect=outputs) as runner:
                    if operation == "resolve":
                        self.assertEqual(minis.resolve_conversation(
                            {"MINIS_CHAT_SESSION_ID": "child"}, runner, root=package), "root")
                    elif operation == "find":
                        result = minis.find_chats({"device_id": "fictional-phone"}, runner=runner, root=package)
                        self.assertEqual([chat["conversation_id"] for chat in result["chats"]], ["root", "other"])
                    elif operation == "cleanup":
                        self.assertEqual(minis.cleanup_task("task-123", "msg-1", "root", runner, root=package),
                                         {"state": "removed"})
                    else:
                        self.assertEqual(minis.invoke({}, {"conversation_id": "root"}, "send", "body", "m-123",
                                                     runner=runner, root=package)["state"], "accepted")
                self.assertEqual(runner.call_count, len(outputs))
                for call in runner.call_args_list:
                    executable = call.args[0][0]
                    self.assertTrue(Path(executable).is_absolute())
                    self.assertIn(executable, paths.values())
                recorded = software_paths(package, "minis")
                self.assertEqual(set(recorded), purposes)
                for purpose, record in recorded.items():
                    command = "minis-sessions-cli" if purpose == "sessions_cli" else "minis-scheduled"
                    self.assertEqual(record["path"], paths[command])
                self.assertFalse((fallback / "runtime").exists())

    def test_custom_runner_does_not_register_mock_software_paths(self):
        with tempfile.TemporaryDirectory() as temporary, mock.patch("host_registry.record_software_path") as record:
            root = Path(temporary)
            runner = Runner(completed(status("root")))
            self.assertEqual(minis.resolve_conversation({"MINIS_CHAT_SESSION_ID": "root"}, runner, root=root), "root")
            record.assert_not_called()
            self.assertFalse((root / "runtime").exists())

    def test_actual_follow_up_chain_binds_both_entries_and_never_retries_metadata_error(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = {name: str(Path(directory) / name) for name in ("minis-sessions-cli", "minis-scheduled")}
            for path in paths.values():
                Path(path).write_text("fixture; not executed", encoding="utf8")
            for failure in (False, True):
                outputs = [completed(status("root")), completed(created_task("task-123", "a2a-m-123", "root"))]
                with self.subTest(failure=failure), \
                     mock.patch.object(minis.shutil, "which", side_effect=paths.get), \
                     mock.patch.object(minis.subprocess, "run", side_effect=outputs) as runner, \
                     mock.patch("host_registry.record_software_path", side_effect=OSError("metadata") if failure else None) as record:
                    result = minis.invoke({}, {"conversation_id": "root"}, "send", "body", "m-123", runner=runner)
                self.assertEqual(result["state"], "accepted")
                self.assertEqual(runner.call_count, 2)
                self.assertEqual(runner.call_args_list[0].args[0][0], str(Path(paths["minis-sessions-cli"]).resolve()))
                self.assertEqual(runner.call_args_list[1].args[0][0], str(Path(paths["minis-scheduled"]).resolve()))
                self.assertEqual([call.args[2] for call in record.call_args_list], ["sessions_cli", "scheduled_cli"])

    def test_executes_and_records_same_absolute_cli_for_each_purpose(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "fictional-cli"
            executable.write_text("fixture; not executed", encoding="utf8")
            for command, purpose in (("minis-sessions-cli", "sessions_cli"), ("minis-scheduled", "scheduled_cli")):
                with self.subTest(command=command), \
                     mock.patch.object(minis.shutil, "which", return_value=str(executable)), \
                     mock.patch.object(minis.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as runner, \
                     mock.patch("host_registry.record_software_path") as record:
                    minis._run([command, "status"], runner)
                self.assertEqual(runner.call_args.args[0], [str(executable.resolve()), "status"])
                record.assert_called_once_with(Path(minis.__file__).resolve().parent.parent, "minis", purpose,
                                               str(executable.resolve()), "native_cli")

    def test_failed_cli_does_not_register_and_metadata_error_does_not_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "fictional-cli"
            executable.write_text("fixture; not executed", encoding="utf8")
            for code in (1, 0):
                result = SimpleNamespace(returncode=code)
                with mock.patch.object(minis.shutil, "which", return_value=str(executable)), \
                     mock.patch.object(minis.subprocess, "run", return_value=result) as runner, \
                     mock.patch("host_registry.record_software_path", side_effect=OSError("fixture")) as record:
                    self.assertIs(minis._run(["minis-scheduled", "status"], runner), result)
                runner.assert_called_once()
                self.assertEqual(record.call_count, 1 if code == 0 else 0)


def completed(value, returncode=0):
    return SimpleNamespace(stdout=json.dumps(value), stderr="private diagnostic", returncode=returncode)


def prompt_file_rejection(*, stderr=False):
    diagnostic = json.dumps({"error": "invalid_args",
                             "message": "unknown option: --prompt-file. minis-scheduled accepts --prompt, --session"})
    return SimpleNamespace(stdout="" if stderr else diagnostic, stderr=diagnostic if stderr else "", returncode=1)


def status(session_id, **fields):
    return {"ok": True, "tool": "minis-sessions-cli", "action": "status",
            "data": {"session_id": session_id, **fields}}


def directory(*sessions, total=None):
    return {"ok": True, "tool": "minis-sessions-cli", "action": "list",
            "data": {"count": len(sessions) if total is None else total, "sessions": list(sessions)}}


def created_task(task_id, label, session_id):
    return {
        "created": {
            "id": task_id, "label": label, "target": "APPEND_TO:" + session_id,
            "trigger": "once", "afterSec": 1, "enabled": True,
        },
        "delivery": "Delivery: follow-up",
        "deliveryTarget": {
            "target": "follow-up", "defaulted": False, "sessionId": session_id,
        },
    }


def listed_task(task_id="task-123", label="a2a-msg-1", session_id="root", **fields):
    task = {
        "id": task_id, "label": label, "target": "APPEND_TO:" + session_id,
        "trigger": "once", "enabled": False, "firedCount": 1,
        "lastFiredAt": 123456, "lastResultSessionId": session_id,
        "prompt": "do not retain or return this prompt",
    }
    task.update(fields)
    return {"tasks": [task], "count": 1}


class Runner:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class MinisAdapterTests(unittest.TestCase):
    def test_sender_child_resolves_recursively_to_root(self):
        runner = Runner(
            completed(status("child", parent_session_id="parent")),
            completed(status("parent", parent_session_id="root")),
            completed(status("root")),
        )
        resolved = minis.resolve_conversation({"MINIS_CHAT_SESSION_ID": "child"}, runner)
        self.assertEqual(resolved, "root")
        self.assertEqual([call[0][3] for call in runner.calls], ["child", "parent", "root"])
        self.assertTrue(all(call[1]["timeout"] == 30 for call in runner.calls))

    def test_parent_key_presence_is_not_a_false_value_root_shortcut(self):
        for parent in (None, "", False, 0, "bad id"):
            with self.subTest(parent=parent), self.assertRaises(BridgeError):
                minis.resolve_conversation({"MINIS_CHAT_SESSION_ID": "child"},
                    Runner(completed(status("child", parent_session_id=parent))))

    def test_directory_normalizes_native_parent_chain_and_strips_every_body_field(self):
        runner = Runner(completed(directory(
            {"session_id": "child", "title": "A child title", "preview": "private message"},
            {"session_id": "root", "title": "Algebra", "group": "Courses", "preview": "private"},
            {"session_id": "other", "title": "Geometry", "preview": "Algebra in private body"},
        )), completed(status("child", parent_session_id="root", title="A child title")),
           completed(status("root", title="Algebra", group="Courses", is_running=False,
                            last_message="private", last_tool_result="private")),
           completed(status("other", title="Geometry", group="", is_running=False)))
        result = minis.find_chats({"device_id": "fictional-phone"}, "ALGEBRA", runner)
        self.assertEqual(result, {"chats": [{"device_id": "fictional-phone", "software": "minis",
            "conversation_id": "root", "title": "Algebra", "group": "Courses"}], "complete": True})
        self.assertEqual(runner.calls[0][0], ["minis-sessions-cli", "list", "--limit", "100"])
        self.assertEqual(len(runner.calls), 4)
        self.assertTrue(all(call[0][1] in {"list", "status"} for call in runner.calls))

    def test_directory_ceiling_never_rejects_a_direct_id_outside_candidates(self):
        candidates = [{"session_id": "root-" + str(i), "title": "Chat", "preview": "private"}
                      for i in range(100)]
        runner = Runner(completed(directory(*candidates, total=101)),
            *(completed(status(item["session_id"], title="Chat", is_running=False)) for item in candidates),
            completed(status("outside-directory", title="Older chat", is_running=False)))
        result = minis.find_chats({"device_id": "fictional-phone"}, runner=runner)
        self.assertEqual(len(result["chats"]), 100)
        self.assertFalse(result["complete"])
        self.assertIn("100", result["reason"])
        self.assertEqual(minis.invoke({}, {"conversation_id": "outside-directory"}, "status", runner=runner),
                         {"state": "ready", "exists": True, "busy": False})
        self.assertEqual(runner.calls[-1][0][3], "outside-directory")

    def test_directory_invalid_parent_record_is_not_promoted_or_declared_complete(self):
        for native_status in (status("wrong"), status("child", parent_session_id=""),
                              {"ok": False, "data": {"error": "session_not_found"}}):
            runner = Runner(completed(directory({"session_id": "child", "title": "Fake"})),
                            completed(native_status))
            with self.subTest(native_status=native_status):
                result = minis.find_chats({"device_id": "fictional-phone"}, runner=runner)
                self.assertEqual(result["chats"], [])
                self.assertFalse(result["complete"])

    def test_directory_unknown_shape_or_failed_list_is_not_success(self):
        for payload in ({"ok": False, "data": {"error": "private"}},
                        {"ok": True, "data": {"count": 0}},
                        {"ok": True, "data": {"count": True, "sessions": []}},
                        {"ok": True, "action": "search", "data": {"count": 0, "sessions": []}}):
            runner = Runner(completed(payload))
            with self.subTest(payload=payload), self.assertRaises(BridgeError):
                minis.find_chats({"device_id": "fictional-phone"}, runner=runner)
            self.assertEqual(len(runner.calls), 1)

    def test_missing_or_invalid_current_identity_is_rejected_without_cli(self):
        for environ in ({}, {"MINIS_CHAT_SESSION_ID": "bad id"}, {"MINIS_CHAT_SESSION_ID": ""}):
            runner = Runner()
            with self.subTest(environ=environ), self.assertRaises(BridgeError):
                minis.resolve_conversation(environ, runner)
            self.assertEqual(runner.calls, [])

    def test_missing_parent_record_and_cycle_fail_closed(self):
        with self.assertRaises(BridgeError):
            minis.resolve_conversation(
                {"MINIS_CHAT_SESSION_ID": "child"},
                Runner(completed(status("child", parent_session_id="parent")),
                       completed(status("wrong"))),
            )
        with self.assertRaisesRegex(BridgeError, "循环"):
            minis.resolve_conversation(
                {"MINIS_CHAT_SESSION_ID": "one"},
                Runner(completed(status("one", parent_session_id="two")),
                       completed(status("two", parent_session_id="one"))),
            )

    def test_status_reports_only_explicit_busy_evidence(self):
        unknown = Runner(completed({"ok": True, "data": {"session_id": "root", "title": "Chat"}}))
        result = minis.invoke({}, {"conversation_id": "root"}, "status", runner=unknown)
        self.assertEqual(result, {"state": "ready", "exists": True})

        busy = Runner(completed(status("root", is_running=True)))
        result = minis.invoke({}, {"conversation_id": "root"}, "status", runner=busy)
        self.assertEqual(result, {"state": "ready", "exists": True, "busy": True})

    def test_target_hidden_child_is_rejected_without_schedule(self):
        runner = Runner(completed(status("child", parent_session_id="root")))
        with self.assertRaisesRegex(BridgeError, "隐藏子会话"):
            minis.invoke({}, {"conversation_id": "child"}, "send", "hello", "msg-1", runner=runner)
        self.assertEqual(len(runner.calls), 1)

    def test_wait_observes_idle_and_rejects_ambiguous_host_state(self):
        runner = Runner(completed(status("root", is_running=True)),
                        completed(status("root", is_running=False)))
        with mock.patch("minis.time.sleep") as sleep:
            minis.wait_for_idle("root", 5, runner=runner)
        sleep.assert_called_once()
        self.assertEqual([call[0][1:4] for call in runner.calls],
                         [["status", "--id", "root"], ["status", "--id", "root"]])
        self.assertTrue(all(call[1]["timeout"] <= 5 for call in runner.calls))
        unknown = Runner(completed(status("root", is_running="false")))
        with self.assertRaisesRegex(BridgeError, "没有返回明确的忙闲状态"):
            minis.wait_for_idle("root", 5, runner=unknown)

    def test_send_schedules_explicit_follow_up_and_returns_task_id(self):
        cli = Runner(
            completed(status("root")),
            completed(created_task("task-123", "a2a-m-123", "root")),
        )
        body = json.dumps({
            "message": ("跨设备长正文\r\n" * 1000) + "完整末行",
            "source": "codex", "source_conversation": "chat://test-pc/codex/test-chat",
        }, ensure_ascii=False)

        def runner(argv, **kwargs):
            if argv[0] == "minis-scheduled":
                self.assertNotIn("--prompt", argv)
                prompt_file = Path(argv[argv.index("--prompt-file") + 1])
                self.assertEqual(prompt_file.read_bytes(), body.encode("utf-8"))
            return cli(argv, **kwargs)

        result = minis.invoke(
            {"device_id": "phone"}, {"conversation_id": "root"}, "send", body, "m-123",
            source="laptop", wait_idle=10, runner=runner,
        )
        self.assertEqual(result, {
            "state": "accepted", "scheduled_task_id": "task-123", "route": "follow-up",
        })
        argv = cli.calls[1][0]
        self.assertEqual(argv[:7], ["minis-scheduled", "create", "--target", "follow-up",
                                    "--session", "root", "--after"])
        self.assertEqual(argv[7], "1s")
        self.assertIn("--label", argv)
        self.assertIn("a2a-m-123", argv)
        self.assertFalse(Path(argv[argv.index("--prompt-file") + 1]).exists())
        self.assertEqual(cli.calls[1][1]["timeout"], 30)

    def test_ambiguous_schedule_results_are_uncertain_and_not_retried(self):
        for schedule_result in (
            completed({"ok": True, "created": {"id": "x"}}),
            completed(created_task("x", "wrong-label", "root")),
            completed(created_task("x", "a2a-msg", "other")),
            completed(created_task("x", "a2a-msg", "root"), returncode=1),
            completed({"error": "invalid_args", "message": "unknown option: --prompt-file", "created": {"id": "x"}},
                      returncode=1),
            completed({"error": "other", "message": "unknown option: --prompt-file"}, returncode=1),
            SimpleNamespace(stdout=json.dumps(created_task("x", "a2a-msg", "root")),
                            stderr=prompt_file_rejection().stdout, returncode=1),
            SimpleNamespace(stdout="unknown option: --prompt-file", stderr="", returncode=1),
            RuntimeError("secret prompt details"),
        ):
            runner = Runner(completed(status("root")), schedule_result)
            with self.subTest(result=schedule_result), self.assertRaises(BridgeError) as caught:
                minis.invoke({}, {"conversation_id": "root"}, "send", "hello", "msg", runner=runner)
            self.assertEqual(caught.exception.state, "uncertain")
            self.assertNotIn("secret prompt", str(caught.exception))
            self.assertEqual(len(runner.calls), 2)
            argv = runner.calls[1][0]
            self.assertFalse(Path(argv[argv.index("--prompt-file") + 1]).exists())

    def test_parser_rejection_reuses_the_same_label_and_exact_prompt(self):
        body = "界" * 2730 + "xy"
        self.assertEqual(len(body.encode("utf-8")), 8192)
        for stderr in (False, True):
            runner = Runner(completed(status("root")), prompt_file_rejection(stderr=stderr),
                            completed(created_task("task-123", "a2a-msg", "root")))
            with self.subTest(stderr=stderr):
                result = minis.invoke({}, {"conversation_id": "root"}, "send", body, "msg", runner=runner)
            self.assertEqual((result["state"], result["scheduled_task_id"]), ("accepted", "task-123"))
            first, second = [call[0] for call in runner.calls[1:]]
            self.assertEqual(first[:-2], second[:-2])
            self.assertEqual(first[-2], "--prompt-file")
            self.assertFalse(Path(first[-1]).exists())
            self.assertEqual(second[-2:], ["--prompt", body])

    def test_oversized_legacy_prompt_is_not_submitted(self):
        runner = Runner(completed(status("root")), prompt_file_rejection())
        with self.assertRaises(BridgeError) as caught:
            minis.invoke({}, {"conversation_id": "root"}, "send", "界" * 2731, "msg", runner=runner)
        self.assertEqual(caught.exception.state, "not_sent")
        self.assertIn("8192", str(caught.exception))
        self.assertEqual(len(runner.calls), 2)

    def test_ambiguous_fallback_never_makes_a_third_attempt(self):
        runner = Runner(completed(status("root")), prompt_file_rejection(),
                        completed({"created": {"id": "unverified-task"}}, returncode=1))
        with self.assertRaises(BridgeError) as caught:
            minis.invoke({}, {"conversation_id": "root"}, "send", "hello", "msg", runner=runner)
        self.assertEqual(caught.exception.state, "uncertain")
        self.assertEqual(len(runner.calls), 3)

    def test_unreadable_or_mismatched_status_does_not_prove_session(self):
        for result in (completed({"ok": True, "data": {"title": "some chat"}}),
                       completed(status("other")),
                       completed(status("root"), returncode=1)):
            with self.subTest(result=result), self.assertRaises(BridgeError):
                minis.invoke({}, {"conversation_id": "root"}, "status", runner=Runner(result))

    def test_cleanup_removes_only_a_finished_exact_owned_task(self):
        runner = Runner(
            completed(status("root", is_running=False)),
            completed(listed_task()),
            completed({"deleted": "task-123"}),
        )
        result = minis.cleanup_task("task-123", "msg-1", "root", runner=runner)
        self.assertEqual(result, {"state": "removed"})
        self.assertEqual([call[0] for call in runner.calls], [
            ["minis-sessions-cli", "status", "--id", "root", "--compact"],
            ["minis-scheduled", "list", "--compact"],
            ["minis-scheduled", "delete", "--id", "task-123"],
        ])
        self.assertNotIn("prompt", result)

    def test_cleanup_does_not_delete_while_busy_or_unproven(self):
        for session_receipt in (status("root", is_running=True), status("root")):
            runner = Runner(completed(session_receipt))
            self.assertEqual(minis.cleanup_task("task-123", "msg-1", "root", runner=runner),
                             {"state": "pending"})
            self.assertEqual(len(runner.calls), 1)

    def test_cleanup_requires_exact_task_markers_and_completed_run(self):
        invalid_tasks = (
            listed_task(label="a2a-other"),
            listed_task(session_id="other"),
            listed_task(enabled=True),
            listed_task(firedCount=0),
            listed_task(lastFiredAt=None),
            listed_task(lastResultSessionId="other"),
            listed_task(trigger="loop"),
        )
        for task in invalid_tasks:
            with self.subTest(task={k: v for k, v in task["tasks"][0].items() if k != "prompt"}):
                runner = Runner(completed(status("root", is_running=False)),
                                completed({"tasks": [task["tasks"][0]], "count": 1}))
                self.assertEqual(minis.cleanup_task("task-123", "msg-1", "root", runner=runner),
                                 {"state": "pending"})
                self.assertEqual(len(runner.calls), 2)

    def test_cleanup_returns_missing_without_deleting_and_delete_errors_are_nonfatal(self):
        missing = Runner(completed(status("root", is_running=False)), completed({"tasks": [], "count": 0}))
        self.assertEqual(minis.cleanup_task("task-123", "msg-1", "root", runner=missing),
                         {"state": "missing"})
        self.assertEqual(len(missing.calls), 2)

        failed_delete = Runner(completed(status("root", is_running=False)), completed(listed_task()),
                               completed({"error": "private diagnostic"}, returncode=1))
        self.assertEqual(minis.cleanup_task("task-123", "msg-1", "root", runner=failed_delete),
                         {"state": "pending"})
        self.assertEqual(len(failed_delete.calls), 3)

    def test_expired_cleanup_cancels_only_exact_unfired_task(self):
        runner = Runner(
            completed(status("root", is_running=False)),
            completed(listed_task(enabled=True, firedCount=0, lastFiredAt=None,
                                  lastResultSessionId=None)),
            completed({"deleted": "task-123"}),
        )
        self.assertEqual(minis.cleanup_task("task-123", "msg-1", "root", runner=runner, expired=True),
                         {"state": "removed"})
        self.assertEqual(runner.calls[-1][0], ["minis-scheduled", "delete", "--id", "task-123"])

    def test_unexpired_unfired_and_expired_claimed_or_running_tasks_stay_pending(self):
        unfired = listed_task(enabled=True, firedCount=0, lastFiredAt=None,
                              lastResultSessionId=None)
        runner = Runner(completed(status("root", is_running=False)), completed(unfired))
        self.assertEqual(minis.cleanup_task("task-123", "msg-1", "root", runner=runner),
                         {"state": "pending"})
        self.assertEqual(len(runner.calls), 2)

        # The alarm has claimed the one-shot but its dispatch has not yet
        # completed; no lastFiredAt receipt means deletion could race a run.
        claimed = listed_task(enabled=False, firedCount=1, lastFiredAt=None,
                              lastResultSessionId=None)
        runner = Runner(completed(status("root", is_running=False)), completed(claimed))
        self.assertEqual(minis.cleanup_task("task-123", "msg-1", "root", runner=runner, expired=True),
                         {"state": "pending"})
        self.assertEqual(len(runner.calls), 2)

        runner = Runner(completed(status("root", is_running=True)))
        self.assertEqual(minis.cleanup_task("task-123", "msg-1", "root", runner=runner, expired=True),
                         {"state": "pending"})
        self.assertEqual(len(runner.calls), 1)

    def test_expiry_never_deletes_a_task_with_wrong_ownership_markers(self):
        for task in (listed_task(label="a2a-other", enabled=True, firedCount=0),
                     listed_task(session_id="other", enabled=True, firedCount=0),
                     listed_task(trigger="loop", enabled=True, firedCount=0)):
            with self.subTest(task=task["tasks"][0]):
                runner = Runner(completed(status("root", is_running=False)), completed(task))
                self.assertEqual(minis.cleanup_task("task-123", "msg-1", "root",
                                                    runner=runner, expired=True), {"state": "pending"})
                self.assertEqual(len(runner.calls), 2)


if __name__ == "__main__":
    unittest.main()
