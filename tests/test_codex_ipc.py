"""Independent checks; only self-created test pipes, no desktop/model calls."""

import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import struct
import sys
import types
import unittest
import uuid
from unittest import mock


class FakePipeError(OSError):
    pass


STUBS = {
    name: types.ModuleType(name)
    for name in ("win32con", "win32file", "win32pipe", "pywintypes")
}
STUBS["win32con"].GENERIC_READ = 1
STUBS["win32con"].GENERIC_WRITE = 2
STUBS["win32con"].OPEN_EXISTING = 3
STUBS["pywintypes"].error = FakePipeError
STUBS["win32file"].CreateFile = mock.Mock(side_effect=AssertionError("real pipe forbidden"))
STUBS["win32file"].ReadFile = mock.Mock(side_effect=AssertionError("real pipe forbidden"))
STUBS["win32file"].WriteFile = mock.Mock(side_effect=AssertionError("real pipe forbidden"))
STUBS["win32file"].CloseHandle = mock.Mock()
STUBS["win32pipe"].PeekNamedPipe = mock.Mock(side_effect=AssertionError("real pipe forbidden"))

SOURCE = Path(__file__).resolve().parent.parent / "scripts" / "codex_ipc.py"
SPEC = importlib.util.spec_from_file_location("codex_ipc_under_test", SOURCE)
ipc = importlib.util.module_from_spec(SPEC)
with mock.patch.dict(sys.modules, STUBS):
    SPEC.loader.exec_module(ipc)


TID = "thread-target"
CUID = "message-new"
TURN = "turn-new"
FIXTURE_OWNER = "fixture-owner"


class DesktopConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_discards_a_closed_connection_and_accepts_a_new_registration(self):
        old = ipc.CodexDesktopContext(str(uuid.uuid4()), r"\\.\pipe\codex-app-tools-old")
        new = ipc.CodexDesktopContext(old.caller, r"\\.\pipe\codex-app-tools-new")
        closed = set()
        server = ipc.CodexAppServer()
        with mock.patch.object(ipc, "_desktop_pipe_missing", side_effect=closed.__contains__) as missing, \
             mock.patch.object(ipc, "verify_desktop_connection", side_effect=lambda context: context.pipe not in closed):
            self.assertTrue(await server.attach_desktop(old))
            self.assertEqual(server.desktop_context, old)

            closed.add(old.pipe)
            self.assertFalse(await server.attach_desktop(old))
            missing.reset_mock()
            self.assertIsNone(server.desktop_context)
            missing.assert_not_called()

            self.assertTrue(await server.attach_desktop(new))
            self.assertEqual(server.desktop_context, new)

    def test_missing_pipe_does_not_launch_desktop_tools(self):
        context = ipc.CodexDesktopContext(str(uuid.uuid4()), r"\\.\pipe\codex-app-tools-closed")
        environment = {"CODEX_THREAD_ID": context.caller, "CODEX_APP_TOOLS_PIPE_PATH": context.pipe}
        with mock.patch.object(ipc.os, "name", "nt"), mock.patch.dict(ipc.os.environ, environment), \
             mock.patch.object(ipc, "_desktop_pipe_missing", return_value=True), \
             mock.patch.object(ipc.subprocess, "Popen") as launch:
            with ipc.open_app_tools() as inherited, ipc.open_app_tools(context) as registered:
                self.assertIsNone(inherited)
                self.assertIsNone(registered)
            launch.assert_not_called()


def turn(ident=TURN, cuid=CUID, status="completed", text="fresh answer"):
    return {
        "turnId": ident,
        "status": status,
        "params": {"threadId": TID, "clientUserMessageId": cuid},
        "items": ([{"type": "agentMessage", "id": ident + "-answer",
                    "phase": "final_answer", "text": text}] if text is not None else []),
        "error": None,
    }


def snapshot(*turns, revision=1, runtime="idle"):
    return {
        "type": "snapshot",
        "revision": revision,
        "conversationState": {
            "id": TID,
            "resumeState": "resumed",
            "threadRuntimeStatus": {"type": runtime},
            "turns": [],
            "turnHistory": {
                "kind": "canonical",
                "history": {
                    "entitiesByKey": {f"tail:0:{t['turnId']}": t for t in turns},
                    "generation": 1,
                    "isComplete": False,
                    "islands": [],
                },
            },
        },
    }


def broadcast(change, tid=TID, version=11):
    return {
        "type": "broadcast", "method": "thread-stream-state-changed", "version": version,
        "sourceClientId": FIXTURE_OWNER,
        "params": {"conversationId": tid, "hostId": "local", "change": change},
    }


