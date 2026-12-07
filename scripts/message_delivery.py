"""Conversation messages and bounded, machine-only delivery receipts."""
import hashlib
import json

from access_policy import chat_ref, compact, registration_alias
from chat_address import conversation_label, from_address
from workbuddy import BridgeError


MODE = "message"
SKILL_ID = "conversation-message-v1"
DELIVERY_TIMING_SKILL_ID = "native-delivery-timing-v1"
MAX_BODY_BYTES = 65536
MAX_WIRE_BYTES = MAX_BODY_BYTES * 6 + 16384
RECEIPT_STATES = frozenset({"waiting", "accepted", "queued", "uncertain", "not_sent"})
RECEIPT_STAGES = frozenset({"relay", "native_host", "host_queue", "minis_scheduler", "external_service"})


def business_payload(source, text):
    if not isinstance(text, str) or not text.strip() or len(text.encode("utf8")) > MAX_BODY_BYTES:
        raise BridgeError("消息正文须非空且不超过64KiB")
    chat_ref(source)
    alias = conversation_label(source.get("alias"), source)
    return {"message": text, "source": source["software"], "source_conversation": alias}


def encode_payload(payload):
    if not isinstance(payload, dict) or set(payload) != {"message", "source", "source_conversation"}:
        raise BridgeError("业务来信字段不完整")
    text = payload["message"]
    if not isinstance(text, str) or not text.strip() or len(text.encode("utf8")) > MAX_BODY_BYTES:
        raise BridgeError("业务正文超过允许范围")
    if not isinstance(payload["source"], str) or not payload["source"] or len(payload["source"]) > 200:
        raise BridgeError("消息来源软件无效")
    conversation_label(payload["source_conversation"])
    if (payload["source_conversation"].startswith("chat://")
            and from_address(payload["source_conversation"])["software"] != payload["source"]):
        raise BridgeError("来源对话地址与来源软件不匹配")
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf8")) > MAX_WIRE_BYTES:
        raise BridgeError("业务消息包装超过上限")
    return encoded


def validate_delivery(delivery, wait_idle):
    if delivery is not None and delivery not in ("insert", "wait"):
        raise BridgeError("投递方式须为 insert 或 wait")
    if delivery == "insert" and wait_idle:
        raise BridgeError("insert 与正数等待秒数不能同时指定")


def workspace_selection(value):
    """An explicit new: name creates a workspace, other values select one."""
    if value is None or not value.startswith("new:"):
        return value, False
    name = value.removeprefix("new:")
    if not name or name.strip() != name or name.startswith("-"):
        raise BridgeError("请用 new:工作区名称，名称须完整")
    return name, True


def creation_options(value=None, capabilities=None):
    """Validate new-chat options, optionally against the receiving adapter."""
    if value is None:
        return {}
    if (not isinstance(value, dict) or set(value) - {"workspace", "permission", "model"}
            or any(not isinstance(item, str) or not 0 < len(item) <= 200
                   or not item.isprintable() or item.strip() != item for item in value.values())):
        raise BridgeError("新聊天的位置、权限或模型格式无效")
    _, new_workspace = workspace_selection(value.get("workspace"))
    if capabilities is not None:
        supported = capabilities.get("create_options", {})
        if not isinstance(supported, dict):
            raise BridgeError("目标软件返回的新建能力无效")
        if "workspace" in value and not supported.get("workspace"):
            raise BridgeError("目标软件当前不提供选择新聊天位置")
        if new_workspace and supported.get("create_workspace") is not True:
            raise BridgeError("目标软件当前不提供新建工作区")
        if "model" in value and supported.get("model") is not True:
            raise BridgeError("目标软件当前不提供选择新聊天模型")
        permissions = supported.get("permission", [])
        if "permission" in value and (not isinstance(permissions, list) or value["permission"] not in permissions):
            raise BridgeError("目标软件当前不提供该新聊天权限")
    return {key: value[key] for key in ("workspace", "permission", "model") if key in value}


def request_hash(target, text, *, delivery=None, wait_idle=0):
    value = {"target": chat_ref(target), "message": text}
    if isinstance(target, dict) and target.get("create_chat") is True:
        value["operation"] = "create_chat"
        options = creation_options(target.get("create_options"))
        if options:
            value["create_options"] = options
    if delivery is not None:
        value["delivery"] = delivery
        value["wait_idle"] = wait_idle
    return hashlib.sha256(compact(value).encode("utf8")).hexdigest()


