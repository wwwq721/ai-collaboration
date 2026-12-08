"""Bounded local client for the DSH collaboration bridge.

The bridge is a DSH Host plugin; this module only speaks its versioned local
HTTP protocol. Credentials stay in a private file and never enter a URL, log,
exception body or public package. Every operation is loopback-only.
"""
import json
import os
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from workbuddy import BridgeError


PROTOCOL = 1
MAX_RESPONSE = 2 * 1024 * 1024
DEFAULT_TIMEOUT = 30.0


def _data_home():
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base)
    return Path.home() / ".local" / "share"


def default_token_file():
    return _data_home() / "ai-collaboration" / "dsh-bridge.token"


def default_state_file():
    return _data_home() / "ai-collaboration" / "dsh-bridge.json"


def _read_text(path, limit=8192):
    try:
        path = Path(path).expanduser()
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
    except OSError:
        return None
    if len(data) > limit:
        return None
    try:
        return data.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        return None


def published_state(path=None):
    """Read the bridge's own registration; the plugin is the only address source."""
    text = _read_text(path or default_state_file(), limit=65536)
    if not text:
        return None
    try:
        document = json.loads(text)
    except ValueError:
        return None
    if not isinstance(document, dict):
        return None
    return document


def _loopback(hostname):
    if not hostname:
        return False
    hostname = hostname.lower()
    if hostname in {"localhost", "::1"}:
        return True
    parts = hostname.split(".")
    return len(parts) == 4 and parts[0] == "127" and all(
        part.isdigit() and 0 <= int(part) <= 255 for part in parts)


