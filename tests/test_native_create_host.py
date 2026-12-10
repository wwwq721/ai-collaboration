"""Explicit native creation under a once-permit; every host is fictional."""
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import host_adapters as hosts
import workbuddy
from workbuddy import BridgeError


TARGET_ID = "11111111-1111-4111-8111-111111111111"
MARKER = "0123456789abcdef0123456789abcdef"
PAYLOAD = {"message": "Fictional question with literal @skill:example", "source": "codex",
           "source_conversation": "chat://fictional-pc/codex/fictional-source"}
TEXT = json.dumps(PAYLOAD, ensure_ascii=False, separators=(",", ":"))
REF = {"device_id": "fictional-pc", "software": "workbuddy", "conversation_id": TARGET_ID}
PERMIT = {"ticket": "fictional-once-ticket", "task_id": "fictional-task", "action": "task",
          "operation": "create_chat", "create_marker": "unapproved-extra-must-not-select-tags"}


class AdapterCreateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.local = {"device_id": "fictional-pc", "python": "fictional-python",
                      "a2a": {"native_chat_protocol": 2},
                      "workbuddy": {"native_device_id": "fictional-native", "account_id": "fictional-user"}}
        self.adapter = hosts.get_adapter(self.local, "workbuddy", {}, Path("fictional-root"))

    async def test_create_dispatches_preallocated_ref_without_probing_missing_target(self):
        with mock.patch.object(self.adapter, "verify_target", side_effect=AssertionError("must not probe")), \
             mock.patch.object(self.adapter, "_dispatch", new=mock.AsyncMock(return_value={"state": "accepted"})) as dispatch:
            self.assertEqual(await self.adapter.deliver(TARGET_ID, TEXT, "fictional-message", permit=PERMIT),
                             {"state": "accepted"})
        self.assertEqual(hosts.ChatRef.from_peer(dispatch.call_args.args[0]).to_dict(), REF)
        self.assertEqual(dispatch.call_args.args[1], "send")
        self.assertIs(dispatch.call_args.args[-1], PERMIT)

    async def test_explicit_create_method_keeps_same_guarded_delivery_primitive(self):
        with mock.patch.object(self.adapter, "deliver", new=mock.AsyncMock(return_value={"state": "accepted"})) as deliver:
            await self.adapter.create_chat(TARGET_ID, TEXT, "fictional-message", permit=PERMIT)
        self.assertEqual(deliver.call_args.args[:3], (TARGET_ID, TEXT, "fictional-message"))
        self.assertIs(deliver.call_args.args[-1], PERMIT)

    async def test_missing_ordinary_target_is_not_automatically_created(self):
        with mock.patch.object(self.adapter, "verify_target", side_effect=BridgeError("missing")), \
             mock.patch.object(self.adapter, "_dispatch") as dispatch:
            with self.assertRaises(BridgeError):
                await self.adapter.deliver(TARGET_ID, TEXT, "fictional-message")
        dispatch.assert_not_called()

    async def test_unsupported_software_and_missing_ticket_do_not_dispatch(self):
        for software in ("codex", "minis"):
            adapter = hosts.get_adapter(self.local, software, {})
            with self.subTest(software=software), mock.patch.object(adapter, "_dispatch") as dispatch:
                with self.assertRaises(BridgeError):
                    await adapter.deliver(TARGET_ID, TEXT, "fictional-message", permit=PERMIT)
                dispatch.assert_not_called()
        with mock.patch.object(self.adapter, "_dispatch") as dispatch:
            with self.assertRaises(BridgeError):
                await self.adapter.deliver(TARGET_ID, TEXT, "fictional-message", permit={"operation": "create_chat"})
            dispatch.assert_not_called()

    def test_invoke_selects_create_only_from_explicit_create_permit(self):
        with mock.patch.object(workbuddy, "invoke", return_value={"state": "accepted"}) as native:
            self.adapter.invoke(REF, "send", TEXT, "fictional-message", permit=PERMIT)
        self.assertEqual(native.call_args.args[2:5], ("create_chat", TEXT, "fictional-message"))
        self.assertIs(native.call_args.kwargs["permit"], PERMIT)
        with mock.patch.object(workbuddy, "invoke") as native:
            with self.assertRaises(BridgeError):
                self.adapter.invoke({**REF, "create_chat": True}, "send", TEXT, "fictional-message")
            native.assert_not_called()

    def test_workbuddy_direct_create_requires_full_mode_permit_target_and_payload(self):
        peer = {**REF, **self.local["workbuddy"]}
        cases = (("create_chat", peer, TEXT, None),
                 ("send", peer, TEXT, PERMIT),
                 ("create_chat", {**peer, "conversation_id": "bad/id"}, TEXT, PERMIT),
                 ("create_chat", peer, "ordinary legacy text", PERMIT),
                 ("create_chat", peer, '{"message":"missing source"}', PERMIT))
        for mode, target, text, permit in cases:
            with self.subTest(mode=mode, target=target["conversation_id"]), \
                 mock.patch.object(workbuddy.importlib, "import_module") as load:
                with self.assertRaises(BridgeError):
                    workbuddy.invoke(self.local, target, mode, text, "fictional-message", permit=permit)
                load.assert_not_called()


