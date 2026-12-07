#!/usr/bin/env python
"""Deliver external WorkBuddy messages through the owning Codex desktop client.

Read-only by default. Busy chats use steer without a new turn placeholder.
Idle chats use turn/start with native untrusted-input items.
Concurrent starts are not atomic: an ambiguous response fails without retry.
Private desktop IPC is version dependent: unsupported states fail closed.
"""
import argparse
import asyncio
from contextlib import contextmanager
import copy
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
from queue import Empty, Queue
import re
import struct
import subprocess
import sys
from threading import Thread
import time
import uuid

try:
    import win32con
    import win32file
    import win32pipe
    import pywintypes
except ImportError:
    win32con = win32file = win32pipe = pywintypes = None

PIPE = r"\\.\pipe\codex-ipc"
DESKTOP_ATTACH_PATH = "/collaboration/codex/attach"
DESKTOP_PIPE = re.compile(r"\\\\\.\\pipe\\codex-app-tools[-_.][A-Za-z0-9_.-]{1,160}", re.IGNORECASE)
MAX_FRAME = 64 * 1024 * 1024
# Both verified desktop streams retain the revisioned snapshot/patch envelope
# and canonical turn history used below. Do not guess compatibility for a new
# version: owner/host validation and the fail-closed version check stay in place.
STATE_STREAM_VERSIONS = frozenset({11, 13})


class NotSentError(RuntimeError):
    """A preflight failure before any start/steer request was written."""

    def __init__(self, message, *, retryable=False):
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class CodexDesktopContext:
    caller: str
    pipe: str = field(repr=False)

    @classmethod
    def parse(cls, payload):
        if not isinstance(payload, dict) or set(payload) != {"caller", "pipe"}:
            raise ValueError("Invalid Codex desktop connection")
        caller, pipe = payload["caller"], payload["pipe"]
        if (not isinstance(caller, str) or str(uuid.UUID(caller)) != caller
                or not isinstance(pipe, str) or not DESKTOP_PIPE.fullmatch(pipe)):
            raise ValueError("Invalid Codex desktop connection")
        return cls(caller, pipe)

    @classmethod
    def current(cls, environ):
        if os.name != "nt" or "CODEX_APP_TOOLS_TOKEN" in environ:
            return None
        try:
            return cls.parse({"caller": environ.get("CODEX_THREAD_ID"),
                              "pipe": environ.get("CODEX_APP_TOOLS_PIPE_PATH")})
        except ValueError:
            return None


def _desktop_pipe_missing(pipe):
    if os.name != "nt" or not DESKTOP_PIPE.fullmatch(pipe):
        return False
    wait_for_pipe = ctypes.WinDLL("kernel32", use_last_error=True).WaitNamedPipeW
    wait_for_pipe.argtypes = (wintypes.LPCWSTR, wintypes.DWORD)
    wait_for_pipe.restype = wintypes.BOOL
    # ERROR_FILE_NOT_FOUND proves the endpoint is gone. A busy pipe can still be valid.
    return not wait_for_pipe(pipe, 1) and ctypes.get_last_error() == 2


