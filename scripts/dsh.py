"""DSH native-chat adapter. The local bridge delivers; the bridge and ACP provide different creation options."""
import asyncio
import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path

import dsh_transport
from message_delivery import creation_options, encode_payload, workspace_selection
from workbuddy import BridgeError


_MESSAGE_ID = re.compile(r"[A-Za-z0-9._:-]{1,200}")


def _same_session(first, second):
    if not isinstance(second, str):
        return False
    if first == second:
        return True
    bare = first.removeprefix("session-")
    try:
        return str(uuid.UUID(bare)) == bare == second.removeprefix("session-")
    except ValueError:
        return False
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


def _model_option(config):
    options = config.get("configOptions")
    if isinstance(options, list):
        for option in options:
            if isinstance(option, dict) and option.get("id") == "model" and option.get("type") == "select":
                return option
    raise ValueError("DSH ACP did not advertise model selection")


def _choose_model(config, requested):
    options = _model_option(config).get("options")
    if not isinstance(options, list):
        raise ValueError("DSH ACP did not list model options")
    matches = {}
    for group in options:
        if not isinstance(group, dict):
            continue
        entries = group.get("options", [group])
        if not isinstance(entries, list):
            continue
        for entry in entries:
            value = entry.get("value") if isinstance(entry, dict) else None
            if not isinstance(value, str):
                continue
            try:
                route = json.loads(value)
            except ValueError:
                continue
            if (isinstance(route, list) and len(route) == 2
                    and all(isinstance(part, str) and part for part in route)
                    and requested in (value, "/".join(route), route[1])):
                matches[value] = {"provider": route[0], "model": route[1]}
    if len(matches) != 1:
        raise ValueError("DSH ACP could not uniquely resolve the requested model")
    return next(iter(matches.items()))


