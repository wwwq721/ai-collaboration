"""Find the current native chat backend for a Tailscale device."""

import json
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import httpx

from network_transport import PairedIPSyncTransport, PairedIPTransport, _ip, read_minis_devices
from send import BridgeError
from tailnet import DEVICE_PATTERN, PEERS_PATH, dns_name, enabled, port_for, read_status, software_names, status_nodes


def network_candidates(local):
    if local.get("platform") == "minis":
        raw = [(None, row.get("dnsName"), row.get("ips")) for row in read_minis_devices()
               if row.get("online") is True]
    else:
        status = read_status()
        self_node, nodes = status_nodes(status)
        if self_node.device != local.get("device_id"):
            raise BridgeError("协作包记录的设备与当前 Tailscale 节点不匹配")
        by_name = {node.name: node for node in nodes.values() if node.online}
        raw = []
        for row in (status["Self"], *(status.get("Peer") or {}).values()):
            if not isinstance(row, dict):
                continue
            try:
                name = dns_name(row.get("DNSName"))
            except BridgeError:
                continue
            node = by_name.get(name)
            if node:
                raw.append((node.device, name, row.get("TailscaleIPs")))
    result = {}
    conflicts = set()
    for expected, raw_name, addresses in raw:
        try:
            name = dns_name(raw_name)
            candidates = set()
            for address in addresses or ():
                try:
                    candidates.add(_ip(address))
                except BridgeError:
                    pass
            if len(candidates) != 1:
                continue
            entry = (expected, name, candidates.pop(), port_for(local))
            if name in result and result[name] != entry:
                conflicts.add(name)
            result[name] = entry
        except (BridgeError, TypeError):
            continue
    return [entry for name, entry in sorted(result.items()) if name not in conflicts]


def probe(candidate):
    expected, name, address, port = candidate
    base_url = f"https://{name}:{port}"
    try:
        # A cold Tailnet route can take several seconds to negotiate TLS.
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=8,
                          transport=PairedIPSyncTransport(name, port, address)) as client:
            with client.stream("GET", base_url + PEERS_PATH) as response:
                response.raise_for_status()
                raw = bytearray()
                for block in response.iter_bytes(chunk_size=8192):
                    raw.extend(block)
                    if len(raw) > 65536:
                        return None
                result = json.loads(raw)
        if not isinstance(result, dict) or result.get("protocol") != 2:
            return None
        device, caller = result.get("device_id"), result.get("caller_device_id")
        if not all(isinstance(value, str) and DEVICE_PATTERN.fullmatch(value) for value in (device, caller)):
            return None
        if expected is not None and device != expected:
            return None
        receivers = result.get("receivers")
        if not isinstance(receivers, dict) or not all(DEVICE_PATTERN.fullmatch(device) and isinstance(alias, str)
                                                     for device, alias in receivers.items()):
            return None
        software = result.get("software", {})
        if not isinstance(software, dict) or set(software) - {device, *receivers}:
            return None
        return {"device_id": device, "caller": caller, "name": name, "base_url": base_url,
                "alias": str(result.get("alias") or "")[:100], "ip": address, "receivers": receivers,
                "software": {key: software_names(names) for key, names in software.items()}}
    except (httpx.HTTPError, BridgeError, ValueError, OSError):
        return None


def discover(local, candidates=network_candidates, query=probe):
    with ThreadPoolExecutor(max_workers=8, thread_name_prefix="tailnet-discovery") as workers:
        online = [entry for entry in workers.map(query, candidates(local)) if entry]
    if not online:
        return []
    callers = {entry["caller"] for entry in online}
    own = local["device_id"] if local.get("platform") != "minis" else None
    if len(callers) != 1 or own is not None and callers != {own}:
        raise BridgeError("私网后台返回的本设备身份不一致")
    counts = {}
    for entry in online:
        device = entry["device_id"]
        counts[device] = counts.get(device, 0) + 1
    return [entry for entry in online if counts[entry["device_id"]] == 1]


def prepare(local):
    if not enabled(local):
        return local
    backends = discover(local)
    if local.get("platform") == "minis":
        if not backends:
            raise BridgeError("尚未发现同一 Tailscale 私网内的在线协作后台")
        local["device_id"] = backends[0]["caller"]
    local["_tailnet_backends"] = backends
    return local


def device_names(local):
    names = {local["device_id"]: {"本机", local["device_id"], local.get("tailnet_alias", "")}}
    for backend in local.get("_tailnet_backends", ()):
        device = backend["device_id"]
        names.setdefault(device, set()).update({device, backend["name"], backend["name"].split(".")[0], backend["alias"]})
        for receiver, full in backend["receivers"].items():
            names.setdefault(receiver, set()).update({receiver, full, full.split(".")[0]})
    return names


def resolve_device(local, name):
    if not enabled(local):
        return local["device_id"] if name == "本机" else name
    names = device_names(local)
    if name in names or DEVICE_PATTERN.fullmatch(name):
        return name
    matches = {device for device, aliases in names.items() if name.casefold() in {x.casefold() for x in aliases if x}}
    if len(matches) != 1:
        raise BridgeError("未确认唯一的 Tailscale 设备，请使用完整设备名称或编号")
    return matches.pop()


def backend_for(local, device):
    if device == local["device_id"] and local.get("platform") != "minis":
        return None
    backends = local.get("_tailnet_backends", ())
    own = next((entry for entry in backends if entry["device_id"] == device), None)
    if own:
        return own
    relay = next((entry for entry in backends if device in entry["receivers"]), None)
    if not relay:
        raise BridgeError("目标设备的协作后台或收件器尚未在线")
    return relay


def device_software(local, device, root):
    if device == local["device_id"]:
        from host_adapters import local_software_names
        return local_software_names(local, root)
    return backend_for(local, device).get("software", {}).get(device)


def native_url(local, device):
    from chat_address import NATIVE_PATH
    backend = backend_for(local, device)
    base = backend["base_url"] if backend else f"http://127.0.0.1:{local['a2a'].get('port', 8788)}"
    return base + NATIVE_PATH


def backend_for_url(local, url):
    parsed = urlsplit(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    for entry in local.get("_tailnet_backends", ()):
        if origin == entry["base_url"]:
            return entry
    if origin == f"http://127.0.0.1:{local.get('a2a', {}).get('port', 8788)}" and local.get("platform") != "minis":
        return None
    raise BridgeError("后台地址未经过 Tailscale 私网发现")


def transport_for(entry, *, sync=False):
    transport = PairedIPSyncTransport if sync else PairedIPTransport
    return transport(entry["name"], urlsplit(entry["base_url"]).port, entry["ip"])