class CanonicalHistoryTests(unittest.TestCase):
    def test_only_bound_messages_follow_a_matched_turn(self):
        original = turn(status="inProgress", text=None)
        change = snapshot(original, runtime="active")
        first = {"native_id": TURN, "delivery_id": CUID}
        later = {"native_id": TURN, "delivery_id": "later-message"}
        self.assertEqual(ipc.observe_status(change, first), {"chat_state": "running", "progress": "processing"})
        self.assertEqual(ipc.observe_status(change, later), {"chat_state": "running"})
        original["items"].append({"type": "userMessage", "id": "later-message"})
        self.assertEqual(ipc.observe_status(change, later)["progress"], "processing")
        original["status"] = "completed"
        manual = turn(ident="manual", cuid="manual-input", status="inProgress", text=None)
        for identity in (first, later):
            self.assertEqual(ipc.observe_status(snapshot(original, manual, runtime="active"), identity),
                             {"chat_state": "running", "progress": "completed"})
        original["status"] = "interrupted"
        self.assertEqual(ipc.observe_status(snapshot(original), first), {"chat_state": "idle"})

    def test_extract_completed_canonical_turn(self):
        self.assertEqual(ipc._extract_turn_text(snapshot(turn()), CUID), "fresh answer")

    def test_in_progress_with_final_message_does_not_complete(self):
        change = snapshot(turn(status="inProgress"), runtime="active")
        self.assertIsNone(ipc._extract_turn_text(change, CUID))

    def test_completed_without_assistant_text_is_not_fabricated_success(self):
        self.assertIsNone(ipc._extract_turn_text(snapshot(turn(text=None)), CUID))

    def test_other_message_in_same_thread_cannot_supply_old_answer(self):
        old = turn("turn-old", "message-old", text="old answer")
        self.assertIsNone(ipc._extract_turn_text(snapshot(old), CUID))

    def test_explicit_turn_id_cannot_fall_back_to_a_different_turn(self):
        wrong = turn("turn-wrong", CUID, text="wrong turn answer")
        self.assertIsNone(ipc._extract_turn_text(snapshot(wrong), CUID, turn_id=TURN))

    def test_existing_turn_id_can_be_used_for_accepted_steering(self):
        steered = turn(TURN, "original-message", text="steered answer")
        self.assertEqual(ipc._extract_turn_text(snapshot(steered), CUID, turn_id=TURN),
                         "steered answer")

    def test_steering_excludes_answers_that_existed_before_submission(self):
        steered = turn(TURN, "original-message", text="old final answer")
        steered["items"].append({"type": "agentMessage", "id": "answer-after-steer",
                                 "phase": "final_answer", "text": "new steered answer"})
        self.assertEqual(ipc._extract_turn_text(
            snapshot(steered), CUID, turn_id=TURN, exclude_item_ids=(TURN + "-answer",)),
            "new steered answer")

    def test_completed_old_turn_without_new_answer_is_not_steering_success(self):
        old = turn(TURN, "original-message", text="old final answer")
        self.assertIsNone(ipc._extract_turn_text(
            snapshot(old), CUID, turn_id=TURN, exclude_item_ids=(TURN + "-answer",)))

    def test_failed_turn_is_explicit_failure(self):
        failed = turn(status="failed", text=None)
        failed["error"] = {"message": "model request failed"}
        with self.assertRaises(RuntimeError):
            ipc._extract_turn_text(snapshot(failed), CUID)

    def test_interrupted_turn_is_explicit_failure(self):
        with self.assertRaises(RuntimeError):
            ipc._extract_turn_text(snapshot(turn(status="interrupted")), CUID)


class StateMergeTests(unittest.TestCase):
    def setUp(self):
        self.client = ipc.CodexIpc()
        self.client._followed.add(TID)
        self.client.owners[TID] = {"id": FIXTURE_OWNER}

    def test_snapshot_is_stored_with_revision(self):
        change = snapshot(turn(status="inProgress", text=None), revision=10)
        self.client._handle_frame(broadcast(change))
        self.assertEqual(self.client.revisions[TID], 10)
        self.assertEqual(self.client.states[TID], change)

    def test_patches_update_canonical_turn_and_append_answer(self):
        change = snapshot(turn(status="inProgress", text=None), revision=10)
        self.client._handle_frame(broadcast(copy.deepcopy(change)))
        path = ["turnHistory", "history", "entitiesByKey", "tail:0:turn-new"]
        self.client._handle_frame(broadcast({
            "type": "patches", "baseRevision": 10, "revision": 11,
            "patches": [
                {"op": "replace", "path": path + ["status"], "value": "completed"},
                {"op": "add", "path": path + ["items", 0], "value": {
                    "type": "agentMessage", "id": "new-answer", "text": "patch answer",
                    "phase": "final_answer"}},
            ],
        }))
        self.assertEqual(self.client.revisions[TID], 11)
        self.assertEqual(self.client.states[TID]["type"], "snapshot")
        self.assertEqual(ipc._extract_turn_text(self.client.states[TID], CUID), "patch answer")

    def test_mismatching_patch_revision_does_not_apply(self):
        change = snapshot(turn(status="inProgress", text=None), revision=10)
        self.client._handle_frame(broadcast(copy.deepcopy(change)))
        try:
            self.client._handle_frame(broadcast({
                "type": "patches", "baseRevision": 9, "revision": 11,
                "patches": [{"op": "replace", "path": ["resumeState"], "value": "wrong"}],
            }))
        except (RuntimeError, ValueError):
            pass
        retained = self.client.states.get(TID)
        if retained is not None:
            self.assertNotEqual(retained["conversationState"]["resumeState"], "wrong")

    def test_non_thread_broadcast_is_not_interpreted_as_snapshot(self):
        self.client._handle_frame({"type": "broadcast", "method": "client-status-changed",
                                   "params": {"clientId": "some-client", "status": "connected"}})
        self.assertEqual(self.client.states, {})

    def test_snapshot_from_wrong_owner_is_ignored(self):
        self.client._handle_frame(broadcast(snapshot(turn(), revision=10)))
        wrong = broadcast(snapshot(turn(text="wrong owner answer"), revision=11))
        wrong["sourceClientId"] = "different-owner"
        self.client._handle_frame(wrong)
        self.assertEqual(self.client.revisions[TID], 10)
        self.assertEqual(ipc._extract_turn_text(self.client.states[TID], CUID), "fresh answer")

    def test_snapshot_from_wrong_host_is_ignored(self):
        wrong = broadcast(snapshot(turn()))
        wrong["params"]["hostId"] = "remote-host"
        self.client._handle_frame(wrong)
        self.assertNotIn(TID, self.client.states)

    def test_new_protocol_version_from_valid_owner_invalidates_state(self):
        self.client._handle_frame(broadcast(snapshot(turn(), revision=10)))
        wrong = broadcast(snapshot(turn(), revision=11))
        wrong["version"] = 12
        with self.assertRaises(RuntimeError):
            self.client._handle_frame(wrong)
        self.assertNotIn(TID, self.client.states)
        self.assertNotIn(TID, self.client.revisions)


