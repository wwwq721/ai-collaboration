"""Managed routing and source-bound credentials; never logs credentials."""
import json
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request, ProxyHandler, HTTPRedirectHandler, build_opener

from workbuddy import BridgeError
from delivery_ticket import managed
from chat_address import enabled, ref_dict, to_address, native_url, source_headers, uses_upstream


def _same_chat(left, right):
    return all(left.get(k) == right.get(k) for k in ("device_id", "software", "conversation_id"))


def source_alias(peers, origin):
    from host_adapters import _peer_values
    matches = [p for p in _peer_values(peers) if _same_chat(p, origin)
               and p.get("enabled", True) is True]
    if len(matches) != 1:
        raise BridgeError("发件原聊天尚未唯一绑定")
    return matches[0]["alias"]


def _token_at(tokens, alias):
    if not isinstance(tokens, dict):
        return None
    matches = [v for k, v in tokens.items() if isinstance(k, str) and k.casefold() == alias.casefold()]
    return matches[0] if len(matches) == 1 and isinstance(matches[0], str) and matches[0] else None


def source_token(local, peers, origin, destination=None):
    if enabled(local):
        ref = ref_dict(origin)
        if ref["device_id"] != local.get("device_id"):
            raise BridgeError("发件来源不属于本设备")
        if local.get("network", {}).get("mode") == "tailnet":
            from tailnet_client import backend_for_url
            if destination is None:
                raise BridgeError("Tailscale 发信需要已选定的后台地址")
            if backend_for_url(local, destination) is not None:
                return None
            value = local.get("a2a", {}).get("tokens", {}).get("local")
            if not isinstance(value, str) or not value:
                raise BridgeError("本机协作后台尚未初始化")
            return value
        try:
            native_url(local)
        except (TypeError, ValueError) as error:
            raise BridgeError("本设备尚未完成有效的协作地址配对，未发送") from error
        if uses_upstream(local):
            token = local.get("network", {}).get("token")
        else:
            config = local.get("a2a", {})
            token = config.get("device_tokens", {}).get(local["device_id"])
            token = token or config.get("tokens", {}).get("local")
        if not isinstance(token, str) or not token:
            raise BridgeError("本设备尚未配对，未发送")
        return token
    alias = source_alias(peers, origin)
    config = local.get("network", {}) if uses_upstream(local) else local.get("a2a", {})
    token = _token_at(config.get("chat_tokens"), alias)
    if not token and uses_upstream(local) and not config.get("chat_tokens"):
        from host_adapters import _peer_values
        sources = [p for p in _peer_values(peers) if p.get("device_id") == local.get("device_id")
                   and p.get("enabled", True) is True and p.get("software") in {"minis", "codex", "workbuddy", "dsh"}]
        if len(sources) == 1 and _same_chat(sources[0], origin):
            token = config.get("token")
    if not isinstance(token, str) or not token:
        raise BridgeError("缺少绑定到发件原聊天的凭据，未发送")
    return token


def central_peer(local, peer):
    """Managed native chats use the existing central service's A2A route."""
    if enabled(local) and local.get("network", {}).get("mode") == "tailnet":
        from tailnet_client import native_url as tailnet_url
        if peer.get("software") == "a2a" or peer.get("transport") == "a2a":
            raise BridgeError("标准 A2A 伙伴须使用其独立接入入口")
        ref = ref_dict(peer)
        return {**peer, "software": "a2a", "host_software": ref["software"],
                "local_a2a": True, "native_chat": True, "url": tailnet_url(local, ref["device_id"])}
    if uses_upstream(local):
        base = local.get("network", {}).get("base_url", "")
        parsed = urlsplit(base)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise BridgeError("管理模式需要已配对的完整 HTTPS 后台地址")
    else:
        config = local.get("a2a", {})
        base = "http://127.0.0.1:" + str(config.get("port", 8788))
    expected = base.rstrip("/") + "/agents/" + quote(peer["alias"], safe="")
    native = (peer.get("software") != "a2a" and peer.get("transport") != "a2a")
    old_central = (peer.get("host_software") and peer.get("conversation_id")
                   and peer.get("url", "").rstrip("/") == expected)
    if enabled(local) and (native or old_central or peer.get("native_chat") is True):
        ref = ref_dict(peer)
        if (not uses_upstream(local) and ref["device_id"] != local.get("device_id")
                and ref["device_id"] not in local.get("a2a", {}).get("device_tokens", {})):
            raise BridgeError("目标设备尚未完成网络配对")
        return {**peer, "software": "a2a", "host_software": ref["software"],
                "local_a2a": True, "native_chat": True, "url": native_url(local)}
    if peer.get("software") == "a2a" or peer.get("transport") == "a2a":
        if peer.get("url", "").rstrip("/") == expected and peer.get("conversation_id"):
            return {**peer, "local_a2a": True}
        validate_external_peer(peer)
        return {**peer, "host_software": peer.get("host_software", peer["software"]),
                "software": "a2a", "local_a2a": True, "url": expected}
    if (not uses_upstream(local) and peer.get("device_id") != local.get("device_id")
            and peer.get("device_id") not in local.get("a2a", {}).get("device_tokens", {})):
        raise BridgeError("目标设备尚未完成网络配对")
    return {**peer, "host_software": peer["software"], "software": "a2a", "local_a2a": True,
            "url": expected}


