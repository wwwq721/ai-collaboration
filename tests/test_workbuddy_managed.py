"""Pinned native WorkBuddy admission semantics with a fictional broker."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import workbuddy
from workbuddy import BridgeError


@unittest.skipUnless(shutil.which("node"), "Node not available")
class NativeAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.record = self.root / "broker.jsonl"
        self.lifecycle = self.root / "lifecycle.jsonl"
        self.received = []
        self.status = 200
        self.permission = {"allowed": True, "allow_busy": False, "action": "task", "task_id": "task"}
        test = self
        class Consume(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                test.received.append(payload)
                self.send_response(test.status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(test.permission).encode())
            def log_message(self, *args):
                pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Consume)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.input = {"userId": "fictional-user", "clientId": "fictional-client", "credentials": {},
                      "deviceId": "fictional-native-device", "conversationId": "wb", "waitIdle": 0,
                      "mode": "send", "text": "fictional task", "messageId": "message", "managed": True,
                      "consumePort": self.server.server_port, "target": {"device_id": "pc", "software": "workbuddy", "conversation_id": "wb"},
                      "permit": {"ticket": "fictional-once-ticket", "task_id": "task", "action": "task"}}

    def run_broker(self, states=("idle",), outcome="accepted", wait=0, history="empty", close_mode="ok",
                   progress_entries=None):
        self.input["waitIdle"] = wait
        for path in (self.record, self.lifecycle):
            if path.exists():
                path.unlink()
        fake = self.root / "fake-sdk.cjs"
        script = """
