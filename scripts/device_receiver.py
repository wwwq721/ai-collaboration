"""Phone-side HTTPS long-poll receiver for A2A deliveries."""
import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import ipaddress
import inspect
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
import uuid

from workbuddy import BridgeError

ROOT = Path(__file__).resolve().parent.parent
RECEIPT_TTL = 86400
MAX_RECEIPTS = 5000
MAX_RESPONSE = 1024 * 1024
MAINTENANCE_INTERVAL = 60


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _PairedOpener:
    """urllib-shaped bounded responses using the shared strict TLS transport."""
    def __init__(self, local, relay=None):
        self.local = local
        self.relay = relay

    @contextmanager
    def open(self, request, timeout=35):
        import httpx
        from network_transport import build_sync_http_options
        if self.relay:
            from tailnet_client import transport_for
            options = {"transport": transport_for(self.relay, sync=True)}
        else:
            options = build_sync_http_options(self.local)
        try:
            with httpx.Client(trust_env=False, follow_redirects=False, timeout=timeout, **options) as client:
                with client.stream(request.get_method(), request.full_url,
                                   headers=dict(request.header_items()), content=request.data) as response:
                    if not 200 <= response.status_code < 300:
                        raise HTTPError(request.full_url, response.status_code, "request rejected", {}, None)

                    class BoundedResponse:
                        def read(self, count=MAX_RESPONSE + 1):
                            limit = min(count if count >= 0 else MAX_RESPONSE + 1, MAX_RESPONSE + 1)
                            data = bytearray()
                            for chunk in response.iter_bytes(chunk_size=16384):
                                data.extend(chunk[:max(0, limit-len(data))])
                                if len(data) >= limit:
                                    break
                            return bytes(data)

                    yield BoundedResponse()
        except httpx.HTTPError as error:
            raise URLError("paired HTTPS connection failed") from error


def network_opener(local, opener=None):
    if opener is not None:
        return opener
    if local.get("network", {}).get("mode") == "paired_ip":
        return _PairedOpener(local)
    proxy = proxy_url(local)
    return build_opener(ProxyHandler({"https": proxy, "http": proxy} if proxy else {}), _NoRedirect())


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as error:
        raise BridgeError("设备接收配置不可用") from error


def _valid_base_url(value):
    if not isinstance(value, str):
        return False
    parsed = urlsplit(value)
    if parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password:
        return not parsed.query and not parsed.fragment
    # Cleartext is permitted only for local test servers.
    return (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1", "localhost"}
            and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment)