@unittest.skipUnless(shutil.which("node"), "Node not available")
class NativeCreateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.record = self.root / "fictional-events.jsonl"
        self.lifecycle = self.root / "lifecycle.jsonl"
        self.status = 200
        self.received = []
        self.permission = {"allowed": True, "allow_busy": False, "action": "task",
                           "operation": "create_chat", "create_marker": MARKER}
        test = self
        class Consume(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                test.received.append(body)
                with test.record.open("a", encoding="utf8") as output:
                    output.write(json.dumps({"type": "consume", "body": body}) + "\n")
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
                      "deviceId": "fictional-native", "conversationId": TARGET_ID, "waitIdle": 0,
                      "mode": "create_chat", "text": TEXT, "messageId": "fictional-message",
                      "managed": True, "confirmDelivery": True, "target": dict(REF),
                      "consumePort": self.server.server_port, "permit": dict(PERMIT),
                      "createMarker": "another-unapproved-marker"}

    def run_native(self, outcome="queued", history="matching", close_mode="ok"):
        if self.lifecycle.exists():
            self.lifecycle.unlink()
        script = """
function init_lib() {}
const fs = require('node:fs');
const spaceFolder = require('node:path').resolve('fictional-workspace');
const workspace = {id:'fictional-space',name:'Fictional workspace',transport:'local',createFolderPath:spaceFolder};
const lifecycle = entry => fs.appendFileSync(LIFECYCLE,JSON.stringify(entry)+'\\n');
const log = console.log.bind(console);
console.log = line => { lifecycle({type:JSON.parse(line).event}); log(line); };
process.on('exit',code=>lifecycle({type:'exit',code}));
let created, admission, wireText, chosenModel;
const sdk = {request:async(channel,cmd)=>{
  fs.appendFileSync(RECORD,JSON.stringify(cmd)+'\\n');
  if(cmd.type==='wb:spaces:list') {
    const items=OUTCOME==='workspace_ambiguous'?[workspace,{...workspace,id:'other-space'}]:[workspace];
    return {payload:{success:true,result:{items}}};
  }
  if(cmd.type==='wb:spaces:create') {
    return {payload:{success:true,result:{...workspace,id:'new-fictional-space',name:cmd.args[0].name}}};
  }
  if(cmd.type==='wb:models:list') {
    return {payload:{success:true,result:{items:[{id:'fictional-model',available:true}]}}};
  }
  if(cmd.type==='wb:conversations:list') {
    return {payload:{success:true,result:{items:[
      {id:'elsewhere',title:'别处',transport:'local'},
      {id:'existing-chat',title:'已有对话',transport:'local'},
    ],hasMore:false}}};
  }
  if(cmd.type==='wb:conversations:create') {
    created=cmd.args[0];
    if(OUTCOME==='lost_create') throw new Error('fictional lost create reply');
    if(OUTCOME==='empty_create') return {payload:{success:true,result:undefined}};
    if(OUTCOME==='collision') return {payload:{success:false,error:{code:'CONVERSATION_ID_ALREADY_EXISTS',message:'exists'}}};
    const info={id:OUTCOME==='wrong_id'?'another-id':created.conversationId,state:'idle',
      transport:OUTCOME==='wrong_transport'?'cloud':'local',
      tags:OUTCOME==='wrong_marker'?{ai_collaboration_create:'wrong'}:created.tags};
    return {payload:{success:true,result:{info}}};
  }
  if(cmd.type==='wb:conversations:configSetModel') {
    if(OUTCOME==='model_rejected') return {payload:{success:true,result:{errorCode:'MODEL_REJECTED'}}};
    chosenModel=cmd.args[1];
    return {payload:{success:true}};
  }
  if(cmd.type==='wb:conversations:get') {
    if(OUTCOME==='reuse') {
      const id=cmd.args[0];
      return {payload:{success:true,result:{info:{id,transport:'local',
        space:{spaceId:id==='existing-chat'?workspace.id:'another-space',cwd:spaceFolder}}}}};
    }
    const info=created ? {id:created.conversationId,state:'idle',transport:'local',tags:created.tags} : undefined;
    if(info && chosenModel && OUTCOME!=='model_not_exposed') {
      info.desiredConfig={model:OUTCOME==='model_changed'?'unrequested-default':chosenModel};
    }
    if(info && created.spaceId) {
      info.space={spaceId:OUTCOME==='workspace_mismatch'?'other-space':created.spaceId,cwd:spaceFolder};
    }
    return {payload:{success:true,result:info ? {info} : undefined}};
  }
  if(cmd.type==='wb:conversations:sendPrompt') {
    admission=cmd.args[2]._meta?.['codebuddy.ai/conversationRequestId'];
    wireText=cmd.args[1][0].text;
    if(OUTCOME==='lost_send') throw new Error('fictional lost first prompt reply');
    if(OUTCOME==='send_busy') return {payload:{success:false,error:{code:'writer_occupied',message:'busy'}}};
    return {payload:{success:true,result:OUTCOME==='queued'?{disposition:'queued',item:{id:'fictional-queue',clientRequestId:cmd.args[2].clientRequestId}}:{}}};
  }
  if(cmd.type==='wb:conversations:requests') return {payload:{success:true,result:{items:HISTORY==='matching'?
    [{id:admission,userMessage:{content:[{type:'text',text:wireText}]}}]:[]}}};
  throw new Error('unexpected native method');
}};
if(CLOSE_MODE!=='missing') sdk.close=async()=>{
  lifecycle({type:'close-start'});
  await new Promise(resolve=>setTimeout(resolve,20));
  if(CLOSE_MODE==='reject') { lifecycle({type:'close-reject'}); throw new Error('fictional close failed'); }
  lifecycle({type:'close-done'});
};
const lib_exports = {handshake:async()=>({sdk})};
""".replace("RECORD", json.dumps(str(self.record))).replace("OUTCOME", json.dumps(outcome)).replace("HISTORY", json.dumps(history)).replace("LIFECYCLE", json.dumps(str(self.lifecycle))).replace("CLOSE_MODE", json.dumps(close_mode))
        fake = self.root / "fictional-sdk.cjs"
        fake.write_text(script, encoding="utf8")
        self.input["sdkFile"] = str(fake)
        result = subprocess.run(["node", str(Path(workbuddy.__file__).with_name("workbuddy_sync.cjs"))],
            input=json.dumps(self.input), text=True, capture_output=True, encoding="utf8", timeout=10)
        event = json.loads(result.stdout)
        self.assertEqual(result.returncode, 0 if event["event"] == "result" else 1, result.stderr)
        events = [json.loads(line) for line in self.record.read_text(encoding="utf8").splitlines()] if self.record.exists() else []
        return event, events

    def assert_closed_before_output(self, event_kind, exit_code):
        lifecycle = [json.loads(line) for line in self.lifecycle.read_text().splitlines()]
        self.assertEqual([entry["type"] for entry in lifecycle],
                         ["close-start", "close-done", event_kind, "exit"])
        self.assertEqual(lifecycle[-1]["code"], exit_code)

    def test_consumes_create_permission_before_create_then_first_send_once(self):
        event, events = self.run_native()
        self.assertEqual([entry["type"] for entry in events],
                         ["consume", "wb:conversations:create", "wb:conversations:sendPrompt"])
        self.assertEqual(self.received, [{"ticket": PERMIT["ticket"], "task_id": PERMIT["task_id"], "action": "task",
            "target": REF, "message_id": "fictional-message", "text_hash": hashlib.sha256(TEXT.encode()).hexdigest(),
            "operation": "create_chat"}])
        options = events[1]["args"][0]
        self.assertEqual(options, {"conversationId": TARGET_ID, "transport": "local", "origin": "desktop", "kind": "task",
                                   "tags": {"ai_collaboration_create": MARKER}})
        self.assertNotIn("cwd", options)
        self.assertEqual(event["result"]["created_chat"], REF)
        native_request_id = events[2]["args"][2]["_meta"]["codebuddy.ai/conversationRequestId"]
        self.assertEqual(event["result"]["receipt"], {
            "state": "queued", "stage": "host_queue", "native_id": "fictional-queue",
            "native_request_id": native_request_id,
        })
        self.assertEqual(json.loads(events[2]["args"][1][0]["text"]), PAYLOAD)
        self.assert_closed_before_output("result", 0)

    def test_create_and_first_prompt_failure_wait_for_async_close_without_retry(self):
        for outcome, types in (("lost_create", ["consume", "wb:conversations:create"]),
                               ("lost_send", ["consume", "wb:conversations:create", "wb:conversations:sendPrompt"])):
            with self.subTest(outcome=outcome):
                self.received.clear()
                if self.record.exists():
                    self.record.unlink()
                event, events = self.run_native(outcome=outcome)
                self.assertEqual(event["state"], "uncertain")
                self.assertEqual([entry["type"] for entry in events], types)
                self.assertEqual(len(self.received), 1)
                self.assert_closed_before_output("error", 1)

    def test_confirms_authorized_model_before_the_first_prompt_with_optional_readback(self):
        self.permission["create_options"] = {"model": "fictional-model"}
        self.input["create_options"] = {"model": "unapproved-override"}
        for outcome in ("direct", "model_not_exposed"):
            with self.subTest(outcome=outcome):
                if self.record.exists():
                    self.record.unlink()
                event, events = self.run_native(outcome=outcome)
                self.assertEqual(event["result"]["receipt"]["state"], "accepted")
                self.assertEqual([entry["type"] for entry in events[:6]], [
                    "consume", "wb:models:list", "wb:conversations:create", "wb:conversations:configSetModel",
                    "wb:conversations:get", "wb:conversations:sendPrompt",
                ])
                self.assertEqual(sum(entry["type"] == "wb:conversations:sendPrompt" for entry in events), 1)
                self.assertEqual(events[3]["args"], [TARGET_ID, "fictional-model"])

    def test_creates_in_authorized_local_workspace_before_first_prompt(self):
        self.permission["create_options"] = {"workspace": "Fictional workspace", "model": "fictional-model"}
        self.input["create_options"] = {"workspace": "unapproved-override"}
        event, events = self.run_native(outcome="direct")
        self.assertEqual(event["result"]["receipt"]["state"], "accepted")
        self.assertEqual([entry["type"] for entry in events[:7]], [
            "consume", "wb:spaces:list", "wb:models:list", "wb:conversations:create",
            "wb:conversations:configSetModel", "wb:conversations:get", "wb:conversations:sendPrompt",
        ])
        self.assertEqual(events[3]["args"][0]["spaceId"], "fictional-space")
        self.assertNotIn("cwd", events[3]["args"][0])

    def test_explicit_new_workbuddy_workspace_is_created_once_before_the_first_prompt(self):
        self.permission["create_options"] = {"workspace": "new:Fictional new workspace", "model": "fictional-model"}
        event, events = self.run_native(outcome="direct")
        self.assertEqual(event["result"]["receipt"]["state"], "accepted")
        self.assertEqual([item["type"] for item in events[:8]], [
            "consume", "wb:spaces:list", "wb:models:list", "wb:spaces:create",
            "wb:conversations:create", "wb:conversations:configSetModel",
            "wb:conversations:get", "wb:conversations:sendPrompt",
        ])
        self.assertEqual(events[3]["args"], [{"name": "Fictional new workspace"}])
        self.assertEqual(events[4]["args"][0]["spaceId"], "new-fictional-space")

    def test_workspace_lookup_checks_original_membership_without_creating_or_sending(self):
        self.input.update(mode="find_chats", query="", workspace="Fictional workspace")
        self.input.pop("permit")
        event, events = self.run_native(outcome="reuse")
        self.assertEqual(event["result"], {"chats": [{"id": "existing-chat", "title": "已有对话"}], "complete": True})
        self.assertEqual([item["type"] for item in events], [
            "wb:spaces:list", "wb:conversations:list", "wb:conversations:get", "wb:conversations:get",
        ])
        self.assertTrue(events[1]["args"][0]["workspacePath"].endswith("fictional-workspace"))

    def test_unconfirmed_workspace_never_sends_the_first_prompt(self):
        for workspace, outcome, state in (("missing", "direct", "not_sent"),
                                          ("Fictional workspace", "workspace_ambiguous", "not_sent"),
                                          ("fictional-space", "workspace_mismatch", "uncertain")):
            with self.subTest(workspace=workspace, outcome=outcome):
                if self.record.exists():
                    self.record.unlink()
                self.permission["create_options"] = {"workspace": workspace}
                event, events = self.run_native(outcome=outcome)
                self.assertEqual(event["state"], state)
                methods = [entry["type"] for entry in events]
                self.assertNotIn("wb:conversations:sendPrompt", methods)
                self.assertEqual("wb:conversations:create" in methods, state == "uncertain")

    def test_wrong_or_unavailable_model_never_sends_the_first_prompt(self):
        for model, outcome, state in (("unknown-model", "queued", "not_sent"),
                                      ("fictional-model", "model_changed", "uncertain"),
                                      ("fictional-model", "model_rejected", "uncertain")):
            with self.subTest(model=model):
                if self.record.exists():
                    self.record.unlink()
                self.permission["create_options"] = {"model": model}
                event, events = self.run_native(outcome=outcome)
                self.assertEqual(event["state"], state)
                self.assertNotIn("wb:conversations:sendPrompt", [entry["type"] for entry in events])

    def test_close_failure_after_first_prompt_stays_uncertain_and_never_retries(self):
        event, events = self.run_native(close_mode="reject")
        self.assertEqual(event["event"], "error")
        self.assertEqual(event["state"], "uncertain")
        self.assertEqual([entry["type"] for entry in events],
                         ["consume", "wb:conversations:create", "wb:conversations:sendPrompt"])
        self.assertEqual(len(self.received), 1)
        lifecycle = [json.loads(line)["type"] for line in self.lifecycle.read_text().splitlines()]
        self.assertEqual(lifecycle, ["close-start", "close-reject", "error", "exit"])

    def test_missing_close_prevents_creation_and_permission_consumption(self):
        event, events = self.run_native(close_mode="missing")
        self.assertEqual(event["state"], "not_sent")
        self.assertIn("关闭接口", event["error"])
        self.assertEqual(events, [])
        self.assertEqual(self.received, [])

    def test_direct_receipt_still_requires_this_first_business_prompt(self):
        event, events = self.run_native(outcome="direct")
        self.assertEqual(event["result"]["receipt"]["state"], "accepted")
        self.assertEqual(event["result"]["receipt"]["stage"], "native_host")
        self.assertEqual(sum(entry["type"].endswith(":create") for entry in events), 1)
        self.assertEqual(sum(entry["type"].endswith(":sendPrompt") for entry in events), 1)

    def test_refused_or_wrong_operation_permission_cannot_write_native(self):
        for status, permission in ((403, self.permission),
                                   (200, {**self.permission, "operation": "deliver"}),
                                   (200, {**self.permission, "create_marker": "bad"}),
                                   (200, {"allowed": True, "allow_busy": False})):
            with self.subTest(status=status, permission=permission):
                self.status, self.permission = status, permission
                if self.record.exists():
                    self.record.unlink()
                event, events = self.run_native()
                self.assertEqual(event["state"], "not_sent")
                self.assertEqual([entry["type"] for entry in events], ["consume"])

    def test_any_unconfirmed_create_stays_uncertain_and_never_first_sends(self):
        for outcome in ("lost_create", "empty_create", "collision", "wrong_id", "wrong_transport", "wrong_marker"):
            with self.subTest(outcome=outcome):
                if self.record.exists():
                    self.record.unlink()
                event, events = self.run_native(outcome=outcome)
                self.assertEqual(event["state"], "uncertain")
                self.assertEqual([entry["type"] for entry in events], ["consume", "wb:conversations:create"])

    def test_first_prompt_error_after_create_never_recreates_or_resends(self):
        for outcome in ("lost_send", "send_busy"):
            with self.subTest(outcome=outcome):
                if self.record.exists():
                    self.record.unlink()
                event, events = self.run_native(outcome=outcome)
                self.assertEqual(event["state"], "uncertain")
                self.assertEqual([entry["type"] for entry in events],
                                 ["consume", "wb:conversations:create", "wb:conversations:sendPrompt"])

    def test_created_chat_without_first_prompt_receipt_is_not_message_success(self):
        event, events = self.run_native(outcome="direct", history="empty")
        self.assertEqual(event["result"]["state"], "uncertain")
        self.assertNotIn("receipt", event["result"])
        self.assertEqual(event["result"]["created_chat"], REF)
        self.assertEqual(sum(entry["type"].endswith(":sendPrompt") for entry in events), 1)
        self.assertEqual(sum(entry["type"].endswith(":requests") for entry in events), 3)

    def test_missing_mode_guard_is_rejected_before_permission_or_host_request(self):
        for field, value in (("managed", False), ("confirmDelivery", False), ("text", "legacy text")):
            with self.subTest(field=field):
                previous = self.input[field]
                self.input[field] = value
                event, events = self.run_native()
                self.input[field] = previous
                self.assertEqual(event["state"], "not_sent")
                self.assertEqual(events, [])
                self.assertEqual(self.received, [])

    def test_plain_send_to_missing_chat_never_calls_create(self):
        self.input["mode"] = "send"
        self.input["permit"].pop("operation")
        event, events = self.run_native()
        self.assertEqual(event["state"], "not_sent")
        self.assertEqual([entry["type"] for entry in events], ["wb:conversations:get"])
        self.assertEqual(self.received, [])


if __name__ == "__main__":
    unittest.main()
