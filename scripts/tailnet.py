"""Tailscale device identities and discovery for the native chat backend."""

import ipaddress
import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from send import BridgeError


DEFAULT_PORT = 18444
PEERS_PATH = "/collaboration/tailnet"
DEVICE_PATTERN = re.compile(r"ts-[A-Za-z0-9_-]{1,80}\Z")
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


def enabled(local):
    return local.get("network", {}).get("mode") == "tailnet"


def software_names(values):
    from access_policy import valid_native_software
    if not isinstance(values, list) or not all(valid_native_software(value) for value in values):
        raise ValueError("设备软件目录格式无效")
    return sorted(set(values))


def wire_device(stable_id):
    if not isinstance(stable_id, str) or not DEVICE_PATTERN.fullmatch("ts-" + stable_id):
        raise BridgeError("Tailscale 没有返回有效的设备编号")
    return "ts-" + stable_id


def dns_name(value):
    if not isinstance(value, str):
        raise BridgeError("Tailscale 设备缺少完整名称")
    name = value.rstrip(".").lower()
    labels = name.split(".")
    if len(name) > 253 or len(labels) != 4 or labels[-2:] != ["ts", "net"] or not all(
        DNS_LABEL.fullmatch(label) for label in labels
    ):
        raise BridgeError("Tailscale 设备名称格式不正确")
    return name


def port_for(local):
    value = local.get("network", {}).get("tailnet_port", DEFAULT_PORT)
    if type(value) is not int or not 1 <= value <= 65535:
        raise BridgeError("协作入口的 Tailscale 端口无效")
    return value


def executable():
    if os.name == "nt":
        installed = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Tailscale" / "tailscale.exe"
        if installed.is_file():
            return str(installed)
    command = shutil.which("tailscale")
    if not command:
        raise BridgeError("本机找不到 Tailscale 客户端")
    return command


def _command(*args):
    try:
        result = subprocess.run(
            [executable(), *args], capture_output=True, check=True, timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if len(result.stdout) > 4 * 1024 * 1024:
            raise ValueError("large result")
        data = json.loads(result.stdout)
        if not isinstance(data, dict):
            raise ValueError("invalid result")
        return data
    except PermissionError:
        # A confined command line cannot capture a child's pipes, so the
        # Tailscale client is unreachable from inside such a session.
        raise BridgeError("受限沙箱拿不到 Tailscale 客户端；在 DSH 里改用 a2a_send 工具"
                          "（由宿主进程执行），不要为此放开会话权限") from None
    except (OSError, ValueError, subprocess.SubprocessError):
        raise BridgeError("本机后台无法查询 Tailscale 客户端") from None


def read_status():
    return _command("status", "--json")


def whois(socket_address):
    return _command("whois", "--json", "--proto=tcp", socket_address)


@dataclass(frozen=True)
class Node:
    device: str
    name: str
    online: bool


def status_nodes(payload):
    if payload.get("BackendState") != "Running" or not isinstance(payload.get("Self"), dict):
        raise BridgeError("请先让本机 Tailscale 连入私网")
    personal = payload["Self"]
    self_node = Node(wire_device(personal.get("ID")), dns_name(personal.get("DNSName")), True)
    suffix = self_node.name.partition(".")[2]
    peers = payload.get("Peer") or {}
    if not isinstance(peers, dict):
        raise BridgeError("Tailscale 设备状态格式不正确")
    nodes = {self_node.device: self_node}
    for peer in peers.values():
        if not isinstance(peer, dict) or peer.get("ShareeNode") is True:
            continue
        try:
            node = Node(wire_device(peer.get("ID")), dns_name(peer.get("DNSName")), peer.get("Online") is True)
        except BridgeError:
            continue
        if node.name.partition(".")[2] == suffix:
            nodes.setdefault(node.device, node)
    return self_node, nodes


class Authority:
    """Resolve the real TCP peer through tailscaled's private forwarding table."""

    def __init__(self, local, reader=read_status, resolver=whois, clock=time.monotonic):
        self.reader, self.resolver, self.clock = reader, resolver, clock
        self.port, self._lock = port_for(local), threading.Lock()
        self.self_node, self._nodes = status_nodes(self.reader())
        self._updated = self.clock()
        if local.get("device_id") != self.self_node.device:
            raise BridgeError("协作包记录的设备与当前 Tailscale 节点不匹配")

    @property
    def origin(self):
        return f"https://{self.self_node.name}:{self.port}"

    def contains(self, device_id):
        return device_id in self._nodes

    def names(self, device_ids):
        nodes = self._nodes
        return {device: nodes[device].name for device in device_ids if device in nodes}

    def _refresh(self):
        with self._lock:
            if self.clock() - self._updated < 5:
                return
            try:
                current, nodes = status_nodes(self.reader())
                if current != self.self_node:
                    raise BridgeError("Tailscale 节点已经变化，请重新启动协作后台")
            except BridgeError:
                self._nodes = {}
                raise
            self._nodes, self._updated = nodes, self.clock()

    def authenticate(self, client, host):
        if not isinstance(client, (list, tuple)) or len(client) != 2:
            return None
        address, port = client
        if host != f"{self.self_node.name}:{self.port}" or type(port) is not int or not 1 <= port <= 65535:
            return None
        try:
            ip = ipaddress.ip_address(address)
            if not ip.is_loopback:
                return None
            self._refresh()
            endpoint = f"[{ip}]:{port}" if ip.version == 6 else f"{ip}:{port}"
            node = self.resolver(endpoint).get("Node")
            if not isinstance(node, dict) or node.get("Sharer"):
                return None
            device = wire_device(node.get("StableID"))
            expected = self._nodes.get(device)
            return device if expected and expected.name == dns_name(node.get("Name")) else None
        except (BridgeError, TypeError, ValueError):
            return None