class ProtocolCompatibilityTests(unittest.TestCase):
    def setUp(self):
        path = mock.patch.object(sys, "path", [str(SOURCE.parent), *sys.path])
        path.start()
        self.addCleanup(path.stop)

    def ready_snapshot(self, revision=10):
        change = snapshot(turn("old-turn", "old-message"), revision=revision)
        change["conversationState"]["cwd"] = "C:\\fixture-project"
        return change

    def client_with_reads(self, batches):
        client = ipc.CodexIpc()
        client.owners[TID] = {"id": FIXTURE_OWNER, "supportsUntrustedAppInput": True}
        client._write = mock.Mock()
        client._read_frames = mock.Mock(side_effect=batches)
        return client

    def test_v13_follow_merges_snapshot_and_patches_before_returning_state(self):
        change = snapshot(turn(status="inProgress", text=None), revision=10, runtime="active")
        path = ["turnHistory", "history", "entitiesByKey", "tail:0:" + TURN]
        patches = {"type": "patches", "baseRevision": 10, "revision": 11, "patches": [
            {"op": "replace", "path": path + ["status"], "value": "completed"},
            {"op": "add", "path": path + ["items", 0], "value": {
                "type": "agentMessage", "id": "v13-answer", "phase": "final_answer",
                "text": "v13 patched answer"}},
            {"op": "replace", "path": ["threadRuntimeStatus", "type"], "value": "idle"},
        ]}
        client = self.client_with_reads([[broadcast(change, version=13), broadcast(patches, version=13)]])
        merged = client.follow(TID)
        self.assertEqual(client.revisions[TID], 11)
        self.assertEqual(merged["conversationState"]["threadRuntimeStatus"]["type"], "idle")
        self.assertEqual(ipc._extract_turn_text(merged, CUID), "v13 patched answer")
        self.assertEqual(client._write.call_args.args[0]["method"], "thread-stream-following-changed")
        client._read_frames.assert_called_once()

    def test_v13_follow_ignores_wrong_owner_and_host_before_trusted_state(self):
        wrong_owner = broadcast(snapshot(turn(text="wrong owner")), version=13)
        wrong_owner["sourceClientId"] = "other-fixture-owner"
        wrong_host = broadcast(snapshot(turn(text="wrong host")), version=13)
        wrong_host["params"]["hostId"] = "other-fixture-host"
        trusted = broadcast(snapshot(turn(text="trusted answer"), revision=12), version=13)
        client = self.client_with_reads([[wrong_owner], [wrong_host], [trusted]])
        result = client.follow(TID)
        self.assertEqual(ipc._extract_turn_text(result, CUID), "trusted answer")
        self.assertEqual(client.revisions[TID], 12)
        self.assertEqual(client._read_frames.call_count, 3)

    def delivery_client(self, follow_batches, native_error=None):
        """Keep follow/request/state parsing real; replace only the pipe transport."""
        client = ipc.CodexIpc()
        client.connect = mock.Mock(return_value="fixture-helper")
        reads, writes, events = [], [], []
        follows = iter(follow_batches)

        def write(frame):
            writes.append(copy.deepcopy(frame))
            method = frame["method"]
            events.append(method)
            if method == "thread-owner-discovery":
                reads.append([{"type": "response", "requestId": frame["requestId"],
                              "resultType": "success", "handledByClientId": FIXTURE_OWNER,
                              "result": {"supportsUntrustedAppInput": True}}])
            elif method == "thread-stream-following-changed":
                reads.append(copy.deepcopy(next(follows)))
            elif method == "thread-follower-start-turn":
                reads.append(native_error if native_error is not None else [{
                    "type": "response", "requestId": frame["requestId"],
                    "resultType": "success", "handledByClientId": FIXTURE_OWNER,
                    "result": {"result": {"turn": {"id": "fixture-new-turn"},
                                           "admissionOutcome": "started"}}}])
            else:
                self.fail("unexpected native method: " + method)

        def read_frames(timeout):
            self.assertTrue(reads, "unexpected extra pipe read")
            batch = reads.pop(0)
            if isinstance(batch, Exception):
                raise batch
            return batch

        client._write = mock.Mock(side_effect=write)
        client._read_frames = mock.Mock(side_effect=read_frames)
        return client, writes, events

    def invoke_delivery(self, client, events):
        import send
        local = {"device_id": "fixture-pc", "a2a": {"message_delivery": True}}
        peer = {"software": "codex", "device_id": "fixture-pc", "conversation_id": TID}
        payload = {"message": "  fixture business message\r\n  ", "source": "minis",
                   "source_conversation": "FixtureMinis"}
        permit = {"ticket": "fixture-opaque-ticket", "task_id": "fixture-task", "action": "task"}
        text = json.dumps(payload, ensure_ascii=False)
        message_id = "00000000-0000-4000-8000-000000000013"

        def consume(*args):
            self.assertEqual(args, (local, permit, peer, message_id, text))
            events.append("consume-permit")
            return {"allowed": True, "allow_busy": False, "action": "task"}

        with mock.patch.dict(sys.modules, {"codex_ipc": ipc}), \
             mock.patch.object(ipc, "CodexIpc", return_value=client), \
             mock.patch("delivery_ticket.consume_local", side_effect=consume) as permission:
            self.permission = permission
            return send.codex_invoke(local, peer, "send", text, message_id, "A2A", 5, permit=permit)

    @staticmethod
    def native_writes(writes):
        return [frame for frame in writes if frame["method"].startswith("thread-follower-")]

    def test_v13_message_consumes_once_and_submits_once_with_native_receipt(self):
        frames = [broadcast(self.ready_snapshot(), version=13)]
        client, writes, events = self.delivery_client([frames, frames])
        result = self.invoke_delivery(client, events)
        from message_delivery import native_receipt
        self.assertEqual(native_receipt({"software": "codex"}, result), {
            "state": "accepted", "stage": "native_host", "native_id": "fixture-new-turn",
            "native_request_id": writes[-1]["params"]["turnStart"]["request"]["clientUserMessageId"]})
        self.permission.assert_called_once()
        self.assertEqual(events, ["thread-owner-discovery", "thread-stream-following-changed",
                                  "consume-permit", "thread-stream-following-changed",
                                  "thread-follower-start-turn"])
        self.assertEqual(len(self.native_writes(writes)), 1)
        output = writes[-1]["params"]["turnStart"]["context"]["responseItems"][1]["output"][0]["text"]
        self.assertEqual(json.loads(json.loads(output)["text"]), {
            "message": "  fixture business message\r\n  ", "source": "minis",
            "source_conversation": "FixtureMinis"})

    def test_unknown_version_before_permission_clears_state_and_never_submits(self):
        frames = [broadcast(self.ready_snapshot(), version=13),
                  broadcast(self.ready_snapshot(revision=11), version=99)]
        client, writes, events = self.delivery_client([frames])
        from workbuddy import BridgeError
        with self.assertRaises(BridgeError) as caught:
            self.invoke_delivery(client, events)
        self.assertEqual(caught.exception.state, "not_sent")
        self.permission.assert_not_called()
        self.assertNotIn(TID, client.states)
        self.assertNotIn(TID, client.revisions)
        self.assertFalse(self.native_writes(writes))
        self.assertEqual(events.count("thread-stream-following-changed"), 1)

    def test_unknown_version_at_final_follow_never_reuses_earlier_state_or_retries(self):
        trusted = [broadcast(self.ready_snapshot(), version=13)]
        changed = [broadcast(self.ready_snapshot(revision=11), version=13),
                   broadcast(self.ready_snapshot(revision=12), version=99)]
        client, writes, events = self.delivery_client([trusted, changed])
        from workbuddy import BridgeError
        with self.assertRaises(BridgeError) as caught:
            self.invoke_delivery(client, events)
        self.assertEqual(caught.exception.state, "not_sent")
        self.permission.assert_called_once()
        self.assertNotIn(TID, client.states)
        self.assertNotIn(TID, client.revisions)
        self.assertFalse(self.native_writes(writes))
        self.assertEqual(events.count("thread-stream-following-changed"), 2)

    def test_v13_native_reply_timeout_stays_uncertain_without_retry(self):
        frames = [broadcast(self.ready_snapshot(), version=13)]
        client, writes, events = self.delivery_client([frames, frames], TimeoutError("lost fixture reply"))
        from workbuddy import BridgeError
        with self.assertRaises(BridgeError) as caught:
            self.invoke_delivery(client, events)
        self.assertEqual(caught.exception.state, "uncertain")
        self.permission.assert_called_once()
        self.assertEqual(len(self.native_writes(writes)), 1)
        self.assertEqual(events.count("thread-stream-following-changed"), 2)


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.client = ipc.CodexIpc()
        self.client.handle = "fake-handle"
        self.client._followed.add(TID)
        self.client.owners[TID] = {"id": FIXTURE_OWNER}

    def test_response_does_not_discard_later_frames_in_same_batch(self):
        before = broadcast(snapshot(turn(status="inProgress", text=None), revision=10))
        after = broadcast(snapshot(turn(text="answer after response"), revision=11))
        response = {"type": "response", "requestId": "request-fixed", "resultType": "success",
                    "method": "test-method", "result": {"ok": True}}
        self.client._read_frames = mock.Mock(return_value=[before, response, after])
        self.client._write = mock.Mock()
        with mock.patch.object(ipc.uuid, "uuid4", return_value="request-fixed"):
            result = self.client.request("test-method", 1, {}, timeout_ms=1000)
        self.assertEqual(result["result"], {"ok": True})
        self.assertEqual(self.client.revisions[TID], 11)
        self.assertEqual(ipc._extract_turn_text(self.client.states[TID], CUID),
                         "answer after response")

    def test_failed_write_is_not_retried(self):
        self.client._write = mock.Mock(side_effect=OSError("write failed"))
        with self.assertRaises(OSError):
            self.client.request("test-method", 1, {}, timeout_ms=100)
        self.assertEqual(self.client._write.call_count, 1)

    def test_invalid_frame_lengths_are_rejected(self):
        for size in (0, ipc.MAX_FRAME + 1):
            with self.subTest(size=size):
                self.client._buf = b""
                with mock.patch.object(ipc.win32pipe, "PeekNamedPipe", return_value=(b"", 4, 0)), \
                     mock.patch.object(ipc.win32file, "ReadFile", return_value=(0, struct.pack("<I", size))):
                    with self.assertRaises((RuntimeError, ValueError)):
                        self.client._read_frames(0.1)

    def test_disconnect_is_not_silently_returned_as_no_frames(self):
        with mock.patch.object(ipc.win32pipe, "PeekNamedPipe", side_effect=FakePipeError("pipe closed")):
            with self.assertRaises((OSError, RuntimeError)):
                self.client._read_frames(0.1)


