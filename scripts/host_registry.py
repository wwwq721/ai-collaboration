"""Native adapters registered by trusted package code, never request data.

Factories are constructors exposing the native adapter interface. Registration
does not execute constructors, import named modules, read configuration, or
probe a host. Built-in factories are None because get_adapter constructs the
existing NativeAdapter for those three implementations.
"""
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from threading import RLock
import time


BUILTIN_SOFTWARE = frozenset({"codex", "workbuddy", "minis"})
_REQUIRED_METHODS = ("current_chat", "find_chats", "verify_target", "deliver", "capabilities")
_SOFTWARE_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
_ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,127}\Z")
_SYSTEM_ENV = frozenset({
    "ALLUSERSPROFILE", "APPDATA", "COMPUTERNAME", "COMSPEC", "HOME", "HOMEDRIVE", "HOMEPATH",
    "LOCALAPPDATA", "LOGNAME", "NUMBER_OF_PROCESSORS", "OLDPWD", "OS", "PATH", "PATHEXT",
    "PROCESSOR_ARCHITECTURE", "PROGRAMDATA", "PROGRAMFILES", "PSMODULEPATH", "PUBLIC", "PWD",
    "SHELL", "SYSTEMDRIVE", "SYSTEMROOT", "TEMP", "TERM", "TMP", "USER", "USERDOMAIN",
    "USERNAME", "USERPROFILE", "WINDIR", "CODEX_HOME", "PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "LANG", "LC_ALL",
})
_LOCK = RLock()
_ADAPTERS = {
    "codex": (None, ("CODEX_THREAD_ID",)),
    "workbuddy": (None, ("CODEBUDDY_SESSION_ID",)),
    "minis": (None, ("MINIS_CHAT_SESSION_ID",)),
}
# Keep this exact object shared with importers; registration updates it in place.
NATIVE_SOFTWARE = set(_ADAPTERS)
_PATH_LOCK = RLock()
_PATH_PURPOSE = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
_PATH_EVIDENCE = frozenset({"native_pipe", "native_cli", "native_sdk"})
_PATH_LOCK_TIMEOUT = 0.75
_PATH_MAX_BYTES = 1024 * 1024


def _name(name):
    if not isinstance(name, str) or not _SOFTWARE_NAME.fullmatch(name) or name == "a2a":
        raise ValueError("原生软件名须为小写英数、下划线或连字符，不能使用外部协议名称")
    return name


def _identity_keys(keys):
    if isinstance(keys, (str, bytes)):
        raise ValueError("宿主身份环境字段须为字段名集合")
    try:
        keys = tuple(keys)
    except TypeError as error:
        raise ValueError("宿主身份环境字段须为字段名集合") from error
    if not keys or any(not isinstance(key, str) or not _ENV_NAME.fullmatch(key) or key in _SYSTEM_ENV for key in keys):
        raise ValueError("宿主身份字段须是专用的大写环境字段，不能复用系统选项")
    if len(set(keys)) != len(keys):
        raise ValueError("宿主身份环境字段重复")
    return tuple(sorted(keys))


def register_adapter(name, factory, identity_env_keys):
    """Register a trusted constructor and its unique per-call identity fields.

    Registration is per software. Adapters obtain any required account context
    from the running host and verify the original chat on each operation.
    Exact repeated registration is harmless. A conflicting factory or identity
    binding is rejected atomically, so an import cannot silently change the
    meaning of an already configured host. Ordinary requests never call this.
    """
    name, keys = _name(name), _identity_keys(identity_env_keys)
    if factory is None:
        if name not in BUILTIN_SOFTWARE:
            raise ValueError("新增原生软件需要可信适配器构造器")
    elif not callable(factory) or any(not callable(getattr(factory, method, None)) for method in _REQUIRED_METHODS):
        raise ValueError("原生适配器构造器缺少必需的原聊天接口")
    with _LOCK:
        previous = _ADAPTERS.get(name)
        if previous is not None:
            if previous[0] is factory and previous[1] == keys:
                return
            raise ValueError("原生软件已有不同的构造器或宿主身份绑定")
        if any(set(keys).intersection(registered_keys) for _, registered_keys in _ADAPTERS.values()):
            raise ValueError("宿主身份环境字段已属于其他原生软件")
        _ADAPTERS[name] = (factory, keys)
        NATIVE_SOFTWARE.add(name)


def adapter_factory(name):
    """Return the trusted constructor, or None for a built-in implementation."""
    name = _name(name)
    with _LOCK:
        if name not in _ADAPTERS:
            raise ValueError("该软件尚无可信原生适配器")
        return _ADAPTERS[name][0]


def identity_keys():
    """All declared identity fields; never a mutable copy of registry state."""
    with _LOCK:
        return frozenset(key for _, keys in _ADAPTERS.values() for key in keys)


def current_sources(environ):
    """Return every declared source, leaving ambiguity visible to the caller.

    Aliases for the same software and same conversation are deduplicated. Two
    different conversations or two different software identities remain two
    entries; this function never picks a default priority among them.
    """
    if not isinstance(environ, Mapping):
        raise ValueError("本次宿主身份上下文须为环境字段映射")
    with _LOCK:
        entries = tuple((name, keys) for name, (_, keys) in _ADAPTERS.items())
    sources, seen = [], set()
    for software, keys in entries:
        for key in keys:
            value = environ.get(key)
            if value is None or value == "":
                continue
            if (not isinstance(value, str) or not value.strip() or len(value) > 512
                    or any(ord(char) < 32 or ord(char) == 127 for char in value)):
                raise ValueError("本次宿主原聊天身份格式无效")
            source = software, value
            if source not in seen:
                sources.append(source)
                seen.add(source)
    return sources