def validate_external_peer(peer):
    """A verified original chat and URL are both required for central egress."""
    from host_adapters import ChatRef
    ChatRef.from_peer(peer)
    from access_policy import chat_ref
    if (peer.get("enabled", True) is not True or peer.get("verified") is not True
            or peer.get("verified_ref") != chat_ref(peer)
            or not (peer.get("transport") == "a2a" or peer.get("software") == "a2a")):
        raise BridgeError("外部 A2A 原聊天尚未核验")
    url = peer.get("url")
    verified = peer.get("verified_url")
    if not isinstance(url, str) or not isinstance(verified, str) or url.rstrip("/") != verified.rstrip("/"):
        raise BridgeError("外部 A2A 地址与已核验地址不符")
    parsed = urlsplit(url)
    try:
        valid_port = parsed.port is None or 1 <= parsed.port <= 65535
    except ValueError:
        valid_port = False
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or not valid_port):
        raise BridgeError("外部 A2A 需要已核验的完整 HTTPS 地址")
    return url.rstrip("/")


def validate_central(local, peer):
    if enabled(local) and peer.get("native_chat") is True:
        ref_dict(peer)
        if local.get("network", {}).get("mode") == "tailnet":
            from tailnet_client import backend_for_url
            url = peer.get("url", "")
            parsed = urlsplit(url)
            if not peer.get("local_a2a") or parsed.path != "/native/v2" or parsed.query or parsed.fragment:
                raise BridgeError("拒绝绕过私网原聊天后台的地址")
            backend_for_url(local, url)
            return
        if not peer.get("local_a2a") or peer.get("url", "").rstrip("/") != native_url(local):
            raise BridgeError("拒绝绕过已配对原聊天后台的地址")
        return
    base = (local.get("network", {}).get("base_url", "") if uses_upstream(local)
            else "http://127.0.0.1:" + str(local.get("a2a", {}).get("port", 8788)))
    expected = base.rstrip("/") + "/agents/" + quote(peer["alias"], safe="")
    if not peer.get("local_a2a") or peer.get("url", "").rstrip("/") != expected:
        raise BridgeError("管理模式拒绝绕过中央后台的 A2A 地址")
    if uses_upstream(local) and urlsplit(base).scheme != "https":
        raise BridgeError("管理模式需要已配对的完整 HTTPS 后台地址")


def local_request(local, path, payload, token=None, *, origin=None):
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if origin is not None:
        headers.update(source_headers(local, origin))
    url = "http://127.0.0.1:" + str(local.get("a2a", {}).get("port", 8788)) + path
    request = Request(url, data=json.dumps(payload).encode("utf8"), headers=headers, method="POST")
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=20) as response:
            data = response.read(65537)
        if len(data) > 65536:
            raise ValueError("response size")
        result = json.loads(data)
        if not isinstance(result, dict):
            raise ValueError("response shape")
        return result
    except Exception as error:
        ambiguous = path == "/collaboration/reply" and not (isinstance(error, HTTPError) and 400 <= error.code < 500)
        raise BridgeError("后台未确认本次操作，请核对原任务" if ambiguous else "后台不可达或拒绝本次操作，未发送",
                          "uncertain" if ambiguous else "not_sent") from error


def native_request(local, peers, origin, path, payload):
    """Bounded read-only discovery through the already paired device channel."""
    if not enabled(local) or path not in {"/collaboration/chats/find", "/collaboration/capabilities"}:
        raise BridgeError("当前后台尚未启用原生聊天查询协议")
    if local.get("network", {}).get("mode") == "tailnet":
        from tailnet_client import backend_for_url, native_url as tailnet_url, transport_for
        import httpx
        url = tailnet_url(local, payload["device_id"])
        base = url.rsplit("/native/v2", 1)[0]
        route = backend_for_url(local, url)
        token = source_token(local, peers, origin, destination=url)
        headers = {"Accept": "application/json", **source_headers(local, origin)}
        if token:
            headers["Authorization"] = "Bearer " + token
        options = {"transport": transport_for(route, sync=True)} if route else {}
        try:
            with httpx.Client(trust_env=False, follow_redirects=False, timeout=60, **options) as client:
                with client.stream("POST", base + path, headers=headers, json=payload) as response:
                    response.raise_for_status()
                    body = bytearray()
                    for part in response.iter_bytes(chunk_size=16384):
                        body.extend(part)
                        if len(body) > 1024 * 1024:
                            raise ValueError("directory size")
            result = json.loads(body)
            if not isinstance(result, dict):
                raise ValueError("directory shape")
            return result
        except (httpx.HTTPError, OSError, ValueError) as error:
            raise BridgeError("私网后台未确认软件的聊天目录或能力") from error
    token = source_token(local, peers, origin)
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
               "Accept": "application/json", **source_headers(local, origin)}
    base = native_url(local).rsplit("/native/v2", 1)[0]
    request = Request(base + path, data=json.dumps(payload).encode("utf8"), headers=headers, method="POST")
    try:
        if uses_upstream(local):
            from device_receiver import network_opener
            opener = network_opener(local)
        else:
            class NoRedirect(HTTPRedirectHandler):
                def redirect_request(self, *args, **kwargs):
                    return None
            opener = build_opener(ProxyHandler({}), NoRedirect())
        with opener.open(request, timeout=60) as response:
            data = response.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError("directory size")
        result = json.loads(data)
        if not isinstance(result, dict):
            raise ValueError("directory shape")
        return result
    except Exception as error:
        detail = ("未取得目标软件的聊天目录，请核对设备在线及适配能力；可改用明确原聊天地址"
                  if path == "/collaboration/chats/find" else "未取得目标软件的能力，请核对设备在线及适配能力")
        raise BridgeError(detail) from error