def proxy_url(local, environ=os.environ):
    """Return only an explicitly opted-in loopback HTTP proxy URL.

    Ambient proxy variables are ignored unless network.proxy_from_env is true.
    """
    network = local.get("network", {}) if isinstance(local, dict) else {}
    if not isinstance(network, dict):
        return None
    value = network.get("proxy_url")
    if value is None and network.get("proxy_from_env") is True:
        candidates = []
        platform_name = local.get("platform") if isinstance(local, dict) else None
        if isinstance(platform_name, str) and platform_name.casefold() == "minis":
            candidates.append(environ.get("MINIS_MCP_PROXY"))
        candidates.extend((environ.get("HTTPS_PROXY"), environ.get("https_proxy"), environ.get("http_proxy")))
        value = next((candidate for candidate in candidates if candidate), None)
    if value is None:
        return None
    if not isinstance(value, str):
        raise BridgeError("本机代理配置不安全")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
        loopback = hostname == "localhost" or (hostname is not None and ipaddress.ip_address(hostname).is_loopback)
        if (parsed.scheme != "http" or not loopback or port is None or not 1 <= port <= 65535
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise ValueError("unsafe proxy")
    except (ValueError, TypeError):
        raise BridgeError("本机代理配置不安全")
    return value


@contextmanager
def _instance_lock(root):
    """Hold an OS advisory lock; the OS releases it when this process exits."""
    directory = Path(root) / "runtime"
    directory.mkdir(parents=True, exist_ok=True)
    handle = (directory / "device-receiver.lock").open("a+b")
    acquired = False
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as error:
                raise BridgeError("设备接收服务已经运行") from error
            acquired = True
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                raise BridgeError("设备接收服务已经运行") from error
            acquired = True
        yield handle
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def _is_running(root):
    try:
        lock = _instance_lock(root)
        handle = lock.__enter__()
    except BridgeError:
        return True
    try:
        return False
    finally:
        lock.__exit__(None, None, None)


class Receiver:
    def __init__(self, root=ROOT, local=None, peers=None, deliver=None, opener=None, clock=None,
                 instance=None, relay=None):
        self.root = Path(root)
        self.local = local if local is not None else _read_json(self.root / "local.json")
        from a2a_state import Limits
        self.limits = Limits.from_local(self.local)
        self.native_v2 = self.limits.native_v2
        if peers is None:
            book = _read_json(self.root / "peers.json")
            peers = book.get("peers", {}) if book.get("version") == 1 else {}
            peers = [{**peer, "alias": alias} for alias, peer in peers.items() if isinstance(peer, dict)]
        self.peers = list(peers.values()) if isinstance(peers, dict) else list(peers)
        self.deliver_callback = deliver
        self.clock = clock or time.time
        self.instance = instance
        self.process_started_at = self.clock()
        self.last_successful_poll = None
        network = self.local.get("network", {})
        if not isinstance(network, dict):
            raise BridgeError("设备接收配置格式不正确")
        self.tailnet = network.get("mode") == "tailnet"
        self.relay = relay["base_url"] if relay else ""
        self.base_url = self.relay if self.tailnet else network.get("base_url")
        self.token = None if self.tailnet else network.get("token")
        if not self.local.get("device_id") or not self.tailnet and not _valid_base_url(self.base_url):
            raise BridgeError("设备接收配置缺少设备名称或安全服务地址")
        if not self.tailnet and (not isinstance(self.token, str) or not self.token):
            raise BridgeError("设备接收配置缺少网络令牌")
        limits = self.local.get("a2a", {})
        self.max_text_bytes = limits.get("max_text_bytes", 65536) if isinstance(limits, dict) else 65536
        if isinstance(self.max_text_bytes, bool) or not isinstance(self.max_text_bytes, int) or self.max_text_bytes <= 0:
            self.max_text_bytes = 65536
        # Permit only an explicitly configured local proxy; TLS validation for
        # the HTTPS service remains urllib's default.
        self.opener = opener if opener is not None else _PairedOpener(self.local, relay) if relay else network_opener(self.local)
        self.db_path = self.root / "runtime" / "device-receipts.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._last_maintenance = None
        self._last_control_maintenance = None
        self._processing = set()
        self._processing_lock = threading.Lock()
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS receipts (
                delivery_id TEXT PRIMARY KEY, state TEXT NOT NULL,
                scheduled_task_id TEXT, created REAL NOT NULL,
                updated REAL NOT NULL, acked INTEGER NOT NULL DEFAULT 0,
                reply_to TEXT, peer TEXT, conversation_id TEXT,
                expires_at REAL, reply_received INTEGER NOT NULL DEFAULT 0,
                cleanup_done INTEGER NOT NULL DEFAULT 0
            )""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(receipts)")}
            for name, definition in (
                ("reply_to", "TEXT"), ("peer", "TEXT"), ("conversation_id", "TEXT"),
                ("expires_at", "REAL"), ("reply_received", "INTEGER NOT NULL DEFAULT 0"),
                ("cleanup_done", "INTEGER NOT NULL DEFAULT 0"),
                ("mode", "TEXT NOT NULL DEFAULT 'legacy'"), ("receipt", "TEXT"),
                ("ack_expired", "INTEGER NOT NULL DEFAULT 0"),
                ("operation", "TEXT NOT NULL DEFAULT 'deliver'"),
                ("relay", "TEXT NOT NULL DEFAULT ''"),
                ("effect_key", "TEXT"),
                ("effect_digest", "TEXT"),
                ("create_options", "TEXT"),
            ):
                if name not in columns:
                    db.execute("ALTER TABLE receipts ADD COLUMN " + name + " " + definition)
            db.execute("CREATE INDEX IF NOT EXISTS receipts_created ON receipts(created)")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS receipts_effect ON receipts(effect_key) WHERE effect_key IS NOT NULL")
            db.execute("""CREATE TABLE IF NOT EXISTS control_receipts (
                control_id TEXT PRIMARY KEY, operation TEXT NOT NULL,
                state TEXT NOT NULL, result TEXT, created REAL NOT NULL,
                expires_at REAL NOT NULL, acked INTEGER NOT NULL DEFAULT 0
            )""")
            controls = {row[1] for row in db.execute("PRAGMA table_info(control_receipts)")}
            if "relay" not in controls:
                db.execute("ALTER TABLE control_receipts ADD COLUMN relay TEXT NOT NULL DEFAULT ''")

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    @property
    def endpoint(self):
        return self.base_url.rstrip("/") + "/devices/" + quote(self.local["device_id"], safe="")

    @property
    def status_path(self):
        return self.root / "runtime" / "device-receiver-status.json"

    @property
    def stop_path(self):
        return self.root / "runtime" / "device-receiver-stop.json"

    def write_health(self):
        if not self.instance:
            return
        data = {"instance": self.instance, "pid": os.getpid(),
                "process_started_at": self.process_started_at,
                "last_successful_poll": self.last_successful_poll,
                "heartbeat_at": self.clock()}
        temporary = self.status_path.with_name(
            self.status_path.name + ".tmp-" + str(os.getpid()))
        try:
            temporary.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
            os.replace(temporary, self.status_path)
        except OSError:
            # Health is advisory. A status reader can briefly hold the file on
            # Windows; that must never terminate polling or delivery.
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def stop_requested(self):
        if not self.instance:
            return False
        try:
            request = json.loads(self.stop_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return (isinstance(request, dict) and request.get("instance") == self.instance
                and request.get("pid") == os.getpid()
                and request.get("process_started_at") == self.process_started_at)

    def remove_lifecycle_files(self):
        if not self.instance:
            return
        for path, token_key in ((self.status_path, "instance"), (self.stop_path, "instance")):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(value, dict) and value.get(token_key) == self.instance:
                    path.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass

    def _request(self, method, path, payload=None, timeout=35):
        if self.tailnet and not self.relay:
            raise BridgeError("尚未发现在线的 Tailscale 协作后台")
        body = _json_bytes(payload) if payload is not None else None
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        request = Request(self.endpoint + path, data=body, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=timeout) as response:
                raw = response.read(MAX_RESPONSE + 1)
                if len(raw) > MAX_RESPONSE:
                    raise BridgeError("接收服务返回内容超过限制", "uncertain")
                if not raw:
                    return {}
                result = json.loads(raw.decode("utf-8"))
                if not isinstance(result, dict):
                    raise ValueError("response is not an object")
                return result
        except HTTPError as error:
            # Do not follow redirects: the bearer token is never sent to a new origin.
            raise BridgeError("接收服务未确认请求（HTTP " + str(error.code) + ")", "uncertain") from error
        except (URLError, TimeoutError, OSError, ValueError) as error:
            raise BridgeError("接收服务连接或回执异常", "uncertain") from error

    def poll(self, wait=25):
        if isinstance(wait, bool) or not isinstance(wait, int) or not 0 <= wait <= 25:
            raise BridgeError("长轮询等待秒数须在 0 到 25 之间")
        parameters = {"wait": wait, "policy": 2, "message_version": 1}
        if self.native_v2:
            parameters["native_chat_protocol"] = 2
            parameters["wait_delivery"] = 1
            parameters["status_query"] = 1
        if self.tailnet:
            from host_adapters import local_software_names
            parameters["software"] = json.dumps(local_software_names(self.local, self.root), separators=(",", ":"))
        return self._request("GET", "/next?" + urlencode(parameters), timeout=wait + 10)

    def _receipt(self, delivery_id):
        with self._db() as db:
            row = db.execute("SELECT * FROM receipts WHERE delivery_id=?", (delivery_id,)).fetchone()
            return dict(row) if row else None

    def _save_state(self, delivery_id, state, task_id=None, receipt=None, *, refresh_ack=False):
        with self._db() as db:
            row = db.execute("SELECT mode FROM receipts WHERE delivery_id=?", (delivery_id,)).fetchone()
            if row and row["mode"] == "message":
                from message_delivery import normalize_receipt
                receipt = normalize_receipt(receipt or {"state": state, "stage": "relay"})
            db.execute("UPDATE receipts SET state=?, scheduled_task_id=?, updated=?,receipt=?,"
                       "acked=CASE WHEN ? THEN 0 ELSE acked END WHERE delivery_id=?",
                       (state, task_id, self.clock(), json.dumps(receipt) if receipt else None, refresh_ack, delivery_id))

    def _claim(self, delivery_id, delivery, state="dispatching"):
        now = self.clock()
        expiry = delivery.get("expires_at") if isinstance(delivery, dict) else None
        if isinstance(expiry, bool) or not isinstance(expiry, (int, float)) or not math.isfinite(expiry):
            expiry = None
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM receipts WHERE delivery_id=?", (delivery_id,)).fetchone():
                return False
            count = db.execute("SELECT count(*) FROM receipts").fetchone()[0]
            if not self.native_v2 and count >= MAX_RECEIPTS:
                return False
            from a2a_state import stored_bytes
            options = json.dumps(delivery["create_options"]) if delivery.get("create_options") else None
            self.limits.check_storage(db, self.db_path.parent, stored_bytes(
                delivery_id, delivery.get("reply_to"), delivery.get("peer"), delivery.get("conversation_id"), options))
            db.execute("""INSERT OR IGNORE INTO receipts(
                delivery_id,state,created,updated,acked,reply_to,peer,conversation_id,expires_at,mode,operation,relay,create_options
            ) VALUES(?,?,?,?,0,?,?,?,?,?,?,?,?)""",
                       (delivery_id, state, now, now,
                        delivery.get("reply_to") if isinstance(delivery.get("reply_to"), str) else None,
                        delivery.get("peer") if isinstance(delivery.get("peer"), str) else None,
                        delivery.get("conversation_id") if isinstance(delivery.get("conversation_id"), str) else None,
                        expiry, "message" if delivery.get("mode") == "message" else "legacy",
                        delivery.get("operation", "deliver") if isinstance(delivery.get("operation", "deliver"), str) else "invalid",
                        self.relay, options))
            inserted = db.execute("SELECT changes()").fetchone()[0] == 1
            self.limits.check_storage(db, self.db_path.parent)
            return inserted

    def _ack(self, delivery_id, state, task_id=None):
        payload = {"delivery_id": delivery_id, "state": state}
        if task_id:
            payload["scheduled_task_id"] = task_id
        old = self._receipt(delivery_id)
        if old and old["mode"] == "message":
            from message_delivery import normalize_receipt
            payload["receipt"] = normalize_receipt(json.loads(old["receipt"]) if old["receipt"]
                                                   else {"state": state, "stage": "relay"})
        result = self._request("POST", "/ack", payload, timeout=15)
        if result.get("state") != "accepted":
            raise BridgeError("接收服务没有确认回执", "uncertain")
        with self._db() as db:
            db.execute("UPDATE receipts SET acked=1, updated=? WHERE delivery_id=?", (self.clock(), delivery_id))

    def _peer_for(self, delivery):
        alias = delivery.get("peer")
        conversation = delivery.get("conversation_id")
        matches = [peer for peer in self.peers
                   if isinstance(peer, dict) and isinstance(alias, str)
                   and isinstance(peer.get("alias"), str)
                   and peer["alias"].casefold() == alias.casefold()
                   and peer.get("software") in {"codex", "workbuddy", "minis", "dsh"}
                   and peer.get("device_id") == self.local["device_id"]
                   and peer.get("conversation_id") == conversation
                   and peer.get("enabled", True) is True]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _resolve_result(value):
        """Use the public adapter contract from this synchronous worker."""
        if not inspect.isawaitable(value):
            return value

        async def finish():
            return await value
        return asyncio.run(finish())

    def _native_permission(self, peer, delivery):
        from chat_address import ref_dict
        from message_delivery import creation_options
        try:
            permission = self._request("POST", "/authorize", {"delivery_id": delivery["delivery_id"]}, timeout=15)
        except BridgeError as error:
            raise BridgeError("后台没有确认最终投递许可，未投递", "not_sent") from error
        try:
            if (permission.get("allowed") is not True
                    or ref_dict(permission.get("source_ref")) != ref_dict(delivery["source_ref"])
                    or ref_dict(permission.get("target_ref")) != ref_dict(delivery["target_ref"])
                    or permission.get("operation", "deliver") != delivery.get("operation", "deliver")
                    or creation_options(permission.get("create_options")) != creation_options(delivery.get("create_options"))
                    or type(permission.get("wait_idle", 0)) is not int
                    or permission.get("wait_idle", 0) != delivery.get("wait_idle", 0)
                    or self.tailnet and permission.get("message_id") != delivery["message_id"]):
                raise ValueError("authorized identity mismatch")
            validated, error = self._validate({**delivery, "source_ref": permission["source_ref"],
                                               "target_ref": permission["target_ref"]})
            if error or ref_dict(validated[0]) != ref_dict(peer):
                raise ValueError("authorized delivery mismatch")
        except (ValueError, TypeError, KeyError, BridgeError) as error:
            raise BridgeError("后台最终许可与来信来源或目标不符，未投递", "not_sent") from error
        return permission

    def _invoke(self, peer, delivery):
        from delivery_ticket import managed
        if self.native_v2 and delivery.get("mode") == "message":
            from chat_address import ref_dict
            from host_adapters import get_adapter
            adapter = get_adapter(self.local, peer["software"], self.peers, self.root)
            operation = delivery.get("operation", "deliver")
            wait_idle = delivery.get("wait_idle", 0)
            if operation == "create_chat":
                from message_delivery import creation_options
                creator = getattr(adapter, "create_via_receiver", None)
                capabilities = self._resolve_result(adapter.capabilities())
                if (not callable(creator) or capabilities.get("network_create_chat_supported") is not True
                        or capabilities.get("create_chat_supported") is not True):
                    raise BridgeError("目标软件尚不支持新建并返回可续接的聊天地址，未投递")
                options = creation_options(delivery.get("create_options"), capabilities)
            else:
                verified = adapter.verify_target(peer["conversation_id"])
                if not isinstance(verified, dict) or verified.get("exists") is not True or ref_dict(verified) != ref_dict(peer):
                    raise BridgeError("目标原聊天未获本机适配器精确核验，未投递")
            if wait_idle:
                wait_for_idle = getattr(adapter, "wait_for_idle", None)
                if self.deliver_callback or not callable(wait_for_idle):
                    raise BridgeError("本机收件入口无法等待当前轮，未投递")
                wait_seconds = min(wait_idle, delivery["expires_at"] - self.clock())
                if wait_seconds <= 0:
                    raise BridgeError("等待当前轮已超时，未投递")
                self._resolve_result(wait_for_idle(peer["conversation_id"], wait_seconds))
            permission = self._native_permission(peer, delivery)
            if operation == "create_chat":
                marker = permission.get("create_marker")
                if not isinstance(marker, str) or not re.fullmatch(r"[0-9a-f]{32}", marker):
                    raise BridgeError("后台未签发有效的新建聊天归属标记")
                return self._resolve_result(creator(delivery["text"], delivery["delivery_id"], options))
            if self.deliver_callback:
                return self._resolve_result(self.deliver_callback(self.local, peer, delivery["text"], delivery["delivery_id"]))
            return self._resolve_result(adapter.deliver(peer["conversation_id"], delivery["text"],
                                                        delivery["delivery_id"], source="A2A", wait_idle=0))
        if delivery.get("mode") == "message" or delivery.get("require_authorize") is True or managed(self.local):
            if peer.get("software") != "minis":
                raise BridgeError("该手机适配器尚未核验安全排队能力，未投递")
            try:
                permission = self._request("POST", "/authorize", {"delivery_id": delivery["delivery_id"]}, timeout=15)
            except BridgeError as error:
                # No native submit happened. Keep a terminal local receipt;
                # reconnects may retry only this receipt's ACK.
                raise BridgeError("后台没有确认最终投递许可，未投递", "not_sent") from error
            if permission.get("allowed") is not True:
                raise BridgeError("后台拒绝最终投递，未投递")
        if self.deliver_callback:
            return self.deliver_callback(self.local, peer, delivery["text"], delivery["delivery_id"])
        # Kept lazy so the receiver itself remains stdlib-only until a real
        # delivery reaches an installed Minis native adapter.
        from host_adapters import get_adapter
        return get_adapter(self.local, peer["software"]).invoke(
            peer, "send", delivery["text"], delivery["delivery_id"], source="A2A",
        )

    def _validate(self, delivery):
        if not isinstance(delivery, dict) or delivery.get("state") != "delivery":
            return None, "not_sent"
        if self.tailnet and delivery.get("mode") != "message":
            return None, "not_sent"
        delivery_id = delivery.get("delivery_id")
        try:
            delivery_id = str(uuid.UUID(delivery_id))
        except (ValueError, TypeError, AttributeError):
            return None, "not_sent"
        text = delivery.get("text")
        if delivery.get("mode") == "message":
            from message_delivery import creation_options, encode_payload
            from access_policy import chat_ref
            try:
                payload = delivery.get("message")
                options = creation_options(delivery.get("create_options"))
                if options and (not self.native_v2 or delivery.get("operation") != "create_chat"):
                    raise ValueError("options require native creation")
                wait_idle = delivery.get("wait_idle", 0)
                if (type(wait_idle) is not int or not 0 <= wait_idle <= 600
                        or wait_idle and (not self.native_v2 or delivery.get("operation", "deliver") != "deliver")):
                    raise ValueError("invalid idle wait")
                text = encode_payload(payload)
                if len(payload["message"].encode("utf8")) > self.max_text_bytes:
                    raise ValueError("body limit")
                sources = [peer for peer in self.peers if isinstance(peer, dict)
                           and isinstance(peer.get("alias"), str)
                           and peer["alias"].casefold() == payload["source_conversation"].casefold()
                           and peer.get("software") == payload["source"]
                           and peer.get("enabled", True) is True
                           and chat_ref(peer) == chat_ref(delivery.get("source_ref"))]
                if self.native_v2:
                    from chat_address import from_address, peer_from_ref, ref_dict
                    from host_adapters import NATIVE_SOFTWARE
                    if delivery.get("operation", "deliver") not in {"deliver", "create_chat"}:
                        raise ValueError("unknown native operation")
                    source_ref, target_ref = ref_dict(delivery.get("source_ref")), ref_dict(delivery.get("target_ref"))
                    if payload["source"] != source_ref["software"]:
                        raise ValueError("wrong source software")
                    source_label = payload["source_conversation"]
                    if source_label.startswith("chat://"):
                        if from_address(source_label) != source_ref:
                            raise ValueError("wrong source address")
                    elif len(sources) != 1:
                        raise ValueError("source alias does not match its authenticated identity")
                    if (target_ref["device_id"] != self.local["device_id"]
                            or target_ref["software"] not in NATIVE_SOFTWARE
                            or delivery.get("conversation_id") != target_ref["conversation_id"]):
                        raise ValueError("wrong target")
                    alias = delivery.get("peer")
                    if isinstance(alias, str) and alias.startswith("chat://"):
                        if from_address(alias) != target_ref:
                            raise ValueError("wrong target address")
                        target = peer_from_ref(target_ref)
                    else:
                        target = self._peer_for(delivery)
                        if target is None or ref_dict(target) != target_ref:
                            raise ValueError("target alias does not match its authenticated identity")
                else:
                    if len(sources) != 1:
                        raise ValueError("source address not registered")
                    target = self._peer_for(delivery)
                    if target is None or chat_ref(target) != chat_ref(delivery.get("target_ref")):
                        raise ValueError("wrong target")
            except (BridgeError, ValueError, TypeError, KeyError, UnicodeError):
                return {**delivery, "delivery_id": delivery_id}, "not_sent"
            expiry = delivery.get("expires_at")
            if isinstance(expiry, bool) or not isinstance(expiry, (int, float)) or not math.isfinite(expiry) or expiry <= self.clock():
                return {**delivery, "delivery_id": delivery_id}, "not_sent"
            normalized = {**delivery, "delivery_id": delivery_id, "text": text}
            if options:
                normalized["create_options"] = options
            return (target, normalized), None
        if delivery.get("mode", "legacy") != "legacy":
            return {**delivery, "delivery_id": delivery_id}, "not_sent"
        if not isinstance(text, str) or not text.strip():
            return {**delivery, "delivery_id": delivery_id}, "not_sent"
        try:
            size = len(text.encode("utf-8"))
        except UnicodeEncodeError:
            return {**delivery, "delivery_id": delivery_id}, "not_sent"
        if size > self.max_text_bytes + 2048:
            return {**delivery, "delivery_id": delivery_id}, "not_sent"
        expiry = delivery.get("expires_at")
        if isinstance(expiry, bool) or not isinstance(expiry, (int, float)) or not math.isfinite(expiry) or expiry <= self.clock():
            return {**delivery, "delivery_id": delivery_id}, "not_sent"
        if not isinstance(delivery.get("reply_to"), str) or not re.fullmatch(r"A2A-[0-9a-fA-F]{12}", delivery["reply_to"]):
            return {**delivery, "delivery_id": delivery_id}, "not_sent"
        peer = self._peer_for(delivery)
        if peer is None:
            return {**delivery, "delivery_id": delivery_id}, "not_sent"
        return (peer, {**delivery, "delivery_id": delivery_id}), None

    def process(self, delivery):
        delivery_id = delivery.get("delivery_id") if isinstance(delivery, dict) else None
        if not isinstance(delivery_id, str):
            return self._process(delivery)
        with self._processing_lock:
            if delivery_id in self._processing:
                return {"state": "waiting"}
            self._processing.add(delivery_id)
        try:
            return self._process(delivery)
        finally:
            with self._processing_lock:
                self._processing.discard(delivery_id)

    def _claim_effect(self, delivery_id, item):
        from hashlib import sha256
        from chat_address import to_address
        message_id = item.get("message_id")
        if not isinstance(message_id, str) or not 0 < len(message_id) <= 128 or not message_id.isprintable():
            raise BridgeError("私网来信缺少可核对的消息编号，未投递")
        key = sha256(_json_bytes([to_address(item["source_ref"]), message_id])).hexdigest()
        digest = sha256(_json_bytes([to_address(item["target_ref"]), item["message"]["message"],
                                      item.get("operation", "deliver"), item.get("wait_idle", 0),
                                      *([item["create_options"]] if item.get("create_options") else [])])).hexdigest()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT * FROM receipts WHERE effect_key=?", (key,)).fetchone()
            if prior:
                if prior["effect_digest"] != digest:
                    raise BridgeError("相同消息编号的来源、目标或正文发生变化，未投递")
                if prior["state"] != "not_sent":
                    return dict(prior)
                db.execute("UPDATE receipts SET effect_key=NULL WHERE delivery_id=?", (prior["delivery_id"],))
            db.execute("UPDATE receipts SET effect_key=?,effect_digest=? WHERE delivery_id=?", (key, digest, delivery_id))
        return None

    def _deliver_once(self, delivery_id, peer, normalized):
        if self.tailnet:
            prior = self._claim_effect(delivery_id, normalized)
            if prior:
                # The relay still needs its own receipt authorization; the host
                # operation belongs to the first delivery and is never replayed.
                self._native_permission(peer, normalized)
                return ("accepted" if prior["state"] == "accepted" else "uncertain", prior["scheduled_task_id"],
                        json.loads(prior["receipt"]) if prior["receipt"] else None)
        result = self._invoke(peer, normalized)
        state = "accepted" if isinstance(result, dict) and result.get("state") == "accepted" else "uncertain"
        task_id = result.get("scheduled_task_id") if isinstance(result, dict) else None
        if task_id is not None and (not isinstance(task_id, str) or len(task_id) > 200):
            task_id = None
        receipt = None
        if normalized.get("mode") == "message":
            from message_delivery import native_receipt
            receipt = native_receipt({**peer, "create_chat": normalized.get("operation") == "create_chat"}, result)
            state = "accepted" if receipt["state"] in {"accepted", "queued"} else receipt["state"]
        return state, task_id, receipt

    def _process(self, delivery):
        validated, error_state = self._validate(delivery)
        raw_id = delivery.get("delivery_id") if isinstance(delivery, dict) else None
        try:
            delivery_id = str(uuid.UUID(raw_id))
        except (ValueError, TypeError, AttributeError):
            return {"state": "not_sent"}
        old = self._receipt(delivery_id)
        if old:
            if old["relay"] != self.relay:
                return {"state": "not_sent"}
            state = "uncertain" if old["state"] == "dispatching" else old["state"]
            if state not in {"accepted", "uncertain", "not_sent"}:
                state = "uncertain"
            if old["state"] == "dispatching":
                self._save_state(delivery_id, state, old["scheduled_task_id"])
            # A duplicate never enters the native adapter. Retry only its metadata ACK.
            if not old["acked"] and not old["ack_expired"]:
                self._ack(delivery_id, state, old["scheduled_task_id"])
            answer = {"state": state, **({"scheduled_task_id": old["scheduled_task_id"]} if old["scheduled_task_id"] else {})}
            if old["mode"] == "message" and old["receipt"]:
                answer["receipt"] = json.loads(old["receipt"])
            return answer
        self._prune_receipts()
        # Store only checked options. Invalid requests get a failure receipt,
        # with no queued work and no user-supplied metadata saved.
        claimed = validated[1] if not error_state else {k: v for k, v in delivery.items() if k != "create_options"}
        inserted = self._claim(delivery_id, claimed)
        if not inserted:
            # At the cap we leave the server delivery unacknowledged so it can
            # be retried after safe receipt pruning creates room.
            raise BridgeError("本机接收回执已满，消息尚未处理，请稍后重试", "not_sent")
        task_id, receipt = None, None
        if error_state:
            state = error_state
        else:
            peer, normalized = validated
            try:
                state, task_id, receipt = self._deliver_once(delivery_id, peer, normalized)
            except BridgeError as error:
                state = error.state if error.state in {"accepted", "uncertain", "not_sent"} else "uncertain"
                task_id = None
            except Exception:
                state, task_id = "uncertain", None
        self._save_state(delivery_id, state, task_id, receipt)
        self._ack(delivery_id, state, task_id)
        self._prune_receipts()
        answer = {"state": state}
        if task_id:
            answer["scheduled_task_id"] = task_id
        if delivery.get("mode") == "message":
            answer["receipt"] = json.loads(self._receipt(delivery_id)["receipt"])
        return answer

    def _control_result(self, operation, data, result, adapter):
        from device_queue import DeviceQueue
        if operation == "capabilities" and isinstance(result, dict):
            if not callable(getattr(adapter, "create_via_receiver", None)):
                result = {**result, "network_create_chat_supported": False}
            result = DeviceQueue.network_capabilities(result)
        return DeviceQueue.control_response(operation, data, result, self.local["device_id"])

    def _control_ack(self, control_id, operation, result):
        reply = self._request("POST", "/control/result", {"control_id": control_id, "operation": operation,
                                                         "result": result}, timeout=15)
        if reply.get("state") != "accepted":
            raise BridgeError("后台未确认设备查询结果")
        with self._db() as db:
            db.execute("UPDATE control_receipts SET acked=1 WHERE control_id=?", (control_id,))

    async def _observe_status(self, adapter, data):
        from host_adapters import observe_adapter
        chat_id = data["conversation_id"]
        tracking = {}
        if "delivery_id" in data:
            row = self._receipt(data["delivery_id"])
            if row and row["conversation_id"] == chat_id and row["mode"] == "message" and row["receipt"]:
                receipt = json.loads(row["receipt"])
                keys = ("native_id", "native_request_id", "stage")
                if all(receipt.get(key) == data.get(key) for key in keys):
                    tracking = {key: data[key] for key in (*keys, "delivery_id") if key in data}
        return {"device_id": self.local["device_id"], "software": data["software"], "conversation_id": chat_id,
                **({"delivery_id": tracking["delivery_id"]} if tracking else {}),
                **await observe_adapter(adapter, chat_id, tracking)}

    def process_control(self, request):
        from device_queue import DeviceQueue
        from a2a_state import stored_bytes
        if not self.native_v2 or not isinstance(request, dict) or request.get("state") != "control":
            raise BridgeError("设备查询需要升级收件器至原生聊天协议v2")
        try:
            control_id = str(uuid.UUID(request.get("control_id")))
            operation = request.get("operation")
            data = DeviceQueue.control_data(operation, request.get("data"))
            expiry = request.get("expires_at")
            if (isinstance(expiry, bool) or not isinstance(expiry, (int, float))
                    or not math.isfinite(expiry) or expiry <= self.clock()):
                raise ValueError("expired control")
        except (ValueError, TypeError, AttributeError) as error:
            raise BridgeError("设备查询参数或期限无效") from error
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM control_receipts WHERE control_id=?", (control_id,)).fetchone()
            if old:
                if old["operation"] != operation or old["relay"] != self.relay:
                    raise BridgeError("设备查询编号与原操作冲突")
                result = json.loads(old["result"]) if old["result"] else {"state": "not_sent", "error": "设备查询曾中断，请重新查询"}
                if old["acked"]:
                    return {"state": "control_done", "control_id": control_id}
                if not old["result"]:
                    db.execute("UPDATE control_receipts SET state='done',result=? WHERE control_id=?",
                               (_json_bytes(result).decode("utf8"), control_id))
            else:
                self.limits.check_storage(db, self.db_path.parent, stored_bytes(control_id, operation))
                db.execute("INSERT INTO control_receipts(control_id,operation,state,created,expires_at,relay) "
                           "VALUES(?,?,'dispatching',?,?,?)", (control_id, operation, self.clock(), expiry, self.relay))
                self.limits.check_storage(db, self.db_path.parent)
                result = None
        if result is None:
            try:
                from host_adapters import get_adapter
                adapter = get_adapter(self.local, data["software"], self.peers, self.root)
                if operation == "find_chats":
                    result = adapter.find_chats(data["query"])
                elif operation == "verify_target":
                    result = adapter.verify_target(data["conversation_id"])
                elif operation == "observe_status":
                    result = self._observe_status(adapter, data)
                else:
                    result = adapter.capabilities()
                result = self._resolve_result(result)
                result = self._control_result(operation, data, result, adapter)
            except Exception:
                result = {"state": "not_sent", "error": "设备目录或目标核验失败，请核对宿主及查询条件"}
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                self.limits.check_storage(db, self.db_path.parent, len(_json_bytes(result)))
                db.execute("UPDATE control_receipts SET state='done',result=? WHERE control_id=?",
                           (_json_bytes(result).decode("utf8"), control_id))
                self.limits.check_storage(db, self.db_path.parent)
        self._control_ack(control_id, operation, result)
        return {"state": "control_done", "control_id": control_id}

    def _prune_receipts(self):
        now = self.clock()
        network = self.local.get("network", {})
        server_ttl = network.get("server_ttl_seconds", RECEIPT_TTL) if isinstance(network, dict) else RECEIPT_TTL
        if isinstance(server_ttl, bool) or not isinstance(server_ttl, (int, float)) or server_ttl <= 0:
            server_ttl = RECEIPT_TTL
        with self._db() as db:
            rows = db.execute("SELECT * FROM receipts WHERE acked=1 OR ack_expired=1").fetchall()
            for row in rows:
                row = dict(row)
                if row["state"] == "uncertain" and row["expires_at"] is not None:
                    if now < row["expires_at"] + server_ttl:
                        continue
                elif now < row["created"] + RECEIPT_TTL:
                    continue
                if (row["state"] == "accepted" and row["scheduled_task_id"] and not row["cleanup_done"]
                        and row["operation"] != "create_chat"):
                    continue
                db.execute("DELETE FROM receipts WHERE delivery_id=?", (row["delivery_id"],))

    def _maintain_creation(self, row):
        from chat_address import from_address
        from host_adapters import get_adapter
        from message_delivery import normalize_receipt

        task_id, delivery_id = row["scheduled_task_id"], row["delivery_id"]
        receipt = normalize_receipt(json.loads(row["receipt"]))
        software = from_address(row["peer"])["software"]
        adapter = get_adapter(self.local, software, self.peers, self.root)
        if receipt["state"] == "queued" and not receipt.get("created_conversation_id"):
            resolve = getattr(adapter, "finish_create", None)
            if not callable(resolve):
                return False
            with self._db() as db:
                owner = db.execute("SELECT delivery_id,receipt FROM receipts WHERE scheduled_task_id=? AND "
                                   "peer=? AND operation='create_chat' ORDER BY created,rowid LIMIT 1",
                                   (task_id, row["peer"])).fetchone()
            if owner and owner["delivery_id"] != delivery_id:
                result = json.loads(owner["receipt"]) if owner["receipt"] else None
            else:
                result = self._resolve_result(resolve(task_id, delivery_id, json.loads(row["create_options"] or "{}")))
            if (not result or not result.get("created_conversation_id")
                    or result.get("native_id") != task_id or result.get("state") not in {"accepted", "uncertain"}):
                return False
            receipt = normalize_receipt(result)
            self._save_state(delivery_id, receipt["state"], task_id, receipt, refresh_ack=True)
            self._ack(delivery_id, receipt["state"], task_id)
        if not receipt.get("created_conversation_id"):
            return False
        cleanup = getattr(adapter, "cleanup_creation", None)
        if not callable(cleanup):
            return True
        result = self._resolve_result(cleanup(task_id, delivery_id, receipt["created_conversation_id"]))
        return isinstance(result, dict) and result.get("state") in {"removed", "missing"}

    def maintenance(self, force=False):
        """Retry durable ACKs and clean owned Minis follow-ups at most once/minute."""
        now_mono = time.monotonic()
        if force or self._last_control_maintenance is None or now_mono - self._last_control_maintenance >= 1:
            self._last_control_maintenance = now_mono
            with self._db() as db:
                db.execute("DELETE FROM control_receipts WHERE expires_at<?", (self.clock() - 60,))
                controls = [dict(row) for row in db.execute(
                    "SELECT * FROM control_receipts WHERE relay=? AND acked=0 AND result IS NOT NULL AND expires_at>?",
                    (self.relay, self.clock()))]
            for row in controls:
                try:
                    self._control_ack(row["control_id"], row["operation"], json.loads(row["result"]))
                except BridgeError:
                    pass
        if (not force and self._last_maintenance is not None
                and now_mono - self._last_maintenance < MAINTENANCE_INTERVAL):
            return {"state": "skipped"}
        self._last_maintenance = now_mono
        now = self.clock()
        server_ttl = self.local.get("network", {}).get("server_ttl_seconds", RECEIPT_TTL)
        if isinstance(server_ttl, bool) or not isinstance(server_ttl, (int, float)) or server_ttl <= 0:
            server_ttl = RECEIPT_TTL
        with self._db() as db:
            db.execute("UPDATE receipts SET ack_expired=1 WHERE mode='message' AND acked=0 AND ack_expired=0 "
                       "AND max(created,coalesce(expires_at,created))+?<=?", (server_ttl, now))
            pending = [dict(row) for row in db.execute("SELECT * FROM receipts WHERE relay=? AND acked=0 AND ack_expired=0",
                                                       (self.relay,))]
            cleanup = [dict(row) for row in db.execute(
                "SELECT * FROM receipts WHERE relay=? AND (state='accepted' OR operation='create_chat' AND state='uncertain') "
                "AND scheduled_task_id IS NOT NULL AND cleanup_done=0",
                (self.relay,))]
        acked = 0
        for row in pending:
            with self._processing_lock:
                if row["delivery_id"] in self._processing:
                    continue
            state = "uncertain" if row["state"] == "dispatching" else row["state"]
            if state not in {"accepted", "uncertain", "not_sent"}:
                state = "uncertain"
            if row["state"] == "dispatching":
                self._save_state(row["delivery_id"], state, row["scheduled_task_id"])
            try:
                self._ack(row["delivery_id"], state, row["scheduled_task_id"])
                acked += 1
            except BridgeError:
                pass
        removed = 0
        for row in cleanup:
            expired = row["expires_at"] is not None and row["expires_at"] <= now
            should_cleanup = row["mode"] == "message" or row["reply_received"] or expired
            if not should_cleanup or not row["conversation_id"]:
                continue
            try:
                if row["operation"] == "create_chat":
                    done = self._maintain_creation(row)
                else:
                    import minis
                    result = minis.cleanup_task(row["scheduled_task_id"], row["delivery_id"],
                                                row["conversation_id"], expired=expired and not row["reply_received"])
                    done = isinstance(result, dict) and result.get("state") in {"removed", "missing"}
            except Exception:
                continue
            if done:
                with self._db() as db:
                    db.execute("UPDATE receipts SET cleanup_done=1,updated=? WHERE delivery_id=?",
                               (self.clock(), row["delivery_id"]))
                removed += 1
        self._prune_receipts()
        return {"state": "maintained", "acks": acked, "cleanups": removed}

    def run_once(self, wait=25):
        if self.tailnet and not self.relay:
            from tailnet_receiver import receive
            return receive(self, once=True)
        self.maintenance()
        delivery = self.poll(wait)
        self.last_successful_poll = self.clock()
        if not self.tailnet:
            self.write_health()
        if delivery.get("state") == "empty":
            return {"state": "empty"}
        result = self.process_control(delivery) if delivery.get("state") == "control" else self.process(delivery)
        self.maintenance()
        return result

    def run(self, wait=25, stop=None):
        if self.tailnet and not self.relay:
            from tailnet_receiver import receive
            return receive(self, stop=stop)
        if self.native_v2:
            return self._run_parallel(wait, stop)
        while stop is None or not stop():
            try:
                result = self.run_once(wait)
                if result.get("state") == "empty":
                    # Some compatible servers return immediately instead of
                    # holding the long poll. Avoid a hot loop in that case.
                    time.sleep(0.1)
            except BridgeError:
                # Network faults are retried by the next poll. The exception
                # text is deliberately not logged because it may contain URLs.
                time.sleep(5)

    def _run_parallel(self, wait, stop):
        # This bounds native executions, not eligible chats or durable messages.
        # The authenticated server offers one message per target until its ACK.
        active = set()
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="native-receiver") as workers:
            while stop is None or not stop():
                for future in tuple(active):
                    if future.done():
                        active.remove(future)
                        try:
                            future.result()
                        except Exception:
                            # Durable receipts retry only ACKs on maintenance.
                            pass
                if len(active) >= 4:
                    time.sleep(.05)
                    continue
                try:
                    self.maintenance()
                    delivery = self.poll(0 if active else wait)
                    self.last_successful_poll = self.clock()
                    self.write_health()
                    if delivery.get("state") == "empty":
                        time.sleep(.1)
                        continue
                    handler = self.process_control if delivery.get("state") == "control" else self.process
                    active.add(workers.submit(handler, delivery))
                except BridgeError:
                    time.sleep(5)


def report_notification(local, task_id, notification_id, state, opener=None, origin=None, peers=None):
    """Report a native receipt; no message body or native operation is sent."""
    network = local.get("network", {})
    base_url, token = network.get("base_url"), network.get("token")
    if (not _valid_base_url(base_url) or not isinstance(token, str) or not token
            or not local.get("device_id") or state not in {"accepted", "uncertain", "not_sent"}
            or not isinstance(task_id, str) or not task_id or len(task_id) > 512
            or not isinstance(notification_id, str) or not notification_id or len(notification_id) > 200):
        raise BridgeError("结果通知回执参数无效")
    from delivery_ticket import managed
    if managed(local):
        from collaboration_client import source_token
        if not isinstance(origin, dict) or peers is None:
            raise BridgeError("管理模式通知回执需要原任务发件聊天绑定")
        token = source_token(local, peers, origin)
    path = "/devices/" + quote(local["device_id"], safe="") + "/notification"
    request = Request(base_url.rstrip("/") + path,
                      data=_json_bytes({"task_id": task_id, "notification_id": notification_id, "state": state}),
                      method="POST", headers={"Authorization": "Bearer " + token,
                                               "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with network_opener(local, opener).open(request, timeout=15) as response:
            raw = response.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            raise ValueError("response too large")
        result = json.loads(raw)
        if not isinstance(result, dict) or result.get("state") != "accepted":
            raise ValueError("not acknowledged")
        return result
    except (HTTPError, URLError, TimeoutError, OSError, ValueError) as error:
        raise BridgeError("后台未确认通知状态，仅待重报元数据", "uncertain") from error


def remote_reply(root, local, address, text, sender, opener=None, peers=None):
    """Forward an A2A reply over the configured HTTPS receiver channel."""
    network = local.get("network", {})
    base_url, token = network.get("base_url"), network.get("token")
    if not local.get("device_id") or not _valid_base_url(base_url) or not isinstance(token, str) or not token:
        raise BridgeError("设备接收配置不可用")
    if not isinstance(address, str) or not re.fullmatch(r"A2A-[0-9a-fA-F]{12}", address):
        raise BridgeError("A2A 回信地址格式不正确")
    if not isinstance(text, str) or not text.strip() or not isinstance(sender, dict):
        raise BridgeError("A2A 回信内容或发件身份不正确")
    limits = local.get("a2a", {})
    limit = limits.get("max_text_bytes", 65536) if isinstance(limits, dict) else 65536
    try:
        if len(text.encode("utf-8")) > limit:
            raise BridgeError("A2A 回信超过正文上限")
    except UnicodeEncodeError as error:
        raise BridgeError("A2A 回信内容编码不正确") from error
    if not all(isinstance(sender.get(key), str) and sender[key]
               for key in ("alias", "conversation_id")):
        raise BridgeError("A2A 回信发件身份不正确")
    from delivery_ticket import managed
    if managed(local):
        from collaboration_client import source_token
        if peers is None:
            peers = _read_json(Path(root) / "peers.json")
        token = source_token(local, peers, sender)
    payload = {"address": address, "text": text, "sender": sender}
    client = network_opener(local, opener)
    path = "/devices/" + quote(local["device_id"], safe="") + "/reply"
    req = Request(base_url.rstrip("/") + path, data=_json_bytes(payload), method="POST",
                  headers={"Authorization": "Bearer " + token, "Accept": "application/json",
                           "Content-Type": "application/json; charset=utf-8"})
    try:
        with client.open(req, timeout=15) as response:
            raw = response.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            raise ValueError("response too large")
        result = json.loads(raw.decode("utf-8")) if raw else {}
        if not isinstance(result, dict) or result.get("state") != "accepted":
            raise ValueError("reply not accepted")
        receipt_db = Path(root) / "runtime" / "device-receipts.db"
        if receipt_db.is_file():
            db = None
            try:
                db = sqlite3.connect(receipt_db, timeout=3)
                with db:
                    db.execute("UPDATE receipts SET reply_received=1,updated=? WHERE reply_to=?",
                               (time.time(), address))
            except sqlite3.Error:
                # A2A accepted the reply; expiry maintenance remains the fallback.
                pass
            finally:
                if db is not None:
                    db.close()
        return result
    except (HTTPError, URLError, TimeoutError, OSError, ValueError) as error:
        raise BridgeError("接收服务未确认回信", "uncertain") from error


def _service_status(root, device_id):
    root = Path(root)
    running = _is_running(root)
    metadata = {}
    status_path = root / "runtime" / "device-receiver-status.json"
    if running:
        try:
            value = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(value, dict):
                metadata = value
        except (OSError, ValueError):
            pass
    stop_path = root / "runtime" / "device-receiver-stop.json"
    stopping = False
    if running and metadata:
        try:
            request = json.loads(stop_path.read_text(encoding="utf-8"))
            stopping = (isinstance(request, dict)
                        and request.get("instance") == metadata.get("instance")
                        and request.get("pid") == metadata.get("pid")
                        and request.get("process_started_at") == metadata.get("process_started_at"))
        except (OSError, ValueError):
            pass
    state = "stopped" if not running else "starting" if not metadata else "stopping" if stopping else "running"
    return {"state": state, "configured": True, "running": running, "device": device_id,
            "pid": metadata.get("pid"), "process_started_at": metadata.get("process_started_at"),
            "last_successful_poll": metadata.get("last_successful_poll"),
            "heartbeat_at": metadata.get("heartbeat_at")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--once", action="store_true", help="只轮询并处理一次")
    parser.add_argument("--status", action="store_true", help="显示接收端配置状态")
    parser.add_argument("--instance", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        receiver = Receiver(args.root, instance=args.instance)
        if args.status:
            print(json.dumps(_service_status(args.root, receiver.local["device_id"]), ensure_ascii=False))
        elif args.once:
            with _instance_lock(args.root):
                print(json.dumps(receiver.run_once(), ensure_ascii=False))
        else:
            with _instance_lock(args.root):
                from result_watcher import background_results
                receiver.write_health()
                try:
                    with background_results(args.root, receiver.local, receiver.peers):
                        receiver.run(stop=receiver.stop_requested)
                finally:
                    receiver.remove_lifecycle_files()
        return 0
    except BridgeError as error:
        print(json.dumps({"state": error.state, "error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
