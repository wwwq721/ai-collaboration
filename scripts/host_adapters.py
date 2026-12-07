"""Allowlisted native chat adapters shared by local sends and result delivery.

These wrappers preserve each application's native receipt and busy semantics.
They do not turn a receipt into a completed AI task, or implement native retry.
"""
import asyncio
from contextlib import asynccontextmanager
import inspect
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

import chat_address
import dsh
from host_registry import BUILTIN_SOFTWARE, NATIVE_SOFTWARE, adapter_factory, current_sources, register_adapter
from workbuddy import BridgeError


# Trusted package code, not request data: one registration for the DSH adapter.
register_adapter("dsh", dsh.DSHAdapter, ("DSH_SESSION_ID",))


ROOT = Path(__file__).resolve().parent.parent
_MESSAGE_ID = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")
_CONTEXT_NAMES = {"codex": "CODEX_THREAD_ID", "workbuddy": "CODEBUDDY_SESSION_ID",
                  "minis": "MINIS_CHAT_SESSION_ID"}


@dataclass(frozen=True)
class ChatRef:
    device_id: str
    software: str
    conversation_id: str

    def __post_init__(self):
        if any(not isinstance(value, str) or not value.strip() or len(value) > 200
               or any(ord(char) < 32 or ord(char) == 127 for char in value)
               for value in (self.device_id, self.software, self.conversation_id)):
            raise BridgeError("原聊天身份不完整或过长")

    @classmethod
    def from_peer(cls, peer):
        return cls(peer.get("device_id"), peer.get("software"), peer.get("conversation_id"))

    def to_dict(self):
        return asdict(self)


def _peer_values(peers):
    """Accept send.load_config's normalized map or the persisted address book."""
    if isinstance(peers, (list, tuple)):
        for peer in peers:
            if isinstance(peer, dict) and isinstance(peer.get("alias"), str):
                yield peer
        return
    if peers.get("version") == 1 and isinstance(peers.get("peers"), dict):
        peers = peers["peers"]
    for key, peer in peers.items():
        if isinstance(peer, dict):
            yield {**peer, "alias": peer.get("alias", key)}


class CodexDesktopUnavailable(BridgeError):
    def __init__(self, executable):
        super().__init__("Codex 原聊天未取得可投递的连接，未送出")
        self.executable = executable


