"""Windows observations and shared bridge authentication settings."""

import ctypes
import json
import os
import socket
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bridge import safety


class SafetyTests(unittest.TestCase):
    def test_token_file_relative_to_bridge_and_env_precedence(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ):
            os.environ.pop("UEFN_BRIDGE_TOKEN", None)
            path = Path(folder) / "sample.txt"
            (Path(folder) / "settings.json").write_text(json.dumps({"auth_token_file": path.name}))
            path.write_text("  synthetic value\n")
            self.assertEqual(safety.bridge_token(folder), "synthetic value")
            os.environ["UEFN_BRIDGE_TOKEN"] = "override"
            self.assertEqual(safety.bridge_token(folder), "override")
            del os.environ["UEFN_BRIDGE_TOKEN"]
            path.write_text("  \n")
            self.assertFalse(safety.bridge_token(folder))

    @mock.patch.object(safety.sys, "platform", "linux")
    def test_non_windows(self):
        self.assertEqual(safety._editor_modals(), [])
        self.assertEqual(safety.port_owner(8000), {"port": 8000, "pid": None, "owner": "unknown"})

    @mock.patch.object(safety.sys, "platform", "win32")
    def test_visible_titled_windows_in_this_process_only(self):
        api = mock.Mock()
        api.kernel32.GetCurrentProcessId.return_value = 23
        user = api.user32
        user.EnumWindows.side_effect = lambda callback, arg: all(callback(i, arg) for i in range(1, 18))
        user.IsWindowVisible.side_effect = lambda hwnd: hwnd != 2

        def pid(hwnd, out):
            out._obj.value = 99 if hwnd == 1 else 23
            return 1

        def title(hwnd, buf, size):
            buf.value = {3: "", 4: "Map - Unreal Editor"}.get(hwnd, f"Save {hwnd}")
            return len(buf.value)

        def window_class(hwnd, buf, size):
            buf.value = "Dialog"
            return len(buf.value)

        user.GetWindowThreadProcessId.side_effect = pid
        user.InternalGetWindowText.side_effect = title
        user.GetClassNameW.side_effect = window_class
        with mock.patch.object(ctypes, "windll", api, create=True), mock.patch.object(
            ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, create=True
        ):
            self.assertEqual(safety._editor_modals(), [
                {"title": f"Save {i}", "class": "Dialog"} for i in range(5, 15)
            ])

    @mock.patch.object(safety.sys, "platform", "win32")
    def test_port_ownership_and_cache(self):
        with mock.patch.object(safety, "_owner_cache", None), mock.patch.object(
            safety, "_listener_pid", side_effect=[os.getpid(), 123456, None, OSError()]
        ) as lookup, mock.patch.object(safety.time, "monotonic", return_value=0) as clock:
            self.assertEqual(safety.port_owner(8000), {"port": 8000, "pid": os.getpid(), "owner": "self"})
            clock.return_value = 29
            self.assertEqual(safety.port_owner(8000)["owner"], "self")
            lookup.assert_called_once_with(8000)
            clock.return_value = 31
            self.assertEqual(safety.port_owner(8000)["owner"], "other")
            self.assertEqual(safety.port_owner(8123)["owner"], "none")
            self.assertEqual(safety.port_owner(8124)["owner"], "unknown")

    def test_windows_tcp_table(self):
        api = mock.Mock()
        table = struct.pack("<I", 2) + b"".join(
            struct.pack("<I4sIIII", 2, socket.inet_aton(ip), socket.htons(8123), 0, 0, pid)
            for ip, pid in [("192.0.2.1", 98), ("127.0.0.1", 77)]
        )

        def read_table(buf, size, *args):
            size._obj.value = len(table)
            if buf is None:
                return 122
            ctypes.memmove(buf, table, len(table))
            return 0

        api.iphlpapi.GetExtendedTcpTable.side_effect = read_table
        with mock.patch.object(ctypes, "windll", api, create=True):
            self.assertEqual(safety._listener_pid(8123), 77)
            self.assertIsNone(safety._listener_pid(8000))

    def test_netstat_fallback(self):
        output = ("  TCP  127.0.0.1:8000  127.0.0.1:50  ESTABLISHED  90\n"
                  "  TCP  0.0.0.0:8000    0.0.0.0:0     LISTENING    77\n")
        with mock.patch.object(ctypes, "windll", None, create=True), mock.patch.object(
            safety.subprocess, "check_output", return_value=output
        ) as run:
            self.assertEqual(safety._listener_pid(8000), 77)
            self.assertEqual(run.call_args.args[0], ["netstat", "-ano", "-p", "TCP"])
            self.assertEqual(run.call_args.kwargs["timeout"], 3)
