"""Recover an existing Windows Desktop connection using a temporary local chat."""

import asyncio
import ctypes
from ctypes import wintypes
import os
import subprocess
import uuid

from codex_ipc import CodexAppServer, CodexDesktopContext, DESKTOP_PIPE, verify_desktop_connection


PACKAGE = "OpenAI.Codex_2p2nqsd0c76g0"
PIPE_DIRECTORY = "\\\\.\\pipe\\"
RELAY_TITLE = "AI 协作桌面登记"
READY_TIMEOUT = 28


def _user_token(process):
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    token = wintypes.HANDLE()
    if not api.OpenProcessToken(process, 8, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD()
        api.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        value = ctypes.create_string_buffer(size.value)
        if not api.GetTokenInformation(token, 1, value, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return value
    finally:
        ctypes.windll.kernel32.CloseHandle(token)


def _same_desktop(pid):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    current_session, peer_session = wintypes.DWORD(), wintypes.DWORD()
    if (not kernel.ProcessIdToSessionId(os.getpid(), ctypes.byref(current_session))
            or not kernel.ProcessIdToSessionId(pid, ctypes.byref(peer_session))
            or current_session.value != peer_session.value):
        return False
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    process = wintypes.HANDLE(kernel.OpenProcess(0x1000, False, pid))
    if not process:
        return False
    try:
        family = ctypes.create_unicode_buffer(256)
        size = wintypes.UINT(len(family))
        if kernel.GetPackageFamilyName(process, ctypes.byref(size), family) or family.value != PACKAGE:
            return False
        local_user = _user_token(wintypes.HANDLE(kernel.GetCurrentProcess()))
        peer_user = _user_token(process)
        sid = ctypes.POINTER(ctypes.c_void_p)
        return bool(ctypes.windll.advapi32.EqualSid(ctypes.cast(local_user, sid).contents,
                                                   ctypes.cast(peer_user, sid).contents))
    except OSError:
        return False
    finally:
        kernel.CloseHandle(process)


def _pipe_owner(pipe):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    # Read only handle metadata. A pipe claiming this name cannot impersonate the opener.
    flags = 0x100000 | 0x10000  # SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION
    handle = kernel.CreateFileW(ctypes.c_wchar_p(pipe), 0x80, 0, None, 3, flags, None)
    if handle == ctypes.c_void_p(-1).value:
        return None
    try:
        pid = wintypes.DWORD()
        if kernel.GetNamedPipeServerProcessId(wintypes.HANDLE(handle), ctypes.byref(pid)):
            return pid.value
    finally:
        kernel.CloseHandle(wintypes.HANDLE(handle))
    return None


def _desktop_endpoint():
    endpoints = []
    for name in os.listdir(PIPE_DIRECTORY):
        pipe = PIPE_DIRECTORY + name
        if DESKTOP_PIPE.fullmatch(pipe):
            pid = _pipe_owner(pipe)
            if pid and _same_desktop(pid):
                endpoints.append((pipe, pid))
    return endpoints[0] if len(endpoints) == 1 else None


def _registered(context, pid):
    return (_pipe_owner(context.pipe) == pid and _same_desktop(pid)
            and verify_desktop_connection(context) and _pipe_owner(context.pipe) == pid)


def _wake(relay):
    guid = ctypes.c_ubyte * 16
    manager_class = guid.from_buffer_copy(uuid.UUID("45ba127d-10a8-46ea-8ab7-56ea9078943c").bytes_le)
    manager_interface = guid.from_buffer_copy(uuid.UUID("2e941141-7f97-4756-ba1d-9decde894a3d").bytes_le)
    ole = ctypes.windll.ole32
    if ole.CoInitializeEx(None, 2) < 0:
        return False
    manager = ctypes.c_void_p()
    try:
        if ole.CoCreateInstance(ctypes.byref(manager_class), None, 1,
                                ctypes.byref(manager_interface), ctypes.byref(manager)) < 0:
            return False
        methods = ctypes.cast(manager, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        activate = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_wchar_p,
                                      ctypes.c_wchar_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong))(methods[3])
        try:
            return activate(manager, PACKAGE + "!App", f"codex://threads/wake/{relay}",
                            2, ctypes.byref(wintypes.DWORD())) == 0
        finally:
            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(methods[2])(manager)
    finally:
        ole.CoUninitialize()


async def _new_relay(root, executable):
    client = CodexAppServer()
    try:
        await client.ready(executable)
        result = await client.request("thread/start", {
            "model": "gpt-6.2-sol", "cwd": str(root), "config": {"model_reasoning_effort": "low"},
            "approvalPolicy": "never", "sandbox": "read-only", "ephemeral": False,
        })
        thread = result.get("thread", {})
        relay = thread.get("id", "")
        if str(uuid.UUID(relay)) != relay or thread.get("ephemeral") is not False:
            return None
        await client.request("thread/name/set", {"threadId": relay, "name": RELAY_TITLE})
        return relay
    finally:
        await client.close()


async def _queue(root, executable, relay):
    # The relay chat receives no command, credentials, connection address or business message.
    prompt = "AI 协作正在后台登记桌面连接。请只回复「就绪」。"
    process = await asyncio.create_subprocess_exec(executable, "queue", "--thread", relay, "--message=" + prompt,
                                                   cwd=root, stdout=asyncio.subprocess.DEVNULL,
                                                   stderr=asyncio.subprocess.DEVNULL,
                                                   creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        return await asyncio.wait_for(process.wait(), 6) == 0
    except (TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
        raise


async def recover(root, executable):
    endpoint = await asyncio.to_thread(_desktop_endpoint)
    if endpoint is None:
        return None
    relay = await _new_relay(root, executable)
    if not relay or not await _queue(root, executable, relay) or not await asyncio.to_thread(_wake, relay):
        return None

    pipe, pid = endpoint
    context = CodexDesktopContext(relay, pipe)
    async with asyncio.timeout(READY_TIMEOUT):
        while True:
            if await asyncio.to_thread(_registered, context, pid):
                return context
            await asyncio.sleep(0.5)
