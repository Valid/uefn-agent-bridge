"""Shared token lookup and read-only Windows editor observations."""

from __future__ import annotations

import ctypes
import os
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

try:
    from . import updates
except ImportError:
    import updates


def bridge_token(bridge_dir: str) -> str:
    token = os.environ.get("UEFN_BRIDGE_TOKEN")
    if token is not None:
        return token.strip()
    filename = updates.load_settings(bridge_dir).get("auth_token_file") if bridge_dir else None
    if not filename:
        return ""
    try:
        return (Path(bridge_dir) / filename).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return ""


def _editor_modals() -> list[dict]:
    """Report other visible windows belonging to this editor, without interacting."""
    if sys.platform != "win32":
        return []
    try:
        from ctypes import wintypes

        user = ctypes.windll.user32
        pid = ctypes.windll.kernel32.GetCurrentProcessId()
        windows = []
        # HWND is pointer-sized, including when passed back to user32. InternalGetWindowText
        # never sends WM_GETTEXT, so it cannot hang while the game thread is blocked.
        user.IsWindowVisible.argtypes = [wintypes.HWND]
        user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        for func in (user.InternalGetWindowText, user.GetClassNameW):
            func.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def collect(hwnd, _):
            owner = wintypes.DWORD()
            user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value != pid or not user.IsWindowVisible(hwnd):
                return True
            title = ctypes.create_unicode_buffer(1024)
            if user.InternalGetWindowText(hwnd, title, len(title)):
                name = ctypes.create_unicode_buffer(256)
                user.GetClassNameW(hwnd, name, len(name))
                rect = wintypes.RECT()
                user.GetWindowRect(hwnd, ctypes.byref(rect))
                area = (rect.right - rect.left) * (rect.bottom - rect.top)
                windows.append((area, {"title": title.value, "class": name.value}))
            return True

        user.EnumWindows(collect, 0)
        if not windows:
            return []
        main = max(windows, key=lambda item: ("Unreal Editor" in item[1]["title"], item[0]))
        return [item[1] for item in windows if item is not main][:10]
    except (AttributeError, OSError, ctypes.ArgumentError):
        return []


def _listener_pid(port: int) -> int | None:
    """Read IPv4 listeners, including wildcard bindings that accept loopback."""
    try:
        table = ctypes.windll.iphlpapi.GetExtendedTcpTable
        size = ctypes.c_ulong()
        # TCP_TABLE_OWNER_PID_LISTENER (3), ERROR_INSUFFICIENT_BUFFER (122).
        if table(None, ctypes.byref(size), False, socket.AF_INET, 3, 0) != 122:
            raise OSError("Cannot size TCP table")
        buf = ctypes.create_string_buffer(size.value)
        if table(buf, ctypes.byref(size), False, socket.AF_INET, 3, 0):
            raise OSError("Cannot read TCP table")
        count, = struct.unpack_from("<I", buf)
        row = struct.Struct("<I4sIIII")  # MIB_TCPROW_OWNER_PID
        for i in range(count):
            _, address, local_port, _, _, pid = row.unpack_from(buf, 4 + i * row.size)
            if address in (b"\x7f\0\0\1", b"\0" * 4) and local_port == socket.htons(port):
                return pid
        return None
    except (AttributeError, OSError, ctypes.ArgumentError, struct.error):
        output = subprocess.check_output(
            ["netstat", "-ano", "-p", "TCP"], timeout=3, text=True, errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for line in output.splitlines():
            fields = line.split()
            if (len(fields) == 5 and fields[0] == "TCP" and fields[3] == "LISTENING"
                    and fields[1] in (f"127.0.0.1:{port}", f"0.0.0.0:{port}")):
                return int(fields[4])
        return None


_owner_cache = None


def port_owner(port: int) -> dict:
    global _owner_cache
    result = {"port": port, "pid": None, "owner": "unknown"}
    if sys.platform != "win32":
        return result
    now = time.monotonic()
    cached = _owner_cache
    if cached and cached[0] > now and cached[1]["port"] == port:
        return cached[1].copy()
    try:
        pid = _listener_pid(port)
        result["pid"] = pid
        result["owner"] = "none" if pid is None else "self" if pid == os.getpid() else "other"
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    _owner_cache = (now + 30, result.copy())
    return result
