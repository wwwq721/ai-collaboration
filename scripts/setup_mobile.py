"""Prepare or pair the Minis phone client."""
from __future__ import annotations

import argparse
import getpass
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import uuid
from urllib.parse import urlsplit
import warnings

from device_pairing import KEY_LIMIT, PairingError, decode_key


ROOT = Path(__file__).resolve().parent.parent
ENV_DIR = ROOT / ".a2a-env"
LOCAL = ROOT / "local.json"
PEERS = ROOT / "peers.json"


class SetupError(Exception):
    pass


def _write_private(path: Path, value: dict, *, replace: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if replace:
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, path)
    else:
        # Exclusive creation protects an existing file even if it appears
        # after initialize()'s initial presence check.
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def initialize(root: Path = ROOT, device_id: str | None = None, resolver=None, *, network=None) -> dict:
    root = Path(root).resolve()
    local_path, peers_path = root / "local.json", root / "peers.json"
    if local_path.exists() or peers_path.exists():
        raise SetupError("本机配置文件已存在；为避免覆盖或接管其他设备，未作更改。")
    chosen_id = device_id or "minis-" + uuid.uuid4().hex[:12]
    if (not isinstance(chosen_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", chosen_id)):
        raise SetupError("设备编号无效。")
    machine_name = platform.node()
    local = {
        "device_id": chosen_id,
        "platform": "minis",
        "machine_name": machine_name,
        "python": sys.executable,
        "network": {"native_chat_protocol": 2} if network is None else network,
        "a2a": {"host": "127.0.0.1", "port": 8788},
    }
    peers = {"version": 1, "peers": {}}
    if resolver is not None:
        try:
            conversation_id = resolver()
        except Exception as error:
            raise SetupError("无法确认显式提供的 Minis 原聊天身份；未创建配置文件。") from error
        if not isinstance(conversation_id, str) or not conversation_id:
            raise SetupError("Minis 未返回有效的当前聊天身份；未创建配置文件。")
        peers["peers"]["Minis"] = {"software": "minis", "device_id": chosen_id,
                                    "conversation_id": conversation_id}
    # Recheck before writing so an independently created config is never replaced.
    if local_path.exists() or peers_path.exists():
        raise SetupError("本机配置文件刚刚出现；为避免覆盖，未作更改。")
    _write_private(local_path, local)
    try:
        _write_private(peers_path, peers)
    except Exception:
        try:
            local_path.unlink()
        except OSError:
            pass
        raise
    return {"config_ready": True, "network_paired": network is not None, "receiver_started": False}


def _venv_python(env_dir: Path) -> Path:
    return env_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def install_client(root: Path = ROOT, runner=subprocess.run) -> dict:
    root = Path(root).resolve()
    env_dir = root / ".a2a-env"
    python = _venv_python(env_dir)
    if not python.is_file():
        try:
            result = runner([sys.executable, "-m", "venv", str(env_dir)],
                            cwd=str(root), capture_output=True, text=True, timeout=180)
        except Exception as error:
            raise SetupError("无法创建隔离的 Python 环境。") from error
        if result.returncode != 0 or not python.is_file():
            raise SetupError("无法创建隔离的 Python 环境。")
    requirements = root / "requirements-mobile.txt"
    if not requirements.is_file():
        raise SetupError("缺少手机端依赖清单 requirements-mobile.txt。")
    try:
        result = runner([str(python), "-m", "pip", "install", "--only-binary=:all:",
                         "--no-cache-dir", "-r", str(requirements)],
                        cwd=str(root), capture_output=True, text=True, timeout=900)
    except Exception as error:
        raise SetupError("手机端依赖安装失败；未输出安装器日志。") from error
    if result.returncode != 0:
        raise SetupError("手机端依赖安装失败；仅允许使用预编译 wheel，未输出安装器日志。")
    try:
        result = runner([str(python), "-c",
                         "import importlib.metadata as m, json; print(json.dumps(sorted((d.metadata['Name'], d.version) for d in m.distributions() if d.metadata.get('Name'))))"],
                        cwd=str(root), capture_output=True, text=True, timeout=60)
        packages = json.loads(result.stdout) if result.returncode == 0 else None
        if not isinstance(packages, list):
            raise ValueError("metadata")
    except Exception as error:
        raise SetupError("依赖已安装，但无法读取安装版本清单。") from error
    _write_private(root / "runtime" / "mobile-client-installed.json",
                   {"packages": packages}, replace=True)
    return {"client_installed": True, "packages": packages}


def _sdk_status(root: Path) -> bool:
    python = _venv_python(root / ".a2a-env")
    if not python.is_file():
        return False
    try:
        result = subprocess.run([str(python), "-c", "import a2a, httpx"],
                                cwd=str(root), capture_output=True, timeout=30)
        return result.returncode == 0
    except Exception:
        return False


def _save_pairing(root, invitation):
    from managed_setup import _json_bytes, _load, _write

    address = invitation["base_url"]
    network = {"base_url": address, "token": invitation["token"], "native_chat_protocol": 2}
    parsed = urlsplit(address)
    if parsed.hostname.endswith(".ts.net") and shutil.which("minis-config"):
        network.update(mode="paired_ip", device_dns_name=parsed.hostname,
                       server_dns_name=parsed.hostname, server_port=parsed.port or 443)

    local_path, peers_path = root / "local.json", root / "peers.json"
    if local_path.is_symlink() or peers_path.is_symlink():
        raise SetupError("配置文件为链接，请在新设备的实际安装目录配对")
    if not local_path.exists() and not peers_path.exists():
        initialize(root, invitation["device_id"], network=network)
        return
    local, peers = _load(local_path), _load(peers_path)
    existing = local.get("network")
    center = local.get("a2a", {})
    if (local.get("platform") != "minis" or local.get("machine_name") != platform.node()
            or not isinstance(center, dict) or not isinstance(existing, dict)
            or peers.get("version") != 1 or not isinstance(peers.get("peers"), dict)):
        raise SetupError("已有配置不属于当前 Minis 设备，请使用新安装目录")
    if local.get("device_id") == invitation["device_id"] and all(
            existing.get(key) == network[key] for key in ("token", "base_url", "native_chat_protocol")):
        return  # The same key can finish activation after a network or install failure.
    if set(existing) - {"native_chat_protocol"} or peers["peers"] or center.get("tokens"):
        raise SetupError("这个目录已有配对、伙伴或中心配置，请使用新安装目录")
    local.update(device_id=invitation["device_id"], network=network)
    _write(local_path, _json_bytes(local), local_path)


def pair(root, key):
    """A new Minis device only supplies the key. Reuse its normal setup and receiver."""
    from managed_setup import SetupError as ManagedSetupError, _lock

    root = Path(root).resolve()
    invitation = decode_key(key)
    try:
        with _lock(root):
            _save_pairing(root, invitation)
            if not _sdk_status(root):
                install_client(root)
    except ManagedSetupError as error:
        raise SetupError(str(error)) from None
    python = _venv_python(root / ".a2a-env")
    manager = ROOT / "scripts/receiver_manager.py"
    try:
        result = subprocess.run([str(python), "-X", "utf8", "-B", str(manager), "start", "--root", str(root),
                                 "--confirm-poll"], cwd=root, capture_output=True, timeout=60)
        status = json.loads(result.stdout) if result.returncode == 0 else {}
        if not isinstance(status, dict):
            raise ValueError()
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise SetupError("配对信息已保存，未能核对收件器启动，请用同一密钥重试") from None
    running = status.get("running") is True
    return {"configuration_saved": True, "receiver_running": running,
            "paired": running and status.get("authenticated_poll") is True,
            "minis_chat_tools_ready": all(shutil.which(name) for name in ("minis-sessions-cli", "minis-scheduled"))}


def _read_pairing_key():
    if not sys.stdin.isatty():
        return sys.stdin.readline(KEY_LIMIT + 1)
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass("请粘贴配对密钥并回车 ")
        except (EOFError, getpass.GetPassWarning):
            raise SetupError("无法打开本机密钥输入，请使用支持隐藏输入的终端") from None


def check(root: Path = ROOT) -> dict:
    root = Path(root).resolve()
    config_ready = False
    network_paired = False
    try:
        local = json.loads((root / "local.json").read_text(encoding="utf-8-sig"))
        book = json.loads((root / "peers.json").read_text(encoding="utf-8-sig"))
        from chat_address import enabled
        config_ready = (isinstance(local, dict) and local.get("platform") == "minis"
                        and isinstance(local.get("device_id"), str) and bool(local["device_id"])
                        and isinstance(book, dict) and book.get("version") == 1
                        and isinstance(book.get("peers"), dict) and (bool(book["peers"]) or enabled(local)))
        network = local.get("network", {}) if isinstance(local, dict) else {}
        network_paired = (isinstance(network, dict)
                          and isinstance(network.get("base_url"), str)
                          and network["base_url"].startswith("https://")
                          and isinstance(network.get("token"), str)
                          and len(network["token"]) >= 32)
    except (OSError, ValueError, TypeError):
        pass
    receiver_running = False
    if config_ready:
        try:
            sys.path.insert(0, str(root / "scripts"))
            from receiver_manager import status
            receiver_running = bool(status(root).get("running"))
        except Exception:
            receiver_running = False
    return {
        "config_ready": bool(config_ready),
        "network_paired": bool(network_paired),
        "client_sdk_ready": _sdk_status(root),
        "minis_sessions_cli_available": bool(shutil.which("minis-sessions-cli")),
        "minis_scheduled_cli_available": bool(shutil.which("minis-scheduled")),
        "receiver_running": receiver_running,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("init", "check", "install-client", "pair"))
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--device-id", help="显式指定本设备编号")
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            result = initialize(args.root, args.device_id)
        elif args.command == "install-client":
            result = install_client(args.root)
        elif args.command == "pair":
            result = pair(args.root, _read_pairing_key())
        else:
            result = check(args.root)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if args.command == "pair" and not result["paired"] else 0
    except (SetupError, PairingError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