def _path_stat(path, directory=False, missing=False):
    try:
        value = path.lstat()
    except FileNotFoundError:
        if missing:
            return None
        raise
    if (stat.S_ISLNK(value.st_mode)
            or getattr(value, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
        raise ValueError("linked software path storage")
    if directory:
        valid = stat.S_ISDIR(value.st_mode)
    else:
        valid = stat.S_ISREG(value.st_mode) and value.st_nlink == 1
    if not valid:
        raise ValueError("invalid software path storage")
    return value


def _path_locations(root, create=False):
    root = Path(root).absolute()
    for part in (root, *root.parents):
        _path_stat(part, directory=True)
    root = root.resolve(strict=True)
    directory = root / "runtime"
    if _path_stat(directory, directory=True, missing=True) is None:
        if not create:
            return None
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        _path_stat(directory, directory=True)
    record, lock = directory / "software-paths.json", directory / "software-paths.lock"
    _path_stat(record, missing=True)
    _path_stat(lock, missing=True)
    return record, lock


def _path_open(path, flags, mode):
    _path_stat(path, missing=True)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        opened, current = os.fstat(descriptor), _path_stat(path)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)):
            raise ValueError("software path storage changed")
        stream = os.fdopen(descriptor, mode)
    except BaseException:
        os.close(descriptor)
        raise
    return stream


def _path_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate software path field")
        result[key] = value
    return result


def _read_software_paths(path):
    if _path_stat(path, missing=True) is None:
        return {}
    with _path_open(path, os.O_RDONLY, "rb") as stream:
        raw = stream.read(_PATH_MAX_BYTES + 1)
    if len(raw) > _PATH_MAX_BYTES:
        raise ValueError("software path storage too large")
    document = json.loads(raw.decode("utf-8"), object_pairs_hook=_path_pairs)
    if not isinstance(document, dict):
        raise ValueError("invalid software path document")
    for software, purposes in document.items():
        _name(software)
        if not isinstance(purposes, dict):
            raise ValueError("invalid software path purposes")
        for purpose, record in purposes.items():
            if (not _PATH_PURPOSE.fullmatch(purpose) or not isinstance(record, dict)
                    or set(record) != {"path", "first_used", "evidence"}
                    or record["evidence"] not in _PATH_EVIDENCE
                    or not isinstance(record["path"], str) or not Path(record["path"]).is_absolute()
                    or any(ord(char) < 32 for char in record["path"])
                    or not isinstance(record["first_used"], str)
                    or datetime.fromisoformat(record["first_used"]).tzinfo is None):
                raise ValueError("invalid software path record")
    return document


@contextmanager
def _software_paths_lock(root):
    deadline = time.monotonic() + _PATH_LOCK_TIMEOUT
    if not _PATH_LOCK.acquire(timeout=_PATH_LOCK_TIMEOUT):
        raise TimeoutError("software path lock busy")
    try:
        record, lock = _path_locations(root, create=True)
        with _path_open(lock, os.O_RDWR | os.O_CREAT, "r+b") as stream:
            if os.name == "nt":
                import msvcrt

                def acquire():
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)

                def release():
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                def acquire():
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

                def release():
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            while True:
                try:
                    acquire()
                    break
                except OSError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("software path lock busy") from None
                    time.sleep(min(0.02, remaining))
            try:
                _path_locations(root)
                current = _path_stat(lock)
                opened = os.fstat(stream.fileno())
                if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
                    raise ValueError("software path lock changed")
                if opened.st_size == 0:
                    stream.write(b"\0")
                    stream.flush()
                yield record
            finally:
                release()
    finally:
        _PATH_LOCK.release()


def _write_software_paths(root, path, document):
    raw = (json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    if len(raw) > _PATH_MAX_BYTES:
        raise ValueError("software path storage too large")
    _path_locations(root)
    descriptor, name = tempfile.mkstemp(prefix=".software-paths-", dir=path.parent)
    temporary = Path(name)
    identity = os.fstat(descriptor)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        _path_locations(root)
        current = _path_stat(temporary)
        if (identity.st_dev, identity.st_ino) != (current.st_dev, current.st_ino):
            raise ValueError("temporary software path storage changed")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            current = _path_stat(temporary)
            if (identity.st_dev, identity.st_ino) == (current.st_dev, current.st_ino):
                temporary.unlink()


def record_software_path(root, software, purpose, path, evidence):
    """Remember one verified software location; never affect delivery on failure.

    Call only after the native interface was actually used. Records are facts,
    not launch settings, source identities, or per-conversation admission.
    """
    try:
        adapter_factory(software)
        if (not isinstance(purpose, str) or not _PATH_PURPOSE.fullmatch(purpose)
                or evidence not in _PATH_EVIDENCE):
            return False
        locations = _path_locations(root)
        if locations and purpose in _read_software_paths(locations[0]).get(software, {}):
            return True
        path = Path(path)
        if not path.is_absolute():
            return False
        path = path.resolve(strict=True)
        if not (path.is_file() or path.is_dir()) or any(ord(char) < 32 for char in str(path)):
            return False
        with _software_paths_lock(root) as destination:
            document = _read_software_paths(destination)
            if purpose in document.get(software, {}):
                return True
            document.setdefault(software, {})[purpose] = {
                "path": str(path), "first_used": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "evidence": evidence,
            }
            _write_software_paths(root, destination, document)
        return True
    except Exception:
        return False


def software_paths(root, software=None):
    """Read first-use locations without creating storage or probing a host."""
    try:
        if software is not None:
            _name(software)
        locations = _path_locations(root)
        document = _read_software_paths(locations[0]) if locations else {}
        return document if software is None else document.get(software, {})
    except Exception:
        return {}
