"""Use the installed authenticated broker, without copying its credentials."""
import base64
import importlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

import chat_address


class BridgeError(RuntimeError):
    def __init__(self, message, state="not_sent"):
        super().__init__(message)
        self.state = state


def parse_native_output(stdout):
    events = []
    for line in stdout.splitlines():
        if line.startswith('{"event":'):
            try:
                events.append(json.loads(line))
            except ValueError as error:
                raise BridgeError("原生回执格式不完整，请先核对原聊天", "uncertain") from error
    if len(events) != 1:
        raise BridgeError("原生接口未返回唯一回执，请先核对原聊天", "uncertain")
    event = events[0]
    if event["event"] == "error":
        raise BridgeError(event.get("error", "原生接口失败"), event.get("state", "uncertain"))
    if event["event"] != "result" or not isinstance(event.get("result"), dict):
        raise BridgeError("原生回执格式已变化，请先核对原聊天", "uncertain")
    return event["result"]


def _host_device_id(config_dir):
    # The installed WorkBuddy profile owns this identifier.
    try:
        with (Path(config_dir) / "device-id").open(encoding="utf-8-sig") as device_file:
            device_id = device_file.read(257).strip()
    except (OSError, ValueError) as error:
        raise BridgeError("WorkBuddy 未提供本机设备标识，请检查软件是否已启动") from error
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", device_id):
        raise BridgeError("WorkBuddy 本机设备标识格式不受支持")
    return device_id


def _host_routes(ipc, host_device):
    routes = []
    with ipc.connect(client_id="ai-collaboration", client_kind="cli") as client:
        pipe = client.get_pipe("wb.request")

        def fetch(method, path, body=None):
            request = {"method": method, "path": path}
            if body is not None:
                request["body_b64"] = base64.b64encode(json.dumps(body).encode()).decode()
            response = pipe.invoke("http.fetch", request, timeout=30)
            status = response.get("status")
            if status != 200:
                # An expired or absent app login answers with an HTTP status, so
                # report the code instead of failing on an empty body.
                raise BridgeError("WorkBuddy 授权接口不可用（HTTP %s），请检查软件登录状态" % status)
            try:
                result = json.loads(base64.b64decode(response.get("body_b64") or ""))
            except ValueError:
                raise BridgeError("WorkBuddy 授权接口返回无法解析的内容") from None
            if not isinstance(result, dict) or result.get("code") != 0:
                raise BridgeError("WorkBuddy 授权接口拒绝请求，请检查软件登录状态")
            return result["data"]

        accounts = fetch("GET", "/console/accounts")["accounts"]
        user_ids = list(dict.fromkeys(account["uid"] for account in accounts
                                      if isinstance(account.get("uid"), str) and account["uid"]))
        if not user_ids:
            raise BridgeError("WorkBuddy 当前没有可用的登录账号")
        devices = fetch("GET", "/console/as/conversation-sync/devices/online")["devices"]
        matches = [device for device in devices if isinstance(device.get("deviceId"), str)
                   and device["deviceId"].casefold() == host_device.casefold()]
        if len(matches) != 1 or not matches[0].get("onlineFlag") or matches[0].get("remoteViewFlag") != 1:
            raise BridgeError("本机 WorkBuddy 离线或既有远程通道不可用")
        device = matches[0]
        target = device["deviceId"]
        for user_id in user_ids:
            client_id = str(uuid.uuid4())
            try:
                credentials = fetch("POST", "/edge-cloud/credentials", {
                    "userId": user_id,
                    "deviceId": client_id,
                    "clientType": "desktop",
                    "deviceName": "AI collaboration",
                    "useDefaultScopes": True,
                    "scopes": ["executor:" + target],
                    "chSdkVersion": device.get("chSdkVersion") or "2.3.1",
                    "appVersion": device.get("appVersion") or "5.9.3",
                })
            except BridgeError:
                if len(user_ids) == 1:
                    raise
                continue
            routes.append({"deviceId": target, "clientId": client_id, "userId": user_id,
                           "credentials": credentials})
    if not routes:
        raise BridgeError("WorkBuddy 当前登录暂未建立本机连接")
    return routes