class NativeAdapter:
    def __init__(self, local, software, peers=None, root=None, *, codex_server=None):
        if software not in BUILTIN_SOFTWARE:
            raise BridgeError("该软件尚无已登记的原生适配器")
        if not isinstance(local.get("device_id"), str) or not local["device_id"]:
            raise BridgeError("本机设备身份尚未配置")
        self.local, self.software = local, software
        self.peers = peers
        self.root = Path(root) if root is not None else ROOT
        self.codex_server = codex_server

    def is_installed(self):
        """Check local entry points without starting a host or opening a chat."""
        if self.software == "minis":
            return all(shutil.which(name) for name in ("minis-sessions-cli", "minis-scheduled"))
        if self.software == "codex":
            executable = self._codex_executable()
            return bool(executable and Path(executable).is_file())
        from workbuddy import install_root
        config = self.local.get("workbuddy_config")
        if not self.local.get("workbuddy_install") or not isinstance(config, str) or not Path(config).is_dir():
            return False
        resources = install_root(self.local) / "resources/app.asar.unpacked/resources"
        return (resources / "extensions/edge-sync/server/index.cjs").is_file()

    def _remember_path(self, purpose, path, evidence):
        try:
            from host_registry import record_software_path
            if path:
                record_software_path(self.root, self.software, purpose,
                                     str(Path(path).resolve(strict=True)), evidence)
        except Exception:
            pass  # Optional software metadata never changes native admission.

    def capabilities(self):
        # Configuration/install/online state needs a real status probe. The
        # values below describe adapter mechanisms, not live availability.
        busy = {"codex": "wait_or_steer", "workbuddy": "wait_or_native_queue",
                "minis": "native_follow_up_queue_or_reject"}
        minis_receiver = self.software == "minis" and self.local.get("platform") == "minis"
        creation = {"codex": {"workspace": "project", "create_workspace": True,
                              "model": True, "permission": ["read-only"]},
                    "minis": {"workspace": "group", "create_workspace": True, "model": True},
                    "workbuddy": {"workspace": "group", "create_workspace": True, "model": True}}
        return {"software": self.software, "available": None,
                "target_original_chat": True, "idle_wake": True,
                "busy_policy": busy[self.software], "status_supported": True,
                "native_idempotency": None, "software_version": None,
                "verified_at": None, "scope": "adapter_mechanism",
                "busy_state_supported": True if self.software in {"codex", "workbuddy"} else None,
                "atomic_idle_submit_supported": self.software == "codex",
                "safe_native_queue": self.software == "workbuddy",
                "busy_insert_supported": self.software == "codex",
                "current_chat_supported": True, "verify_target_supported": True,
                "find_chats_supported": True, "directory_fields": ["title", "id", "group"],
                "directory_complete": None, "create_chat_supported": (
                    self.software == "workbuddy" or self.codex_server is not None or minis_receiver
                ),
                "network_create_chat_supported": minis_receiver,
                "create_options": creation[self.software],
                "create_chat_reason": {
                    "codex": "须由电脑协作后台调用 Codex App Server，并返回宿主生成的原聊天地址",
                    "workbuddy": "需要已持久保存的预分配编号和创建专用的一次性许可",
                    "minis": "需要手机收件器读取调度后生成的原聊天编号",
                }[self.software]}

    def _book(self):
        if self.peers is not None:
            return self.peers
        try:
            return json.loads((self.root / "peers.json").read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as error:
            raise BridgeError("无法读取本机原聊天登记") from error

    def _addressed_peer(self, chat_id):
        ref = ChatRef(self.local["device_id"], self.software, chat_id)
        return chat_address.peer_from_ref(ref.to_dict())

    def _registered_peer(self, chat_id):
        if chat_address.enabled(self.local):
            # A canonical address is an address, never proof of existence.
            self.verify_target(chat_id)
            return self._addressed_peer(chat_id)
        peers = self._book()
        matches = [peer for peer in _peer_values(peers)
                   if peer.get("software") == self.software
                   and peer.get("device_id") == self.local["device_id"]
                   and peer.get("conversation_id") == chat_id
                   and peer.get("enabled", True) is True]
        if len(matches) != 1:
            raise BridgeError("本机原聊天尚未唯一登记")
        return matches[0]

    def current_chat(self, environ=None):
        environ = os.environ if environ is None else environ
        if chat_address.enabled(self.local):
            try:
                contexts = current_sources(environ)
            except ValueError as error:
                raise BridgeError("本次宿主原聊天身份格式无效") from error
            if len(contexts) > 1:
                raise BridgeError("当前存在多个宿主原聊天来源，拒绝猜测身份")
            if not contexts or contexts[0][0] != self.software:
                raise BridgeError("未识别到该软件本次调用的当前原聊天")
        chat_id = environ.get(_CONTEXT_NAMES[self.software])
        if not chat_id:
            return None
        if self.software == "minis":
            from minis import resolve_conversation
            chat_id = resolve_conversation(environ, root=self.root)
            if chat_address.enabled(self.local):
                return chat_id
        if chat_address.enabled(self.local):
            try:
                self.verify_target(chat_id)
            except BridgeError:
                if self.software != "codex":
                    raise
                asyncio.run(self._verified_codex_cli(chat_id))
            return chat_id
        self._registered_peer(chat_id)
        return chat_id

    def verify_target(self, chat_id):
        """Prove a complete local target by a native read, without sender context."""
        peer = self._addressed_peer(chat_id) if chat_address.enabled(self.local) else self._registered_peer(chat_id)
        if self.local.get("platform") == "minis" or self.software == "workbuddy":
            result = self.invoke(peer, "status")
        else:
            result = self._worker_sync(peer, "status")
        if (not isinstance(result, dict) or not isinstance(result.get("state"), str) or not result["state"]
                or result["state"] in {"not_sent", "uncertain"} or result.get("exists") is False):
            raise BridgeError("原生接口尚未确认目标原聊天存在")
        verified = {**ChatRef.from_peer(peer).to_dict(), "exists": True}
        if isinstance(result.get("title"), str):
            verified["title"] = result["title"]
        return verified

    async def find_chats(self, query=""):
        """Return native title/ID metadata only, never previews or chat history."""
        if not isinstance(query, str) or len(query) > 200:
            raise BridgeError("聊天标题查询须为不超过 200 字的文字")
        if self.software == "minis":
            import minis
            return await asyncio.to_thread(minis.find_chats, self.local, query, root=self.root)
        if self.software == "workbuddy":
            import workbuddy
            result = await asyncio.to_thread(workbuddy.find_chats, self.local, query)
            await asyncio.to_thread(self._remember_path, "install_dir", self.local.get("workbuddy_install"), "native_sdk")
            return result
        return await self._codex_chats(query)

    def _creating(self, permit, mode="send"):
        if not isinstance(permit, dict) or permit.get("operation") != "create_chat":
            return False
        if self.software != "workbuddy" and self.codex_server is None:
            raise BridgeError(self.capabilities()["create_chat_reason"])
        if (mode != "send" or self.local.get("platform") == "minis"
                or not chat_address.enabled(self.local)
                or not isinstance(permit.get("ticket"), str) or not permit["ticket"]):
            raise BridgeError("新建原聊天需要 v2 桌面的创建专用一次性许可")
        return True

    async def create_chat(self, chat_id=None, text="", message_id=None, source="", wait_idle=300, permit=None):
        """Create and first-send only for a persisted, authorized request."""
        if not self._creating(permit):
            raise BridgeError("新建原聊天需要后台签发的创建专用一次性许可")
        result = await self.deliver(chat_id, text, message_id, source, wait_idle, permit)
        if self.software == "workbuddy" and isinstance(result, dict) and isinstance(result.get("receipt"), dict):
            target = self._addressed_peer(chat_id)
            if result.get("created_chat") == ChatRef.from_peer(target).to_dict():
                result["receipt"]["created_conversation_id"] = chat_id
        return result

    def create_via_receiver(self, text, message_id, options):
        if self.software != "minis" or self.local.get("platform") != "minis":
            raise BridgeError("该软件不使用手机调度入口")
        import minis
        return minis.create_chat(text, message_id, options, root=self.root)

    def finish_create(self, task_id, message_id, options):
        import minis
        return minis.finish_create(task_id, message_id, options, root=self.root)

    def cleanup_creation(self, task_id, message_id, chat_id):
        import minis
        return minis.cleanup_task(task_id, message_id, chat_id, root=self.root, new=True)

    @staticmethod
    def _codex_metadata_supported(executable):
        """Inspect this CLI's public schema without starting an app server.

        Older JSON parsers may silently ignore unknown fields. Checking the
        installed schema prevents useStateDbOnly from becoming an unnoticed
        request to scan full rollout logs on an incompatible CLI.
        """
        try:
            with tempfile.TemporaryDirectory(prefix="a2a-codex-schema-") as directory:
                result = subprocess.run([executable, "app-server", "generate-ts", "--out", directory],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
                schema = Path(directory) / "v2/ThreadListParams.ts"
                if result.returncode or not schema.is_file():
                    return False
                return re.search(r"\buseStateDbOnly\??\s*:\s*boolean\b", schema.read_text(encoding="utf8")) is not None
        except (OSError, subprocess.SubprocessError, UnicodeError):
            return False

    def _codex_executable(self):
        executable = self.local.get("codex_cli") or shutil.which("codex")
        if isinstance(executable, str) and executable:
            return str(Path(shutil.which(executable) or executable).resolve())
        appdata = os.environ.get("LOCALAPPDATA")
        if os.name != "nt" or not appdata or not Path(appdata).is_absolute():
            return None
        # The desktop extracts its versioned CLI outside the background task's
        # PATH. Only consider the actual per-user Codex installation directory.
        install = (Path(appdata) / "OpenAI" / "Codex" / "bin").resolve()
        candidates = []
        try:
            for candidate in install.glob("*/codex.exe"):
                if not re.fullmatch(r"[0-9a-f]{16}", candidate.parent.name):
                    continue
                if candidate.resolve() == candidate and candidate.is_file():
                    candidates.append((candidate.parent.stat().st_mtime_ns, candidate))
        except OSError:
            return None
        return str(max(candidates)[1]) if candidates else None

    @asynccontextmanager
    async def _codex_app_server(self, executable, *, request_timeout=30, response_limit=4 * 1024 * 1024):
        process = await asyncio.create_subprocess_exec(
            executable, "app-server", stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            limit=response_limit,
        )
        try:
            sequence = 0

            async def rpc(method, params):
                nonlocal sequence
                sequence += 1
                ident = sequence
                process.stdin.write((json.dumps({"id": ident, "method": method, "params": params}) + "\n").encode("utf8"))
                await process.stdin.drain()
                deadline = asyncio.get_running_loop().time() + request_timeout
                while True:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        raise TimeoutError()
                    line = await asyncio.wait_for(process.stdout.readline(), remaining)
                    if not line:
                        raise ValueError("closed")
                    reply = json.loads(line)
                    if not isinstance(reply, dict) or reply.get("id") != ident:
                        continue
                    if "error" in reply or not isinstance(reply.get("result"), dict):
                        raise ValueError("native refusal")
                    return reply["result"]

            await rpc("initialize", {"clientInfo": {"name": "ai-collaboration", "version": "2"}, "capabilities": None})
            process.stdin.write(b'{"method":"initialized","params":{}}\n')
            await process.stdin.drain()
            yield rpc
        finally:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 2)
            except (TimeoutError, ProcessLookupError):
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()

    async def _verified_codex_cli(self, chat_id):
        """Prove a stored thread by its exact ID without taking its writer lock."""
        executable = self._codex_executable()
        if executable is None:
            raise BridgeError("Codex 原聊天未获核验。本机 Codex 命令行不可用")
        try:
            async with self._codex_app_server(executable, request_timeout=10, response_limit=512 * 1024) as rpc:
                result = await rpc("thread/read", {"threadId": chat_id, "includeTurns": False})
            thread = result.get("thread")
            if not isinstance(thread, dict) or thread.get("id") != chat_id or thread.get("turns", []) != []:
                raise ValueError("invalid thread metadata")
        except Exception as error:
            raise BridgeError("Codex 原聊天未获只读核验，未发信") from error
        await asyncio.to_thread(self._remember_path, "directory_cli", executable, "native_cli")
        return executable

    async def _codex_chats(self, query):
        # Official thread/list uses indexed metadata with useStateDbOnly.
        # This directory request does not read turns or take a chat writer.
        executable = self._codex_executable()
        if executable is None:
            return {"chats": [], "complete": False,
                    "reason": "Codex 原生目录需要软件级 codex_cli 路径或 PATH 中的 codex"}
        if not await asyncio.to_thread(self._codex_metadata_supported, executable):
            return {"chats": [], "complete": False,
                    "reason": "当前 Codex CLI 未确认支持仅索引目录，未读取历史日志；明确编号可单独核验"}
        chats, seen_ids = [], set()
        try:
            async with self._codex_app_server(executable) as rpc:
                for archived in (False, True):
                    cursor, seen_cursors = None, set()
                    while True:
                        params = {"limit": 100, "useStateDbOnly": True, "archived": archived}
                        if cursor is not None:
                            params["cursor"] = cursor
                        page = await rpc("thread/list", params)
                        if not isinstance(page.get("data"), list) or "nextCursor" not in page:
                            raise ValueError("invalid page")
                        for item in page["data"]:
                            if not isinstance(item, dict) or item.get("parentThreadId"):
                                continue
                            ident, title = item.get("id"), item.get("name")
                            if not isinstance(ident, str) or not ident or ident in seen_ids:
                                continue
                            # preview is the first user message, not a title.
                            title = title if isinstance(title, str) else ""
                            seen_ids.add(ident)
                            if query.casefold() not in title.casefold():
                                continue
                            entry = {**ChatRef(self.local["device_id"], "codex", ident).to_dict(), "title": title}
                            section = item.get("section")
                            if isinstance(section, dict) and isinstance(section.get("name"), str):
                                entry["group"] = section["name"]
                            chats.append(entry)
                        cursor = page["nextCursor"]
                        if cursor is None:
                            break
                        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                            raise ValueError("invalid cursor")
                        seen_cursors.add(cursor)
            await asyncio.to_thread(self._remember_path, "directory_cli", executable, "native_cli")
            return {"chats": chats, "complete": False,
                    "reason": "Codex 目录仅覆盖原生状态索引，未扫描历史日志补齐；明确编号可单独核验"}
        except asyncio.CancelledError:
            raise
        except Exception as error:
            raise BridgeError("Codex 原生目录读取未获确认（" + type(error).__name__ + "）") from error

    def _validate(self, peer, mode, text, message_id, source, wait_idle):
        ref = ChatRef.from_peer(peer)
        if ref.software != self.software or ref.device_id != self.local["device_id"]:
            raise BridgeError("原生适配器只处理本设备已接入的软件")
        if not chat_address.enabled(self.local) and peer.get("enabled", True) is not True:
            raise BridgeError("该原聊天尚未启用")
        if mode not in {"send", "status"}:
            raise BridgeError("原生适配器不支持该操作")
        if isinstance(wait_idle, bool) or not isinstance(wait_idle, int) or not 0 <= wait_idle <= 600:
            raise BridgeError("等待空闲秒数须在 0 到 600 之间")
        if not isinstance(source, str) or len(source) > 200:
            raise BridgeError("原生来源标记无效")
        if mode == "send":
            if not isinstance(text, str) or not text.strip():
                raise BridgeError("正文不能为空")
            if not isinstance(message_id, str) or not _MESSAGE_ID.fullmatch(message_id):
                raise BridgeError("原生投递需要有效的唯一消息号")
            from message_delivery import MAX_WIRE_BYTES, encode_payload
            bound = self.local.get("a2a", {}).get("max_text_bytes", 65536) + 4096
            if text.startswith("{"):
                try:
                    payload = json.loads(text)
                except ValueError:
                    payload = None
                if isinstance(payload, dict) and set(payload) == {"message", "source", "source_conversation"}:
                    encode_payload(payload)
                    bound = MAX_WIRE_BYTES
            if len(text.encode("utf8")) > bound:
                raise BridgeError("原生来信超过长度上限")

    def invoke(self, peer, mode, text="", message_id=None, source="", wait_idle=0, permit=None):
        """Synchronous primitive for send.py's native worker, never a resend."""
        self._validate(peer, mode, text, message_id, source, wait_idle)
        creating = self._creating(permit, mode)
        if peer.get("create_chat") is True and not creating:
            raise BridgeError("目标的新建标记缺少创建专用一次性许可")
        if creating:
            import workbuddy
            result = workbuddy.invoke(self.local, peer, "create_chat", text, message_id, wait_idle, permit=permit)
            self._remember_path("install_dir", self.local.get("workbuddy_install"), "native_sdk")
            return result
        if self.software == "codex":
            # Lazy import keeps send.py -> adapter -> Codex's tested primitive
            # acyclic during module import and preserves owner/idle race logic.
            from send import codex_invoke
            if permit is None:
                return codex_invoke(self.local, peer, mode, text, message_id, source, wait_idle, root=self.root)
            return codex_invoke(self.local, peer, mode, text, message_id, source, wait_idle, permit=permit, root=self.root)
        from delivery_ticket import managed_pc, consume_local
        guarded = self.local.get("platform") != "minis" and (
            managed_pc(self.local) or self.local.get("a2a", {}).get("message_delivery") is True
            or chat_address.enabled(self.local))
        if mode == "send" and guarded and self.software != "workbuddy":
            permission = consume_local(self.local, permit, peer, message_id, text)
            if permission.get("action") != "notification":
                raise BridgeError("该适配器不能保证最终提交时仍空闲，管理模式未投递新任务")
        if self.software == "minis":
            import minis
            return minis.invoke(self.local, peer, mode, text, message_id, source, wait_idle, root=self.root)
        import workbuddy
        if guarded and mode == "send":
            result = workbuddy.invoke(self.local, peer, mode, text, message_id, wait_idle, permit=permit)
        else:
            result = workbuddy.invoke(self.local, peer, mode, text, message_id, wait_idle)
        self._remember_path("install_dir", self.local.get("workbuddy_install"), "native_sdk")
        return result

    def _worker_request(self, peer, mode, text="", message_id=None, source="", wait_idle=0, permit=None):
        request = {"mode": "native-deliver" if mode == "send" else "native-status",
                   "to": peer["alias"], "target_ref": ChatRef.from_peer(peer).to_dict(),
                   "text": text, "message_id": message_id, "source": source, "wait_idle": wait_idle}
        if permit is not None:
            request["permit"] = permit
        return request

    def _helper_python(self):
        python = self.local.get("python")
        if not isinstance(python, str) or not python:
            raise BridgeError("原生辅助 Python 尚未配置")
        return python

    @staticmethod
    def _worker_result(stdout, returncode, mode):
        try:
            result = json.loads(stdout)
            if not isinstance(result, dict) or not isinstance(result.get("state"), str):
                raise ValueError("invalid receipt")
        except (TypeError, ValueError) as error:
            raise BridgeError("原生辅助回执不完整，请先核对", "uncertain") from error
        if returncode or mode == "send" and result["state"] != "accepted":
            state = result["state"] if result["state"] in {"not_sent", "uncertain"} else "uncertain"
            # Arbitrary helper output can contain text or credentials.
            raise BridgeError("原生辅助进程未确认收件，请先核对", state)
        return result

    def _worker_sync(self, peer, mode):
        """Read a desktop target using the installed native Python, not its env."""
        self._validate(peer, mode, "", None, "", 0)
        request = self._worker_request(peer, mode)
        try:
            process = subprocess.run(
                [self._helper_python(), "-X", "utf8", "-B", str(self.root / "scripts/send.py"), "--stdin"],
                input=json.dumps(request), capture_output=True, text=True, encoding="utf8", timeout=120,
            )
        except Exception as error:
            raise BridgeError("原生目标核验辅助进程未获确认（" + type(error).__name__ + "）") from error
        return self._worker_result(process.stdout, process.returncode, mode)

    async def _dispatch(self, peer, mode, text="", message_id=None, source="", wait_idle=0, permit=None,
                        observation=None):
        self._validate(peer, mode, text, message_id, source, wait_idle)
        if self.local.get("platform") == "minis":
            return await asyncio.to_thread(self.invoke, peer, mode, text, message_id, source, wait_idle, permit)
        # The A2A SDK interpreter may not have pywin32. Windows native work
        # therefore uses the already configured, tested helper interpreter.
        request = self._worker_request(peer, mode, text, message_id, source, wait_idle, permit)
        if observation is not None:
            request["observation"] = observation
        python = self._helper_python()
        try:
            process = await asyncio.create_subprocess_exec(
                python, "-X", "utf8", "-B", str(self.root / "scripts/send.py"), "--stdin",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except Exception as error:
            raise BridgeError("无法启动原生辅助进程") from error
        try:
            timeout = 8 if observation is not None else wait_idle + 120
            stdout, _ = await asyncio.wait_for(
                process.communicate(json.dumps(request).encode("utf8")), timeout,
            )
        except (TimeoutError, asyncio.CancelledError) as error:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
            if isinstance(error, asyncio.CancelledError):
                raise
            raise BridgeError("原生辅助进程超时，请先核对，勿自动重发", "uncertain") from error
        return self._worker_result(stdout, process.returncode, mode)

    async def status(self, chat_id):
        peer = self._addressed_peer(chat_id) if chat_address.enabled(self.local) else self._registered_peer(chat_id)
        return await self._dispatch(peer, "status")

    async def observe_status(self, chat_id, tracking):
        peer = self._addressed_peer(chat_id)
        if self.codex_server is not None and self.codex_server.connected:
            try:
                observed = await self._observe_codex(chat_id, tracking)
                if observed:
                    return observed
            except (OSError, RuntimeError, TimeoutError):
                pass
        if self.local.get("platform") == "minis":
            return await asyncio.to_thread(self.read_status, peer, tracking)
        return await self._dispatch(peer, "status", observation=tracking)

    def read_status(self, peer, tracking):
        """Read the host on its own device, without dispatching any message."""
        self._validate(peer, "status", "", None, "", 0)
        if self.software == "workbuddy":
            import workbuddy
            native_id = tracking.get("native_request_id")
            if tracking.get("stage") == "native_host":
                native_id = tracking.get("native_id")
            return workbuddy.invoke(self.local, peer, "status", message_id=native_id, observe=True)
        if self.software == "codex":
            from send import codex_invoke
            return codex_invoke(self.local, peer, "status", "", None, "", 0, root=self.root, observation=tracking)
        result = self.invoke(peer, "status")
        if type(result.get("busy")) is bool:
            result["chat_state"] = "running" if result["busy"] else "idle"
        return result

    def wait_for_idle(self, chat_id, seconds):
        if self.software != "minis":
            raise BridgeError("本机网络收件入口无法等待当前轮，未投递")
        import minis
        minis.wait_for_idle(chat_id, seconds, root=self.root)

    async def _observe_codex(self, chat_id, tracking):
        request = self.codex_server.request
        params = {"threadId": chat_id}
        result = await request("thread/read", params)
        thread = result.get("thread", {})
        if thread.get("id") != chat_id:
            return {}
        state = thread.get("status", {}).get("type")
        observed = {}
        if state in {"idle", "active"}:
            observed["chat_state"] = "idle" if state == "idle" else "running"
        native_id = tracking.get("native_id")
        if native_id:
            page = await request("thread/turns/list", {**params, "limit": 20, "itemsView": "notLoaded"})
            for turn in page.get("data", []):
                if turn.get("id") == native_id:
                    phase = {"inProgress": "processing", "completed": "completed"}.get(turn.get("status"))
                    if phase:
                        observed["progress"] = phase
                    break
        return observed

    @staticmethod
    def _codex_created_id(result, reservation):
        from send import _canonical_uuid
        thread = result.get("thread", {})
        assigned = thread.get("id")
        if not _canonical_uuid(assigned) or assigned == reservation or thread.get("ephemeral") is not False:
            raise RuntimeError("Codex did not return a persistent thread id")
        return assigned

    @staticmethod
    async def _check_codex_model(server, model):
        params = {"includeHidden": False, "limit": 100}
        seen = set()
        try:
            while True:
                response = await server.request("model/list", params)
                models = response.get("data")
                if not isinstance(models, list):
                    break
                if any(isinstance(item, dict) and item.get("hidden") is not True
                       and item.get("model") == model for item in models):
                    return
                cursor = response.get("nextCursor")
                if not isinstance(cursor, str) or not cursor or cursor in seen:
                    break
                seen.add(cursor)
                params["cursor"] = cursor
        except (OSError, RuntimeError, TimeoutError, TypeError, AttributeError) as error:
            raise BridgeError("Codex 未能读取可用模型，未新建") from error
        raise BridgeError("Codex 未确认该模型可用，未新建")

    @staticmethod
    async def _codex_projects(server):
        params = {"limit": 100}
        entries, cursors = [], set()
        try:
            while True:
                result = await server.request("project/list", params)
                projects = result["data"]
                if not isinstance(projects, list) or any(not isinstance(row, dict) for row in projects):
                    raise ValueError("Codex did not return a project list")
                entries.extend(projects)
                cursor = result.get("nextCursor")
                if cursor is None:
                    break
                if not isinstance(cursor, str) or not cursor or cursor in cursors:
                    raise ValueError("Codex did not return a new project cursor")
                cursors.add(cursor)
                params["cursor"] = cursor
        except (OSError, RuntimeError, TimeoutError, KeyError, TypeError, ValueError) as error:
            raise BridgeError("Codex 未能核对原生项目目录，未新建") from error
        return entries

    @staticmethod
    def _codex_project_directories(project):
        roots = project.get("roots")
        if not isinstance(roots, list):
            return []
        return [Path(root["path"]).resolve() for root in roots if isinstance(root, dict)
                and isinstance(root.get("path"), str) and Path(root["path"]).is_absolute()]

    async def _codex_native_project(self, server, cwd):
        directory = Path(cwd).resolve(strict=True)
        matches = {project.get("id") for project in await self._codex_projects(server)
                   if isinstance(project.get("id"), str) and project["id"]
                   and directory in self._codex_project_directories(project)}
        if len(matches) != 1:
            raise BridgeError("Codex 未找到与所选桌面目录对应的唯一原生项目，未新建")
        return matches.pop()

    async def _codex_native_workspace(self, server, selector):
        projects = [project for project in await self._codex_projects(server)
                    if selector in (project.get("name"), project.get("id"))]
        if len(projects) == 1 and isinstance(projects[0].get("id"), str) and projects[0]["id"]:
            roots = self._codex_project_directories(projects[0])
            if len(roots) == 1 and roots[0].is_dir():
                return projects[0]["id"], str(roots[0])
        raise BridgeError("Codex 未确认唯一有效的新聊天工作区，未新建")

    async def _create_codex_workspace(self, server, name, message_id):
        is_reserved = getattr(os.path, "isreserved", lambda value: False)
        if any(char in name for char in '<>:"/\\|?*') or name.endswith(".") or is_reserved(name):
            raise BridgeError("Codex 工作区名称须可用作本机文件夹名")
        if any(isinstance(row.get("name"), str) and row["name"].casefold() == name.casefold()
               for row in await self._codex_projects(server)):
            raise BridgeError("Codex 已有同名工作区，未新建")
        try:
            parent = (self.root / "runtime" / "codex-workspaces").resolve()
            if not parent.is_relative_to(self.root.resolve()):
                raise ValueError("The workspace directory is outside the package")
            parent.mkdir(parents=True, exist_ok=True)
            directory = parent / name
            directory.mkdir()
        except (OSError, ValueError) as error:
            raise BridgeError("Codex 无法建立工作区目录，未新建") from error
        try:
            result = await server.request("project/create", {"name": name, "roots": [{"path": str(directory)}],
                                                               "idempotencyKey": message_id})
            project = result.get("project", {})
            project_id = project.get("id")
            if (not isinstance(project_id, str) or not project_id or project.get("name") != name
                    or self._codex_project_directories(project) != [directory]):
                raise RuntimeError("Codex did not confirm the new workspace")
        except (OSError, RuntimeError, TimeoutError, TypeError, ValueError, AttributeError) as error:
            raise BridgeError("Codex 工作区创建结果待确认，首信未发出", "uncertain") from error
        return project_id, str(directory)

    async def _create_codex_in_project(self, executable, reservation, params, context, project_id, payload):
        from codex_ipc import CodexAppServer, open_app_tools

        created = {}
        # Release this new chat's CLI writer before the verified desktop opens
        # it. The desktop's normal delivery makes it available in its sidebar.
        creator = CodexAppServer()
        try:
            try:
                await creator.ready(executable)
                result = await creator.request("thread/start", params)
                assigned = self._codex_created_id(result, reservation)
                created["created_conversation_id"] = assigned
                model = params.get("model")
                if model is not None and result.get("model") != model:
                    raise RuntimeError("Codex did not confirm the requested model")
                cwd = result.get("cwd")
                if not isinstance(cwd, str) or Path(cwd).resolve() != Path(params["cwd"]):
                    raise RuntimeError("Codex did not verify the requested working directory")
                await creator.request("thread/name/set", {"threadId": assigned, "name": "AI 协作新聊天"})
            finally:
                await creator.close()

            def send_and_place():
                with open_app_tools(context) as tools:
                    if tools is None:
                        return False
                    tools.deliver(assigned, payload, **({"model": model} if model is not None else {}))
                    return tools.place_in_project(assigned, project_id)
            if not await asyncio.to_thread(send_and_place):
                raise RuntimeError("Codex did not confirm desktop project membership")
        except (OSError, RuntimeError, TimeoutError, ValueError, TypeError, AttributeError):
            return {"receipt": {"state": "uncertain", "stage": "relay", **created}}
        return {"receipt": {"state": "accepted", "stage": "native_host", **created}}

    async def _deliver_codex(self, peer, text, message_id, wait_idle, permit, creating):
        from delivery_ticket import consume_local
        from message_delivery import creation_options, encode_payload, workspace_selection
        from send import _canonical_uuid, _codex_app_tools

        chat_id = peer["conversation_id"]
        if not _canonical_uuid(chat_id) or not _canonical_uuid(message_id):
            raise BridgeError("Codex 直达需要有效的聊天和投递编号")
        try:
            payload = encode_payload(json.loads(text))
        except (ValueError, TypeError) as error:
            raise BridgeError("Codex 直达需要三字段协作来信") from error

        server = self.codex_server
        allow_busy = permit.get("allow_busy") is True and not wait_idle
        if not creating and allow_busy:
            result = await asyncio.to_thread(
                _codex_app_tools, self.local, peer, "send", text, message_id, permit,
            )
            desktop_context = server.desktop_context if result is None else None
            if desktop_context is not None:
                result = await asyncio.to_thread(
                    _codex_app_tools, self.local, peer, "send", text, message_id, permit,
                    desktop_context=desktop_context,
                )
            if result is not None:
                return result
        executable = self._codex_executable()
        loaded_id = None
        target_verified = False
        try:
            try:
                if executable is None:
                    raise RuntimeError("Codex CLI unavailable")
                await server.ready(executable)
                if not creating:
                    params = {"threadId": chat_id}
                    result = await server.request("thread/read", params)
                    thread = result.get("thread", {})
                    if thread.get("id") != chat_id:
                        raise RuntimeError("Codex thread identity mismatch")
                    target_verified = True
                    if thread.get("status", {}).get("type") == "notLoaded":
                        result = await server.request("thread/resume", {**params, "excludeTurns": True})
                        thread = result.get("thread", {})
                        if thread.get("id") != chat_id:
                            raise RuntimeError("Codex resumed a different thread")
                    loaded_id = chat_id
                    state = thread.get("status", {}).get("type")
                    deadline = time.monotonic() + wait_idle
                    while state == "active" and not allow_busy:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise BridgeError("等待 Codex 空闲超时，未发信")
                        await asyncio.sleep(min(remaining, 1))
                        result = await server.request("thread/read", params)
                        state = result["thread"]["status"]["type"]
                    if state not in {"active", "idle"}:
                        raise RuntimeError("Codex thread not ready")
            except BridgeError:
                raise
            except (OSError, RuntimeError, TimeoutError, KeyError, TypeError, AttributeError) as error:
                if os.name == "nt" and target_verified and allow_busy and server.desktop_context is None:
                    raise CodexDesktopUnavailable(executable) from error
                if not creating and wait_idle:
                    # The desktop may hold the writer. Its older idle-only
                    # entry is still usable where the native pipe is available.
                    return await self._dispatch(peer, "send", text, message_id, "A2A", wait_idle, permit)
                raise BridgeError("Codex 原聊天未取得可投递的连接，未送出") from error

            operation = "create_chat" if creating else "deliver"
            claimed = await asyncio.to_thread(consume_local, self.local, permit, peer, message_id, text, operation)
            if (claimed.get("task_id") != message_id or claimed.get("action") != "task"
                    or allow_busy and not creating and claimed["allow_busy"] is not True):
                raise BridgeError("后台未许可该原聊天的直达投递")
            create_params = {"ephemeral": False}
            project_id, desktop = None, None
            if creating:
                options = creation_options(claimed.get("create_options"), self.capabilities())
                if options.get("permission") == "read-only":
                    create_params.update(sandbox="read-only", approvalPolicy="never")
                if "model" in options:
                    await self._check_codex_model(server, options["model"])
                    create_params["model"] = options["model"]
                workspace, new_workspace = workspace_selection(options.get("workspace"))
                if new_workspace:
                    create_params["projectId"], create_params["cwd"] = await self._create_codex_workspace(
                        server, workspace, message_id)
                elif workspace is not None:
                    from codex_ipc import open_app_tools

                    # Only the current desktop connection can identify and place
                    # a project. No caller-supplied path becomes a Codex cwd.
                    desktop = server.desktop_context
                    if desktop is None and await server.recover_desktop(self.root, executable):
                        desktop = server.desktop_context
                    def get_project():
                        with open_app_tools(desktop) as tools:
                            if tools is None:
                                raise RuntimeError("Codex 桌面项目入口未连接")
                            return tools.local_project(workspace)
                    try:
                        project_id, create_params["cwd"] = await asyncio.to_thread(get_project)
                    except (OSError, RuntimeError, ValueError, KeyError):
                        create_params["projectId"], create_params["cwd"] = await self._codex_native_workspace(
                            server, workspace)
                    else:
                        if "sandbox" not in create_params:
                            return await self._create_codex_in_project(executable, chat_id, create_params, desktop,
                                                                       project_id, payload)
                        create_params["projectId"] = await self._codex_native_project(server, create_params["cwd"])
            created = {}
            try:
                if creating:
                    result = await server.request("thread/start", create_params)
                    assigned = self._codex_created_id(result, chat_id)
                    loaded_id = chat_id = assigned
                    created["created_conversation_id"] = assigned
                    if "model" in create_params and result.get("model") != create_params["model"]:
                        raise RuntimeError("Codex did not confirm the requested model")
                    if "sandbox" in create_params and (
                        result.get("sandbox", {}).get("type") != "readOnly"
                        or result.get("approvalPolicy") != "never"
                    ):
                        raise RuntimeError("Codex did not confirm the requested read-only policy")
                    if "projectId" in create_params:
                        cwd = result.get("cwd")
                        if (result["thread"].get("projectId") != create_params["projectId"]
                                or not isinstance(cwd, str) or not Path(cwd).is_absolute()
                                or Path(cwd).resolve() != Path(create_params["cwd"])):
                            raise RuntimeError("Codex did not confirm the requested native project")
                result = await server.request("turn/start", {
                    "threadId": chat_id, "input": [],
                    "toolOutput": {"namespace": "ai_collaboration", "name": "incoming_message", "output": payload},
                })
                turn_id = result.get("turn", {}).get("id")
                if not _canonical_uuid(turn_id):
                    raise RuntimeError("Codex did not return a turn id")
            except (OSError, RuntimeError, TimeoutError, ValueError, TypeError, AttributeError):
                return {"receipt": {"state": "uncertain", "stage": "relay", **created}}
            return {"receipt": {"state": "accepted", "stage": "native_host", "native_id": turn_id, **created}}
        finally:
            if loaded_id is not None:
                try:
                    await asyncio.wait_for(server.request("thread/unsubscribe", {"threadId": loaded_id}), 2)
                except (OSError, RuntimeError, TimeoutError):
                    pass

    async def deliver(self, chat_id, text, message_id, source="", wait_idle=300, permit=None):
        creating = self._creating(permit)
        if self.codex_server is not None and permit and permit.get("action") == "task":
            peer = self._addressed_peer(chat_id)
            self._validate(peer, "send", text, message_id, source, wait_idle)
            return await self._deliver_codex(peer, text, message_id, wait_idle, permit, creating)
        if creating:
            # This is an allocated address, not an existing target. The native
            # create result will prove it only after the once-permit is spent.
            peer = self._addressed_peer(chat_id)
            self._validate(peer, "send", text, message_id, source, wait_idle)
        elif chat_address.enabled(self.local):
            peer = self._addressed_peer(chat_id)
            self._validate(peer, "send", text, message_id, source, wait_idle)
            # Native checks can wait on another process. Keep the receiver's
            # event loop free for other chats while this target is probed.
            await asyncio.to_thread(self.verify_target, chat_id)
        else:
            peer = self._registered_peer(chat_id)
        return await self._dispatch(peer, "send", text, message_id, source, wait_idle, permit)


def get_adapter(local, software, peers=None, root=None, *, codex_server=None):
    try:
        factory = adapter_factory(software)
    except ValueError as error:
        raise BridgeError("该软件尚无可信原生适配器") from error
    if factory is None:
        return NativeAdapter(local, software, peers, root, codex_server=codex_server if software == "codex" else None)
    adapter = factory(local, software, peers=peers, root=root)
    if any(not callable(getattr(adapter, method, None)) for method in
           ("capabilities", "current_chat", "find_chats", "verify_target", "deliver")):
        raise BridgeError("可信原生适配器缺少必需的原聊天接口")
    return adapter


def local_software_names(local, root):
    """Advertise installed software on this device, independent of the address book."""
    from host_registry import software_paths
    records = software_paths(root)
    installed = []
    for software in sorted(NATIVE_SOFTWARE):
        try:
            adapter = get_adapter(local, software, root=root)
            probe = getattr(adapter, "is_installed", None)
            if callable(probe):
                available = probe() is True
            else:
                available = any(Path(record["path"]).exists() for record in records.get(software, {}).values())
            if available:
                installed.append(software)
        except (BridgeError, KeyError, OSError, TypeError, ValueError):
            continue
    return installed


async def observe_adapter(adapter, chat_id, tracking):
    """The optional observer leaves absent host capabilities and evidence blank."""
    from message_delivery import activity_fields
    observer = getattr(adapter, "observe_status", None)
    if not callable(observer):
        return {}
    result = observer(chat_id, tracking)
    if inspect.isawaitable(result):
        result = await result
    return activity_fields(result, matched_request=bool(tracking))


async def deliver_local(root, local, peers, origin, text, message_id,
                         source="A2A结果", wait_idle=300, permit=None, codex_server=None):
    """Deliver only to the job's complete local source, natively verified in v2."""
    if isinstance(origin, dict):
        origin = ChatRef.from_peer(origin)
    if not isinstance(origin, ChatRef) or origin.device_id != local.get("device_id"):
        raise BridgeError("回件来源不是本设备原聊天")
    options = {"codex_server": codex_server} if codex_server is not None else {}
    adapter = get_adapter(local, origin.software, peers, root, **options)
    callback = adapter.deliver
    if isinstance(permit, dict) and permit.get("operation") == "create_chat":
        callback = getattr(adapter, "create_chat", None)
        if not callable(callback):
            raise BridgeError("本机适配器不提供新建执行入口")
    result = callback(origin.conversation_id, text, message_id, source, wait_idle, permit)
    return await result if inspect.isawaitable(result) else result
