"""DSH native-chat adapter over the package's local collaboration bridge.

The bridge is the only DSH-specific native entry: it runs inside the DSH Host,
calls the Host session service, and exposes a bounded loopback protocol. This
adapter keeps the package's five-method contract, so the center, addressing,
receipts and queue never learn about DSH internals.
"""
import asyncio
import json
import os
import re
import time
from pathlib import Path

import dsh_transport
from message_delivery import encode_payload
from workbuddy import BridgeError


_MESSAGE_ID = re.compile(r"[A-Za-z0-9._:-]{1,200}")
MAX_BODY_BYTES = 65536


def _chats(local, entries):
    device_id = local.get("device_id")
    if not isinstance(device_id, str) or not device_id:
        raise BridgeError("本机设备身份尚未配置")
    result = []
    for item in entries:
        session_id = item.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise BridgeError("DSH 聊天目录条目格式不正确")
        entry = {"device_id": device_id, "software": "dsh", "conversation_id": session_id}
        if isinstance(item.get("title"), str) and item["title"]:
            entry["title"] = item["title"]
        result.append(entry)
    return result


class DSHAdapter:
    """Five-method native adapter; construction performs no I/O."""

    def __init__(self, local, software, peers=None, root=None):
        if software != "dsh":
            raise BridgeError("DSH 适配器只接受 dsh 原生软件")
        self.local = local
        self.software = software
        self.peers = peers
        self.root = Path(root) if root is not None else Path(__file__).resolve().parent.parent

    def _bridge(self):
        return dsh_transport.DshTransport(root=self.root)

    def _peer(self, chat_id):
        return {"device_id": self.local.get("device_id"), "software": "dsh",
                "conversation_id": chat_id}

    def capabilities(self):
        # Mechanism declaration only: no live host handshake is implied.
        return {
            "software": "dsh", "available": None, "target_original_chat": True,
            "idle_wake": True, "busy_policy": "wait_or_native_queue",
            "status_supported": True, "native_idempotency": True,
            "software_version": None, "verified_at": None, "scope": "adapter_mechanism",
            "busy_state_supported": True, "atomic_idle_submit_supported": False,
            "safe_native_queue": True, "busy_insert_supported": False,
            "current_chat_supported": True, "verify_target_supported": True,
            "find_chats_supported": True, "directory_fields": ["title", "id", "group"],
            "directory_complete": True, "create_chat_supported": True,
            "create_chat_fields": ["cwd", "agentPreset"],
            "create_chat_reason": None,
            "wait_delivery": True,
        }

    def current_chat(self, environ=None):
        environ = os.environ if environ is None else environ
        session_id = environ.get("DSH_SESSION_ID")
        if not isinstance(session_id, str) or not session_id.strip():
            raise BridgeError("未识别到本次调用的 DSH 原聊天")
        self.verify_target(session_id.strip())
        return session_id.strip()

    def find_chats(self, query=""):
        transport = self._bridge()
        data = transport.sessions(query)
        return {"chats": _chats(self.local, data["chats"]), "complete": data["complete"]}

    def verify_target(self, chat_id):
        if not isinstance(chat_id, str) or not chat_id or len(chat_id) > 200:
            raise BridgeError("DSH 原聊天编号无效")
        try:
            info = self._bridge().session(chat_id)
        except BridgeError:
            raise
        if info.get("origin") == "subagent":
            raise BridgeError("DSH 子代理会话不是原聊天，未发送")
        verified = self._peer(chat_id)
        verified["exists"] = True
        if isinstance(info.get("title"), str) and info["title"]:
            verified["title"] = info["title"]
        return verified

    def _text(self, text, source):
        address = source or "A2A"
        if isinstance(text, str) and text.startswith("{"):
            try:
                payload = json.loads(text)
            except ValueError:
                payload = None
            if isinstance(payload, dict) and ({"message", "source", "source_conversation"} & set(payload)):
                encode_payload(payload)
                address = payload["source_conversation"]
                text = payload["message"]
                origin = payload["source"]
            else:
                origin = source or "A2A"
        else:
            origin = source or "A2A"
        if not isinstance(text, str) or not text.strip():
            raise BridgeError("正文不能为空")
        body = "【A2A 来信，来自 " + origin + " / " + address + "，回信给 " + address + "】\n" + text
        if self.root.is_dir():
            script = "send.ps1" if os.name == "nt" else "send.sh"
            body += "\n\n（回信：在包目录运行 " + script + " \"" + address + "\" \"正文\"；包目录 " + str(self.root) + "）"
        if len(body.encode("utf8")) > MAX_BODY_BYTES:
            raise BridgeError("DSH 来信超过长度上限，未发送")
        return body

    async def deliver(self, chat_id, text, message_id, source="", wait_idle=300, permit=None):
        if (not isinstance(message_id, str) or not _MESSAGE_ID.fullmatch(message_id)):
            raise BridgeError("DSH 投递需要有效的唯一消息号")
        if (not isinstance(chat_id, str) or not chat_id
                or chat_id in {"", "0"} or len(chat_id) > 200):
            raise BridgeError("DSH 原聊天编号无效")
        body = self._text(text, source)
        creating = isinstance(permit, dict) and permit.get("operation") == "create_chat"
        if creating:
            return await self._create(chat_id, text, body, message_id, source, permit)
        await asyncio.to_thread(self.verify_target, chat_id)
        if isinstance(wait_idle, bool) or not isinstance(wait_idle, int) or not 0 <= wait_idle <= 600:
            raise BridgeError("等待空闲秒数无效")
        if wait_idle and not await asyncio.to_thread(self.wait_for_idle, chat_id, wait_idle):
            raise BridgeError("等待 DSH 当前轮结束超时，未发送")
        if permit is not None:
            from delivery_ticket import consume_local
            claimed = await asyncio.to_thread(
                consume_local, self.local, permit, self._peer(chat_id), message_id, text)
            if claimed.get("action") != "task":
                raise BridgeError("后台未许可该 DSH 原聊天的投递")
        transport = self._bridge()
        result = await asyncio.to_thread(
            transport.send, message_id, chat_id, body, source or "A2A", "queue")
        self._remember_path()
        state = result.get("state")
        if state == "queued":
            receipt = {"state": "queued", "stage": "host_queue",
                       "native_id": result.get("nativeId") or message_id}
        else:
            receipt = {"state": "accepted", "stage": "native_host",
                       "native_id": result.get("nativeId") or message_id}
        return {"receipt": receipt}

    async def _create(self, chat_id, text, body, message_id, source, permit):
        """Create one ordinary Session, then deliver the first letter to it."""
        from delivery_ticket import consume_local
        claimed = await asyncio.to_thread(
            consume_local, self.local, permit, self._peer(chat_id), message_id, text,
            operation="create_chat")
        if claimed.get("action") != "task":
            raise BridgeError("后台未许可该 DSH 新建聊天")
        transport = self._bridge()
        result = await asyncio.to_thread(
            transport.create, message_id, body, source or "A2A")
        self._remember_path()
        created = result["sessionId"]
        return {"receipt": {"state": "accepted", "stage": "native_host",
                            "native_id": result.get("nativeId") or message_id,
                            "created_conversation_id": created}}

    def wait_for_idle(self, chat_id, seconds):
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds < 0:
            raise BridgeError("等待空闲秒数无效")
        deadline = time.monotonic() + float(seconds)
        while True:
            info = self._bridge().session(chat_id)
            if info.get("running") is not True:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.5, remaining))

    def observe_status(self, chat_id, tracking):
        try:
            info = self._bridge().session(chat_id)
        except BridgeError:
            return {}
        running = info.get("running")
        if running is True:
            return {"chat_state": "running"}
        if running is False:
            return {"chat_state": "idle"}
        return {}

    def _bridge_address_published(self):
        state = dsh_transport.published_state()
        if not state or state.get("protocol") != dsh_transport.PROTOCOL:
            return False
        try:
            dsh_transport.DshTransport._validated_base(state.get("base_url"))
        except BridgeError:
            return False
        return True

    def is_installed(self):
        return self._bridge_address_published() and dsh_transport.default_token_file().is_file()

    def check_dependencies(self):
        """Read-only local facts about the registered bridge and bundle."""
        url_ready = self._bridge_address_published()
        token_ready = bool(dsh_transport._read_text(str(dsh_transport.default_token_file())))
        bundle = self.root / "dsh-bridge" / "package.json"
        try:
            manifest = json.loads(bundle.read_text(encoding="utf-8-sig"))
            bundle_ready = isinstance(manifest, dict) and isinstance(manifest.get("version"), str)
        except (OSError, ValueError):
            bundle_ready = False
        return {"dsh_bridge_address": url_ready, "dsh_bridge_token": token_ready,
                "dsh_bridge_bundle": bundle_ready}

    def _remember_path(self):
        try:
            from host_registry import record_software_path
            bridge = self.root / "dsh-bridge"
            if bridge.is_dir():
                record_software_path(self.root, "dsh", "bridge", str(bridge), "native_sdk")
        except Exception:
            pass