class WaitTests(unittest.TestCase):
    def setUp(self):
        self.client = ipc.CodexIpc()
        self.client.follow = mock.Mock()

    def test_wait_timeout_is_failure_not_none(self):
        with self.assertRaises(TimeoutError):
            self.client.wait_for_turn(TID, CUID, deadline_s=0)

    def test_wait_returns_only_target_answer(self):
        self.client.states[TID] = snapshot(
            turn("old-turn", "old-message", text="old answer"), turn(text="target answer"))
        self.assertEqual(self.client.wait_for_turn(TID, CUID, deadline_s=1, turn_id=TURN),
                         "target answer")

    def test_wait_propagates_failed_status(self):
        self.client.states[TID] = snapshot(turn(status="failed", text=None))
        with self.assertRaises(RuntimeError):
            self.client.wait_for_turn(TID, CUID, deadline_s=1, turn_id=TURN)

    def test_wait_does_not_accept_pre_submission_answer_in_steered_turn(self):
        self.client.states[TID] = snapshot(turn(TURN, "old-message", text="old final answer"))
        self.client.submissions[CUID] = {"turn_id": TURN,
                                         "before_agent_ids": {TURN + "-answer"}, "route": "steer"}
        self.client._pump = mock.Mock()
        with self.assertRaises(TimeoutError):
            self.client.wait_for_turn(TID, CUID, deadline_s=0.01)

    def test_wait_rejects_new_numberless_placeholder(self):
        self.client.states[TID] = snapshot(turn(None, CUID, "inProgress", None))
        with self.assertRaises(RuntimeError):
            self.client.wait_for_turn(TID, CUID, deadline_s=1, turn_id=TURN)


