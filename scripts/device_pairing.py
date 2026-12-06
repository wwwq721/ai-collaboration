"""Issue a device key locally and carry its HTTPS address and device identity."""
import argparse
import base64
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
KEY_PREFIX = "AIC2."
KEY_LIMIT = 2048


class PairingError(ValueError):
    pass


def https_origin(value):
    try:
        if (not isinstance(value, str) or not value or len(value) > 512
                or any(char.isspace() or ord(char) < 32 or char in "\\?#" for char in value)):
            raise ValueError()
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.path not in ("", "/") or parsed.port == 0):
            raise ValueError()
    except ValueError:
        raise PairingError("配对需要可访问的 HTTPS 根地址") from None
    return value.rstrip("/")


def encode_key(device_id, base_url, token):
    record = {"device_id": device_id, "base_url": base_url, "token": token}
    body = json.dumps(record, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    return KEY_PREFIX + base64.urlsafe_b64encode(body).decode("ascii").rstrip("=")


def decode_key(key):
    try:
        if not isinstance(key, str) or len(key) > KEY_LIMIT:
            raise ValueError()
        payload = key.strip()
        if not payload.startswith(KEY_PREFIX):
            raise ValueError()
        payload = payload[len(KEY_PREFIX):]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", payload):
            raise ValueError()
        data = base64.b64decode(payload + "=" * (-len(payload) % 4), altchars=b"-_", validate=True)
        record = json.loads(data)
        if (not isinstance(record, dict) or set(record) != {"device_id", "base_url", "token"}
                or not isinstance(record["device_id"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", record["device_id"])
                or not isinstance(record["token"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", record["token"])):
            raise ValueError()
        record["base_url"] = https_origin(record["base_url"])
        return record
    except (ValueError, TypeError):
        raise PairingError("配对密钥格式无效，请重新复制完整的一串") from None


def checked_devices(devices, reserved):
    """Use the same device-token rules for startup, reload and local issuance."""
    if (not isinstance(devices, dict) or any(not isinstance(device, str) or not device
            or len(device) > 64 or "/" in device for device in devices)):
        raise PairingError("配对设备编号无效")
    used = set(reserved)
    for token in devices.values():
        if not isinstance(token, str) or len(token) < 32 or token in used:
            raise PairingError("设备凭据无效或重复")
        used.add(token)
    return dict(devices)


def live_device_tokens(root, config, reserved, *, refresh):
    """Refresh only device credentials, keeping the app's shared config in sync."""
    config["device_tokens"] = checked_devices(config.get("device_tokens", {}), reserved)
    path = Path(root) / "local.json"
    revision = None

    def current():
        nonlocal revision
        if refresh:
            try:
                stat = path.stat()
                observed = (stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
                if observed != revision:
                    with path.open(encoding="utf-8-sig") as stream:
                        document = json.load(stream)
                    devices = checked_devices(document["a2a"].get("device_tokens", {}), reserved)
                    config["device_tokens"] = devices
                    revision = observed
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                # Fail closed for devices until the private config is readable again.
                config["device_tokens"] = {}
                revision = None
        return config["device_tokens"]

    return current


def require_ready_center(config):
    port = config.get("port", 8788)
    token = config.get("tokens", {}).get("local")
    if (config.get("host", "127.0.0.1") != "127.0.0.1" or type(port) is not int
            or not 1 <= port <= 65535 or not isinstance(token, str) or len(token) < 32):
        raise PairingError("中心缺少配对所需的本机服务配置")
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request("GET", "/health", headers={"Authorization": "Bearer " + token})
        response = connection.getresponse()
        info = json.loads(response.read(16384)) if response.status == 200 else {}
        if info.get("service") == "ai-collaboration-a2a" and info.get("device_pairing_ready") is True:
            return
    except (OSError, ValueError, TypeError, AttributeError, http.client.HTTPException):
        pass
    finally:
        connection.close()
    raise PairingError("请先启动支持设备配对的电脑协作后台")


def issue(root, output, *, ready=require_ready_center):
    """Save a new device credential, then pass the key to a local display only."""
    from managed_setup import _json_bytes, _load, _lock, _write

    root = Path(root).resolve()
    path = root / "local.json"
    with _lock(root):
        if path.is_symlink():
            raise PairingError("本机配置文件为链接，请核对实际安装目录")
        old = path.read_bytes()
        document = _load(path)
        if document.get("network", {}).get("mode") == "tailnet":
            raise PairingError("私网接入使用 Tailscale 设备身份，旧版配对入口已停用")
        config = document.get("a2a")
        if not isinstance(config, dict) or config.get("native_chat_protocol") != 2:
            raise PairingError("配对需要已启用新版协议的电脑协作后台")
        address = https_origin(config.get("public_base_url"))
        ready(config)
        reserved = set(config.get("tokens", {}).values()) | set(config.get("chat_tokens", {}).values())
        devices = checked_devices(config.get("device_tokens", {}), reserved)
        device_id = "device-" + secrets.token_hex(8)
        token = secrets.token_urlsafe(32)
        if device_id in devices or device_id == document.get("device_id") or token in reserved or token in devices.values():
            raise PairingError("生成设备身份时发生冲突，请重试")
        devices[device_id] = token
        config["device_tokens"] = devices
        new = _json_bytes(document)
        if path.read_bytes() != old:
            raise PairingError("中心配置正在修改，请重新打开添加协作设备")
        try:
            _write(path, new, path)
            output(encode_key(device_id, address, token))
        except Exception:
            if path.read_bytes() == new:
                _write(path, old, path)
            raise PairingError("保存或复制配对密钥失败，请重新打开添加协作设备") from None
        return device_id


def _copy_windows(key):
    clip = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "clip.exe"
    subprocess.run([str(clip)], input=key.encode("ascii"), stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=5, check=True,
                   creationflags=subprocess.CREATE_NO_WINDOW)


def main(argv=None):
    parser = argparse.ArgumentParser(description="在电脑上生成并复制一台新设备的配对密钥。")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    if os.name != "nt":
        parser.error("生成配对密钥请在 Windows 协作中心运行")
    import ctypes
    from managed_setup import SetupError

    try:
        issue(args.root, _copy_windows)
        message = "配对密钥已复制。请粘贴到新设备的协作接入提示。"
        exit_code = 0
    except (PairingError, SetupError) as error:
        message = str(error)
        exit_code = 1
    except Exception:
        message = "无法生成配对密钥，请检查电脑协作后台的状态。"
        exit_code = 1
    ctypes.windll.user32.MessageBoxW(None, message, "添加协作设备", 0x40 if exit_code == 0 else 0x10)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
