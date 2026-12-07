"""Private delivery transport behind A2A. A device polls; only its chat can reply."""
import asyncio
import json
import math
import time
import uuid

from a2a_state import stored_bytes
from workbuddy import BridgeError
from message_delivery import encode_payload, normalize_receipt, native_receipt_allowed


class DeviceQueue:
    def __init__(self, mailbox):
        self.mailbox = mailbox
        with mailbox.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS device_deliveries (
                    delivery_id TEXT PRIMARY KEY, device_id TEXT NOT NULL,
                    peer TEXT NOT NULL, conversation_id TEXT NOT NULL,
                    reply_to TEXT NOT NULL, text TEXT,
                    state TEXT NOT NULL, scheduled_task_id TEXT,
                    created REAL NOT NULL, expires_at REAL NOT NULL,
                    finished REAL
                );
                CREATE INDEX IF NOT EXISTS device_pending
                    ON device_deliveries(device_id,state,created);
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(device_deliveries)")}
            for name, definition in (("mode", "TEXT NOT NULL DEFAULT 'legacy'"), ("receipt", "TEXT"),
                                     ("native_version", "INTEGER NOT NULL DEFAULT 1"), ("offered_at", "REAL"),
                                     ("operation", "TEXT NOT NULL DEFAULT 'deliver'"),
                                     ("wait_idle", "INTEGER NOT NULL DEFAULT 0")):
                if name not in columns:
                    db.execute("ALTER TABLE device_deliveries ADD COLUMN " + name + " " + definition)
            db.executescript("""
                CREATE TABLE IF NOT EXISTS device_protocols (
                    device_id TEXT PRIMARY KEY, native_chat_protocol INTEGER NOT NULL,
                    updated REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS device_controls (
                    control_id TEXT PRIMARY KEY, device_id TEXT NOT NULL,
                    operation TEXT NOT NULL, data TEXT, result TEXT,
                    state TEXT NOT NULL, created REAL NOT NULL,
                    expires_at REAL NOT NULL, finished REAL
                );
                CREATE INDEX IF NOT EXISTS device_control_pending
                    ON device_controls(device_id,state,created);
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(device_protocols)")}
            if "status_query" not in columns:
                db.execute("ALTER TABLE device_protocols ADD COLUMN status_query INTEGER NOT NULL DEFAULT 0")

    @staticmethod
    def control_data(operation, data):
        """A closed, read-only adapter API; never network-selected code."""
        from access_policy import valid_native_software
        fields = {"find_chats": {"software", "query"},
                  "verify_target": {"software", "conversation_id"},
                  "observe_status": {"software", "conversation_id", "native_id", "native_request_id", "stage", "delivery_id"},
                  "capabilities": {"software"}}
        if not isinstance(operation, str) or operation not in fields or not isinstance(data, dict) or set(data) - fields[operation]:
            raise BridgeError("设备查询操作或字段无效")
        if not valid_native_software(data.get("software")):
            raise BridgeError("设备查询软件标识无效")
        checked = {"software": data["software"]}
        key = "query" if operation == "find_chats" else "conversation_id" if operation in {"verify_target", "observe_status"} else None
        if key is not None:
            value = data.get(key, "")
            if (not isinstance(value, str) or len(value) > 200 or any(ord(c) < 32 for c in value)
                    or key == "conversation_id" and not value.strip()):
                raise BridgeError("设备查询参数无效")
            checked[key] = value
        if operation == "observe_status" and set(data) - set(checked):
            if data.get("stage") not in ("native_host", "host_queue", "minis_scheduler"):
                raise BridgeError("设备状态查询缺少有效收件位置")
            checked["stage"] = data["stage"]
            for name in ("delivery_id", "native_id", "native_request_id"):
                if name == "native_request_id" and name not in data:
                    continue
                value = data.get(name)
                if not isinstance(value, str) or not 0 < len(value) <= 200 or any(ord(c) < 32 for c in value):
                    raise BridgeError("设备状态查询缺少已核验的原生编号")
                checked[name] = value
        return checked

    @staticmethod
    def control_response(operation, data, result, device_id):
        """Validate both sides of the control channel and discard previews."""
        from chat_address import ref_dict
        if not isinstance(result, dict):
            raise BridgeError("设备查询结果无效")
        if result.get("state") == "not_sent":
            return {"state": "not_sent", "error": "设备目录或目标核验失败，请核对宿主及查询条件"}
        if operation == "find_chats":
            if not isinstance(result.get("chats"), list) or type(result.get("complete")) is not bool:
                raise BridgeError("设备目录结果无效")
            chats = []
            for candidate in result["chats"]:
                if not isinstance(candidate, dict):
                    raise BridgeError("设备目录候选无效")
                ref = ref_dict(candidate)
                if ref["device_id"] != device_id or ref["software"] != data["software"]:
                    raise BridgeError("设备目录候选身份不符")
                item = {**ref, "id": ref["conversation_id"]}
                for key in ("title", "group"):
                    if key in candidate:
                        if not isinstance(candidate[key], str):
                            raise BridgeError("设备目录标题无效")
                        item[key] = candidate[key][:512 if key == "title" else 200]
                chats.append(item)
            safe = {"chats": chats, "complete": result["complete"]}
            if isinstance(result.get("reason"), str):
                safe["reason"] = result["reason"][:512]
        elif operation == "verify_target":
            ref = ref_dict(result)
            if (result.get("exists") is not True or ref["device_id"] != device_id
                    or ref["software"] != data["software"] or ref["conversation_id"] != data["conversation_id"]):
                raise BridgeError("设备目标核验身份不符")
            safe = {**ref, "exists": True}
            if isinstance(result.get("title"), str):
                safe["title"] = result["title"][:512]
        elif operation == "observe_status":
            from message_delivery import activity_fields
            ref = ref_dict(result)
            if (ref["device_id"] != device_id or ref["software"] != data["software"]
                    or ref["conversation_id"] != data["conversation_id"]):
                raise BridgeError("设备状态查询结果的聊天身份不符")
            matched = ("delivery_id" in data and result.get("delivery_id") == data["delivery_id"])
            safe = {**ref, **activity_fields(result, matched_request=matched)}
            if matched:
                safe["delivery_id"] = data["delivery_id"]
        elif operation == "capabilities":
            fields = {"software", "available", "target_original_chat", "idle_wake", "busy_policy",
                      "status_supported", "native_idempotency", "software_version", "verified_at", "scope",
                      "busy_state_supported", "atomic_idle_submit_supported", "safe_native_queue",
                      "busy_insert_supported", "find_chats_supported", "verify_target_supported",
                      "current_chat_supported", "create_chat_supported", "create_chat_reason",
                      "host_create_chat_supported", "network_create_chat_supported",
                      "directory_supported", "directory_complete", "reason"}
            safe = {key: value[:512] if isinstance(value, str) else value for key, value in result.items()
                    if key in fields and isinstance(value, (str, int, float, bool, type(None)))}
            if safe.get("software") != data["software"]:
                raise BridgeError("设备能力声明的软件不符")
            if isinstance(result.get("directory_fields"), list):
                safe["directory_fields"] = [key for key in ("title", "id", "group") if key in result["directory_fields"]]
            options = result.get("create_options")
            if isinstance(options, dict) and safe.get("create_chat_supported") is True:
                supported = {}
                workspace = options.get("workspace")
                if isinstance(workspace, str) and 0 < len(workspace) <= 40 and workspace.isidentifier():
                    supported["workspace"] = workspace
                if options.get("model") is True:
                    supported["model"] = True
                permissions = options.get("permission")
                if isinstance(permissions, list):
                    supported["permission"] = [name for name in permissions[:16]
                                               if isinstance(name, str) and 0 < len(name) <= 40 and name.isprintable()]
                if supported:
                    safe["create_options"] = supported
        else:
            raise BridgeError("设备查询操作无效")
        try:
            encoded = json.dumps(safe, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except (ValueError, TypeError) as error:
            raise BridgeError("设备查询结果格式无效") from error
        if len(encoded.encode("utf8")) > 256 * 1024:
            raise BridgeError("设备目录超过本次传输字节上限，请缩小查询范围")
        return safe

    @staticmethod
    def network_capabilities(result):
        """Do not mistake a host's local creation API for this network path."""
        if not isinstance(result, dict):
            return result
        result = dict(result)
        if result.get("network_create_chat_supported") is not True:
            result["network_create_chat_supported"] = False
            if result.get("create_chat_supported") is True:
                result["host_create_chat_supported"] = True
                result["create_chat_supported"] = False
                result["create_chat_reason"] = "协作包的网络收件路径尚未接入安全的新建执行入口；宿主新建能力与本路径分别核验"
        return result

    def protocol(self, device_id):
        with self.mailbox.connect() as db:
            row = db.execute("SELECT native_chat_protocol FROM device_protocols WHERE device_id=?", (device_id,)).fetchone()
            return row[0] if row else None

    def online_devices(self):
        with self.mailbox.connect() as db:
            return [row[0] for row in db.execute(
                "SELECT device_id FROM device_protocols WHERE native_chat_protocol=2 AND updated>=? ORDER BY device_id",
                (time.time() - 90,),
            )]

    async def control(self, device_id, operation, data, timeout=30):
        if (not self.mailbox.limits.native_v2 or not isinstance(device_id, str) or not 0 < len(device_id) <= 200
                or isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= 60):
            raise BridgeError("设备查询需要原生聊天协议v2及有效等待时间")
        data = self.control_data(operation, data)
        control_id, now = str(uuid.uuid4()), time.time()
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        with self.mailbox.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            protocol = db.execute("SELECT native_chat_protocol,updated,status_query FROM device_protocols WHERE device_id=?", (device_id,)).fetchone()
            if not protocol or protocol[0] != 2:
                raise BridgeError("设备尚未通过认证轮询声明原生聊天协议v2，请升级并启动收件器")
            if protocol[1] < now - 90:
                raise BridgeError("设备收件器最近没有在线轮询，请恢复后再查询")
            if operation == "observe_status" and not protocol[2]:
                raise BridgeError("设备收件器尚未声明状态查询能力")
            self.mailbox.limits.check_storage(db, self.mailbox.path.parent,
                                             stored_bytes(control_id, device_id, operation, encoded))
            db.execute("INSERT INTO device_controls(control_id,device_id,operation,data,state,created,expires_at) "
                       "VALUES(?,?,?,?,'queued',?,?)", (control_id, device_id, operation, encoded, now, now + timeout))
            self.mailbox.limits.check_storage(db, self.mailbox.path.parent)
        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                with self.mailbox.connect() as db:
                    row = db.execute("SELECT state,result FROM device_controls WHERE control_id=?", (control_id,)).fetchone()
                if row and row["state"] == "done":
                    return json.loads(row["result"])
                if not row or row["state"] == "failed":
                    raise BridgeError("设备未确认本次目录查询，请核对收件器")
                await asyncio.sleep(.05)
            raise BridgeError("设备目录查询等待超时，请核对收件器")
        finally:
            with self.mailbox.connect() as db:
                db.execute("UPDATE device_controls SET state=CASE WHEN state='done' THEN state ELSE 'failed' END,"
                           "data=NULL,finished=coalesce(finished,?) WHERE control_id=?", (time.time(), control_id))

    def control_result(self, device_id, body):
        if (not isinstance(body, dict) or set(body) != {"control_id", "operation", "result"}
                or not isinstance(body.get("result"), dict)):
            raise BridgeError("设备查询结果格式无效")
        try:
            control_id = str(uuid.UUID(body["control_id"]))
        except (ValueError, TypeError, AttributeError):
            raise BridgeError("设备查询结果格式无效")
        with self.mailbox.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM device_controls WHERE control_id=? AND device_id=?", (control_id, device_id)).fetchone()
            if not row or row["operation"] != body["operation"] or row["expires_at"] <= time.time():
                raise BridgeError("设备没有当前这项查询的结果授权")
            data = json.loads(row["data"]) if row["data"] else None
            if row["state"] == "done":
                # The result is normalized before comparison, but request data
                # has been released. Its recorded software remains in result.
                saved = json.loads(row["result"])
                if saved == body["result"]:
                    return {"state": "accepted"}
                raise BridgeError("设备查询结果与已确认记录冲突")
            if row["state"] != "offered":
                raise BridgeError("设备查询尚未领取或已经结束")
            safe = self.control_response(row["operation"], data, body["result"], device_id)
            encoded = json.dumps(safe, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            self.mailbox.limits.check_storage(db, self.mailbox.path.parent, len(encoded.encode("utf8")))
            db.execute("UPDATE device_controls SET state='done',data=NULL,result=?,finished=? WHERE control_id=?",
                       (encoded, time.time(), control_id))
            self.mailbox.limits.check_storage(db, self.mailbox.path.parent)
        return {"state": "accepted"}

    def enqueue(self, device_id, peer, conversation_id, text, delivery_id, reply_to, timeout, mode=None, *, wait_idle=0):
        record = self.mailbox.row(delivery_id)
        mode = mode or (record["mode"] if record else "legacy")
        operation = record["operation"] if record else "deliver"
        if mode not in {"legacy", "message"} or record and mode != record["mode"]:
            raise BridgeError("投递模式与消息记录不符")
        native_version = 2 if operation == "create_chat" else 1
        if mode == "message":
            if self.mailbox.limits.native_v2:
                from chat_address import from_address
                for address in (peer, text.get("source_conversation") if isinstance(text, dict) else None):
                    try:
                        from_address(address)
                        native_version = 2
                    except (BridgeError, ValueError, TypeError):
                        pass
            encoded = encode_payload(text)
            if len(text["message"].encode("utf8")) > self.mailbox.limits.max_text_bytes:
                raise BridgeError("业务正文超过本机限制")
            text = encoded
        elif not isinstance(text, str) or len(text.encode("utf8")) > self.mailbox.limits.max_text_bytes + 2048:
            raise BridgeError("包装后的来信超过上限，未投递")
        if (type(wait_idle) is not int or not 0 <= wait_idle <= 600
                or wait_idle and (mode != "message" or native_version != 2 or operation != "deliver")):
            raise BridgeError("该网络任务不能等待当前轮，未投递")
        now = time.time()
        with self.mailbox.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM device_deliveries WHERE delivery_id=?", (delivery_id,)).fetchone():
                raise BridgeError("该任务已登记网络投递，未重复派发")
            if native_version == 2:
                protocol = db.execute("SELECT native_chat_protocol FROM device_protocols WHERE device_id=?", (device_id,)).fetchone()
                if not protocol or protocol[0] != 2:
                    raise BridgeError("目标设备收件器未声明原生聊天协议v2，请先升级；新地址未投递")
            pending = db.execute("SELECT count(*) FROM device_deliveries WHERE text IS NOT NULL").fetchone()[0]
            if not self.mailbox.limits.native_v2 and pending >= self.mailbox.limits.max_active_tasks:
                raise BridgeError("网络待投递任务已满，未派发")
            self.mailbox.limits.check_storage(db, self.mailbox.path.parent, stored_bytes(
                delivery_id, device_id, peer, conversation_id, reply_to, text, operation))
            db.execute(
                "INSERT INTO device_deliveries(delivery_id,device_id,peer,conversation_id,reply_to,text,state,"
                "created,expires_at,mode,native_version,operation,wait_idle) VALUES(?,?,?,?,?,?,'queued',?,?,?,?,?,?)",
                (delivery_id, device_id, peer, conversation_id, reply_to, text, now, now + timeout, mode,
                 native_version, operation, wait_idle),
            )
            self.mailbox.limits.check_storage(db, self.mailbox.path.parent)

    def next(self, device_id, now=None, *, can_offer=None, message_capable=False, native_chat_protocol=None,
              wait_capable=False, status_query=False, tailnet=False):
        now = time.time() if now is None else now
        with self.mailbox.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            v2 = self.mailbox.limits.native_v2 and type(native_chat_protocol) is int and native_chat_protocol == 2
            if self.mailbox.limits.native_v2:
                db.execute("INSERT INTO device_protocols(device_id,native_chat_protocol,updated,status_query) VALUES(?,?,?,?) "
                           "ON CONFLICT(device_id) DO UPDATE SET native_chat_protocol=excluded.native_chat_protocol,"
                           "updated=excluded.updated,status_query=excluded.status_query",
                           (device_id, 2 if v2 else 1, now, int(v2 and status_query is True)))
            if v2:
                control = db.execute("SELECT control_id,operation,data,expires_at FROM device_controls "
                                      "WHERE device_id=? AND state='queued' AND expires_at>? "
                                      "AND (?=1 OR operation!='observe_status') ORDER BY created,rowid LIMIT 1",
                                      (device_id, now, int(status_query is True))).fetchone()
                if control:
                    db.execute("UPDATE device_controls SET state='offered' WHERE control_id=?", (control["control_id"],))
                    return {"state": "control", "control_id": control["control_id"], "operation": control["operation"],
                            "data": json.loads(control["data"]), "expires_at": control["expires_at"]}
            # A restarted A2A service must never redeliver an abandoned task.
            db.execute(
                "UPDATE device_deliveries SET state='closed',text=NULL,finished=coalesce(finished,?) "
                "WHERE device_id=? AND state='queued' AND (expires_at<=? OR delivery_id NOT IN "
                "(SELECT task_id FROM replies WHERE state='waiting'))", (now, device_id, now),
            )
            while True:
                if self.mailbox.limits.native_v2:
                    row = db.execute(
                        "SELECT d.delivery_id,d.peer,d.conversation_id,d.reply_to,d.text,d.expires_at,d.mode,"
                        "d.native_version,d.wait_idle "
                        "FROM device_deliveries d JOIN replies r ON r.task_id=d.delivery_id "
                        "WHERE d.device_id=? AND d.state='queued' AND (d.mode='legacy' OR ?=1) "
                        "AND (?=1 OR d.native_version=1) "
                        "AND r.issued_at IS NULL AND (d.offered_at IS NULL OR d.offered_at<=?) AND NOT EXISTS "
                        "(SELECT 1 FROM device_deliveries p JOIN replies pr ON pr.task_id=p.delivery_id "
                        "WHERE p.device_id=d.device_id AND p.state='queued' AND p.rowid<d.rowid "
                        "AND ((r.target_ref IS NOT NULL AND pr.target_ref=r.target_ref) OR "
                        "(r.target_ref IS NULL AND p.peer=d.peer AND p.conversation_id=d.conversation_id))) "
                        "ORDER BY d.created,d.rowid LIMIT 1", (device_id, int(message_capable), int(v2), now - 60)).fetchone()
                else:
                    row = db.execute(
                        "SELECT delivery_id,peer,conversation_id,reply_to,text,expires_at,mode,native_version FROM device_deliveries "
                        "WHERE device_id=? AND state='queued' AND native_version=1 AND (mode='legacy' OR ?=1) ORDER BY created,rowid LIMIT 1",
                        (device_id, int(message_capable))).fetchone()
                if row is None:
                    return {"state": "empty"}
                task = db.execute("SELECT * FROM replies WHERE task_id=?", (row["delivery_id"],)).fetchone()
                # Older v2 receivers understand these addresses but would
                # silently send the message without honoring its wait choice.
                unavailable_wait = self.mailbox.limits.native_v2 and row["wait_idle"] and not (v2 and wait_capable)
                if task and not unavailable_wait and (can_offer is None or task["issued_at"] or can_offer(task)):
                    result = {"state": "delivery", **dict(row)}
                    result.pop("native_version", None)
                    if result.get("wait_idle") == 0:
                        result.pop("wait_idle")
                    if self.mailbox.limits.native_v2:
                        db.execute("UPDATE device_deliveries SET offered_at=? WHERE delivery_id=?", (now, row["delivery_id"]))
                    if v2:
                        result["native_chat_protocol"] = 2
                    if can_offer is not None or row["mode"] == "message":
                        result["require_authorize"] = True
                    if row["mode"] == "message":
                        result["message"] = json.loads(result.pop("text"))
                        result["source_ref"] = json.loads(task["source_ref"])
                        result["target_ref"] = json.loads(task["target_ref"])
                        if self.mailbox.limits.native_v2:
                            result["operation"] = task["operation"]
                            if task["create_options"]:
                                result["create_options"] = json.loads(task["create_options"])
                            if tailnet:
                                result["message_id"] = task["message_id"]
                    else:
                        result.pop("mode")
                    return result
                if task and task["mode"] == "message":
                    self.mailbox._record_delivery(db, task, {"state": "not_sent", "stage": "relay"})
                db.execute("UPDATE device_deliveries SET state='not_sent',text=NULL,finished=? WHERE delivery_id=?",
                           (now, row["delivery_id"]))

    def authorize(self, device_id, delivery_id, instance, decide, *, tailnet=False):
        """Final permission decision, once, immediately before the receiver calls its host."""
        now = time.time()
        with self.mailbox.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT r.*,d.wait_idle FROM replies r JOIN device_deliveries d ON d.delivery_id=r.task_id "
                "WHERE r.task_id=? AND d.device_id=? AND r.instance=? AND r.state='waiting' "
                "AND d.state='queued' AND d.operation=r.operation AND d.expires_at>? AND r.issued_at IS NULL "
                "AND (?=0 OR d.offered_at IS NOT NULL)",
                (delivery_id, device_id, instance, now, int(self.mailbox.limits.native_v2))).fetchone()
            if not row:
                return {"allowed": False}
            allowed = decide(row)
            if not allowed["contact"]:
                db.execute("UPDATE device_deliveries SET state='not_sent',text=NULL,finished=? WHERE delivery_id=?",
                           (now, delivery_id))
                return {"allowed": False}
            db.execute("UPDATE replies SET issued_at=? WHERE task_id=?", (now, delivery_id))
            result = {"allowed": True, "allow_busy": allowed["busy"]}
            if self.mailbox.limits.native_v2:
                result.update(source_ref=json.loads(row["source_ref"]) if row["source_ref"] else None,
                              target_ref=json.loads(row["target_ref"]) if row["target_ref"] else None,
                              operation=row["operation"])
                if tailnet:
                    result["message_id"] = row["message_id"]
                if row["operation"] == "create_chat":
                    result["create_marker"] = row["create_marker"]
                    if row["create_options"]:
                        result["create_options"] = json.loads(row["create_options"])
                if row["wait_idle"]:
                    result["wait_idle"] = row["wait_idle"]
            return result

    def ack(self, device_id, delivery_id, state, scheduled_task_id=None, receipt=None, *, authenticated_remote=False):
        if state not in {"accepted", "uncertain", "not_sent"}:
            raise BridgeError("收件状态不受支持")
        if scheduled_task_id is not None and (not isinstance(scheduled_task_id, str) or len(scheduled_task_id) > 128):
            raise BridgeError("触发记录编号无效")
        with self.mailbox.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM device_deliveries WHERE delivery_id=? AND device_id=?",
                             (delivery_id, device_id)).fetchone()
            if not row:
                raise BridgeError("该设备没有这项投递")
            if row["mode"] == "message":
                task = db.execute("SELECT * FROM replies WHERE task_id=?", (delivery_id,)).fetchone()
                if not task or task["mode"] != "message" or not task["target_ref"]:
                    raise BridgeError("消息投递记录不存在")
                target = json.loads(task["target_ref"])
                if target[0] != device_id or target[2] != row["conversation_id"]:
                    raise BridgeError("该设备不能确认其他原聊天")
                checked = normalize_receipt(receipt)
                expected_state = "accepted" if checked["state"] in {"accepted", "queued"} else checked["state"]
                if state != expected_state:
                    raise BridgeError("回执与投递状态不符")
                if checked["state"] in {"accepted", "queued"}:
                    # Only the authenticated transport supplies this context;
                    # an ACK body cannot grant remote-software trust.
                    remote_proof = (authenticated_remote is True and self.mailbox.limits.native_v2
                                    and row["offered_at"] is not None and task["issued_at"] is not None)
                    if not native_receipt_allowed(target[1], checked, authenticated_remote=remote_proof,
                                                  creating=task["operation"] == "create_chat"):
                        raise BridgeError("该宿主不能证明这种收件状态")
                    if target[1] == "minis" and (not scheduled_task_id or checked.get("native_id") != scheduled_task_id):
                        raise BridgeError("Minis收件回执缺少相符的调度编号")
                saved = self.mailbox._record_delivery(db, task, checked)
                transport_state = "accepted" if saved["state"] in {"accepted", "queued"} else saved["state"]
                stored = {k: saved[k] for k in ("state", "stage", "native_id", "created_conversation_id") if k in saved}
                db.execute("UPDATE device_deliveries SET state=?,text=NULL,scheduled_task_id=coalesce(?,scheduled_task_id),"
                           "receipt=?,finished=coalesce(finished,?) WHERE delivery_id=?",
                           (transport_state, scheduled_task_id, json.dumps(stored), time.time(), delivery_id))
                return saved
            if row["state"] == state:
                return
            if row["state"] == "closed":
                # Terminal tasks no longer need an ACK, but a lost ACK response
                # is safe for the same authenticated device to confirm again.
                return
            if row["state"] != "queued":
                raise BridgeError("已有收件状态，未覆盖")
            # No input body remains after the native dispatch attempt. Unknown
            # delivery is never automatically retried, but a real result may arrive.
            db.execute("UPDATE device_deliveries SET state=?,text=NULL,scheduled_task_id=?,finished=? "
                       "WHERE delivery_id=?", (state, scheduled_task_id, time.time(), delivery_id))

    def state(self, delivery_id):
        with self.mailbox.connect() as db:
            row = db.execute("SELECT state FROM device_deliveries WHERE delivery_id=?", (delivery_id,)).fetchone()
            return row["state"] if row else "closed"

    def sender_for_reply(self, device_id, address, instance):
        """The delivery row, not client-supplied sender fields, grants reply rights."""
        with self.mailbox.connect() as db:
            row = db.execute(
                "SELECT d.peer,d.conversation_id,d.state,d.expires_at,r.instance,r.state AS task_state,"
                "r.agent,r.conversation,r.target_ref FROM device_deliveries d JOIN replies r ON r.task_id=d.delivery_id "
                "WHERE d.device_id=? AND d.reply_to=?", (device_id, address),
            ).fetchone()
            if (not row or row["instance"] != instance or row["state"] not in {"queued", "accepted", "uncertain", "closed"}
                    or row["task_state"] not in {"waiting", "done"}
                    or row["state"] == "closed" and row["task_state"] != "done"
                    or row["peer"].casefold() != row["agent"].casefold()
                    or row["conversation_id"] != row["conversation"]
                    or row["state"] == "queued" and row["expires_at"] <= time.time()):
                raise BridgeError("该设备没有当前实例的这项回件授权")
            result = {"peer": row["peer"], "conversation_id": row["conversation_id"]}
            if self.mailbox.limits.native_v2 and row["target_ref"]:
                target = json.loads(row["target_ref"])
                if target[0] != device_id or target[2] != row["conversation_id"]:
                    raise BridgeError("设备回件与原目标身份不符")
                result["target_ref"] = target
            return result

    def close(self, delivery_id):
        with self.mailbox.connect() as db:
            db.execute("UPDATE device_deliveries SET state=CASE WHEN state='queued' THEN 'closed' ELSE state END,text=NULL,finished=coalesce(finished,?) "
                       "WHERE delivery_id=?", (time.time(), delivery_id))

    def cleanup(self, now=None):
        now = time.time() if now is None else now
        with self.mailbox.connect() as db:
            db.execute("UPDATE device_deliveries SET state='closed',text=NULL,finished=coalesce(finished,?) "
                       "WHERE text IS NOT NULL AND (expires_at<=? OR delivery_id NOT IN "
                       "(SELECT task_id FROM replies WHERE state='waiting'))", (now, now))
            db.execute("DELETE FROM device_deliveries WHERE finished<?", (now-self.mailbox.limits.metadata_ttl_seconds,))
            if not self.mailbox.limits.native_v2:
                db.execute("DELETE FROM device_deliveries WHERE delivery_id IN (SELECT delivery_id FROM device_deliveries "
                           "WHERE finished IS NOT NULL ORDER BY finished DESC LIMIT -1 OFFSET ?)",
                           (self.mailbox.limits.max_metadata,))
            db.execute("UPDATE device_controls SET state='failed',data=NULL,result=NULL,finished=coalesce(finished,?) "
                       "WHERE expires_at<=?", (now, now))
            db.execute("DELETE FROM device_controls WHERE finished<?", (now - 60,))

    async def deliver(self, device_id, alias, conversation_id, text, task_id, timeout, *, wait_idle=0):
        row = self.mailbox.row(task_id)
        self.enqueue(device_id, alias, conversation_id, text, task_id, row["address"], timeout,
                     mode=row["mode"], wait_idle=wait_idle)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            reply = self.mailbox.row(task_id)
            if row["mode"] == "message" and reply and reply["receipt_state"] in {"accepted", "queued", "uncertain", "not_sent"}:
                receipt = self.mailbox._receipt_result(reply)
                return {"state": "accepted" if receipt["state"] in {"accepted", "queued"} else receipt["state"],
                        "receipt": {k: receipt[k] for k in ("state", "stage", "native_id", "created_conversation_id") if k in receipt}}
            if reply and reply["result"] is not None:
                return {"state": "accepted"}
            state = self.state(task_id)
            if state in {"accepted", "uncertain"}:
                return {"state": state}
            if state in {"not_sent", "closed"}:
                if row["mode"] == "message":
                    value = {"state": "not_sent" if state == "not_sent" or not reply["issued_at"] else "uncertain",
                             "stage": "relay"}
                    saved = self.mailbox.record_delivery(task_id, value)
                    return {"state": saved["state"], "receipt": {k: saved[k] for k in ("state", "stage", "native_id", "created_conversation_id") if k in saved}}
                raise BridgeError("手机未接纳此任务，请核对原聊天和接收器；未重新投递")
            await asyncio.sleep(.25)
        if row["mode"] == "message":
            if wait_idle:
                with self.mailbox.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    current = db.execute("SELECT * FROM replies WHERE task_id=?", (task_id,)).fetchone()
                    state = "uncertain" if current and current["issued_at"] else "not_sent"
                    receipt = self.mailbox._record_delivery(db, current, {"state": state, "stage": "relay"})
            else:
                receipt = self.mailbox.record_delivery(task_id, {"state": "uncertain", "stage": "relay"})
            return {"state": receipt["state"], "receipt": {k: receipt[k] for k in ("state", "stage", "native_id", "created_conversation_id") if k in receipt}}
        raise BridgeError("手机未及时确认收件，请核对接收器；未重新投递", "uncertain")