def _run_native(local, request):
    try:
        timeout = 5 if request.get("observeStatus") else max(90, request["waitIdle"] + 100)
        process = subprocess.run(
            [local["node"], str(Path(__file__).with_name("workbuddy_sync.cjs"))],
            input=json.dumps(request), capture_output=True, text=True,
            encoding="utf-8", timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise BridgeError("原生接口超时，先核对原聊天，未自动重发", "uncertain") from error
    result = parse_native_output(process.stdout)
    # The唯一回执 is printed only after the native operation settles. Node can still
    # abort inside its own exit while closing WorkBuddy SDK handles on Windows, so a
    # late abnormal code must not turn a published outcome into an unknown one. A
    # process that died before publishing anything fails in parse_native_output.
    return result


def _route_operation(local, request, routes):
    if len(routes) == 1:
        return _run_native(local, {**request, **routes[0]})
    mode = request["mode"]
    if mode == "create_chat":
        raise BridgeError("WorkBuddy 未明确新聊天使用的账号，未创建")
    listing = mode == "find_chats"
    probe = {key: request[key] for key in ("sdkFile", "conversationId")}
    probe.update(mode="find_chats" if listing else "status", waitIdle=0)
    if listing:
        probe["query"] = request["query"]
    elif mode == "status" and request.get("observeStatus"):
        probe.update(observeStatus=True, messageId=request.get("messageId"))
    verified = []
    for route in routes:
        try:
            report = _run_native(local, {**probe, **route})
        except BridgeError:
            # A read-only probe may fail on an account that cannot see the chat.
            continue
        if listing:
            valid = isinstance(report.get("chats"), list)
        else:
            state = report.get("state")
            valid = isinstance(state, str) and bool(state) and state not in {"not_sent", "uncertain"}
        if valid:
            verified.append((route, report))
    if not verified:
        raise BridgeError("WorkBuddy 当前登录未能核验目标原聊天或目录")
    if listing:
        return {"chats": [chat for _, result in verified for chat in result["chats"]],
                "complete": len(verified) == len(routes) and all(
                    result.get("complete") is True for _, result in verified)}
    if len(verified) != 1:
        raise BridgeError("WorkBuddy 多个账号返回同一原聊天，无法唯一核验")
    route, result = verified[0]
    if mode == "status":
        return result
    # Only the matching account receives the payload and the one-use permit.
    return _run_native(local, {**request, **route})


def install_root(local):
    """Accept both flat and versioned WorkBuddy installs; never guess a version."""
    configured = Path(local.get("workbuddy_install") or ".")
    if (configured / "resources").is_dir():
        return configured
    try:
        candidates = [item for item in (configured / "versions").iterdir()
                      if (item / "resources").is_dir()]
    except OSError:
        return configured
    if not candidates:
        return configured

    def order(path):
        return tuple(int(part) if part.isdigit() else -1 for part in path.name.split("."))
    return max(candidates, key=order)


def _database_path(config_dir):
    """The app's own database; the configured profile is the folder holding it."""
    folder = Path(config_dir)
    direct = folder / "workbuddy.db"
    if direct.is_file():
        return direct
    return folder.parent / "workbuddy.db"


def projects(local):
    """WorkBuddy's own project list, read without writing to its database.

    A project is a folder: the app keeps every opened folder in `workspaces` and
    stamps it on each chat as `cwd`. Reading it is the only way to turn a name a
    person would say ("哥德巴赫猜想") into the folder the app would use.
    """
    database = _database_path(local["workbuddy_config"])
    if not database.is_file():
        return []
    import sqlite3
    try:
        connection = sqlite3.connect("file:%s?mode=ro&immutable=1" % database.as_posix(), uri=True)
    except sqlite3.Error:
        return []
    try:
        rows = connection.execute(
            "select path from workspaces where path is not null order by last_opened_at desc").fetchall()
    except sqlite3.Error:
        return []
    finally:
        connection.close()
    return [row[0].replace("/", os.sep) for row in rows if isinstance(row[0], str) and row[0]]


def resolve_project(local, wanted):
    """Turn a project name or folder into the folder WorkBuddy records for it."""
    known = projects(local)
    if not known:
        raise BridgeError("读取不到 WorkBuddy 的项目列表，无法确定新聊天位置")
    text = wanted.strip().rstrip("\\/")
    # The app stores forward slashes; a person types whichever separator is at
    # hand, so compare folder spellings rather than raw strings.
    text = text.replace("/", os.sep).replace("\\", os.sep)
    folded = text.casefold()
    direct = [path for path in known if path.rstrip("\\/").casefold() == folded]
    if direct:
        return direct[0]
    by_name = [path for path in known
               if Path(path).name.casefold() == folded]
    if len(by_name) == 1:
        return by_name[0]
    if len({path.rstrip("\\/").casefold() for path in by_name}) > 1:
        raise BridgeError("WorkBuddy 有多个同名项目，请改用完整路径：%s" % "、".join(known[:5]))
    raise BridgeError("WorkBuddy 没有名为 %s 的项目；已有：%s"
                      % (wanted, "、".join(sorted(Path(path).name for path in known)[:8])))


def project_chats(local, folder):
    """Active chats the app recorded in this folder, newest first.

    WorkBuddy keeps a chat's folder as its `cwd`; a project is only that folder.
    """
    database = _database_path(local["workbuddy_config"])
    if not database.is_file():
        return []
    import sqlite3
    try:
        connection = sqlite3.connect("file:%s?mode=ro&immutable=1" % database.as_posix(), uri=True)
    except sqlite3.Error:
        return []
    wanted = folder.replace("\\", "/").rstrip("/").casefold()
    try:
        rows = connection.execute(
            "select id, title, cwd from sessions where deleted_at is null "
            "and status = 'active' order by coalesce(last_activity_at, created_at) desc").fetchall()
    except sqlite3.Error:
        return []
    finally:
        connection.close()
    chats = []
    for chat_id, title, cwd in rows:
        if not isinstance(chat_id, str) or not isinstance(cwd, str):
            continue
        if cwd.replace("\\", "/").rstrip("/").casefold() != wanted:
            continue
        chats.append((chat_id, title if isinstance(title, str) else ""))
    return chats


def _chat_folder(local, conversation_id):
    """Which folder the app actually recorded for a chat; None when unknown."""
    database = _database_path(local["workbuddy_config"])
    if not database.is_file():
        return None
    import sqlite3
    try:
        connection = sqlite3.connect("file:%s?mode=ro&immutable=1" % database.as_posix(), uri=True)
    except sqlite3.Error:
        return None
    try:
        row = connection.execute("select cwd from sessions where id = ?",
                                 (conversation_id,)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        connection.close()
    return row[0].replace("/", os.sep) if row and isinstance(row[0], str) else None


def invoke(local, peer, mode, text="", message_id=None, wait_idle=0, permit=None, query="", *, observe=False):
    from delivery_ticket import managed_pc
    if mode not in {"send", "status", "find_chats", "create_chat"}:
        raise BridgeError("WorkBuddy 不支持该原生操作")
    creating = mode == "create_chat"
    permit_creates = isinstance(permit, dict) and permit.get("operation") == "create_chat"
    if creating != permit_creates:
        raise BridgeError("新建原聊天须使用创建专用操作与一次性许可")
    if creating:
        from host_adapters import ChatRef
        if (local.get("platform") == "minis" or not chat_address.enabled(local)
                or ChatRef.from_peer(peer).device_id != local.get("device_id")
                or peer.get("software") != "workbuddy"
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", peer.get("conversation_id", ""))
                or not isinstance(message_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,200}", message_id)):
            raise BridgeError("WorkBuddy 新建需要本设备 v2 原生地址与有效的预分配编号")
        from message_delivery import encode_payload
        try:
            payload = json.loads(text)
        except (TypeError, ValueError) as error:
            raise BridgeError("新建原聊天的首条业务消息格式不正确") from error
        encode_payload(payload)
    if mode == "find_chats" and (not isinstance(query, str) or len(query) > 200):
        raise BridgeError("聊天标题查询须为不超过 200 字的文字")
    guarded = creating or local.get("platform") != "minis" and mode == "send" and (
        managed_pc(local) or local.get("a2a", {}).get("message_delivery") is True
        or chat_address.enabled(local))
    if guarded and (not isinstance(permit, dict) or not isinstance(permit.get("ticket"), str)):
        raise BridgeError("原生投递需要后台签发的一次性许可")
    install = install_root(local)
    sdk_file = install / "resources/app.asar.unpacked/resources/extensions/edge-sync/server/index.cjs"
    library = install / "resources/app.asar.unpacked/resources/plugins/workbuddy-builtin/skills/library"
    if not sdk_file.is_file() or not (library / "workbuddy_ipc/__init__.py").is_file():
        raise BridgeError("WorkBuddy 安装路径或内置接口不匹配，请重新检查本机配置")
    config_dir = local["workbuddy_config"]
    os.environ["WORKBUDDY_CONFIG_DIR"] = config_dir
    sys.path.insert(0, str(library))
    ipc = importlib.import_module("workbuddy_ipc")
    try:
        routes = _host_routes(ipc, _host_device_id(config_dir))
    except Exception as error:
        if type(error) is not getattr(ipc, "NotWorkBuddyEnv", None):
            raise
        raise BridgeError("WorkBuddy 本机连接未就绪，请核对软件是否正在运行") from error
    request = {
        "sdkFile": str(sdk_file),
        "conversationId": peer.get("conversation_id"),
        "mode": mode,
        "text": text,
        "messageId": message_id,
        "confirmDelivery": (local.get("a2a", {}).get("message_delivery") is True
                            or chat_address.enabled(local)),
        "waitIdle": wait_idle,
    }
    if mode == "find_chats":
        request["query"] = query
    if mode == "status" and observe:
        request["observeStatus"] = True
    if creating:
        # A new chat inherits the folder of a project the app already knows, so a
        # task does not land in the app's throwaway workspace instead.
        options = permit.get("create_options") if isinstance(permit, dict) else None
        wanted = options.get("workspace") if isinstance(options, dict) else None
        if isinstance(wanted, str) and wanted:
            request["workspacePath"] = str(resolve_project(local, wanted))
    if guarded:
        from host_adapters import ChatRef
        port = local.get("a2a", {}).get("port", 8788)
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise BridgeError("本机协作服务端口无效")
        request.update(managed=True, permit=permit, target=ChatRef.from_peer(peer).to_dict(), consumePort=port)
    return _route_operation(local, request, routes)


def find_chats(local, query=""):
    """Use the native paginated catalog; never call requests/inputHistory."""
    try:
        result = invoke(local, {}, "find_chats", query=query)
    except BridgeError as error:
        raise BridgeError("WorkBuddy 原生聊天目录未获确认") from error
    if (not isinstance(result.get("chats"), list)
            or not isinstance(result.get("complete"), bool)):
        raise BridgeError("WorkBuddy 原生聊天目录格式不受支持")
    from host_adapters import ChatRef
    chats = []
    seen = set()
    for item in result["chats"]:
        if not isinstance(item, dict) or not isinstance(item.get("title"), str):
            raise BridgeError("WorkBuddy 原生聊天目录条目格式不受支持")
        ref = ChatRef(local["device_id"], "workbuddy", item.get("id"))
        if ref.conversation_id in seen:
            continue
        seen.add(ref.conversation_id)
        if query.casefold() in item["title"].casefold():
            chats.append({**ref.to_dict(), "title": item["title"]})
    directory = {"chats": chats, "complete": result["complete"]}
    if result["complete"] is False:
        directory["reason"] = "WorkBuddy 原生目录报告部分结果或分页未能完整结束，明确编号可单独核验"
    return directory