function init_lib() {}
const fs = require('node:fs');
const lifecycle = entry => fs.appendFileSync(LIFECYCLE, JSON.stringify(entry)+'\\n');
const log = console.log.bind(console);
console.log = line => { lifecycle({type:JSON.parse(line).event}); log(line); };
process.on('exit', code => lifecycle({type:'exit',code}));
const states = STATES;
let index = 0;
let admission;
let wireText;
let reads = 0;
const sdk = {request:async(channel, cmd, options)=>{
  fs.appendFileSync(RECORD, JSON.stringify({...cmd, timeoutMs:options.timeoutMs})+'\\n');
  if (cmd.type.endsWith(':list')) return {payload:{success:true,result:{items:[{id:'wb',title:'Fictional'}],hasMore:false}}};
  if (cmd.type.endsWith(':get') && OUTCOME==='get_error') throw new Error('fictional get failure');
  if (cmd.type.endsWith(':get')) return {payload:{success:true,result:{info:{id:'wb',state:states[Math.min(index++,states.length-1)]}}}};
  if (cmd.type.endsWith(':inputHistory')) throw new Error('unsupported remote command');
  if (cmd.type.endsWith(':requests')) {
    reads++;
     if (PROGRESS_ENTRIES !== null) return {payload:{success:true,result:{items:PROGRESS_ENTRIES}}};
    if (HISTORY==='lost' || (HISTORY==='delayed_lost' && reads===1)) throw new Error('fictional requests read failed');
    let entries = [];
    if (HISTORY!=='empty' && !(['delayed','delayed_lost'].includes(HISTORY) && reads<3)) {
      const entry = {id:HISTORY==='wrong_id'?'another':admission,
        userMessage:{content:[{type:'text',text:HISTORY==='wrong_text'?'another text':wireText}]}};
      if (HISTORY==='extra_blocks') entry.userMessage.content.push({type:'text',text:'unexpected'});
      entries = HISTORY==='duplicate'?[entry,entry]:[entry];
    }
    if (HISTORY==='old_shape') return {payload:{success:true,result:[{requestId:admission,blocks:[{type:'text',text:wireText}]}]}};
    return {payload:{success:true,result:{items:entries}}};
  }
  if (!cmd.type.endsWith(':sendPrompt')) throw new Error('unsupported remote command');
  admission = cmd.args[2]._meta?.['codebuddy.ai/conversationRequestId'];
  wireText = cmd.args[1][0].text.replace(/@skill:[A-Za-z0-9_-]+/g,'fictional-expanded-skill');
  if (OUTCOME==='lost') throw new Error('fictional lost response');
  if (OUTCOME==='writer_occupied') return {payload:{success:false,error:{code:'writer_occupied',message:'busy'}}};
  return {payload:{success:true,result:OUTCOME.startsWith('queued')?{disposition:'queued',item:{id:'queue',clientRequestId:OUTCOME==='queued_wrong_id'?'another':cmd.args[2].clientRequestId}}:{}}};
}};
if (CLOSE_MODE!=='missing') sdk.close = CLOSE_MODE==='invalid'?true:async()=>{
  lifecycle({type:'close-start'});
  await new Promise(resolve=>setTimeout(resolve,20));
  if (CLOSE_MODE==='reject') { lifecycle({type:'close-reject'}); throw new Error('fictional close failed'); }
  lifecycle({type:'close-done'});
};
const lib_exports = {handshake:async()=>({sdk})};
 """.replace("STATES", json.dumps(states)).replace("RECORD", json.dumps(str(self.record))).replace("OUTCOME", json.dumps(outcome)).replace("HISTORY", json.dumps(history)).replace("LIFECYCLE", json.dumps(str(self.lifecycle))).replace("CLOSE_MODE", json.dumps(close_mode)).replace("PROGRESS_ENTRIES", json.dumps(progress_entries))
        fake.write_text(script, encoding="utf8")
        self.input["sdkFile"] = str(fake)
        result = subprocess.run(["node", str(Path(workbuddy.__file__).with_name("workbuddy_sync.cjs"))],
                                input=json.dumps(self.input), text=True, capture_output=True, timeout=12)
        event = json.loads(result.stdout)
        self.assertEqual(result.returncode, 0 if event["event"] == "result" else 1, result.stderr)
        commands = [json.loads(line) for line in self.record.read_text().splitlines()] if self.record.exists() else []
        sends = [c for c in commands if c["type"].endswith(":sendPrompt")]
        return event, commands, sends

    def assert_closed_before_output(self, event_kind, exit_code):
        lifecycle = [json.loads(line) for line in self.lifecycle.read_text().splitlines()]
        self.assertEqual([entry["type"] for entry in lifecycle],
                         ["close-start", "close-done", event_kind, "exit"])
        self.assertEqual(lifecycle[-1]["code"], exit_code)

    def test_status_success_and_failure_wait_for_async_close_before_output(self):
        self.input["mode"] = "status"
        for outcome in ("accepted", "get_error"):
            with self.subTest(outcome=outcome):
                event, commands, sends = self.run_broker(states=("working",), outcome=outcome)
                self.assertEqual([command["type"] for command in commands], ["wb:conversations:get"])
                self.assertEqual(sends, [])
                self.assertEqual(self.received, [])
                if outcome == "accepted":
                    self.assertEqual(event["result"]["state"], "working")
                self.assert_closed_before_output(event["event"], 0 if outcome == "accepted" else 1)

    def test_directory_waits_for_async_close_before_result(self):
        self.input.update(mode="find_chats", query="")
        event, commands, sends = self.run_broker()
        self.assertEqual(event["result"], {"chats": [{"id": "wb", "title": "Fictional"}], "complete": True})
        self.assertEqual([command["type"] for command in commands], ["wb:conversations:list"])
        self.assertEqual(sends, [])
        self.assertEqual(self.received, [])
        self.assert_closed_before_output("result", 0)

    def test_processing_requires_the_exact_streaming_request_and_real_model_activity(self):
        native_id = "a" * 32
        self.input.update(mode="status", messageId=native_id, observeStatus=True)
        running = {"id": native_id, "state": "streaming",
                   "assistantMessage": {"content": [{"type": "text", "text": "fictional draft"}]}}
        cases = [([running], "processing"), ([{**running, "id": "b" * 32}], None),
                 ([{**running, "id": "b" * 32}, {**running, "state": "completed"}], "completed"),
                 ([{**running, "state": "cancelled"}], None), ([running, running], None),
                 ([{**running, "assistantMessage": {"content": []}}], None)]
        for entries, expected in cases:
            with self.subTest(expected=expected, entries=entries):
                event, commands, sends = self.run_broker(states=("working",), progress_entries=entries)
                self.assertEqual(event["result"].get("progress"), expected)
                self.assertEqual(event["result"]["chat_state"], "running")
                self.assertNotIn("fictional draft", json.dumps(event))
                self.assertEqual([cmd["type"] for cmd in commands], ["wb:conversations:get", "wb:conversations:requests"])
                self.assertEqual(sends, [])
                self.assertEqual(self.received, [])
        event, commands, _ = self.run_broker(states=("idle",), progress_entries=[running])
        self.assertNotIn("progress", event["result"])
        self.assertEqual(event["result"]["chat_state"], "idle")
        self.assertEqual([cmd["type"] for cmd in commands], ["wb:conversations:get", "wb:conversations:requests"])

    def test_send_success_and_failure_wait_for_async_close_without_retry(self):
        for outcome, state in (("accepted", "accepted"), ("writer_occupied", "not_sent"), ("lost", "uncertain")):
            with self.subTest(outcome=outcome):
                self.received.clear()
                event, commands, sends = self.run_broker(outcome=outcome)
                self.assertEqual(event.get("result", event)["state"], state)
                self.assertEqual(len(sends), 1)
                self.assertEqual(len(self.received), 1)
                self.assert_closed_before_output(event["event"], 0 if outcome == "accepted" else 1)

    def test_close_failure_never_outputs_delivery_success_or_retries(self):
        self.input["confirmDelivery"] = True
        event, commands, sends = self.run_broker(outcome="queued", close_mode="reject")
        self.assertEqual(event["event"], "error")
        self.assertEqual(event["state"], "uncertain")
        self.assertEqual(len(sends), 1)
        self.assertEqual(len(self.received), 1)
        lifecycle = [json.loads(line)["type"] for line in self.lifecycle.read_text().splitlines()]
        self.assertEqual(lifecycle, ["close-start", "close-reject", "error", "exit"])

    def test_missing_or_invalid_close_rejects_before_host_requests_and_permission(self):
        for close_mode in ("missing", "invalid"):
            with self.subTest(close_mode=close_mode):
                event, commands, sends = self.run_broker(close_mode=close_mode)
                self.assertEqual(event["state"], "not_sent")
                self.assertIn("关闭接口", event["error"])
                self.assertEqual(commands, [])
                self.assertEqual(sends, [])
                self.assertEqual(self.received, [])

    def test_idle_consumes_bound_permission_then_submits_once_without_steer(self):
        event, commands, sends = self.run_broker()
        self.assertEqual(event["result"], {"state": "accepted", "route": "native-sendPrompt"})
        self.assertEqual(len(sends), 1)
        self.assertNotIn("queueDelivery", sends[0]["args"][2])
        self.assertTrue(sends[0]["args"][2]["_expectQueueReceipt"])
        self.assertEqual(self.received, [{"ticket": "fictional-once-ticket", "task_id": "task", "action": "task",
                                         "target": self.input["target"], "message_id": "message",
                                         "text_hash": hashlib.sha256(b"fictional task").hexdigest()}])

    def test_busy_without_wait_never_consumes_or_submits(self):
        for state in ("working", "planning", "pending", "unknown", "", None):
            with self.subTest(state=state):
                event, commands, sends = self.run_broker(states=(state,))
                self.assertEqual(event["state"], "not_sent")
                self.assertEqual(sends, [])
                self.assertEqual(self.received, [])

    def test_native_prompt_ready_states_submit_with_or_without_wait(self):
        self.input["confirmDelivery"] = True
        for state in ("idle", "error", "failed", "terminated"):
            for wait in (0, 5):
                with self.subTest(state=state, wait=wait):
                    self.received.clear()
                    event, commands, sends = self.run_broker(states=(state,), wait=wait, history="matching")
                    self.assertEqual(event["result"]["receipt"]["state"], "accepted")
                    self.assertEqual(len(sends), 1)
                    self.assertNotIn("queueDelivery", sends[0]["args"][2])
                    self.assertEqual(sum(command["type"].endswith(":get") for command in commands), 1)
                    self.assertEqual(sum(command["type"].endswith(":requests") for command in commands), 1)
                    self.assertEqual(len(self.received), 1)

    def test_busy_waits_until_idle_and_consumes_only_after_wait(self):
        event, commands, sends = self.run_broker(states=("working", "idle"), wait=5)
        self.assertEqual(event["result"]["state"], "accepted")
        self.assertEqual(len(commands), 3)
        self.assertEqual(len(sends), 1)
        self.assertEqual(len(self.received), 1)

    def test_unknown_waits_for_ready_terminal_state_before_consuming(self):
        event, commands, sends = self.run_broker(states=("unknown", "terminated"), wait=5)
        self.assertEqual(event["result"]["state"], "accepted")
        self.assertEqual(len(commands), 3)
        self.assertEqual(len(sends), 1)
        self.assertEqual(len(self.received), 1)

    def test_revocation_at_final_consume_never_submits(self):
        self.status = 403
        self.permission = {"allowed": False}
        event, commands, sends = self.run_broker()
        self.assertEqual(event["state"], "not_sent")
        self.assertEqual(sends, [])
        self.assertEqual(len(self.received), 1)

    def test_native_race_queue_is_accepted_without_steer_or_resubmit(self):
        event, commands, sends = self.run_broker(outcome="queued")
        self.assertEqual(event["result"], {"state": "accepted", "route": "native-queue"})
        self.assertEqual(len(sends), 1)
        self.assertNotIn("queueDelivery", sends[0]["args"][2])

    def test_native_writer_occupied_is_not_sent_and_no_retry(self):
        event, commands, sends = self.run_broker(outcome="writer_occupied")
        self.assertEqual(event["state"], "not_sent")
        self.assertEqual(len(sends), 1)

    def test_lost_submit_response_is_uncertain_and_no_retry(self):
        event, commands, sends = self.run_broker(outcome="lost")
        self.assertEqual(event["state"], "uncertain")
        self.assertEqual(len(sends), 1)

    def test_confirmed_queue_receipt_matches_this_client_message(self):
        self.input["confirmDelivery"] = True
        event, commands, sends = self.run_broker(outcome="queued")
        self.assertEqual(len(sends), 1)
        options = sends[0]["args"][2]
        self.assertEqual(event["result"]["receipt"], {"state": "queued", "stage": "host_queue", "native_id": "queue",
                                                      "native_request_id": options["_meta"]["codebuddy.ai/conversationRequestId"]})
        self.assertEqual(options["clientRequestId"], self.input["messageId"])
        self.assertRegex(options["_meta"]["codebuddy.ai/conversationRequestId"], r"^[0-9a-f]{12}7[0-9a-f]{19}$")
        self.assertFalse(any(command["type"].endswith(":requests") for command in commands))

    def test_confirmed_direct_receipt_requires_exact_remote_request(self):
        self.input["confirmDelivery"] = True
        event, commands, sends = self.run_broker(history="matching")
        admission = sends[0]["args"][2]["_meta"]["codebuddy.ai/conversationRequestId"]
        self.assertEqual(event["result"]["receipt"], {"state": "accepted", "stage": "native_host", "native_id": admission})
        self.assertEqual(len(sends), 1)
        history = [command for command in commands if command["type"].endswith(":requests")]
        self.assertEqual([command["args"] for command in history], [["wb", 0, 3]])
        self.assertEqual(history[0]["timeoutMs"], 3000)
        self.assertFalse(any(command["type"].endswith(":inputHistory") for command in commands))

    def test_empty_or_ambiguous_history_stays_unconfirmed(self):
        self.input["confirmDelivery"] = True
        for history in ("empty", "wrong_id", "wrong_text", "extra_blocks", "duplicate", "old_shape"):
            with self.subTest(history=history):
                event, commands, sends = self.run_broker(history=history)
                self.assertEqual(event["result"]["state"], "uncertain")
                self.assertNotIn("receipt", event["result"])
                self.assertEqual(len(sends), 1)
                self.assertEqual(sum(command["type"].endswith(":requests") for command in commands), 3)

    def test_history_read_failure_never_repeats_prompt_submission(self):
        self.input["confirmDelivery"] = True
        event, commands, sends = self.run_broker(history="lost")
        self.assertEqual(event["result"]["state"], "uncertain")
        self.assertEqual(len(sends), 1)
        self.assertEqual(sum(command["type"].endswith(":requests") for command in commands), 3)

    def test_delayed_request_visibility_retries_only_reads(self):
        self.input["confirmDelivery"] = True
        for history in ("delayed", "delayed_lost"):
            with self.subTest(history=history):
                event, commands, sends = self.run_broker(history=history)
                self.assertEqual(event["result"]["receipt"]["state"], "accepted")
                self.assertEqual(len(sends), 1)
                self.assertEqual(sum(command["type"].endswith(":requests") for command in commands), 3)

    def test_unknown_send_marker_is_not_reused_or_reconciled(self):
        self.input["confirmDelivery"] = True
        first, _, first_sends = self.run_broker(history="empty")
        self.input["messageId"] = "next-message"
        second, _, second_sends = self.run_broker(history="matching")
        first_marker = first_sends[0]["args"][2]["_meta"]["codebuddy.ai/conversationRequestId"]
        second_marker = second_sends[0]["args"][2]["_meta"]["codebuddy.ai/conversationRequestId"]
        self.assertEqual(first["result"]["state"], "uncertain")
        self.assertNotEqual(first_marker, second_marker)
        self.assertEqual(second["result"]["receipt"]["native_id"], second_marker)

    def test_three_field_message_escapes_skill_mentions_without_changing_json_or_permission(self):
        self.input["confirmDelivery"] = True
        payload = {"message": "literal @skill:danger and \\@skill:other", "source": "codex", "source_conversation": "name@home"}
        self.input["text"] = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        event, commands, sends = self.run_broker(history="matching")
        wire_text = sends[0]["args"][1][0]["text"]
        self.assertEqual(event["result"]["receipt"]["state"], "accepted")
        self.assertNotIn("@", wire_text)
        self.assertIn("\\u0040skill:danger", wire_text)
        self.assertEqual(json.loads(wire_text), payload)
        self.assertEqual(self.received[-1]["text_hash"], hashlib.sha256(self.input["text"].encode()).hexdigest())

    def test_legacy_or_non_message_json_keeps_its_wire_text(self):
        for text in ("legacy @skill:example", '{"message":"@skill:example"}',
                     '{"message":"@skill:example","source":"codex","source_conversation":"chat"}',
                     '{"message":"@skill:example","source":"codex","source_conversation":"chat","extra":true}',
                     '{"message":42,"source":"codex","source_conversation":"chat"}'):
            with self.subTest(text=text):
                self.input["text"] = text
                event, commands, sends = self.run_broker()
                self.assertEqual(event["result"]["state"], "accepted")
                self.assertEqual(sends[0]["args"][1][0]["text"], text)

    def test_new_mode_keeps_non_message_text_unescaped(self):
        self.input["confirmDelivery"] = True
        for text in ("legacy @skill:example", '{"message":"@skill:example"}',
                     '{"message":"@skill:example","source":"codex","source_conversation":"chat","extra":true}'):
            with self.subTest(text=text):
                self.input["text"] = text
                event, commands, sends = self.run_broker(outcome="queued")
                self.assertEqual(event["result"]["receipt"]["state"], "queued")
                self.assertEqual(sends[0]["args"][1][0]["text"], text)

    def test_unmatched_queue_message_does_not_confirm_receipt(self):
        self.input["confirmDelivery"] = True
        event, commands, sends = self.run_broker(outcome="queued_wrong_id")
        self.assertEqual(event["result"]["state"], "uncertain")
        self.assertNotIn("receipt", event["result"])
        self.assertEqual(len(sends), 1)


class HelperTests(unittest.TestCase):
    def test_managed_missing_permit_rejected_before_any_broker_or_credentials(self):
        with mock.patch("workbuddy.importlib.import_module") as load, self.assertRaises(BridgeError):
            workbuddy.invoke({"device_id": "pc", "a2a": {"managed_ui": True}},
                             {"device_id": "pc", "software": "workbuddy", "conversation_id": "wb"},
                             "send", "task", "message")
        load.assert_not_called()

    def test_multiple_native_accounts_only_send_after_matching_original_chat(self):
        routes = [{"userId": "other-current-account"}, {"userId": "matching-current-account"}]
        request = {"sdkFile": "fictional-sdk", "conversationId": "fictional-original",
                   "mode": "send", "waitIdle": 0, "text": "message", "permit": {"ticket": "fictional"}}
        uncertain = BridgeError("write outcome unknown", "uncertain")
        with mock.patch.object(workbuddy, "_run_native",
                               side_effect=[BridgeError("not this account"), {"state": "idle"}, uncertain]) as native:
            with self.assertRaises(BridgeError) as caught:
                workbuddy._route_operation({}, request, routes)
        self.assertIs(caught.exception, uncertain)
        first, second, sent = [call.args[1] for call in native.call_args_list]
        for probe in (first, second):
            self.assertEqual(probe["mode"], "status")
            self.assertEqual(probe["conversationId"], request["conversationId"])
            self.assertNotIn("text", probe)
            self.assertNotIn("permit", probe)
        self.assertEqual(sent, {**request, **routes[1]})

    def test_ambiguous_original_does_not_submit_under_either_account(self):
        routes = [{"userId": "fictional-a"}, {"userId": "fictional-b"}]
        request = {"sdkFile": "fictional-sdk", "conversationId": "fictional-original",
                   "mode": "send", "waitIdle": 0, "text": "message"}
        with mock.patch.object(workbuddy, "_run_native", return_value={"state": "idle"}) as native:
            with self.assertRaisesRegex(BridgeError, "无法唯一核验"):
                workbuddy._route_operation({}, request, routes)
        self.assertEqual([call.args[1]["mode"] for call in native.call_args_list], ["status", "status"])


if __name__ == "__main__":
    unittest.main()