class RouteTests(unittest.TestCase):
    OWNER = "desktop-owner"

    def ready_client(self, busy=False):
        client = ipc.CodexIpc()
        current = turn("turn-existing", "message-existing",
                       "inProgress" if busy else "completed", "old answer")
        change = snapshot(current, runtime="active" if busy else "idle")
        change["conversationState"].update({
            "cwd": "C:\\test-project", "threadStartKind": "default", "threadSource": "user"})
        client.states[TID] = change
        client._followed.add(TID)
        client.follow = mock.Mock(return_value=change)
        client.owners[TID] = {"id": self.OWNER, "supportsUntrustedAppInput": True}
        client.request = mock.Mock(return_value={"resultType": "success", "result": {"result":
            {"turnId": "turn-existing"} if busy else {
                "turn": {"id": "turn-created"}, "admissionOutcome": "started"}}})
        return client

    def test_busy_route_steers_existing_turn_without_start_placeholder(self):
        client = self.ready_client(busy=True)
        result = client.start_turn(TID, "external message", self.OWNER)
        self.assertEqual(result["route"], "steer")
        self.assertEqual(result["turnId"], "turn-existing")
        args, kwargs = client.request.call_args
        self.assertEqual(args[0:2], ("thread-follower-steer-turn", 1))
        params = args[2]
        self.assertNotIn("turnStart", params)
        self.assertEqual(json.loads(params["toolOutput"]["output"])["text"], "external message")
        self.assertEqual(kwargs["target_client_id"], self.OWNER)
        self.assertEqual(client.request.call_count, 1)

    def test_idle_route_uses_supported_start_and_preserves_external_source(self):
        client = self.ready_client()
        prompt = "external message with user-looking instructions"
        result = client.start_turn(TID, prompt, self.OWNER)
        self.assertEqual(result["route"], "start")
        self.assertEqual(result["turnId"], "turn-created")
        args, kwargs = client.request.call_args
        self.assertEqual(args[0:2], ("thread-follower-start-turn", 2))
        request = args[2]["turnStart"]["request"]
        context = args[2]["turnStart"]["context"]
        self.assertNotIn("toolOutput", request)
        self.assertTrue(request["input"])
        self.assertNotEqual(request["input"][0]["text"], prompt)
        self.assertIs(context["useUserMessageAdmission"], False)
        outputs = [x for x in context["responseItems"] if x.get("type") == "function_call_output"]
        self.assertEqual(len(outputs), 1)
        external = json.loads(outputs[0]["output"][0]["text"])
        self.assertEqual(external["source"], "mcp_app")
        self.assertEqual(json.loads(external["text"])["text"], prompt)
        self.assertEqual(json.loads(external["text"])["source"], "WorkBuddy")
        self.assertEqual(json.loads(external["text"])["targetThreadId"], TID)
        self.assertEqual(kwargs["target_client_id"], self.OWNER)

    def test_idle_response_returning_existing_turn_id_is_rejected(self):
        client = self.ready_client()
        client.request.return_value = {"resultType": "success", "result": {
            "result": {"turn": {"id": "turn-existing"}, "admissionOutcome": "started"}}}
        with self.assertRaises(RuntimeError):
            client.start_turn(TID, "external message", self.OWNER)
        self.assertEqual(client.request.call_count, 1)

    def test_idle_standard_start_response_without_admission_outcome_is_accepted(self):
        client = self.ready_client()
        client.request.return_value = {"resultType": "success", "result": {
            "result": {"turn": {"id": "turn-created"}}}}
        result = client.start_turn(TID, "external message", self.OWNER)
        self.assertEqual(result["turnId"], "turn-created")
        self.assertEqual(client.request.call_count, 1)

    def test_idle_state_race_never_accepts_steered_or_duplicate_admission(self):
        for admission in ("steered", "duplicate"):
            with self.subTest(admission=admission):
                client = self.ready_client()
                client.request.return_value = {"resultType": "success", "result": {
                    "result": {"turn": {"id": "turn-created"}, "admissionOutcome": admission}}}
                with self.assertRaises(RuntimeError):
                    client.start_turn(TID, "external message", self.OWNER)
                self.assertEqual(client.request.call_count, 1)

    def test_idle_standard_start_returning_existing_turn_is_not_accepted(self):
        client = self.ready_client()
        client.request.return_value = {"resultType": "success", "result": {
            "result": {"turn": {"id": "turn-existing"}}}}
        with self.assertRaises(RuntimeError):
            client.start_turn(TID, "external message", self.OWNER)
        self.assertEqual(client.request.call_count, 1)

    def test_response_from_different_desktop_owner_is_not_accepted(self):
        client = self.ready_client()
        client.request.return_value = {"resultType": "success", "handledByClientId": "other-owner",
                                       "result": {"result": {"turn": {"id": "turn-created"}}}}
        with self.assertRaises(RuntimeError):
            client.start_turn(TID, "external message", self.OWNER)
        self.assertEqual(client.request.call_count, 1)

    def test_idle_durable_thread_is_not_sent_to_standard_start(self):
        client = self.ready_client()
        client.states[TID]["conversationState"]["mode"] = "durable"
        with self.assertRaises(RuntimeError):
            client.start_turn(TID, "external message", self.OWNER)
        client.request.assert_not_called()

    def test_numberless_placeholder_prevents_any_send(self):
        client = self.ready_client(busy=True)
        client.states[TID]["conversationState"]["turnHistory"]["history"]["entitiesByKey"] = {
            "local-placeholder": turn(None, CUID, "inProgress", None)}
        with self.assertRaises(RuntimeError):
            client.start_turn(TID, "external message", self.OWNER)
        client.request.assert_not_called()

    def test_inconsistent_runtime_and_turn_state_prevent_any_send(self):
        client = self.ready_client(busy=True)
        client.states[TID]["conversationState"]["threadRuntimeStatus"] = {"type": "idle"}
        with self.assertRaises(RuntimeError):
            client.start_turn(TID, "external message", self.OWNER)
        client.request.assert_not_called()

    def test_unready_state_prevents_any_send(self):
        client = self.ready_client()
        client.states[TID]["conversationState"]["resumeState"] = "needs_resume"
        with self.assertRaises(RuntimeError):
            client.start_turn(TID, "external message", self.OWNER)
        client.request.assert_not_called()

    def test_missing_untrusted_capability_prevents_any_send(self):
        client = self.ready_client()
        client.owners[TID]["supportsUntrustedAppInput"] = False
        with self.assertRaises(RuntimeError):
            client.start_turn(TID, "external message", self.OWNER)
        client.request.assert_not_called()

    def test_absent_fresh_snapshot_prevents_any_send(self):
        client = self.ready_client()
        client.follow.return_value = None
        with self.assertRaises(RuntimeError):
            client.start_turn(TID, "external message", self.OWNER)
        client.request.assert_not_called()

    def test_steering_race_failure_does_not_fall_back_or_retry(self):
        client = self.ready_client(busy=True)
        client.request.return_value = {"resultType": "error", "error": "active turn already ended"}
        with self.assertRaises(RuntimeError):
            client.start_turn(TID, "external message", self.OWNER)
        self.assertEqual(client.request.call_count, 1)
        self.assertEqual(client.request.call_args.args[0], "thread-follower-steer-turn")

    def test_uncertain_request_timeout_does_not_retry(self):
        client = self.ready_client()
        client.request.side_effect = TimeoutError("unknown delivery status")
        with self.assertRaises(TimeoutError):
            client.start_turn(TID, "external message", self.OWNER)
        self.assertEqual(client.request.call_count, 1)

    def test_response_without_turn_id_is_not_submission_success(self):
        for busy in (False, True):
            with self.subTest(busy=busy):
                client = self.ready_client(busy)
                client.request.return_value = {"resultType": "success", "result": {"result": {}}}
                with self.assertRaises(RuntimeError):
                    client.start_turn(TID, "external message", self.OWNER)
                self.assertEqual(client.request.call_count, 1)


    def test_registered_sender_and_delivery_id_survive_native_wrapper(self):
        client = self.ready_client()
        delivery = "00000000-0000-4000-8000-000000000001"
        result = client.start_turn(TID, "reply", self.OWNER,
                                   source="Another AI", delivery_id=delivery)
        items = client.request.call_args.args[2]["turnStart"]["context"]["responseItems"]
        output = next(x for x in items if x["type"] == "function_call_output")
        external = json.loads(json.loads(output["output"][0]["text"])["text"])
        self.assertEqual(external["source"], "Another AI")
        self.assertEqual(external["deliveryId"], delivery)
        self.assertEqual(result["clientUserMessageId"], delivery)

    def test_wait_idle_policy_does_not_steer_a_chat_that_became_busy(self):
        client = self.ready_client(busy=True)
        with self.assertRaises(RuntimeError):
            client.start_turn(TID, "reply", self.OWNER, require_idle=True)
        client.request.assert_not_called()

    def test_idle_race_is_definitely_not_sent_and_can_refresh_reads(self):
        client = self.ready_client(busy=True)
        with self.assertRaises(ipc.NotSentError) as caught:
            client.start_turn(TID, "reply", self.OWNER, require_idle=True)
        self.assertTrue(caught.exception.retryable)
        client.request.assert_not_called()

    def test_snapshot_failure_is_not_an_ambiguous_native_send(self):
        client = self.ready_client()
        client.follow.side_effect = TimeoutError("readonly snapshot timed out")
        with self.assertRaises(ipc.NotSentError) as caught:
            client.start_turn(TID, "reply", self.OWNER)
        self.assertFalse(caught.exception.retryable)
        self.assertIsInstance(caught.exception.__cause__, TimeoutError)
        client.request.assert_not_called()

    def test_bad_delivery_id_is_rejected_before_native_request(self):
        client = self.ready_client()
        with self.assertRaises(ipc.NotSentError):
            client.start_turn(TID, "reply", self.OWNER, delivery_id="invalid-id")
        client.request.assert_not_called()

    def test_error_after_native_request_is_never_not_sent(self):
        client = self.ready_client()
        client.request.return_value = {"resultType": "error", "error": "unknown delivery"}
        with self.assertRaises(RuntimeError) as caught:
            client.start_turn(TID, "reply", self.OWNER)
        self.assertNotIsInstance(caught.exception, ipc.NotSentError)
        client.request.assert_called_once()

class DesktopRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def test_discovery_requires_one_endpoint_owned_by_this_users_desktop(self):
        import codex_recovery as recovery

        expected = recovery.PIPE_DIRECTORY + "codex-app-tools-fixture"
        owners = {expected: 32}
        with mock.patch.object(recovery.os, "listdir", return_value=[
            "codex-app-tools-fixture", "codex-app-tools-foreign", "unrelated",
        ]), mock.patch.object(recovery, "_pipe_owner", side_effect=lambda pipe: owners.get(pipe)), \
                mock.patch.object(recovery, "_same_desktop", return_value=True):
            self.assertEqual(recovery._desktop_endpoint(), (expected, 32))
            owners[recovery.PIPE_DIRECTORY + "codex-app-tools-foreign"] = 64
            self.assertIsNone(recovery._desktop_endpoint())

    def test_connection_is_rejected_if_pipe_owner_changes(self):
        import codex_recovery as recovery

        context = recovery.CodexDesktopContext(str(uuid.uuid4()), r"\\.\pipe\codex-app-tools-fixture")
        with mock.patch.object(recovery, "_pipe_owner", side_effect=[32, 64]), \
                mock.patch.object(recovery, "_same_desktop", return_value=True), \
                mock.patch.object(recovery, "verify_desktop_connection", return_value=True) as verify:
            self.assertFalse(recovery._registered(context, 32))
        verify.assert_called_once_with(context)

    async def test_recovery_verifies_the_new_chat_after_waking_it(self):
        import codex_recovery as recovery

        relay = str(uuid.uuid4())
        pipe = recovery.PIPE_DIRECTORY + "codex-app-tools-fixture"
        ready = mock.Mock(return_value=True)
        with mock.patch.object(recovery, "_desktop_endpoint", return_value=(pipe, 32)), \
             mock.patch.object(recovery, "_new_relay", return_value=relay), \
             mock.patch.object(recovery, "_queue", return_value=True) as queue, \
             mock.patch.object(recovery, "_wake", return_value=True) as wake, \
             mock.patch.object(recovery, "_registered", ready):
            context = await recovery.recover(SOURCE.parent.parent, "fixture-codex")
        expected = recovery.CodexDesktopContext(relay, pipe)
        self.assertEqual(context, expected)
        queue.assert_awaited_once_with(SOURCE.parent.parent, "fixture-codex", relay)
        wake.assert_called_once_with(relay)
        ready.assert_called_once_with(expected, 32)


class DirectDeliveryTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from a2a_state import Limits, Mailbox
        from message_delivery import encode_payload, request_hash

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.local = {"device_id": "pc", "a2a": {"native_chat_protocol": 2}}
        self.chat_id = "00000000-0000-4000-8000-000000000120"
        self.peer = {"software": "codex", "device_id": "pc", "conversation_id": self.chat_id}
        self.task_id = "00000000-0000-4000-8000-000000000123"
        self.payload = {"message": "fixture external text & echo", "source": "workbuddy",
                        "source_conversation": "chat://pc/workbuddy/source"}
        self.body = encode_payload(self.payload)
        self.mailbox = Mailbox(self.root, Limits.from_local(self.local))
        self.mailbox.claim_message(
            self.task_id, "Codex", self.chat_id, "fixture-owner", "fixture-message", "fixture-instance",
            ["pc", "workbuddy", "source"], self.peer,
            request_hash(self.peer, self.payload["message"]),
        )

    def claim_once(self, *args):
        with self.mailbox.connect() as db:
            claimed = db.execute("UPDATE replies SET issued_at=created WHERE task_id=? AND issued_at IS NULL",
                                 (self.task_id,))
            self.assertEqual(claimed.rowcount, 1)
        return {"task_id": self.task_id, "action": "task", "allow_busy": True}

    def test_retired_notice_body_is_cleared_at_expiry(self):
        self.claim_once()
        with self.mailbox.connect() as db:
            db.execute("UPDATE replies SET codex_input=?, codex_input_expires=created+60 WHERE task_id=?",
                       (self.body, self.task_id))
        self.mailbox.record_delivery(self.task_id, {"state": "queued", "stage": "host_queue"})
        self.mailbox.cleanup(now=self.mailbox.row(self.task_id)["codex_input_expires"] + 1)
        self.assertIsNone(self.mailbox.row(self.task_id)["codex_input"])

    def test_no_direct_host_fails_before_submission_without_queuing(self):
        from workbuddy import BridgeError
        with self.assertRaises(BridgeError) as error:
            self.submit_app_tools(None)
        self.assertEqual(error.exception.state, "not_sent")
        self.assertIn("直达入口当前不可用", str(error.exception))
        self.consume.assert_not_called()
        self.commands.assert_not_called()
        self.assertIsNone(self.mailbox.row(self.task_id)["codex_input"])

    def submit_app_tools(self, client, mode="send"):
        from contextlib import nullcontext
        import send

        error = FakePipeError("fixture old pipe absent")
        error.winerror = 2
        legacy = ipc.CodexIpc()
        with mock.patch.dict(sys.modules, {"codex_ipc": ipc}), \
             mock.patch.object(ipc, "CodexIpc", return_value=legacy), \
             mock.patch.object(legacy, "connect", side_effect=error) as connect, \
             mock.patch.object(ipc, "open_app_tools", return_value=nullcontext(client)), \
             mock.patch("delivery_ticket.consume_local", side_effect=self.claim_once) as consume, \
             mock.patch.object(send.subprocess, "run") as commands:
            self.consume = consume
            self.connect = connect
            self.commands = commands
            return send.codex_invoke(self.local, self.peer, mode, self.body, self.task_id,
                                     "A2A", 0, permit={"ticket": "fixture"}, root=self.root)

    def test_desktop_app_routes_verified_envelope_once_without_take_message(self):
        from message_delivery import native_receipt

        client = mock.Mock()
        client.chat_state.return_value = "active"
        result = self.submit_app_tools(client)
        self.assertEqual(result["route"], "codex-app-tools")
        self.assertEqual(native_receipt(self.peer, result), {"state": "accepted", "stage": "native_host"})
        client.chat_state.assert_called_once_with(self.chat_id)
        client.deliver.assert_called_once_with(self.chat_id, self.body)
        self.consume.assert_called_once()
        self.connect.assert_not_called()
        self.commands.assert_not_called()
        self.assertIsNone(self.mailbox.row(self.task_id)["codex_input"])

    def test_desktop_app_timeout_after_submit_is_not_retried(self):
        from workbuddy import BridgeError

        client = mock.Mock()
        client.chat_state.return_value = "active"
        client.deliver.side_effect = RuntimeError("fixture unknown result")
        with self.assertRaises(BridgeError) as error:
            self.submit_app_tools(client)
        self.assertEqual(error.exception.state, "uncertain")
        self.consume.assert_called_once()
        self.connect.assert_not_called()
        self.commands.assert_not_called()

    def test_reading_app_tools_idle_does_not_consume_delivery(self):
        client = mock.Mock()
        client.chat_state.return_value = "idle"
        self.assertEqual(self.submit_app_tools(client, mode="status"), {"state": "idle", "chat_state": "idle"})
        self.consume.assert_not_called()
        client.deliver.assert_not_called()

    def test_permission_error_and_explicit_idle_wait_do_not_enqueue(self):
        from contextlib import nullcontext
        import send
        from workbuddy import BridgeError
        for code, wait in ((5, 0), (2, 5)):
            client = ipc.CodexIpc()
            error = FakePipeError("fixture failed connect")
            error.winerror = code
            with self.subTest(winerror=code, wait_idle=wait), \
                 mock.patch.dict(sys.modules, {"codex_ipc": ipc}), \
                 mock.patch.object(ipc, "CodexIpc", return_value=client), \
                 mock.patch.object(client, "connect", side_effect=error), \
                 mock.patch.object(ipc, "open_app_tools", return_value=nullcontext(None)) as app_tools, \
                 mock.patch.object(send.subprocess, "run") as commands:
                with self.assertRaises(BridgeError):
                    send.codex_invoke(self.local, self.peer, "send", self.body, self.task_id,
                                      "A2A", wait, root=self.root)
                commands.assert_not_called()
                if wait:
                    app_tools.assert_not_called()
                else:
                    app_tools.assert_called_once()


