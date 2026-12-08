"""One small send action. AI supplies a recipient and message, not API details."""
import argparse
import asyncio
from codecs import BOM_UTF8
from collections.abc import Mapping
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import time
import uuid

from workbuddy import BridgeError
import workbuddy
from chat_address import enabled as native_v2, from_address, peer_from_ref, ref_dict, to_address
from host_registry import NATIVE_SOFTWARE, current_sources, identity_keys
import host_adapters  # noqa: F401 - importing the adapter module registers dsh
from message_delivery import MAX_BODY_BYTES, failure_text, message_summary

ROOT = Path(__file__).resolve().parent.parent
SUPPORTED = {"codex", "workbuddy", "minis", "dsh", "a2a"}
_NO_SENDER_CONTEXT = object()
_SENDER_IDENTITY_KEYS = frozenset({"CODEBUDDY_SESSION_ID", "CODEX_THREAD_ID", "MINIS_CHAT_SESSION_ID",
                                   "DSH_SESSION_ID"})


class SendInputError(BridgeError):
    """A local validation error whose fixed message is safe to show."""


def _validate_body_size(size):
    if size > MAX_BODY_BYTES:
        raise SendInputError("正文超过 64 KiB（按 UTF-8 字节计）")


def _validate_message_body(text):
    if not isinstance(text, str) or not text.strip():
        raise SendInputError("正文不能为空")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise SendInputError("正文含无法编码为 UTF-8 的字符") from error
    _validate_body_size(size)


def message_enabled(local):
    return (local.get("a2a", {}).get("message_delivery") is True
            or local.get("network", {}).get("message_delivery") is True or native_v2(local))