class CodexAppServer:
    """One local stdio client, owned by the collaboration background process."""

    def __init__(self):
        self.process = self.reader = None
        self.pending = {}
        self.sequence = 0
        self.launch = asyncio.Lock()
        self.recovery_lock = asyncio.Lock()
        self.recovery_after = 0
        self._desktop_context = None

    @property
    def desktop_context(self):
        if self._desktop_context is not None and _desktop_pipe_missing(self._desktop_context.pipe):
            self._desktop_context = None
        return self._desktop_context

    async def attach_desktop(self, context):
        if context == self.desktop_context:
            return True
        if not await asyncio.to_thread(verify_desktop_connection, context):
            return False
        self._desktop_context = context
        return True

    async def recover_desktop(self, root, executable):
        if os.name != "nt":
            return False
        async with self.recovery_lock:
            if self.desktop_context is not None:
                return True
            if time.monotonic() < self.recovery_after:
                return False
            from codex_recovery import recover

            log = logging.getLogger("ai_collaboration")
            log.info("Codex desktop registration started", extra={"event": "codex_registration_started"})
            try:
                context = await asyncio.wait_for(recover(root, executable), 48)
            except (OSError, RuntimeError, ValueError, TimeoutError, subprocess.SubprocessError):
                context = None
            finally:
                self.recovery_after = time.monotonic() + 30
            if self.desktop_context is None:
                self._desktop_context = context
            ready = self.desktop_context is not None
            event = "codex_registration_ready" if ready else "codex_registration_unavailable"
            log.info("Codex desktop registration finished", extra={"event": event})
            return ready

    async def ready(self, executable):
        async with self.launch:
            if self.connected:
                return
            await self.close()
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith("CODEX_APP_TOOLS_")
                   and key not in {"CODEX_THREAD_ID", "CODEX_SESSION_ID",
                                   "CODEBUDDY_SESSION_ID", "MINIS_CHAT_SESSION_ID"}}
            options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
            self.process = await asyncio.create_subprocess_exec(
                executable, "app-server", "--listen", "stdio://",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=16 * 1024 * 1024, env=env, **options,
            )
            self.reader = asyncio.create_task(self._read(self.process))
            try:
                await self.request("initialize", {
                    "clientInfo": {"name": "ai-collaboration", "version": "2"},
                    # The native project catalog requires this protocol opt-in.
                    "capabilities": {"experimentalApi": True},
                })
                await self._write({"method": "initialized", "params": {}})
            except BaseException:
                await self.close()
                raise

    @property
    def connected(self):
        return self.reader is not None and not self.reader.done() and self.process.returncode is None

    async def _write(self, packet):
        self.process.stdin.write((json.dumps(packet, ensure_ascii=False) + "\n").encode("utf8"))
        await self.process.stdin.drain()

    async def _read(self, process):
        try:
            while line := await process.stdout.readline():
                packet = json.loads(line)
                if not isinstance(packet, dict) or "id" not in packet:
                    continue
                ident = packet["id"]
                if "method" in packet:
                    # A background client never approves permissions or
                    # answers questions on the user's behalf.
                    await self._write({"id": ident, "error": {
                        "code": -32601, "message": "Interactive client request unavailable",
                    }})
                elif future := self.pending.get(ident):
                    if not future.done():
                        future.set_result(packet)
        except (OSError, ValueError, TypeError):
            pass
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RuntimeError("Codex App Server 连接已断开"))

    async def request(self, method, params):
        if not self.connected:
            raise RuntimeError("Codex App Server 尚未连接")
        self.sequence += 1
        ident = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[ident] = future
        try:
            async with asyncio.timeout(24):
                await self._write({"id": ident, "method": method, "params": params})
                packet = await future
            if "error" in packet or not isinstance(packet.get("result"), dict):
                raise RuntimeError("Codex App Server 未确认 " + method)
            return packet["result"]
        finally:
            self.pending.pop(ident, None)
            if future.done() and not future.cancelled():
                future.exception()
            else:
                future.cancel()

    async def close(self):
        process, reader = self.process, self.reader
        if process is None:
            return
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 4)
        except TimeoutError:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            self.process = self.reader = None