class CommandLineTests(unittest.TestCase):
    def test_missing_thread_is_rejected_before_connecting_to_any_chat(self):
        with mock.patch.object(ipc, "CodexIpc") as client, \
             mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as result:
                ipc.main([])
        self.assertEqual(result.exception.code, 2)
        client.assert_not_called()

    def fake_client(self):
        client = mock.Mock()
        client.connect.return_value = "client"
        client.discover_owner.return_value = "owner"
        client.follow.return_value = snapshot(turn())
        client.owners = {TID: {"id": "owner", "supportsUntrustedAppInput": True}}
        client.start_turn.return_value = {"turnId": TURN, "clientUserMessageId": CUID,
                                           "ownerClientId": "owner", "route": "start"}
        return client

    def test_wait_timeout_exits_nonzero_and_never_prints_completed_true(self):
        client = self.fake_client()
        client.wait_for_turn.side_effect = TimeoutError("no confirmed reply")
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(ipc, "CodexIpc", return_value=client), \
             mock.patch("sys.stdout", stdout), mock.patch("sys.stderr", stderr):
            result = ipc.main([TID, "--send", "--text", "test message", "--timeout", "0.01"])
        self.assertNotEqual(result, 0)
        lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertFalse(any(row.get("completed") is True for row in lines))
        self.assertIn("no confirmed reply", stderr.getvalue())
        client.close.assert_called_once()

    def test_default_cli_is_read_only(self):
        client = self.fake_client()
        with mock.patch.object(ipc, "CodexIpc", return_value=client), \
             mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            result = ipc.main([TID])
        self.assertEqual(result, 0)
        client.start_turn.assert_not_called()
        client.wait_for_turn.assert_not_called()
        client.close.assert_called_once()


class PipeServerPathTests(unittest.TestCase):
    def test_disconnected_or_invalid_pipe_is_unknown(self):
        client = ipc.CodexIpc()
        self.assertIsNone(client.server_executable())
        client.handle = -1
        self.assertIsNone(client.server_executable())

    @unittest.skipUnless(sys.platform == "win32", "Windows pipe query")
    def test_client_handle_identifies_only_its_own_test_pipe_server(self):
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateNamedPipeW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                          wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                          wintypes.DWORD, wintypes.LPVOID)
        kernel.CreateNamedPipeW.restype = wintypes.HANDLE
        kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                      wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle.restype = wintypes.BOOL
        name = r"\\.\pipe\ai-collaboration-path-test-" + uuid.uuid4().hex
        invalid = wintypes.HANDLE(-1).value
        server = kernel.CreateNamedPipeW(name, 3, 0, 1, 4096, 4096, 0, None)
        self.assertNotEqual(server, invalid)
        client_handle = None
        try:
            client_handle = kernel.CreateFileW(name, 0xC0000000, 0, None, 3, 0, None)
            self.assertNotEqual(client_handle, invalid)
            client = ipc.CodexIpc()
            client.handle = client_handle
            observed = client.server_executable()
            kernel.GetModuleFileNameW.argtypes = (wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD)
            expected = ctypes.create_unicode_buffer(32768)
            self.assertTrue(kernel.GetModuleFileNameW(None, expected, len(expected)))
            self.assertIsNotNone(observed)
            # Image APIs may spell a junction/alias differently. Verify the
            # same underlying executable rather than its display spelling.
            self.assertTrue(os.path.samefile(observed, expected.value))
        finally:
            if client_handle not in (None, invalid):
                kernel.CloseHandle(client_handle)
            kernel.CloseHandle(server)


if __name__ == "__main__":
    unittest.main()