def _bounded_timeout(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.5 <= value <= 120:
        return DEFAULT_TIMEOUT
    return float(value)


class DshTransport:
    """One configured bridge; construction performs no I/O beyond reading files."""

    def __init__(self, *, root=None, state_file=None, token_file=None, timeout=None):
        self.root = Path(root) if root is not None else None
        self.timeout = _bounded_timeout(DEFAULT_TIMEOUT if timeout is None else timeout)
        state = published_state(state_file)
        if not state:
            raise BridgeError("DSH 桥尚未登记，请先在本机启用 DSH 协作桥插件，未发送")
        if state.get("protocol") != PROTOCOL:
            raise BridgeError("DSH 桥协议版本与本包不匹配，未发送")
        self.base_url = self._validated_base(state.get("base_url"))
        token = _read_text(token_file or default_token_file())
        self._token = token if isinstance(token, str) and token.strip() else None

    @staticmethod
    def _validated_base(value):
        if not isinstance(value, str) or len(value) > 2048:
            raise BridgeError("DSH 桥地址无效，未发送")
        parsed = urlsplit(value.strip())
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
                or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}):
            raise BridgeError("DSH 桥地址须是本机根地址，未发送")
        if not _loopback(parsed.hostname):
            raise BridgeError("DSH 桥只允许本机回环地址，未发送")
        return parsed.scheme + "://" + parsed.netloc

    def _token_or_fail(self):
        if not self._token:
            raise BridgeError("DSH 桥令牌尚未配置，未发送")
        return self._token

    def _request(self, method, path, payload=None):
        token = self._token_or_fail()
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf8")
            if len(body) > 65536 * 6 + 16384:
                raise BridgeError("DSH 桥请求超过上限，未发送")
        headers = {"Accept": "application/json", "X-Collab-Token": token}
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = Request(self.base_url + path, data=body, headers=headers, method=method)
        opener = build_opener(ProxyHandler({}), _NoRedirect())
        try:
            with opener.open(request, timeout=self.timeout) as response:
                data = response.read(MAX_RESPONSE + 1)
        except HTTPError as error:
            _raise_http(error)
        except (URLError, TimeoutError, OSError) as error:
            ambiguous = method == "POST" and path.endswith(("/messages", "/sessions"))
            raise BridgeError(
                "DSH 桥不可达，未确认本次投递" if ambiguous else "DSH 桥不可达，未执行本次操作",
                "uncertain" if ambiguous else "not_sent",
            ) from error
        if len(data) > MAX_RESPONSE:
            raise BridgeError("DSH 桥响应超过上限，未确认本次结果", "uncertain")
        try:
            value = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as error:
            raise BridgeError("DSH 桥返回了无法识别的结果，未确认本次投递", "uncertain") from error
        if not isinstance(value, dict):
            raise BridgeError("DSH 桥返回格式不正确，未确认本次投递", "uncertain")
        if value.get("ok") is False:
            state = value.get("state")
            raise BridgeError(str(value.get("error") or "DSH 桥拒绝了本次操作"),
                              state if state in {"not_sent", "uncertain"} else "not_sent")
        return value

    def health(self):
        value = self._request("GET", "/collab/dsh/v1/health")
        if value.get("protocol") != PROTOCOL:
            raise BridgeError("DSH 桥协议版本与本包不匹配，未发送")
        return value

    def sessions(self, query=""):
        if not isinstance(query, str) or len(query) > 200:
            raise BridgeError("DSH 聊天标题查询须为不超过 200 字的文字")
        path = "/collab/dsh/v1/sessions"
        if query:
            path += "?query=" + quote(query, safe="")
        value = self._request("GET", path)
        chats = value.get("chats")
        if not isinstance(chats, list) or type(value.get("complete")) is not bool:
            raise BridgeError("DSH 聊天目录格式不正确")
        result = []
        for item in chats:
            if not isinstance(item, dict) or not isinstance(item.get("sessionId"), str):
                raise BridgeError("DSH 聊天目录条目格式不正确")
            result.append({
                "sessionId": item["sessionId"],
                "title": item.get("title") if isinstance(item.get("title"), str) else "",
                "running": item.get("running") if isinstance(item.get("running"), bool) else None,
                **({"cwd": item["cwd"]} if isinstance(item.get("cwd"), str) else {}),
            })
        return {"chats": result, "complete": value["complete"]}

    def session(self, session_id):
        if not isinstance(session_id, str) or not session_id or len(session_id) > 200:
            raise BridgeError("DSH 原聊天编号无效")
        return self._request("GET", "/collab/dsh/v1/sessions/" + quote(session_id, safe=""))

    def send(self, message_id, session_id, text, source, mode="queue"):
        if mode not in {"queue", "steer"}:
            raise BridgeError("DSH 投递方式无效")
        value = self._request("POST", "/collab/dsh/v1/messages", {
            "messageId": message_id,
            "sessionId": session_id,
            "text": text,
            "source": source,
            "mode": mode,
        })
        if value.get("state") not in {"accepted", "queued"}:
            raise BridgeError("DSH 桥未返回有效收件状态，未确认本次投递", "uncertain")
        return value

    def create(self, message_id, text, source, cwd=None, agent_preset=None, *, workspace=None, permission=None,
               model=None):
        """Create one ordinary Session in the Host and optionally send the first letter."""
        if not isinstance(message_id, str) or not message_id or len(message_id) > 200:
            raise BridgeError("DSH 新建聊天需要有效的唯一消息号")
        if not isinstance(text, str) or not text.strip():
            raise BridgeError("正文不能为空")
        payload = {"messageId": message_id, "text": text, "source": source}
        payload.update({key: value for key, value in (("cwd", cwd), ("agentPreset", agent_preset),
                        ("workspace", workspace), ("permission", permission), ("model", model)) if value is not None})
        value = self._request("POST", "/collab/dsh/v1/sessions", payload)
        session_id = value.get("sessionId")
        try:
            bare = session_id.removeprefix("session-")
            if str(uuid.UUID(bare)) != bare:
                raise ValueError("noncanonical DSH session ID")
        except (AttributeError, ValueError) as error:
            raise BridgeError("DSH 桥没有返回新建聊天的有效编号，未确认本次投递", "uncertain") from error
        if value.get("state") not in {"created", "accepted", "queued"}:
            raise BridgeError("DSH 桥未返回有效新建状态，未确认本次投递", "uncertain")
        return {"sessionId": session_id, "state": value["state"],
                "nativeId": value.get("nativeId") or message_id}


def _raise_http(error):
    code = error.code
    problem = None
    try:
        if code == 409:
            details = json.loads(error.read(4096))
            if isinstance(details, dict):
                problem = details.get("error")
    except (AttributeError, OSError, ValueError):
        pass
    finally:
        try:
            error.close()
        except (OSError, ValueError):
            pass
    if code in {401, 403}:
        raise BridgeError("DSH 桥令牌不匹配或已失效，未发送") from error
    if code == 404:
        raise BridgeError("DSH 原聊天不存在或已归档，未发送") from error
    if code == 409:
        if problem == "subagent-session":
            raise BridgeError("DSH 子代理会话不是原聊天，未发送") from error
        raise BridgeError("DSH 原聊天当前不可接纳该消息，未发送") from error
    if 400 <= code < 500:
        raise BridgeError("DSH 桥拒绝了本次请求，未发送") from error
    raise BridgeError("DSH 桥暂时不可用，未确认本次投递", "uncertain") from error


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None