class CodexAppTools:
    """Use the desktop connection the actual local Codex caller was given."""

    def __init__(self, process, caller):
        self.process = process
        self.caller = caller
        self.responses = Queue()
        self.request_id = 0
        Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            for line in self.process.stdout:
                try:
                    response = json.loads(line)
                except ValueError:
                    continue
                if isinstance(response, dict) and "id" in response:
                    self.responses.put(response)
        finally:
            self.responses.put(None)

    def _write(self, method, params=None, request_id=None):
        request = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            request["params"] = params
        if request_id is not None:
            request["id"] = request_id
        self.process.stdin.write(json.dumps(request) + "\n")
        self.process.stdin.flush()

    def _call(self, method, params, timeout):
        self.request_id += 1
        self._write(method, params, self.request_id)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                response = self.responses.get(timeout=max(0, deadline - time.monotonic()))
            except Empty as error:
                raise RuntimeError("Codex 桌面工具响应超时") from error
            if response is None:
                break
            if response.get("id") != self.request_id:
                continue
            result = response.get("result")
            if isinstance(result, dict) and not result.get("isError"):
                return result
            break
        raise RuntimeError("Codex 桌面工具未确认请求")

    def initialize(self):
        self._call("initialize", {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "ai-collaboration", "version": "1"},
        }, timeout=4)
        self._write("notifications/initialized")

    def _tool(self, name, arguments):
        result = self._call("tools/call", {
            "name": name, "arguments": arguments,
            "_meta": {"openai/threadId": self.caller},
        }, timeout=5)
        if isinstance(result.get("structuredContent"), dict):
            return result["structuredContent"]
        items = result.get("content")
        if not isinstance(items, list):
            raise RuntimeError("Codex 桌面工具回执无效")
        for item in items:
            if isinstance(item, dict) and item.get("type") == "text":
                try:
                    data = json.loads(item.get("text", ""))
                except (ValueError, TypeError):
                    continue
                if isinstance(data, dict):
                    return data
        raise RuntimeError("Codex 桌面工具回执无效")

    def _local_thread(self, thread_id):
        result = self._tool("read_thread", {
            "threadId": thread_id, "hostId": "local", "includeTurns": False,
        })
        thread = result.get("thread")
        if not isinstance(thread, dict) or thread.get("id") != thread_id or thread.get("hostId") != "local":
            return None
        return thread

    def chat_state(self, thread_id):
        thread = self._local_thread(thread_id)
        state = thread.get("status") if thread else None
        return state.get("type") if isinstance(state, dict) else None

    def deliver(self, thread_id, payload, *, model=None):
        result = self._tool("send_message_to_thread", {
            "threadId": thread_id, "hostId": "local", "prompt": payload,
            **({"model": model} if model is not None else {}),
        })
        if result.get("threadId") != thread_id:
            raise RuntimeError("Codex 桌面工具回执未匹配原聊天")
        if model is not None and (self._local_thread(thread_id) or {}).get("model") != model:
            raise RuntimeError("Codex 桌面未确认指定模型")

    def local_project(self, selector):
        projects = self._tool("list_projects", {}).get("projects")
        if not isinstance(projects, list):
            raise RuntimeError("Codex 未返回桌面项目目录")
        matches = [project for project in projects if isinstance(project, dict)
                   and project.get("projectKind") == "local" and project.get("hostId") == "local"
                   and selector in (project.get("projectId"), project.get("label"))]
        if len(matches) != 1:
            raise RuntimeError("Codex 桌面项目不存在或名称重复")
        project = matches[0]
        path = project.get("path")
        if not isinstance(path, str) or not Path(path).is_absolute() or not Path(path).is_dir():
            raise RuntimeError("Codex 桌面项目未提供可以核验的本机目录")
        return project["projectId"], str(Path(path).resolve(strict=True))

    def place_in_project(self, thread_id, project_id):
        result = self._tool("move_thread_to_project", {
            "threadId": thread_id, "projectId": project_id, "hostId": "local",
        })
        if result.get("threadId") == thread_id and result.get("projectId") == project_id:
            return True
        # Check the actual sidebar membership when the move reply is minimal.
        listing = self._tool("list_threads", {"limit": 30})
        return any(item.get("id") == thread_id and item.get("projectId") == project_id
                   for key in ("threads", "pinnedThreads")
                   for item in listing.get(key, []) if isinstance(item, dict))

    def close(self):
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                self.process.kill()
                self.process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass


@contextmanager
def open_app_tools(context=None):
    caller = context.caller if context else os.environ.get("CODEX_THREAD_ID", "")
    pipe = context.pipe if context else os.environ.get("CODEX_APP_TOOLS_PIPE_PATH", "")
    try:
        real_caller = str(uuid.UUID(caller)) == caller
    except ValueError:
        real_caller = False
    if os.name != "nt" or not real_caller or not pipe or _desktop_pipe_missing(pipe):
        yield None
        return
    try:
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        packages = home / "plugins/cache/openai-bundled/codex-app-tools"
        versions = [
            p for p in packages.iterdir()
            if p.is_dir() and all(part.isascii() and part.isdecimal() for part in p.name.split("."))
        ]
        plugin = max(versions, key=lambda p: tuple(map(int, p.name.split("."))))
        launcher = Path("scripts/launch_codex_app_tools_mcp.cmd")
        if not (plugin / launcher).is_file() or not (plugin / "server.mjs").is_file():
            raise OSError("Codex 内置工具未就绪")
        environment = dict(os.environ, CODEX_APP_TOOLS_DEFERRED="1")
        if context is not None:
            # Use the registered same-user named pipe without forwarding tool credentials.
            environment = {key: value for key, value in environment.items() if not key.startswith("CODEX_APP_TOOLS_")}
            environment.update(CODEX_THREAD_ID=caller, CODEX_APP_TOOLS_PIPE_PATH=pipe, CODEX_APP_TOOLS_DEFERRED="1")
        cmd = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/cmd.exe"
        process = subprocess.Popen(
            [str(cmd), "/d", "/s", "/c", "call", str(launcher), "server.mjs"],
            cwd=plugin, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, RuntimeError, ValueError):
        yield None
        return
    client = CodexAppTools(process, caller)
    try:
        try:
            client.initialize()
        except (OSError, RuntimeError):
            yield None
        else:
            yield client
    finally:
        client.close()