def load_config(root=ROOT):
    try:
        local = json.loads((root / "local.json").read_text(encoding="utf-8-sig"))
        book = json.loads((root / "peers.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as error:
        raise BridgeError("请先按迁移说明填写 local.json 和 peers.json") from error
    if book.get("version") != 1:
        raise BridgeError("伙伴地址簿版本不受支持")
    if local.get("machine_name", "").casefold() != platform.node().casefold():
        raise BridgeError("本机配置属于另一台电脑，请重新填写 local.json")
    if not local.get("device_id"):
        raise BridgeError("本机设备名称尚未配置")
    peers = book.get("peers")
    if not isinstance(peers, dict) or not peers and not native_v2(local):
        raise BridgeError("伙伴地址簿为空")
    normalized = {}
    from access_policy import is_external_a2a, tailnet_external_peer
    tailnet = local.get("network", {}).get("mode") == "tailnet"
    for alias, peer in peers.items():
        if not isinstance(alias, str) or not alias.strip() or not isinstance(peer, dict):
            raise BridgeError("伙伴地址簿格式不正确")
        if tailnet and not tailnet_external_peer(peer):
            continue
        key = alias.casefold()
        if key in normalized:
            raise BridgeError("伙伴名称重复")
        if alias.upper().startswith("A2A-"):
            raise BridgeError("A2A- 前缀保留给临时回信地址")
        fields = ("software", "device_id")
        fields += ("url",) if is_external_a2a(peer) else ("conversation_id",)
        if not all(isinstance(peer.get(k), str) and peer[k] for k in fields):
            raise BridgeError("伙伴缺少软件、设备或聊天地址")
        normalized[key] = {**peer, "alias": alias}
    return local, normalized


def peer_at(peers, alias, local=None):
    peer = peers.get(alias.casefold())
    if peer is None:
        if local is not None and native_v2(local) and alias.startswith("chat://"):
            try:
                ref = from_address(alias)
            except ValueError as error:
                raise BridgeError("原聊天地址无效") from error
            matches = [p for p in peers.values() if _same_ref(p, ref)]
            if len(matches) == 1:
                matched = matches[0]
                if matched.get("software") == "a2a" or matched.get("transport") == "a2a":
                    # Verified external endpoints and credentials are bound to
                    # their configured alias, even when selected by ChatRef.
                    return peer_at(peers, matched["alias"], local)
                return {**matched, "alias": alias}
            return peer_from_ref(ref)
        raise BridgeError("未知伙伴，请先列出伙伴或登记地址")
    native = peer.get("software") != "a2a" and peer.get("transport") != "a2a"
    if peer.get("enabled", True) is not True and not (local is not None and native_v2(local) and native):
        raise BridgeError("该伙伴尚未启用")
    if peer.get("transport") not in (None, "native", "a2a"):
        raise BridgeError("该协议连接器尚未接入")
    if (peer["software"] not in SUPPORTED and peer.get("transport") != "a2a"
            and not (local is not None and native_v2(local) and peer["software"] in NATIVE_SOFTWARE)):
        raise BridgeError("该软件还没有经过验证的收件方式")
    return peer


def _same_ref(peer, ref):
    try:
        return ref_dict(peer) == ref_dict(ref)
    except (ValueError, TypeError):
        return False


class TargetChoice(BridgeError):
    def __init__(self, message, choices=(), code="ambiguous_target"):
        super().__init__(message)
        self.choices, self.code = list(choices), code


def _target_scope(local, peers, scope):
    known = peers.get(scope.casefold())
    if known is not None:
        ref = ref_dict(known)
        return ref["device_id"], ref["software"]
    scopes = {(p["device_id"], p.get("host_software", p["software"])) for p in peers.values()
              if p.get("host_software", p["software"]).casefold() == scope.casefold()}
    if len(scopes) == 1:
        return next(iter(scopes))
    if not scopes and scope.casefold() in NATIVE_SOFTWARE:
        return local["device_id"], scope.casefold()
    raise TargetChoice("请将目标写成设备/软件/聊天标题，或使用明确原聊天地址", code="target_scope_required")


def resolve_target(local, peers, selector, sender, *, create_options=None, reuse=False):
    """Resolve titles once; clear addresses never need a directory lookup."""
    tailnet = local.get("network", {}).get("mode") == "tailnet"
    if tailnet:
        from tailnet_client import resolve_device
    if selector.casefold() in peers or selector.startswith("chat://"):
        peer = peer_at(peers, selector, local)
        if tailnet and peer.get("software") != "a2a" and peer.get("transport") != "a2a":
            ref = ref_dict(peer)
            ref["device_id"] = resolve_device(local, ref["device_id"])
            return peer_from_ref(ref)
        return peer
    if selector.startswith("new:"):
        scope = selector[len("new:"):]
        parts = scope.split("/")
        if len(parts) == 1:
            device, software = _target_scope(local, peers, scope)
        elif len(parts) == 2 and all(parts):
            device, software = parts
            device = local["device_id"] if device == "本机" else device
            software = software.casefold()
        else:
            raise TargetChoice("请将新建目标写成new:设备/软件", code="target_scope_required")
        if tailnet:
            device = resolve_device(local, device)
        from collaboration_client import native_request
        capabilities = native_request(local, peers, sender, "/collaboration/capabilities",
                                      {"device_id": device, "software": software})
        if (capabilities.get("software") != software
                or type(capabilities.get("create_chat_supported")) is not bool):
            raise BridgeError("目标软件未返回可靠的新建能力，未发送")
        if capabilities.get("create_chat_supported") is not True:
            raise TargetChoice(capabilities.get("create_chat_reason") or "该软件暂无可靠的原聊天新建接口",
                               code="create_unsupported")
        from message_delivery import creation_options
        options = creation_options(create_options, capabilities)
        if software == "workbuddy" and device == local["device_id"] and options.get("workspace") and reuse:
            # WorkBuddy cannot place a new chat in a project: its create call takes
            # no folder, so a created chat lands in the app's throwaway workspace.
            # Reuse only when asked; `new:` still creates, as it says it does.
            import workbuddy
            folder = workbuddy.resolve_project(local, options["workspace"])
            chats = workbuddy.project_chats(local, folder)
            if not chats:
                raise BridgeError("WorkBuddy 项目 %s 里还没有聊天，无法复用；去掉 --reuse 可新建" % folder)
            chat_id, title = chats[0]
            peer = peer_from_ref({"device_id": device, "software": software,
                                  "conversation_id": chat_id})
            return {**peer, "reused_chat": {"project": folder, "conversation_id": chat_id,
                                            "title": title}}
        if reuse and software == "workbuddy":
            raise BridgeError("复用已有聊天需要同时给出 --workspace 项目名")
        peer = peer_from_ref({"device_id": device, "software": software,
                              "conversation_id": str(uuid.uuid4())})
        return {**peer, "create_chat": True, **({"create_options": options} if options else {})}
    parts = selector.split("/", 2)
    if len(parts) == 2:
        scope, query = parts
        device, software = _target_scope(local, peers, scope)
    elif len(parts) == 3:
        device, software, query = parts
        if device == "本机":
            device = local["device_id"]
        software = software.casefold()
    else:
        raise TargetChoice("未知目标；请使用软件/聊天标题或明确原聊天地址", code="target_scope_required")
    if not query.strip():
        raise TargetChoice("请提供目标聊天标题", code="target_title_required")
    if tailnet:
        device = resolve_device(local, device)
    from collaboration_client import native_request
    result = native_request(local, peers, sender, "/collaboration/chats/find",
                            {"device_id": device, "software": software, "query": query})
    if (not isinstance(result.get("chats"), list) or type(result.get("complete")) is not bool):
        raise BridgeError("原生目录返回格式不正确，未发送")
    found = {}
    for item in result["chats"]:
        ref = ref_dict(item)
        if ref["device_id"] != device or ref["software"] != software:
            raise BridgeError("原生目录返回了其他设备或软件的聊天，未发送")
        title = item.get("title")
        if not isinstance(title, str) or query.casefold() not in title.casefold():
            continue
        found[to_address(ref)] = {**ref, "title": title,
                                  **({"group": item["group"]} if isinstance(item.get("group"), str)
                                     and item["group"] else {})}
    exact = {key: item for key, item in found.items() if item["title"].casefold() == query.casefold()}
    choices = [{"title": " ".join(item["title"].split())[:80], "target": key,
                **({"group": item["group"][:80]} if item.get("group") else {})}
               for key, item in list((exact or found).items())[:5]]
    if not found:
        raise TargetChoice("目录未完整覆盖聊天，请改用明确地址" if not result["complete"] else "未找到目标聊天",
                           code="directory_incomplete" if not result["complete"] else "target_not_found")
    selected = exact or found
    if not result["complete"]:
        raise TargetChoice("目录未完整覆盖聊天，请从已返回地址明确指定目标", choices, "directory_incomplete")
    if len(selected) != 1:
        raise TargetChoice("目标标题重名，请用候选中的明确地址", choices)
    return peer_from_ref(next(iter(selected.values())))


def _source_key(software):
    """The environment field a host uses to name its own chat."""
    return {"dsh": "A2A_SOURCE_CONVERSATION", "minis": "MINIS_CHAT_SESSION_ID",
            "workbuddy": "CODEBUDDY_SESSION_ID", "codex": "CODEX_THREAD_ID"}.get(software, "DSH_SESSION_ID")


def _other_spelling(environ, software, conversation):
    """The same chat named the other way round, when there is one.

    DSH registers some chats as `<uuid>` and others as `session-<uuid>`; a host
    may hand its tool the spelling it happens to have. Only DSH is respelled.
    """
    if software != "dsh" or not isinstance(conversation, str) or not conversation:
        return None
    if conversation.startswith("session-"):
        return conversation[len("session-"):] or None
    return "session-" + conversation


def _sole_source(contexts):
    """The one software that is sending, or a refusal naming the problem."""
    if len(contexts) != 1:
        raise BridgeError("未识别到唯一的实际宿主原聊天，拒绝猜测来源")
    return contexts[0][0]


def _refusal(contexts, local, root):
    """Say which kind of refusal this is, so the sender knows what to do.

    The package only accepts an original chat, and a subagent is not one: it
    sits outside the chat directory. Only DSH can be checked that way today, so
    nothing is asked of a host whose adapter is not the DSH one.
    """
    if len(contexts) == 1 and contexts[0][0] == "dsh":
        from host_adapters import get_adapter
        try:
            adapter = get_adapter(local, "dsh", {}, root)
            adapter.current_chat({_source_key("dsh"): contexts[0][1]})
        except BridgeError:
            return ("DSH 子代理或子会话不是原聊天，未发送；要发信请在桌面原聊天里发"
                    "（协作包只接受原聊天身份，这不是权限问题，也不需要放开会话权限）")
        except Exception:
            pass
    return "未识别到唯一的实际宿主原聊天，拒绝猜测来源"


def sender_at(local, peers, environ=os.environ, explicit=None, strict=False, root=None):
    if explicit:
        from delivery_ticket import managed
        if managed(local) or message_enabled(local) or strict:
            raise BridgeError("管理模式禁止用 --as 改变发件原聊天身份")
        peer = peer_at(peers, explicit)
        if peer["software"] not in {"codex", "workbuddy", "minis", "dsh"}:
            raise BridgeError("发件身份须是已登记的本端原聊天")
        if peer["device_id"] != local["device_id"]:
            raise BridgeError("发件身份属于另一台设备")
        return peer
    if native_v2(local):
        contexts = current_sources(environ)
        # A refused caller is not the same thing as a caller that cannot be
        # named: subagents sit outside the chat directory, so their send must
        # say why instead of looking like a missing registration.
        try:
            software = _sole_source(contexts)
        except BridgeError:
            raise BridgeError(_refusal(contexts, local, root or ROOT)) from None
        from host_adapters import get_adapter
        adapter = get_adapter(local, software, peers, root or ROOT)
        try:
            conversation = adapter.current_chat(environ)
        except BridgeError:
            # Hosts register one chat under either spelling of its id, and the
            # environment carries only one of them. Accept the other spelling
            # when it names the same chat, instead of refusing to send at all.
            conversation = None
            for software_name, candidate in contexts:
                if software_name != software:
                    continue
                alternate = _other_spelling(environ, software, candidate)
                if alternate is None:
                    continue
                try:
                    adapter.current_chat({**environ, _source_key(software): alternate})
                except BridgeError:
                    continue
                conversation = alternate
                break
            if conversation is None:
                raise BridgeError(_refusal(contexts, local, root or ROOT)) from None
        ref = {"device_id": local["device_id"], "software": software, "conversation_id": conversation}
        matches = [p for p in peers.values() if _same_ref(p, ref)]
        source = matches[0] if len(matches) == 1 else peer_from_ref(ref)
        return {**source, "verified": True}
    minis_id = environ.get("MINIS_CHAT_SESSION_ID")
    if minis_id:
        from minis import resolve_conversation
        minis_id = resolve_conversation(environ)
    contexts = (
        ("minis", minis_id),
        ("workbuddy", environ.get("CODEBUDDY_SESSION_ID")),
        ("codex", environ.get("CODEX_THREAD_ID")),
        ("dsh", environ.get("DSH_SESSION_ID")),
    )
    # A host that already knows its own chat may name it outright. DSH is the
    # one that needs this: it registers some chats under a bare id and others
    # under a session- prefixed one, and the environment carries only the
    # documented convention, not the registered spelling.
    stated = environ.get("A2A_SOURCE_CONVERSATION")
    if isinstance(stated, str) and stated and isinstance(environ.get("DSH_SESSION_ID"), str) \
            and environ.get("DSH_SESSION_ID"):
        contexts = tuple(("dsh", stated) if software == "dsh" else (software, chat)
                         for software, chat in contexts)
    # Both DSH fields describe the same calling chat, not a second sender.
    contexts = tuple(item for item in contexts if item != ("dsh", environ.get("DSH_SESSION_ID"))
                     or not (isinstance(stated, str) and stated))
    from delivery_ticket import managed
    if (managed(local) or message_enabled(local) or strict) and len({(software, chat) for software, chat in contexts if chat}) > 1:
        raise BridgeError("当前存在多个宿主原聊天来源，管理模式拒绝猜测身份")
    for software, conversation in contexts:
        if not conversation:
            continue
        matches = [
            peer for peer in peers.values()
            if peer["software"] == software and peer.get("conversation_id") == conversation
            and peer["device_id"] == local["device_id"] and peer.get("enabled", True) is True
        ]
        if len(matches) != 1:
            raise BridgeError("当前聊天尚未唯一登记，请先登记本端地址")
        return matches[0]
    raise BridgeError("未识别到当前 AI 聊天；人工检查时可用 --as 指定已登记的本端")


def _canonical_uuid(value):
    try:
        return str(uuid.UUID(value)) == value
    except (AttributeError, TypeError, ValueError):
        return False


def _codex_app_tools(local, peer, mode, text, message_id, permit, *, desktop_context=None):
    from codex_ipc import open_app_tools
    from delivery_ticket import consume_local
    from message_delivery import encode_payload

    chat_id = peer["conversation_id"]
    if not _canonical_uuid(chat_id):
        return None
    with open_app_tools(desktop_context) as client:
        if client is None:
            return None
        try:
            state = client.chat_state(chat_id)
        except (OSError, RuntimeError):
            return None
        if state not in {"active", "idle"}:
            return None
        if mode == "status":
            return {"state": state, "chat_state": "running" if state == "active" else "idle"}
        if not _canonical_uuid(message_id):
            raise BridgeError("Codex 直达需要明确的本次投递编号")
        try:
            payload = encode_payload(json.loads(text))
        except (ValueError, TypeError) as error:
            raise BridgeError("Codex 直达需要三字段协作来信") from error
        claimed = consume_local(local, permit, peer, message_id, text)
        if (claimed.get("task_id") != message_id or claimed.get("action") != "task"
                or claimed.get("allow_busy") is not True):
            raise BridgeError("后台未许可该原聊天的直达投递")
        try:
            client.deliver(chat_id, payload)
        except (OSError, RuntimeError) as error:
            raise BridgeError("Codex 直达回执未确认，请先核对", "uncertain") from error
        return {"state": "accepted", "route": "codex-app-tools",
                "receipt": {"state": "accepted", "stage": "native_host"}}


def _attach_codex_desktop(local, caller=None):
    from codex_ipc import CodexDesktopContext, DESKTOP_ATTACH_PATH
    from collaboration_client import local_request

    context = CodexDesktopContext.current(os.environ)
    token = local.get("a2a", {}).get("tokens", {}).get("local")
    if (context is None or not isinstance(token, str) or not token or not native_v2(local)
            or local.get("platform") == "minis" or caller is not None and context.caller != caller):
        return False
    try:
        result = local_request(local, DESKTOP_ATTACH_PATH, {"caller": context.caller, "pipe": context.pipe}, token)
        return result.get("attached") is True
    except BridgeError:
        return False


def codex_invoke(local, peer, mode, text, message_id, source, wait_idle, permit=None, *, root=ROOT,
                 observation=None):
    import codex_ipc
    if peer["device_id"] != local["device_id"]:
        raise BridgeError("当前 Codex 收件入口只验证过本机，未向远端发送")
    if native_v2(local) and (mode == "send" and not wait_idle or mode == "status" and observation is None):
        result = _codex_app_tools(local, peer, mode, text, message_id, permit)
        if result is not None:
            return result
    client = codex_ipc.CodexIpc()
    sending = False
    try:
        try:
            client.connect()
        except Exception as error:
            if not (native_v2(local) and client.handle is None and getattr(error, "winerror", None) == 2):
                raise
            if mode == "status" and observation is not None:
                result = _codex_app_tools(local, peer, mode, text, message_id, permit)
                if result is not None:
                    return result
            if mode == "status" and observation is None:
                from host_adapters import get_adapter
                adapter = get_adapter(local, "codex", root=root)
                asyncio.run(adapter._verified_codex_cli(peer["conversation_id"]))
                return {"state": "stored", "exists": True}
            if mode == "send":
                detail = "Codex 当前无法按空闲条件投递" if wait_idle else "Codex 桌面直达入口当前不可用"
                raise BridgeError(detail + "，未送出") from error
            raise
        # Record the entry actually connected to, never the CLI/Python or an
        # environment-claimed desktop path. Metadata failure cannot block work.
        try:
            from host_registry import record_software_path
            executable = client.server_executable()
            if executable:
                record_software_path(root, "codex", "ipc_server", executable, "native_pipe")
        except Exception:
            pass
        owner = client.discover_owner(peer["conversation_id"])
        if not owner:
            raise BridgeError("Codex 桌面未持有目标原聊天，请先打开目标聊天")
        deadline = time.monotonic() + wait_idle
        while True:
            snapshot = client.follow(peer["conversation_id"])
            if not snapshot:
                raise BridgeError("未取得 Codex 原聊天的当前状态")
            state = snapshot["conversationState"].get("threadRuntimeStatus", {}).get("type")
            if state not in {"active", "idle"}:
                raise BridgeError("Codex 原聊天尚未就绪")
            if mode == "status":
                if observation is not None:
                    return {"state": state, **codex_ipc.observe_status(snapshot, observation)}
                return {"state": state}
            if wait_idle and state != "idle":
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BridgeError("等待 Codex 空闲超时，未发信")
                time.sleep(min(2, remaining))
                continue
            from delivery_ticket import managed_pc, consume_local
            guarded = local.get("platform") != "minis" and (managed_pc(local) or message_enabled(local))
            permission = consume_local(local, permit, peer, message_id, text) if guarded else None
            if guarded and state != "idle" and not permission["allow_busy"]:
                raise BridgeError("目标忙，后台未许可忙时插入，未发信")
            sending = True
            try:
                result = client.start_turn(
                    peer["conversation_id"], text, owner, source=source,
                    delivery_id=message_id, require_idle=bool(wait_idle) or guarded and not permission["allow_busy"],
                )
            except codex_ipc.NotSentError as error:
                sending = False
                remaining = deadline - time.monotonic()
                if not guarded and wait_idle and error.retryable and remaining > 0:
                    # Only refresh reads before any native send, inside the
                    # original deadline. A sent RPC is never retried.
                    time.sleep(min(2, remaining))
                    continue
                raise BridgeError(str(error), "not_sent") from error
            receipt = {"state": "accepted", "route": result["route"], "turn_id": result["turnId"]}
            if guarded and result["route"] == "start" and result.get("clientUserMessageId"):
                receipt["native_request_id"] = result["clientUserMessageId"]
            return receipt
    except BridgeError:
        raise
    except Exception as error:
        raise BridgeError(
            "Codex 接口未确认投递，请核对原聊天和软件版本",
            "uncertain" if sending else "not_sent",
        ) from error
    finally:
        try:
            client.close()
        except Exception:
            pass


def invoke(local, peer, mode, text="", message_id=None, source="", wait_idle=0, permit=None, *, root=ROOT):
    from host_adapters import get_adapter
    return get_adapter(local, peer["software"], root=root).invoke(
        peer, mode, text, message_id, source, wait_idle, permit=permit,
    )


def _configured_path(value, *, directory=False):
    if not isinstance(value, str) or not value:
        return False
    return Path(value).is_dir() if directory else Path(value).is_file()


def _python_has_modules(python, modules):
    """Check only an already configured interpreter; never execute discovery hits.

    No host API, configuration or message is passed. Discard interpreter output
    so a dependency error cannot leak environment details or grow a capture.
    """
    if not _configured_path(python):
        return None
    try:
        result = subprocess.run(
            [python, "-X", "utf8", "-B", "-c", "import " + ", ".join(modules)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=str(Path(__file__).resolve().parent),
            env={key: value for key, value in os.environ.items() if key.upper() != "PYTHONPATH"},
            timeout=10,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def check(local, software=None, *, root=ROOT, environ=None):
    """Immediate, optional dependency diagnosis; never a chat admission check.

    Host context is a selection hint only. It is not authenticated here, is not
    returned, and cannot become a sending identity. No live host is contacted.
    Trusted adapters may optionally supply check_dependencies() -> {name: bool
    or None}; absence of that hook means unknown, not a contact prohibition.
    """
    environ = os.environ if environ is None else environ
    selection = "explicit" if software else "common"
    if software is not None:
        if not isinstance(software, str) or not software.strip():
            raise BridgeError("请提供要诊断的软件名称")
        software = software.strip().casefold()
    else:
        try:
            hints = current_sources(environ)
        except ValueError:
            hints = []
        if len(hints) == 1:
            software, selection = hints[0][0], "host_hint"

    items = {"python": _configured_path(sys.executable)}
    discovered = {}
    if software in {"codex", "workbuddy"}:
        items["native_python"] = _configured_path(local.get("python"))
    if software == "codex":
        items["pywin32"] = _python_has_modules(
            local.get("python"), ("win32con", "win32file", "win32pipe", "pywintypes"))
    elif software == "workbuddy":
        items["node"] = _configured_path(local.get("node"))
        items["workbuddy_install"] = _configured_path(local.get("workbuddy_install"), directory=True)
        install = workbuddy.install_root(local)
        resources = install / "resources/app.asar.unpacked/resources"
        items["workbuddy_sdk"] = items["workbuddy_install"] and (resources / "extensions/edge-sync/server/index.cjs").is_file()
        items["workbuddy_ipc"] = items["workbuddy_install"] and (resources / "plugins/workbuddy-builtin/skills/library/workbuddy_ipc/__init__.py").is_file()
        items["workbuddy_config"] = _configured_path(local.get("workbuddy_config"), directory=True)
        if not items["node"]:
            candidate = shutil.which("node")
            if candidate:
                discovered["node"] = candidate  # A hint, not a config rewrite or execution.
    elif software == "minis":
        items.update({name: bool(shutil.which(name)) for name in ("minis-scheduled", "minis-sessions-cli")})
    elif software not in {None, "a2a"}:
        # No request can choose an import/module. Only trusted registry factories
        # may offer a software-specific, read-only dependency diagnostic.
        hook = None
        try:
            if software in NATIVE_SOFTWARE:
                from host_adapters import get_adapter
                hook = getattr(get_adapter(local, software, root=root), "check_dependencies", None)
            extra = hook() if callable(hook) else {"software_dependencies": None}
        except Exception as error:
            raise BridgeError("软件依赖诊断未完成（" + type(error).__name__ + "）") from error
        if (not isinstance(extra, dict) or len(extra) > 32
                or any(not isinstance(key, str) or not key.isidentifier() or len(key) > 64
                       or value is not None and type(value) is not bool for key, value in extra.items())
                or items.keys() & extra.keys()):
            raise BridgeError("软件依赖诊断返回格式不正确")
        items.update(extra)

    if software == "a2a" or message_enabled(local):
        python = Path(root) / (".a2a-env/Scripts/python.exe" if os.name == "nt" else ".a2a-env/bin/python")
        items["a2a_python"] = python.is_file()
        items["a2a_sdk"] = _python_has_modules(str(python), ("a2a.client", "httpx", "google.protobuf"))

    missing = [name for name, available in items.items() if available is False]
    unknown = [name for name, available in items.items() if available is None]
    dependency_state = "failed" if missing else "unknown" if unknown else "passed"
    from host_registry import software_paths
    registered = software_paths(root, software) if software else {}
    return {
        "state": "not_ready" if missing else "checked" if unknown else "ready",
        "scope": "dependencies", "device": local["device_id"],
        "software": software, "selection": selection,
        "checked_at": int(time.time()),
        "python_version": platform.python_version(), "software_version": None,
        **({"software_paths": registered} if registered else {}),
        "checks": {
            "dependencies": {"state": dependency_state, "items": items,
                             **({"discovered": discovered} if discovered else {})},
            "connection": {"state": "not_checked"},
            "conversation": {"state": "not_checked"},
            "admission": {"state": "not_checked"},
        },
        **({"error": "依赖不可用：" + "、".join(missing)} if missing else {}),
    }


def _sender_environment(sender_context):
    """Copy only host-provided identity fields, never a request's JSON fields."""
    if not isinstance(sender_context, Mapping):
        raise BridgeError("宿主当前聊天上下文格式不正确")
    context = dict(sender_context)
    if not context or any(
            not isinstance(key, str) or key not in identity_keys()
            or not isinstance(value, str) or not value.strip() or len(value) > 512
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
            for key, value in context.items()):
        raise BridgeError("宿主当前聊天上下文格式不正确")
    return context


def run(request, root=ROOT, *, sender_context=_NO_SENDER_CONTEXT):
    """Optional in-process host context is isolated from CLI JSON and process environment."""
    strict_context = sender_context is not _NO_SENDER_CONTEXT
    context_environ = _sender_environment(sender_context) if strict_context else None
    local, peers = load_config(root)
    request["_message_mode"] = message_enabled(local)
    if strict_context and not message_enabled(local):
        raise BridgeError("宿主消息入口需要已启用消息模式，未转为旧版直发")
    mode = request.get("mode", "send")
    if mode == "attach-codex":
        if strict_context or any(request.get(key) for key in ("as", "to", "text")):
            raise BridgeError("连接 Codex 桌面时使用当前宿主，不能指定聊天或正文")
        return {"state": "ready" if _attach_codex_desktop(local) else "not_ready"}
    lookup_id = request.get("lookup_id")
    if lookup_id is not None:
        if (mode != "status" or not message_enabled(local) or not isinstance(lookup_id, str)
                or not 0 < len(lookup_id) <= 128 or not lookup_id.isprintable() or not lookup_id.strip()):
            raise BridgeError("消息编号只用于查询本次发件原聊天的发送状态")
    delivery_mode = request.get("delivery")
    from message_delivery import creation_options
    create_options = creation_options(request.get("create_options"))
    if create_options and (mode != "send" or not native_v2(local)
                           or not isinstance(request.get("to"), str) or not request["to"].startswith("new:")):
        raise BridgeError("只有新建原聊天时可选择位置、权限或模型")
    if delivery_mode is not None:
        from message_delivery import validate_delivery
        validate_delivery(delivery_mode, request.get("wait_idle", 0))
        if mode != "send" or not native_v2(local):
            raise BridgeError("选择投递方式需要原生消息发送入口")
    from delivery_ticket import managed, managed_pc
    if (managed(local) or message_enabled(local) or strict_context) and request.get("as"):
        raise BridgeError("管理模式禁止用 --as 改变发件原聊天身份")
    bound_sender = None

    def resolve_sender():
        nonlocal bound_sender
        if bound_sender is not None:
            return bound_sender
        if strict_context:
            # A disconnected registration cannot authenticate a host invocation.
            registered = {name: peer for name, peer in peers.items()
                          if peer.get("enabled", True) is True}
            bound_sender = sender_at(local, registered, environ=context_environ, strict=True, root=root)
        else:
            bound_sender = sender_at(local, peers, explicit=request.get("as"), root=root)
        if mode == "send" and bound_sender["software"] == "codex":
            _attach_codex_desktop(local, bound_sender["conversation_id"])
        return bound_sender

    if mode == "check":
        if request.get("to") or request.get("text"):
            raise BridgeError("依赖检查不接收聊天或正文；仅需 --check 和可选 --software")
        return check(local, request.get("software"), root=root,
                     environ=context_environ if strict_context else os.environ)
    if request.get("software"):
        raise BridgeError("--software 仅用于依赖诊断，不能指定发件身份")
    tailnet = local.get("network", {}).get("mode") == "tailnet" and mode in {"list", "send", "status"}
    if tailnet:
        from tailnet_client import prepare
        prepare(local)
    if strict_context:
        bound_sender = resolve_sender()
        if bound_sender.get("verified") is not True:
            raise BridgeError("宿主当前原聊天尚未核验")
    if mode == "list":
        result = {"peers": [
            {"name": peer["alias"], "software": peer["software"], "device": peer["device_id"]}
            for peer in peers.values() if peer.get("enabled", True) is True
        ]}
        if tailnet:
            from tailnet_client import device_names, device_software
            result["devices"] = [{"device": key, "names": sorted(name for name in names if name and name != key),
                                  "software": device_software(local, key, root)}
                                 for key, names in device_names(local).items()]
        return result
    alias = request.get("to")
    if alias is None and lookup_id is not None and native_v2(local):
        from result_watcher import PendingResults
        job = PendingResults(root).latest_message(resolve_sender(), None, lookup_id)
        if job is None:
            return {"state": "not_found"}
        alias = job["peer"]["alias"]
    if not isinstance(alias, str) or not alias:
        raise BridgeError("请提供收件人")
    if mode == "send" and request["_message_mode"] and not alias.upper().startswith("A2A-"):
        _validate_message_body(request.get("text"))
    if delivery_mode is not None and (alias.startswith("new:") or alias.upper().startswith("A2A-")):
        raise BridgeError("只有发往已有原聊天的消息可选择投递方式")
    if (tailnet or strict_context) and alias.upper().startswith("A2A-"):
        raise BridgeError("请输入来源原聊天地址，旧版临时回信地址已停用")
    if alias.upper().startswith("A2A-") and mode == "send":
        from a2a_state import Mailbox
        sender = resolve_sender()
        text = request.get("text")
        if not isinstance(text, str) or not text.strip():
            raise BridgeError("正文不能为空")
        if local.get("network"):
            from device_receiver import remote_reply
            return remote_reply(root, local, alias, text, sender, peers=peers)
        if managed(local):
            from collaboration_client import local_request, source_token
            return local_request(local, "/collaboration/reply", {"address": alias, "text": text},
                                 source_token(local, peers, sender))
        Mailbox(root).submit(alias, text, sender)
        return {"state": "accepted", "to": alias}
    if mode in {"native-status", "native-deliver"}:
        if "target_ref" in request:
            try:
                ref = ref_dict(request["target_ref"])
            except (ValueError, TypeError) as error:
                raise BridgeError("原生辅助目标身份无效") from error
            if ref["device_id"] != local["device_id"]:
                raise BridgeError("原生辅助入口不能访问另一设备")
            target = peer_at(peers, alias, local) if alias.casefold() in peers else peer_from_ref(ref)
            if not _same_ref(target, ref):
                raise BridgeError("原生辅助目标与别名不匹配")
            if alias.startswith("chat://") and from_address(alias) != ref:
                raise BridgeError("原生辅助目标与地址不匹配")
            target = {**target, "alias": alias}
        else:
            target = peer_at(peers, alias, local)
        if target["device_id"] != local["device_id"]:
            raise BridgeError("原生辅助入口只处理本设备")
        if mode == "native-status":
            if target["software"] == "a2a" or target.get("transport") == "a2a":
                raise BridgeError("原生状态入口不接受 A2A 目标")
            if "observation" in request:
                from host_adapters import get_adapter
                return get_adapter(local, target["software"], root=root).read_status(target, request["observation"])
            return invoke(local, target, "status", root=root)
        if local.get("platform") == "minis" and (managed(local) or message_enabled(local)):
            raise BridgeError("手机原生投递只允许已授权收件器执行")
        if managed(local) and not managed_pc(local):
            raise BridgeError("手机原生收件须由已配对收件器领取并取得交付许可")
        if target["software"] == "a2a" or target.get("transport") == "a2a":
            raise BridgeError("原生收件入口不接受 A2A 转发目标")
        if message_enabled(local) and not isinstance(request.get("permit"), dict):
            raise BridgeError("原生投递需要后台许可")
        return invoke(local, target, "send", request["text"], request["message_id"],
                      source=request.get("source", "A2A"), wait_idle=request.get("wait_idle", 0),
                      permit=request.get("permit"), root=root)
    if native_v2(local) and mode != "send" and alias.startswith("new:"):
        raise TargetChoice("查询请使用上次返回的明确聊天地址，不能重新请求新建", code="create_status_needs_address")
    target = (resolve_target(local, peers, alias, resolve_sender(),
                             reuse=request.get("reuse") is True,
                             **({"create_options": create_options} if create_options else {})) if native_v2(local)
              else peer_at(peers, alias))
    if managed(local) or message_enabled(local):
        from collaboration_client import central_peer
        target = central_peer(local, target)
    if target.get("transport") == "a2a" and target["software"] != "a2a":
        target = {**target, "host_software": target["software"], "software": "a2a"}
    if delivery_mode is not None and target.get("native_chat") is not True:
        raise BridgeError("目标走外部任务接口，无法选择原聊天投递方式")
    if target["software"] != "a2a" and target["device_id"] != local["device_id"]:
        # Public sending stays two fields. This computer's SDK endpoint bridges
        # the registered remote chat to its device's outbound connection.
        config = local.get("a2a", {})
        if target["device_id"] not in config.get("device_tokens", {}):
            raise BridgeError("目标设备尚未完成网络配对")
        from urllib.parse import quote
        target = {**target, "host_software": target["software"], "software": "a2a", "local_a2a": True,
                  "url": "http://127.0.0.1:" + str(config.get("port", 8788))
                         + "/agents/" + quote(target["alias"], safe="")}
    if mode == "status":
        if target["software"] == "a2a":
            import a2a_transport
            sender = resolve_sender()
            return a2a_transport.invoke(root, local, target, "status", source=sender["conversation_id"], origin=sender,
                                        **({"message_mode": True} if message_enabled(local) else {}),
                                        **({"lookup_id": lookup_id} if lookup_id is not None else {}),
                                        **({"sender_context": context_environ} if strict_context else {}))
        result = invoke(local, target, "status", root=root)
        return {"to": target["alias"], **result}
    if mode != "send":
        raise BridgeError("不支持的操作")
    text = request.get("text")
    if not isinstance(text, str) or not text.strip():
        raise BridgeError("正文不能为空")
    wait_idle = request.get("wait_idle", 0)
    if isinstance(wait_idle, bool) or not isinstance(wait_idle, int) or not 0 <= wait_idle <= 600:
        raise BridgeError("等待空闲秒数须在 0 到 600 之间")
    sender = resolve_sender()
    uid = str(uuid.uuid4())
    if target["software"] == "a2a":
        import a2a_transport
        try:
            result = a2a_transport.invoke(
                root, local, target, "send", text, source=sender["conversation_id"], message_id=uid, origin=sender,
                **({"delivery": delivery_mode} if delivery_mode is not None else {}),
                **({"wait_idle": wait_idle} if (wait_idle or request.get("queue")) and (managed(local) or message_enabled(local)) else {}),
                **({"queue": True} if request.get("queue") and target.get("native_chat") is True else {}),
                **({"message_mode": True} if message_enabled(local) else {}),
                **({"debug": True} if request.get("debug") else {}),
                **({"sender_context": context_environ} if strict_context else {}),
            )
            if request.get("debug") and message_enabled(local):
                return {**result, "message_id": uid}
            return result
        except BridgeError as error:
            if message_enabled(local) and not request.get("debug"):
                raise BridgeError(failure_text(alias, text, error.state), error.state) from error
            raise
    message = "【AI 来信，来自 " + sender["alias"] + "，回信给 " + sender["alias"] + "】\n" + text
    try:
        result = invoke(
            local, target, "send", message, uid,
            source=sender["alias"], wait_idle=wait_idle, root=root,
        )
    except BridgeError as error:
        if error.state == "uncertain":
            error.args = (str(error) + "；本次消息号 " + uid + "，请先核对，勿盲目重发",)
        raise
    if result.get("state") != "accepted":
        raise BridgeError("目标软件没有给出接纳回执，请先核对", "uncertain")
    reply = {"state": result["state"], "to": target["alias"]}
    if request.get("debug"):
        reply.update({"message_id": uid, "from": sender["alias"], **result})
    return reply


def _read_body_file(name):
    size = MAX_BODY_BYTES + len(BOM_UTF8) + 1
    try:
        if name == "-":
            body = sys.stdin.buffer.read(size)
        else:
            with Path(name).open("rb") as stream:
                body = stream.read(size)
    except OSError as error:
        raise SendInputError("无法读取指定的正文文件或输入管道") from error
    body = body.removeprefix(BOM_UTF8)
    _validate_body_size(len(body))
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError as error:
        raise SendInputError("正文文件或输入管道须使用 UTF-8 文本") from error


def _validate_windows_positional_body(text):
    if os.name != "nt" or text is None:
        return
    # Leave room for a command-shell prefix that is not visible in argv.
    command = subprocess.list2cmdline(sys.orig_argv)
    command_units = len(command.encode("utf-16-le", errors="surrogatepass")) // 2
    if command_units >= 8000 or "\ufffd" in text:
        raise SendInputError("Windows 命令行正文可能已截断，请改用 --file <路径> 或 --file -")


def main():
    output_encoding = (getattr(sys.stdout, "encoding", None) or "").lower().replace("_", "-")
    ascii_only = output_encoding not in {"utf-8", "utf8", "cp65001"}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("to", nargs="?")
    parser.add_argument("text", nargs="?")
    parser.add_argument("--stdin", action="store_true", help="从标准输入读取含 to 和 text 的 JSON 请求")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--message-id", help="查询本原聊天此前发出的一条消息")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--attach-codex", action="store_true", help="将当前 Codex 桌面的本机收件入口交给协作后台")
    parser.add_argument("--software", help="仅选择 --check 的本机软件依赖范围，不改变发件身份")
    parser.add_argument("--file", metavar="PATH",
                        help="跨设备读取发件端的 UTF-8 正文文件。用 - 从输入管道读。同机可在正文中告知文件路径")
    parser.add_argument("--as", dest="sender")
    parser.add_argument("--wait-idle", type=int, default=0)
    parser.add_argument("--delivery", choices=("insert", "wait"), help="选择向当前轮追加或等当前轮结束")
    parser.add_argument("--queue", action="store_true",
                        help="目标在跑时直接排进它的队列，不等当前轮结束")
    parser.add_argument("--workspace", help="仅用于 new:，目标软件中的已有项目、分组或本机登记目录")
    parser.add_argument("--reuse", action="store_true",
                        help="仅用于 new:，把信发进该项目已有的聊天，不新建")
    parser.add_argument("--permission", help="仅用于 new:，目标软件支持的新聊天权限")
    parser.add_argument("--model", help="仅用于 new:，目标软件可用的模型编号")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()
    request = {}
    try:
        options = {}
        if args.workspace is not None:
            options["workspace"] = args.workspace
        if args.permission is not None:
            options["permission"] = args.permission
        if args.model is not None:
            options["model"] = args.model
        if args.stdin and args.file is not None:
            raise SendInputError("--stdin 和 --file 只能使用其中一个")
        if args.stdin and options:
            raise SendInputError("使用 --stdin 时将新建参数放在 JSON 的 create_options 中")
        if args.attach_codex:
            if args.stdin or args.file is not None or args.to is not None or args.text is not None or args.sender or options:
                parser.error("--attach-codex 不接收聊天、正文、文件或来源参数")
            request = {"mode": "attach-codex"}
        elif args.stdin:
            request = json.load(sys.stdin)
            if not isinstance(request, dict):
                raise BridgeError("请求应为对象")
            # The JSON body carries the business request; flags still apply to
            # the process that relays it, so a caller can turn on debug or ask
            # for the queue without repeating them in the body.
            for key, value in (("debug", args.debug), ("queue", args.queue)):
                if value:
                    request.setdefault(key, value)
            if args.wait_idle:
                request.setdefault("wait_idle", args.wait_idle)
            if args.delivery is not None:
                request.setdefault("delivery", args.delivery)
        else:
            if args.file is None:
                _validate_windows_positional_body(args.text)
                text = args.text
            else:
                text = _read_body_file(args.file)
            mode = "list" if args.list else "check" if args.check else "status" if args.status else "send"
            request = {"mode": mode, "to": args.to, "text": text, "as": args.sender,
                       "wait_idle": args.wait_idle, "debug": args.debug, "queue": args.queue,
                       **({"lookup_id": args.message_id} if args.message_id is not None else {}),
                       **({"delivery": args.delivery} if args.delivery is not None else {}),
                       **({"create_options": options} if options else {}),
                       **({"reuse": True} if args.reuse else {}),
                       **({"software": args.software} if args.software else {})}
        result = run(request)
        print(json.dumps(result, ensure_ascii=ascii_only), flush=True)
        return 2 if request.get("mode") in {"check", "attach-codex"} and result.get("state") == "not_ready" else 0
    except BridgeError as error:
        if isinstance(error, TargetChoice):
            print(json.dumps({"state": "not_sent", "to": request.get("to", ""),
                              "error": str(error), "code": error.code,
                              **({"choices": error.choices} if error.choices else {})},
                             ensure_ascii=ascii_only), flush=True)
            return 2
        text = str(error)
        if isinstance(error, SendInputError):
            target = request.get("to") or args.to
            excerpt = message_summary(request.get("text")).encode("utf-8", errors="replace").decode("utf-8")
            summary = failure_text(target, excerpt, error.state) if target else "发送失败。"
            text = summary + text + "。"
        elif isinstance(request, dict) and request.get("_message_mode") and request.get("mode", "send") == "send" and not request.get("debug"):
            text = failure_text(request.get("to", ""), request.get("text", ""), error.state)
        print(json.dumps({"state": error.state, "error": text}, ensure_ascii=ascii_only), flush=True)
        return 2
    except Exception as error:
        # Do not echo SDK logs, temporary credentials, or full native errors.
        text = "配置或连接检查失败（" + type(error).__name__ + "）"
        if isinstance(request, dict) and request.get("_message_mode") and request.get("mode", "send") == "send" and not request.get("debug"):
            text = failure_text(request.get("to", ""), request.get("text", ""))
        print(json.dumps({"state": "not_sent", "error": text},
                         ensure_ascii=ascii_only), flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