def normalize_receipt(value):
    if not isinstance(value, dict) or value.get("state") not in RECEIPT_STATES:
        raise BridgeError("收件回执无效", "uncertain")
    if value.get("stage") not in RECEIPT_STAGES:
        raise BridgeError("收件回执位置无效", "uncertain")
    state, stage = value["state"], value["stage"]
    if state in {"accepted", "queued"} and stage == "relay":
        raise BridgeError("中转记录不能确认目标收件", "uncertain")
    if state == "accepted" and stage != "native_host":
        raise BridgeError("该回执只确认排队", "uncertain")
    if state == "queued" and stage not in {"host_queue", "minis_scheduler", "external_service"}:
        raise BridgeError("排队位置无效", "uncertain")
    result = {"state": state, "stage": stage}
    for key in ("native_id", "native_request_id"):
        native_id = value.get(key)
        if native_id is not None:
            if not isinstance(native_id, str) or not native_id or len(native_id) > 200 or any(ord(c) < 32 for c in native_id):
                raise BridgeError("原生收件标记无效", "uncertain")
            result[key] = native_id
    created_id = value.get("created_conversation_id")
    if created_id is not None:
        try:
            if state not in {"accepted", "queued", "uncertain"}:
                raise ValueError()
            chat_ref(["local", "native", created_id])
        except (TypeError, ValueError, AttributeError) as error:
            raise BridgeError("新建聊天回执没有有效的宿主编号", "uncertain") from error
        result["created_conversation_id"] = created_id
    return result


def activity_fields(value, *, matched_request=False):
    """Keep only the optional, live observations supported by this adapter."""
    fields = {}
    if isinstance(value, dict):
        if value.get("chat_state") in ("idle", "running"):
            fields["chat_state"] = value["chat_state"]
        if matched_request and value.get("progress") in ("processing", "completed"):
            fields["progress"] = value["progress"]
    return fields


def native_receipt(peer, result):
    if not isinstance(result, dict):
        return {"state": "uncertain", "stage": "relay"}
    if "receipt" in result:
        receipt = normalize_receipt(result["receipt"])
        if (peer["software"] == "minis" and receipt["state"] in {"accepted", "queued"}
                and not native_receipt_allowed("minis", receipt, creating=peer.get("create_chat") is True)):
            raise BridgeError("Minis当前只确认调度排队", "uncertain")
        return receipt
    if result.get("state") in {"uncertain", "not_sent"}:
        return {"state": result["state"], "stage": "relay"}
    if result.get("state") == "accepted":
        if peer["software"] == "minis" and result.get("route") == "follow-up" and result.get("scheduled_task_id"):
            return normalize_receipt({"state": "queued", "stage": "minis_scheduler", "native_id": result["scheduled_task_id"]})
        if peer["software"] == "codex" and result.get("route") in {"start", "steer"} and result.get("turn_id"):
            return normalize_receipt({"state": "accepted", "stage": "native_host", "native_id": result["turn_id"],
                                      "native_request_id": result.get("native_request_id") if result["route"] == "start" else None})
        if peer["software"] == "workbuddy" and result.get("route") == "native-queue":
            return {"state": "queued", "stage": "host_queue"}
    return {"state": "uncertain", "stage": "relay"}


def native_receipt_allowed(software, receipt, *, authenticated_remote=False, creating=False):
    """Use a local trusted registry or the paired device's authorized handoff."""
    from host_registry import NATIVE_SOFTWARE
    from access_policy import valid_native_software
    if (not valid_native_software(software)
            or software not in NATIVE_SOFTWARE and authenticated_remote is not True):
        return False
    try:
        checked = normalize_receipt(receipt)
    except (BridgeError, TypeError):
        return False
    proof = checked["state"], checked["stage"]
    if (software == "minis" and creating and proof == ("accepted", "native_host")
            and checked.get("created_conversation_id") and checked.get("native_id")):
        return True
    builtins = {"minis": {("queued", "minis_scheduler")},
                "codex": {("accepted", "native_host")},
                "workbuddy": {("accepted", "native_host"), ("queued", "host_queue")}}
    return proof in builtins.get(software, {("accepted", "native_host"), ("queued", "host_queue")})


def message_summary(text):
    return " ".join(text.split())[:32] if isinstance(text, str) else ""


def failure_text(alias, summary, state="not_sent"):
    target = " ".join(str(alias).split())[:40]
    excerpt = message_summary(summary)
    label = "送达未确认" if state in {"uncertain", "waiting", "expired"} else "发送失败"
    subject = "发给 " + target + (" 的「" + excerpt + "」" if excerpt else "")
    return subject + label + "。"