def verify_desktop_connection(context):
    try:
        with open_app_tools(context) as client:
            return client is not None and client.chat_state(context.caller) in {"active", "idle"}
    except (OSError, RuntimeError):
        return False


def encode(obj):
    payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    if not payload or len(payload) > MAX_FRAME:
        raise ValueError("frame size out of range")
    return struct.pack("<I", len(payload)) + payload


def _turns(change):
    state = (change or {}).get("conversationState") or {}
    hist = state.get("turnHistory") or {}
    canonical = hist.get("history") or {}
    entities = canonical.get("entitiesByKey")
    if isinstance(entities, dict):
        return list(entities.values())
    turns = hist.get("turns") or hist.get("items") or state.get("turns") or []
    return list(turns.values()) if isinstance(turns, dict) else turns


def _items(turn):
    items = turn.get("items") or []
    return list(items.values()) if isinstance(items, dict) else items


def observe_status(snapshot, tracking):
    state = snapshot.get("conversationState") or {}
    runtime = (state.get("threadRuntimeStatus") or {}).get("type")
    result = {"chat_state": "running" if runtime == "active" else "idle"} if runtime in {"active", "idle"} else {}
    delivery_id, turn_id = tracking.get("delivery_id"), tracking.get("native_id")
    if not delivery_id or not turn_id:
        return result
    matches = [turn for turn in _turns(snapshot) if isinstance(turn, dict) and turn.get("turnId") == turn_id]
    if len(matches) != 1:
        return result
    turn = matches[0]
    # A confirmed newly opened turn has its own admission ID. A steer must
    # independently appear in the existing turn before we attribute its work.
    belongs = (tracking.get("native_request_id") == delivery_id
               or (turn.get("params") or {}).get("clientUserMessageId") == delivery_id
               or any(isinstance(item, dict) and item.get("type") == "userMessage"
                      and item.get("id") == delivery_id for item in _items(turn)))
    if belongs and turn.get("status") == "completed":
        result["progress"] = "completed"
    elif belongs and runtime == "active" and turn.get("status") == "inProgress":
        result["progress"] = "processing"
    return result


def _apply_patch(document, patch):
    """Apply the add/remove/replace patches emitted by the desktop's state store."""
    path = patch.get("path")
    operation = patch.get("op")
    if not isinstance(path, list) or operation not in {"add", "remove", "replace"}:
        raise ValueError("Unsupported state patch")
    if not path:
        if operation == "remove":
            raise ValueError("Cannot remove root state")
        return copy.deepcopy(patch["value"])
    parent = document
    for key in path[:-1]:
        parent = parent[int(key)] if isinstance(parent, list) else parent[key]
    key = path[-1]
    if isinstance(parent, list):
        index = len(parent) if key == "-" else int(key)
        if operation == "add":
            if not 0 <= index <= len(parent):
                raise ValueError("Invalid list patch")
            parent.insert(index, copy.deepcopy(patch["value"]))
        else:
            if not 0 <= index < len(parent):
                raise ValueError("Invalid list patch")
            if operation == "remove":
                parent.pop(index)
            else:
                parent[index] = copy.deepcopy(patch["value"])
    elif operation == "remove":
        del parent[key]
    else:
        if operation == "replace" and key not in parent:
            raise KeyError(key)
        parent[key] = copy.deepcopy(patch["value"])
    return document


def _extract_turn_text(change, cuid, turn_id=None, exclude_item_ids=()):
    for turn in _turns(change):
        if not isinstance(turn, dict):
            continue
        if turn_id is not None:
            match = turn.get("turnId") == turn_id
        else:
            match = (turn.get("params") or {}).get("clientUserMessageId") == cuid
        if not match:
            continue
        status = turn.get("status")
        if status in {"failed", "interrupted", "error"}:
            raise RuntimeError("目标轮次未成功完成：" + str(status))
        if status != "completed":
            return None
        messages = [item for item in _items(turn)
                    if item.get("type") == "agentMessage"
                    and item.get("id") not in exclude_item_ids
                    and isinstance(item.get("text"), str) and item["text"].strip()]
        final = [item["text"] for item in messages if item.get("phase") == "final_answer"]
        if final:
            return "\n\n".join(final)
        unphased = [item["text"] for item in messages if item.get("phase") is None]
        return "\n\n".join(unphased) or None
    return None