async def _acp_create(executable, cwd, model=None):
    """Open one durable session with the installed ACP CLI and release its writer."""
    env_keys = {"PATH", "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "HOMEDRIVE",
                "HOMEPATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP",
                "LANG", "LC_ALL", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CONFIG_HOME"}
    env = {key: value for key, value in os.environ.items() if key.upper() in env_keys}
    try:
        process = await asyncio.create_subprocess_exec(
            executable, "--profile", "acp", cwd=cwd, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as error:
        raise BridgeError("无法启动本机 DSH ACP，未建聊天") from error

    async def rpc(method, params, request_id):
        request = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        process.stdin.write((json.dumps(request) + "\n").encode("utf-8"))
        await process.stdin.drain()
        while line := await process.stdout.readline():
            message = json.loads(line)
            if isinstance(message, dict) and message.get("id") == request_id:
                result = message.get("result")
                if message.get("jsonrpc") == "2.0" and isinstance(result, dict):
                    return result
                break
        raise ValueError("DSH ACP did not return a matching result")

    submitted = False
    chat_id = None
    try:
        async with asyncio.timeout(25):
            negotiated = await rpc("initialize", {"protocolVersion": 1, "clientCapabilities": {}}, 1)
            if negotiated.get("protocolVersion") != 1:
                raise ValueError("DSH ACP protocol mismatch")
            if model is not None:
                advertised = negotiated.get("agentCapabilities") or {}
                lifecycle = advertised.get("sessionCapabilities") or {}
                if not all(isinstance(lifecycle.get(method), dict) for method in ("close", "resume")):
                    raise ValueError("DSH ACP cannot verify the persisted model")
            submitted = True
            result = await rpc("session/new", {"cwd": cwd, "mcpServers": []}, 2)
            assigned = result.get("sessionId")
            if str(uuid.UUID(assigned)) != assigned:
                raise ValueError("DSH ACP did not return the expected native session ID")
            chat_id = assigned
            if model is None:
                return chat_id, None
            value, selected = _choose_model(result, model)
            changed = await rpc("session/set_config_option", {
                "sessionId": chat_id, "configId": "model", "value": value,
            }, 3)
            if _model_option(changed).get("currentValue") != value:
                raise ValueError("DSH ACP did not confirm the model")
            await rpc("session/close", {"sessionId": chat_id}, 4)
            restored = await rpc("session/resume", {"sessionId": chat_id, "cwd": cwd, "mcpServers": []}, 5)
            await rpc("session/close", {"sessionId": chat_id}, 6)
            if _model_option(restored).get("currentValue") != value:
                raise ValueError("DSH ACP did not restore the selected model")
            return chat_id, selected
    except (OSError, ValueError, TypeError, AttributeError, TimeoutError) as error:
        if chat_id is not None:
            return chat_id, None
        raise BridgeError("DSH ACP 无法确认新建结果" if submitted else "DSH ACP 未完成连接，未建聊天",
                          "uncertain" if submitted else "not_sent") from error
    finally:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 3)
        except TimeoutError:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()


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

    def _cli(self):
        from host_registry import software_paths
        recorded = software_paths(self.root, "dsh").get("acp_cli", {})
        for candidate in (self.local.get("dsh_cli"), recorded.get("path"), shutil.which("dsh")):
            if isinstance(candidate, str):
                path = Path(candidate)
                if path.is_absolute() and path.is_file():
                    return str(path.resolve())
        return None

    def capabilities(self, *, health=None):
        installed = self.is_installed()
        if installed and health is None:
            try:
                health = dsh_transport.DshTransport(root=self.root, timeout=2).health()
            except BridgeError:
                pass
        features = (health or {}).get("features", {})
        if not isinstance(features, dict):
            features = {}
        executable = self._cli()
        can_create = features.get("create", installed) is True or (installed and executable is not None)
        return {
            "software": "dsh", "available": None, "target_original_chat": True,
            "idle_wake": True, "busy_policy": "wait_or_steer" if features.get("steer") is True else "wait_or_native_queue",
            "status_supported": True, "native_idempotency": True,
            "software_version": None, "verified_at": None, "scope": "adapter_mechanism",
            "busy_state_supported": True, "atomic_idle_submit_supported": False,
            "safe_native_queue": True, "busy_insert_supported": features.get("steer") is True,
            "current_chat_supported": True, "verify_target_supported": True,
            "find_chats_supported": True, "directory_fields": ["title", "id", "group"],
            "directory_complete": True, "create_chat_supported": can_create,
            "create_chat_reason": None if can_create else "需要已启用建聊功能的本机 DSH 协作桥",
            "create_options": self._create_options(features, installed=installed, executable=executable),
            "wait_delivery": True,
        }

    def _create_options(self, features, *, installed, executable):
        """Keep local directory aliases and advertise what the Host can enforce."""
        names = self.local.get("dsh_workspaces")
        options = {}
        if installed or features.get("create") is True:
            options["workspace"] = "directory"
        if executable:
            options.update(workspace="directory", model=True)
        if features.get("create") is True:
            if features.get("workspace") is True:
                options["workspace"] = "project"
                options["create_workspace"] = features.get("create_workspace") is True
            if features.get("session_model") is True:
                options["model"] = True
            if features.get("read_only") is True:
                options["permission"] = ["read-only"]
        if isinstance(names, dict) and options:
            options = {**options, "workspaces": sorted(name for name in names if isinstance(name, str))}
        return options

    def current_chat(self, environ=None):
        environ = os.environ if environ is None else environ
        session_id = environ.get("DSH_SESSION_ID")
        if not isinstance(session_id, str) or not session_id.strip():
            raise BridgeError("未识别到本次调用的 DSH 原聊天")
        return self.verify_target(session_id.strip())["conversation_id"]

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
        native_id = info.get("sessionId")
        if info.get("exists") is not True or not _same_session(chat_id, native_id):
            raise BridgeError("DSH 未核验目标原聊天，未发送")
        if info.get("origin") == "subagent":
            raise BridgeError("DSH 子代理会话不是原聊天，未发送")
        verified = self._peer(native_id)
        verified["exists"] = True
        if isinstance(info.get("title"), str) and info["title"]:
            verified["title"] = info["title"]
        return verified

    def _text(self, text, source):
        origin = address = source or "A2A"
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
        if not isinstance(text, str) or not text.strip():
            raise BridgeError("正文不能为空")
        body = f"来源　{origin}\n来源对话　{address}\n\n{text}"
        if len(body.encode("utf8")) > MAX_BODY_BYTES:
            raise BridgeError("DSH 来信超过长度上限，未发送")
        return body

    async def deliver(self, chat_id, text, message_id, source="", wait_idle=300, permit=None):
        if (not isinstance(message_id, str) or not _MESSAGE_ID.fullmatch(message_id)):
            raise BridgeError("DSH 投递需要有效的唯一消息号")
        if (not isinstance(chat_id, str) or not chat_id
                or chat_id in {"", "0"} or len(chat_id) > 200):
            raise BridgeError("DSH 原聊天编号无效")
        if isinstance(permit, dict) and permit.get("operation") == "create_chat":
            return await self.create_chat(chat_id, text, message_id, source, wait_idle, permit)
        body = self._text(text, source)
        await asyncio.to_thread(self.verify_target, chat_id)
        if isinstance(wait_idle, bool) or not isinstance(wait_idle, int) or not 0 <= wait_idle <= 600:
            raise BridgeError("等待空闲秒数无效")
        if wait_idle and not await asyncio.to_thread(self.wait_for_idle, chat_id, wait_idle):
            raise BridgeError("等待 DSH 当前轮结束超时，未发送")
        mode = "queue"
        if permit is not None:
            from delivery_ticket import consume_local
            claimed = await asyncio.to_thread(
                consume_local, self.local, permit, self._peer(chat_id), message_id, text)
            if claimed.get("action") != "task":
                raise BridgeError("后台未许可该 DSH 原聊天的投递")
            if not wait_idle and claimed.get("allow_busy") is True:
                mode = "steer"
        return {"receipt": await self._send_body(chat_id, body, message_id, source, mode=mode)}

    async def _send_body(self, chat_id, body, message_id, source, *, mode="queue"):
        transport = self._bridge()
        result = await asyncio.to_thread(
            transport.send, message_id, chat_id, body, source or "A2A", mode)
        self._remember_path()
        state = result.get("state")
        if state == "queued":
            receipt = {"state": "queued", "stage": "host_queue",
                       "native_id": result.get("nativeId") or message_id}
        else:
            receipt = {"state": "accepted", "stage": "native_host",
                       "native_id": result.get("nativeId") or message_id}
        return receipt

    def _new_directory(self, name):
        choices = self.local.get("dsh_workspaces", {})
        if name is None and (not isinstance(choices, dict) or "default" not in choices):
            directory = self.root / "runtime" / "dsh-workspace"
            directory.mkdir(parents=True, exist_ok=True)
        else:
            value = choices.get(name or "default") if isinstance(choices, dict) else None
            if not isinstance(value, str) or not Path(value).is_absolute():
                raise BridgeError("DSH 新聊天只能选择接收设备登记的工作目录名称")
            directory = Path(value)
        if not directory.is_dir():
            raise BridgeError("DSH 选定的工作目录不存在")
        return str(directory.resolve(strict=True))

    async def create_chat(self, chat_id, text, message_id, source="", wait_idle=300, permit=None):
        from delivery_ticket import consume_local
        from host_registry import record_software_path

        if not isinstance(message_id, str) or not _MESSAGE_ID.fullmatch(message_id):
            raise BridgeError("DSH 创建需要可核对的唯一消息号")
        if not isinstance(permit, dict) or permit.get("operation") != "create_chat":
            raise BridgeError("DSH 新建需要后台签发的一次性许可")
        body = self._text(text, source)
        bridge = self._bridge()
        health = await asyncio.to_thread(bridge.health)
        claimed = await asyncio.to_thread(
            consume_local, self.local, permit, self._peer(chat_id), message_id, text, "create_chat")
        if claimed.get("action") != "task" or claimed.get("task_id") != message_id:
            raise BridgeError("后台未许可该 DSH 新建请求")
        options = creation_options(claimed.get("create_options"), self.capabilities(health=health))
        features = health.get("features", {})
        if not isinstance(features, dict):
            raise BridgeError("DSH 桥能力响应格式不正确，未建聊天")
        supports_create = features.get("create") is True
        aliases = self.local.get("dsh_workspaces")
        aliases = aliases if isinstance(aliases, dict) else {}
        workspace = options.get("workspace")
        _, new_workspace = workspace_selection(workspace)
        native_workspace = (workspace is not None and features.get("workspace") is True
                            and (new_workspace or workspace not in aliases))
        model = options.get("model")
        permission = options.get("permission")
        executable = self._cli()
        # The Host service can create the session itself, so a chosen directory
        # needs no ACP command line; an available command line still wins when
        # the caller asked for a directory or a model, because it verifies more.
        configured_default = "default" in aliases
        use_native_options = native_workspace or permission is not None or (executable is None and model is not None)
        if use_native_options and model is not None and features.get("session_model") is not True:
            raise BridgeError("当前 DSH 宿主无法同时核验这组工作区、权限与模型选项，未建聊天")
        if supports_create and (use_native_options or (model is None
                                and (executable is None or not (options or configured_default)))):
            directory = None
            if not native_workspace and (workspace or configured_default):
                directory = self._new_directory(workspace)
            native_options = {key: value for key, value in (
                ("workspace", workspace if native_workspace else None), ("permission", permission), ("model", model),
            ) if value is not None}
            result = await asyncio.to_thread(
                bridge.create, message_id, body, source or "A2A", cwd=directory, **native_options)
            state = result["state"]
            if state == "created":
                receipt = {"state": "uncertain", "stage": "relay"}
            else:
                receipt = {"state": state, "stage": "host_queue" if state == "queued" else "native_host",
                           "native_id": result.get("nativeId") or message_id}
            self._remember_path()
            if directory is not None:
                receipt = self._verified_directory(result["sessionId"], directory, receipt)
            return {"receipt": {**receipt, "created_conversation_id": result["sessionId"]}}
        if not executable:
            raise BridgeError("DSH ACP 命令行未就绪，未建聊天")
        model = options.get("model")
        try:
            cwd = self._new_directory(options.get("workspace"))
        except OSError as error:
            raise BridgeError("DSH 无法使用选定的工作目录，未建聊天") from error
        assigned, selected = await _acp_create(executable, cwd, **({"model": model} if model is not None else {}))
        record_software_path(self.root, "dsh", "acp_cli", executable, "native_cli")
        try:
            session = await asyncio.to_thread(bridge.session, assigned)
            directory = await asyncio.to_thread(bridge.sessions)
            native_id = session.get("sessionId")
            matches = [item for item in directory["chats"] if item.get("sessionId") == native_id]
            native_cwd = matches[0].get("cwd") if len(matches) == 1 else None
            if (not _same_session(assigned, native_id) or session.get("exists") is not True
                    or session.get("origin") == "subagent" or not isinstance(native_cwd, str)
                    or Path(native_cwd).resolve() != Path(cwd)):
                raise BridgeError("DSH 桌面未核验新聊天的实际目录")
            if model is not None and selected is None:
                raise BridgeError("DSH 未核验新聊天保存后的模型")
            receipt = await self._send_body(assigned, body, message_id, source)
        except (BridgeError, OSError, ValueError):
            receipt = {"state": "uncertain", "stage": "relay"}
        return {"receipt": {**receipt, "created_conversation_id": assigned}}

    def _verified_directory(self, assigned, directory, receipt):
        """Keep the receipt honest about where the desktop actually opened it."""
        try:
            session = self._bridge().session(assigned)
            directory_listing = self._bridge().sessions()
            native_id = session.get("sessionId")
            matches = [item for item in directory_listing["chats"] if item.get("sessionId") == native_id]
            native_cwd = matches[0].get("cwd") if len(matches) == 1 else None
            if (not _same_session(assigned, native_id) or session.get("exists") is not True
                    or session.get("origin") == "subagent" or not isinstance(native_cwd, str)
                    or Path(native_cwd).resolve() != Path(directory).resolve()):
                raise BridgeError("DSH 桌面未核验新聊天的实际目录")
        except (BridgeError, OSError, ValueError):
            return {"state": "uncertain", "stage": "relay"}
        return receipt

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
