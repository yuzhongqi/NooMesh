"""Cross-platform & Windows compatibility tests for NooMesh runtime and tray HUD."""

import json
import socket
import socketserver
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from local_learning_runtime.clients import _is_llr_command
from local_learning_runtime.core import RuntimeErrorBase, Store, canonical
from local_learning_runtime.menubar import (
    _read_pid,
    _windows_csc_reference_args,
    build_windows_tray_app,
    windows_tray_source_path,
)
from local_learning_runtime.platform_compat import (
    detached_popen_kwargs,
    is_lock_held,
    lock_file_exclusive,
    quote_shell_command,
    safe_chmod,
    unlock_file,
)


class WindowsCompatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_file_lock_roundtrip_and_nonblocking_probe(self):
        lock_path = self.home / "test.lock"
        self.assertFalse(is_lock_held(lock_path))
        with lock_path.open("a+b") as handle:
            self.assertTrue(lock_file_exclusive(handle, blocking=False))
            unlock_file(handle)
        self.assertFalse(is_lock_held(lock_path))
        safe_chmod(lock_path, 0o600)

    def test_shell_quoting_and_client_command_detection(self):
        self.assertTrue(_is_llr_command(r"C:\Users\dev\.local\venv\Scripts\python.exe C:\Users\dev\Developer\NooMesh\tools\llr.py"))
        self.assertTrue(_is_llr_command("/Users/dev/NooMesh/tools/llr.py --home /tmp/h"))
        quoted = quote_shell_command(["python", "C:\\Program Files\\NooMesh\\llr.py", "--home", "C:\\Users\\a b"])
        self.assertIn("llr.py", quoted)
        kwargs = detached_popen_kwargs(hide_window=True)
        self.assertTrue("start_new_session" in kwargs or "creationflags" in kwargs)

    def test_windows_tray_source_and_csc_references(self):
        src = windows_tray_source_path()
        self.assertTrue(src.is_file())
        self.assertEqual(src.name, "NooMeshTray.cs")
        text = src.read_text(encoding="utf-8")
        self.assertIn("KnowledgeKindInfo", text)
        self.assertIn("menubar-update", text)
        self.assertIn("menubar-workspace-add", text)
        self.assertIn("new UTF8Encoding(false)", text)

        bom_pid = self.home / "bom.pid"
        bom_pid.write_bytes(b"\xef\xbb\xbf11428\n")
        self.assertEqual(_read_pid(bom_pid), 11428)

        fake_fx = self.root / "v4.0.30319"
        fake_wpf = fake_fx / "WPF"
        fake_wpf.mkdir(parents=True)
        (fake_wpf / "PresentationFramework.dll").write_bytes(b"")
        (fake_fx / "System.Windows.Forms.dll").write_bytes(b"")
        args = _windows_csc_reference_args(fake_fx / "csc.exe")
        self.assertTrue(any("PresentationFramework.dll" in a for a in args))
        self.assertTrue(any("System.Windows.Forms.dll" in a for a in args))
        self.assertTrue(any("System.Web.Extensions.dll" in a for a in args))

    def test_windows_tcp_ipc_loopback_authentication(self):
        from local_learning_runtime import host as host_mod

        store = Store(self.home)
        store.close()
        with mock.patch.object(host_mod, "IS_POSIX", False):
            ep = host_mod.endpoint(self.home)
            self.assertEqual(ep.name, "host.endpoint.json")

            class _TcpTestServer(socketserver.ThreadingTCPServer):
                daemon_threads = True
                allow_reuse_address = False

                def __init__(self, home_dir):
                    self.home = home_dir
                    self.idle_seconds = 60
                    self.last_used = 0.0
                    self.stopping = threading.Event()
                    self.working = threading.Event()
                    self.mission_lock = threading.Lock()
                    self.slots = threading.BoundedSemaphore(8)
                    self.active_lock = threading.Lock()
                    self.active_requests = 0
                    self.socket_path = host_mod.endpoint(home_dir)
                    self.auth_token = "a" * 64
                    super().__init__(("127.0.0.1", 0), host_mod.AgentHandler)
                    self.socket_path.write_text(
                        canonical({
                            "host": "127.0.0.1",
                            "port": self.server_address[1],
                            "token": self.auth_token,
                            "pid": 12345,
                        }),
                        encoding="utf-8",
                    )

            srv = _TcpTestServer(self.home)
            srv.worker = threading.Thread(target=lambda: None, daemon=True)
            t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            t.start()
            try:
                health = host_mod.raw_call(self.home, {"method": "health"}, timeout=5)
                self.assertEqual(health["status"], "READY")

                # Requests with a wrong token must be rejected
                port = srv.server_address[1]
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    sock.settimeout(5)
                    sock.connect(("127.0.0.1", port))
                    sock.sendall(canonical({"method": "health", "auth_token": "b" * 64}).encode() + b"\n")
                    resp = json.loads(sock.makefile("rb").readline())
                self.assertIn("Unauthorized", resp.get("error", ""))
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2)

    @unittest.skipUnless(sys.platform == "win32", "Native Windows csc.exe compilation runs on Windows")
    def test_windows_tray_compiles_natively(self):
        exe = build_windows_tray_app(self.home)
        self.assertTrue(exe.is_file())
        self.assertTrue(exe.name.startswith("NooMeshTray-"))
        self.assertTrue(exe.name.endswith(".exe"))

    def test_windows_tray_duration_formatter_uses_64bit_long(self):
        src = Path(__file__).resolve().parents[1] / "adapters" / "windows_tray" / "NooMeshTray.cs"
        text = src.read_text(encoding="utf-8")
        self.assertIn("public static long Long(", text)
        self.assertIn("private static string FormatDurationMs(long ms)", text)
        self.assertIn('JsonHelpers.Long(rec, "net_ms", 0)', text)
        self.assertIn('JsonHelpers.Long(rec, "active_ms", 0)', text)


if __name__ == "__main__":
    unittest.main()