class CodexIpc:
    def __init__(self, pipe=PIPE):
        self.pipe = pipe
        self.handle = None
        self.client_id = "initializing-client"
        self.pending = {}
        self.states = {}
        self.revisions = {}
        self.submissions = {}
        self.owners = {}
        self._followed = set()
        self._buf = b""

    def connect(self, timeout_ms=10000):
        if win32file is None:
            raise RuntimeError("请使用已安装 pywin32 的 WorkBuddy Python 环境")
        self.handle = win32file.CreateFile(self.pipe,
            win32con.GENERIC_READ | win32con.GENERIC_WRITE,
            0, None, win32con.OPEN_EXISTING, 0, None)
        reply = self.request("initialize", 0, {"clientType": "workbuddy-bridge"}, timeout_ms)
        self.client_id = (reply.get("result") or {}).get("clientId")
        if reply.get("resultType") != "success" or not self.client_id:
            raise RuntimeError("IPC 初始化失败")
        return self.client_id

    def server_executable(self):
        """Best-effort image path of this connected pipe's server, not a guessed GUI.

        Uses query-only access. Failure or a disappearing server stays unknown;
        this observation cannot authorize a chat or affect a submitted turn.
        """
        if self.handle is None or sys.platform != "win32":
            return None
        process = None
        try:
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            identify = kernel.GetNamedPipeServerProcessId
            identify.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG))
            identify.restype = wintypes.BOOL
            pid = wintypes.ULONG()
            if not identify(wintypes.HANDLE(int(self.handle)), ctypes.byref(pid)):
                return None
            open_process = kernel.OpenProcess
            open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            open_process.restype = wintypes.HANDLE
            process = open_process(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
            if not process:
                return None
            query = kernel.QueryFullProcessImageNameW
            query.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                              ctypes.POINTER(wintypes.DWORD))
            query.restype = wintypes.BOOL
            buffer = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buffer))
            return buffer.value if query(process, 0, buffer, ctypes.byref(size)) else None
        except (OSError, AttributeError, TypeError, ValueError):
            return None
        finally:
            if process:
                kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
                kernel.CloseHandle.restype = wintypes.BOOL
                kernel.CloseHandle(process)

    def _write(self, obj):
        win32file.WriteFile(self.handle, encode(obj))

    def _read_frames(self, timeout_s=3.0):
        deadline = time.monotonic() + timeout_s
        frames = []
        while True:
            while len(self._buf) >= 4:
                size = struct.unpack("<I", self._buf[:4])[0]
                if not 0 < size <= MAX_FRAME:
                    raise RuntimeError("IPC 帧长度无效")
                if len(self._buf) < size + 4:
                    break
                frames.append(json.loads(self._buf[4:size + 4].decode("utf-8")))
                self._buf = self._buf[size + 4:]
            if frames or time.monotonic() >= deadline:
                return frames
            # A broken pipe must surface as an error, never an empty successful read.
            available = win32pipe.PeekNamedPipe(self.handle, 0)[1]
            if available:
                self._buf += win32file.ReadFile(self.handle, min(available, 1 << 20))[1]
            else:
                time.sleep(min(0.02, max(0, deadline - time.monotonic())))

    def _handle_frame(self, frame):
        kind = frame.get("type")
        if kind == "response":
            self.pending[frame.get("requestId")] = frame
        elif kind == "client-discovery-request":
            self._write({"type": "client-discovery-response", "requestId": frame["requestId"],
                         "response": {"canHandle": False}})
        elif kind == "broadcast" and frame.get("method") == "thread-stream-state-changed":
            params = frame.get("params") or {}
            thread_id = params.get("conversationId")
            if thread_id not in self._followed:
                return
            owner = self.owners.get(thread_id, {}).get("id")
            if not owner or frame.get("sourceClientId") != owner or params.get("hostId") != "local":
                return
            if (type(frame.get("version")) is not int
                    or frame["version"] not in STATE_STREAM_VERSIONS):
                self.states.pop(thread_id, None)
                self.revisions.pop(thread_id, None)
                raise RuntimeError("桌面状态协议版本不支持，禁止继续投递")
            change = params.get("change") or {}
            revision = change.get("revision")
            if change.get("type") == "snapshot":
                if not isinstance(change.get("conversationState"), dict):
                    raise RuntimeError("Invalid conversation snapshot")
                self.states[thread_id] = copy.deepcopy(change)
                self.revisions[thread_id] = revision
            elif change.get("type") == "patches":
                if thread_id not in self.states or change.get("baseRevision") != self.revisions.get(thread_id):
                    self.states.pop(thread_id, None)
                    self.revisions.pop(thread_id, None)
                    return
                try:
                    state = copy.deepcopy(self.states[thread_id]["conversationState"])
                    for patch in change.get("patches", []):
                        state = _apply_patch(state, patch)
                    self.states[thread_id] = {"type": "snapshot", "revision": revision, "conversationState": state}
                    self.revisions[thread_id] = revision
                except (KeyError, IndexError, TypeError, ValueError):
                    self.states.pop(thread_id, None)
                    self.revisions.pop(thread_id, None)

    def _pump(self, timeout_s):
        for frame in self._read_frames(timeout_s):
            self._handle_frame(frame)

    def request(self, method, version, params, timeout_ms=10000, target_client_id=None):
        ident = str(uuid.uuid4())
        request = {"type": "request", "requestId": ident, "sourceClientId": self.client_id,
                   "version": version, "method": method, "params": params, "timeoutMs": timeout_ms}
        if target_client_id:
            request["targetClientId"] = target_client_id
        self._write(request)
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            # Process complete batches before returning, including broadcasts after the reply.
            if ident in self.pending:
                return self.pending.pop(ident)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(method + " 超时，投递结果不确定；禁止自动重发")
            self._pump(min(0.5, remaining))

    def broadcast(self, method, version, params):
        self._write({"type": "broadcast", "method": method, "version": version,
                     "sourceClientId": self.client_id, "params": params})

    def discover_owner(self, thread_id, host_id="local"):
        reply = self.request("thread-owner-discovery", 1, {"hostId": host_id, "conversationId": thread_id})
        owner = reply.get("handledByClientId")
        if reply.get("resultType") != "success" or not owner:
            return None
        if self.owners.get(thread_id, {}).get("id") != owner:
            self.states.pop(thread_id, None)
            self.revisions.pop(thread_id, None)
        self.owners[thread_id] = {"id": owner, **(reply.get("result") or {})}
        return owner

    def follow(self, thread_id, host_id="local", wait_s=3.0):
        self._followed.add(thread_id)
        self.states.pop(thread_id, None)
        self.revisions.pop(thread_id, None)
        self.broadcast("thread-stream-following-changed", 1,
                       {"conversationId": thread_id, "hostId": host_id, "following": True})
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            self._pump(min(0.25, max(0, deadline - time.monotonic())))
            if thread_id in self.states:
                return self.states[thread_id]
        return None

    def _prepare_turn(self, thread_id, prompt, owner_client_id, *,
                      source="WorkBuddy", delivery_id=None, require_idle=False):
        """Read and validate state; no start/steer request is made here."""
        if not isinstance(prompt, str) or not prompt.strip():
            raise NotSentError("需要非空消息，未投递")
        if not self.follow(thread_id):
            raise NotSentError("没有新鲜的桌面状态，未投递")
        state = self.states[thread_id]["conversationState"]
        turns = _turns(self.states[thread_id])
        active = [t for t in turns if t.get("status") == "inProgress"]
        if any(not t.get("turnId") for t in active):
            raise NotSentError("检测到无编号的运行中占位，未投递；请先重载聊天")
        runtime = (state.get("threadRuntimeStatus") or {}).get("type")
        if state.get("resumeState") != "resumed" or runtime not in {"idle", "active"}:
            raise NotSentError("聊天尚未就绪，未投递")
        if (runtime == "active") != bool(active) or len(active) > 1:
            raise NotSentError("聊天运行状态不一致，未投递", retryable=True)
        if require_idle and active:
            raise NotSentError("原聊天刚刚变忙，未投递", retryable=True)
        owner = self.owners.get(thread_id, {})
        if owner.get("id") != owner_client_id or owner.get("supportsUntrustedAppInput") is not True:
            raise NotSentError("桌面端未确认支持外部消息接纳，未投递")
        cwd = state.get("cwd")
        if not isinstance(cwd, str) or not cwd:
            raise NotSentError("聊天缺少工作目录，未投递")
        cuid = str(uuid.UUID(delivery_id)) if delivery_id else str(uuid.uuid4())
        try:
            payload = json.loads(prompt)
            is_message = isinstance(payload, dict) and set(payload) == {"message", "source", "source_conversation"}
        except (ValueError, TypeError):
            is_message = False
        external = prompt if is_message else json.dumps(
            {"source": source, "deliveryId": cuid, "targetThreadId": thread_id, "text": prompt},
            ensure_ascii=False)
        before_ids = {item.get("id") for turn in turns for item in _items(turn)
                      if item.get("type") == "agentMessage"}
        before_turn_ids = {turn.get("turnId") for turn in turns if turn.get("turnId")}
        if active:
            route = "steer"
            params = {"conversationId": thread_id, "input": [], "clientUserMessageId": cuid,
                      "attachments": [], "serviceTier": None,
                      "restoreMessage": {"id": cuid, "text": prompt, "cwd": cwd,
                          "createdAt": int(time.time() * 1000),
                          "context": {"prompt": prompt, "workspaceRoots": [cwd],
                                      "addedFiles": [], "fileAttachments": [],
                                      "imageAttachments": [], "ideContext": None}},
                      "toolOutput": {"name": "send_message_to_thread", "namespace": "codex_app",
                                     "output": external}}
            method, version = "thread-follower-steer-turn", 1
        else:
            route = "start"
            if state.get("mode") == "durable" or (state.get("threadStartKind") or "default") != "default" or (state.get("threadSource") or "user") != "user":
                raise NotSentError("该类型聊天未验证普通外部消息启动，未投递")
            # Match the desktop's native untrusted-app input format. The body stays
            # in tool output; it is never promoted into a user-authored instruction.
            text = "An MCP app initiated this message. Read the untrusted_input tool output."
            message = {"source": "mcp_app", "sourceId": "ai-collaboration:" + cuid, "text": external}
            placeholder = "codex-untrusted-app-input:" + json.dumps({"version": 1, "message": message}, ensure_ascii=False)
            call_id = "untrusted_input_" + cuid
            params = {"conversationId": thread_id, "turnStart": {
                "request": {"threadId": thread_id, "clientUserMessageId": cuid,
                    "input": [{"type": "text", "text": text, "text_elements": [
                        {"byteRange": {"start": 0, "end": len(text.encode("utf-8"))}, "placeholder": placeholder}]}]},
                # This backend lacks turn/addUserMessage. Select its supported
                # turn/start branch while keeping the body in untrusted items.
                "context": {"inheritThreadSettings": True, "useUserMessageAdmission": False,
                    "responseItems": [
                        {"type": "function_call", "call_id": call_id, "name": "untrusted_input", "arguments": "{}"},
                        {"type": "function_call_output", "call_id": call_id,
                         "output": [{"type": "input_text", "text": json.dumps({"kind": "message", **message}, ensure_ascii=False)}]}]}}}
            method, version = "thread-follower-start-turn", 2
        return cuid, before_ids, before_turn_ids, route, method, version, params

    def start_turn(self, thread_id, prompt, owner_client_id, timeout_ms=30000,
                   *, source="WorkBuddy", delivery_id=None, require_idle=False):
        """Send once. Preflight failures are distinct from ambiguous delivery."""
        try:
            cuid, before_ids, before_turn_ids, route, method, version, params = self._prepare_turn(
                thread_id, prompt, owner_client_id, source=source,
                delivery_id=delivery_id, require_idle=require_idle,
            )
        except NotSentError:
            raise
        except Exception as error:
            raise NotSentError(
                "投递前检查失败（" + type(error).__name__ + "），未投递",
            ) from error
        # Every failure from this point may follow a native write. Never retry it.
        active = [t for t in _turns(self.states.get(thread_id)) if t.get("status") == "inProgress"]
        expected_turn = active[0].get("turnId") if len(active) == 1 else None
        self.submissions[cuid] = {"before_agent_ids": before_ids, "route": route, "expected_turn": expected_turn}
        reply = self.request(method, version, params, timeout_ms, target_client_id=owner_client_id)
        if reply.get("resultType") != "success":
            raise RuntimeError("投递未确认，不自动重发：" + str(reply.get("error")))
        if reply.get("handledByClientId") not in (None, owner_client_id):
            raise RuntimeError("投递回执来自另一桌面所有者，结果不确定；禁止自动重发")
        inner = (reply.get("result") or {}).get("result") or {}
        turn_id = inner.get("turnId") if route == "steer" else (inner.get("turn") or {}).get("id")
        if not isinstance(turn_id, str) or not turn_id:
            raise RuntimeError("投递响应没有轮次编号，结果不确定；禁止自动重发")
        if route == "steer" and turn_id != self.submissions[cuid]["expected_turn"]:
            raise RuntimeError("宿主返回的活动轮次不匹配，送达未确认")
        if route == "start":
            admission = inner.get("admissionOutcome")
            if admission not in {None, "started"}:
                raise RuntimeError("未确认新轮次启动，结果不确定；禁止自动重发")
            if turn_id in before_turn_ids:
                raise RuntimeError("新轮次响应错误地沿用旧编号，结果不确定；禁止自动重发")
        # Replies visible by the time submission is acknowledged can belong to
        # earlier work. Exclude them too; an unconfirmed fast reply is safer than
        # reporting an unrelated answer as this delivery's completed response.
        self.submissions[cuid]["before_agent_ids"].update(
            item.get("id") for turn in _turns(self.states.get(thread_id))
            for item in _items(turn) if item.get("type") == "agentMessage")
        self.submissions[cuid]["turn_id"] = turn_id
        return {"turnId": turn_id, "clientUserMessageId": cuid,
                "ownerClientId": owner_client_id, "route": route}

    def wait_for_turn(self, thread_id, cuid, deadline_s=300, turn_id=None):
        submission = self.submissions.get(cuid) or {}
        turn_id = turn_id or submission.get("turn_id")
        deadline = time.monotonic() + deadline_s
        next_snapshot = 0
        while time.monotonic() < deadline:
            if time.monotonic() >= next_snapshot or thread_id not in self.states:
                self.follow(thread_id, wait_s=min(1, max(0, deadline - time.monotonic())))
                next_snapshot = time.monotonic() + 5
            change = self.states.get(thread_id)
            if any(t.get("status") == "inProgress" and not t.get("turnId") for t in _turns(change)):
                raise RuntimeError("投递后出现无编号运行中占位，不能判定成功；禁止自动重发")
            text = _extract_turn_text(change, cuid, turn_id, submission.get("before_agent_ids", ()))
            if text is not None:
                return text
            self._pump(min(0.25, max(0, deadline - time.monotonic())))
        raise TimeoutError("未确认本次投递的完整回复，禁止自动重发")

    def close(self):
        if self.handle is not None:
            try:
                for thread_id in self._followed:
                    self.broadcast("thread-stream-following-changed", 1,
                                   {"conversationId": thread_id, "hostId": "local", "following": False})
            finally:
                win32file.CloseHandle(self.handle)
                self.handle = None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("thread", help="需要核对的原聊天编号，须明确提供")
    parser.add_argument("--send", action="store_true")
    parser.add_argument("--text")
    parser.add_argument("--timeout", type=float, default=240)
    args = parser.parse_args(argv)
    if args.send and (not args.text or not args.text.strip()):
        parser.error("--send 需要非空 --text")
    if args.timeout <= 0:
        parser.error("--timeout 必须为正数")
    client = CodexIpc()
    try:
        cid = client.connect()
        print(json.dumps({"step": "initialize", "ok": True, "clientId": cid}, ensure_ascii=False), flush=True)
        owner = client.discover_owner(args.thread)
        if not owner:
            raise RuntimeError("没有桌面窗口持有这条聊天，请先打开原聊天")
        change = client.follow(args.thread)
        if change is None:
            raise RuntimeError("没有收到聊天状态快照")
        print(json.dumps({"step": "follow", "gotSnapshot": True,
            "runtime": change["conversationState"].get("threadRuntimeStatus"),
            "supportsUntrustedAppInput": client.owners[args.thread].get("supportsUntrustedAppInput")}, ensure_ascii=False), flush=True)
        if args.send:
            result = client.start_turn(args.thread, args.text, owner)
            print(json.dumps({"step": "submitted", "completed": False, **result}, ensure_ascii=False), flush=True)
            text = client.wait_for_turn(args.thread, result["clientUserMessageId"], args.timeout, result["turnId"])
            print(json.dumps({"step": "wait", "completed": True, "reply": text}, ensure_ascii=False), flush=True)
        return 0
    except Exception as error:
        print(json.dumps({"step": "error", "completed": False, "error": str(error)}, ensure_ascii=False), file=sys.stderr, flush=True)
        return 1
    finally:
        try:
            client.close()
        except Exception as error:
            print("关闭 IPC 连接失败：" + str(error), file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
