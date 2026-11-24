"""Reversible original-chat addresses. No chat registration, credentials or I/O."""
from collections.abc import Mapping
from urllib.parse import quote, unquote


ORIGIN_HEADER = "X-Collaboration-Origin"
NATIVE_PATH = "/native/v2"
NATIVE_SKILL_ID = "native-chat-v2"
_FIELDS = ("device_id", "software", "conversation_id")
MAX_ADDRESS_LENGTH = 8192  # All three 200-character native identifiers, even percent-encoded Unicode.


def uses_upstream(local):
    """Route via an explicitly configured upstream, independently of host OS.

    This selects sending and read-only queries. It grants no native receiving
    permission or replacement for a desktop's local one-use delivery bridge.
    URL syntax and HTTPS are still checked when native_url is constructed.
    """
    network = local.get("network", {})
    return isinstance(network, Mapping) and isinstance(network.get("base_url"), str) and bool(network["base_url"].strip())


def _network_protocol_only(local):
    """Preserve an unpaired install's declaration without inventing a route."""
    network, a2a = local.get("network", {}), local.get("a2a", {})
    return (isinstance(network, Mapping) and "native_chat_protocol" in network
            and (not isinstance(a2a, Mapping) or "native_chat_protocol" not in a2a))


def enabled(local):
    """The device's protocol version, never a per-chat permission switch."""
    section = "network" if uses_upstream(local) or _network_protocol_only(local) else "a2a"
    value = local.get(section, {}).get("native_chat_protocol")
    return type(value) is int and value == 2


def ref_dict(peer):
    # Lazy imports keep this shared format usable by policy and host adapters.
    from access_policy import chat_ref
    if hasattr(peer, "to_dict"):
        peer = peer.to_dict()
    if isinstance(peer, Mapping):
        peer = dict(peer)
        if peer.get("software") == "a2a" and peer.get("host_software"):
            peer["software"] = peer["host_software"]
    return dict(zip(_FIELDS, chat_ref(peer)))


def to_address(peer):
    ref = ref_dict(peer)
    return "chat://" + "/".join(quote(ref[key], safe="") for key in _FIELDS)


def from_address(address):
    if (not isinstance(address, str) or not address.startswith("chat://")
            or len(address) > MAX_ADDRESS_LENGTH
            or any(ord(char) <= 32 for char in address)):
        raise ValueError("原聊天地址须为 chat://设备/软件/会话编号")
    parts = address[len("chat://"):].split("/")
    if len(parts) != 3 or any(not part or "?" in part or "#" in part for part in parts):
        raise ValueError("原聊天地址不完整或包含未编码字符")
    try:
        decoded = [unquote(part, encoding="utf-8", errors="strict") for part in parts]
    except UnicodeError as error:
        raise ValueError("原聊天地址编码无效") from error
    ref = ref_dict(decoded)
    # One canonical encoding avoids alternate interpretations of %, slash or @.
    if to_address(ref) != address:
        raise ValueError("原聊天地址不是程序生成的完整地址")
    return ref


def peer_from_ref(ref, alias=None):
    peer = ref_dict(ref)
    if alias is not None and (not isinstance(alias, str) or not alias):
        raise ValueError("原聊天别名无效")
    return {**peer, "alias": alias or to_address(peer), "dynamic": True}


def source_headers(local, origin):
    return {ORIGIN_HEADER: to_address(origin)} if enabled(local) else {}


def parse_origin(value):
    return from_address(value)


def conversation_label(value, peer=None):
    """A legacy short name or a reversible reply address, not an access list."""
    if isinstance(value, str) and value.startswith("chat://"):
        ref = from_address(value)
        if peer is not None and ref != ref_dict(peer):
            raise ValueError("来源对话地址与真实来源不匹配")
        return value
    from access_policy import registration_alias
    return registration_alias(value)


def native_url(local):
    if uses_upstream(local):
        from urllib.parse import urlsplit
        base = local.get("network", {}).get("base_url", "")
        parsed = urlsplit(base)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username
                or parsed.password or parsed.query or parsed.fragment):
            raise ValueError("需要已配对的完整 HTTPS 后台地址")
        return base.rstrip("/") + NATIVE_PATH
    if _network_protocol_only(local):
        raise ValueError("上游尚未完成 HTTPS 地址配对")
    port = local.get("a2a", {}).get("port", 8788)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("本机协作端口无效")
    return "http://127.0.0.1:" + str(port) + NATIVE_PATH
