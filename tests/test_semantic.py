import io
import json
import socket
import socketserver
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

from local_learning_runtime.core import RuntimeErrorBase, Store, canonical
from local_learning_runtime.semantic import configure, local_config, synthesize


class LocalTeachingTests(unittest.TestCase):
    workspace = "example/generic"
    other = "second/generic"
    model = "qwen3:4b"
    port = 11434

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / "state")
        self.addCleanup(self.store.close)
        for workspace in (self.workspace, self.other):
            folder = self.root / workspace
            folder.mkdir(parents=True)
            self.store.register(workspace, folder, "generic")
        self.lessons = [{"title": "Reload settings after account changes", "kind": "memo",
                         "why": "The cache may live longer than the active user.", "basis": "inferred",
                         "takeaway": "Test a switch", "when": "Changing accounts", "category": "debugging",
                         "verification": "raw output /Users/private/log.txt", "path": "do-not-send.py"},
                        {"title": "The selected language changed", "kind": "claim", "basis": "observed"}]
        self.idea = {"title": "Check who owns a cache", "why": "A long-lived cache may outlast a session.",
                     "principle": "Bind user data to a matching lifetime.", "sources": [0, 1],
                     "try_next": "Compare two accounts in one process.", "question": "When does this cache expire?"}
        self.answer = {"headline": "Look for mismatched lifetimes", "insights": [self.idea]}
        # Exercise the stdlib HTTP implementation without opening a real socket on any OS.
        self.network = patch("socket.create_connection", side_effect=self.connect)
        self.connections = self.network.start()
        self.addCleanup(self.network.stop)
        self.sockets = []
        self.responses = []

    def connect(self, address, *args, **kwargs):
        self.assertEqual(address, ("127.0.0.1", self.port))
        sock = MagicMock(spec=socket.socket)
        sock.makefile.return_value = io.BytesIO(self.responses.pop(0))
        self.sockets.append(sock)
        return sock

    def queue(self, payload, status=200):
        raw = canonical(payload).encode()
        headers = f"HTTP/1.1 {status} Response\r\nContent-Length: {len(raw)}\r\nLocation: https://invalid.test\r\n\r\n"
        self.responses.append(headers.encode() + raw)

    def enable(self):
        return configure(self.store, self.workspace, self.model, self.port, True)

    def run_model(self, answer=None, **extra):
        self.queue({"details": {"format": "gguf"}})
        payload = {"done": True, "done_reason": "stop", "message": {
            "role": "assistant", "content": canonical(self.answer if answer is None else answer)}}
        self.queue(dict(payload, **extra))
        return synthesize(self.store, self.workspace, self.lessons)

    def test_explicit_scoped_opt_in_and_disable(self):
        self.assertIsNone(local_config(self.store, self.workspace))
        with self.assertRaises(RuntimeErrorBase):
            configure(self.store, self.workspace, self.model, self.port, False)
        self.assertEqual(self.enable()["status"], "ENABLED")
        self.assertEqual(local_config(self.store, self.workspace), {"model": self.model, "port": self.port})
        with self.assertRaises(RuntimeErrorBase):
            synthesize(self.store, self.other, self.lessons)
        for name, port in (("remote:cloud", 11434), ("chat-cloud", 11434), ("x/y", 11434),
                           ("https://example.org", 11434), ("x", True), ("x", 0), ("x", 65536)):
            with self.subTest(name=name, port=port), self.assertRaises(RuntimeErrorBase):
                configure(self.store, self.workspace, name, port, True)
        configure(self.store, self.workspace, None, self.port, True)
        with self.assertRaises(RuntimeErrorBase):
            synthesize(self.store, self.workspace, self.lessons)
        self.connections.assert_not_called()

    def test_real_protocol_bounded_input_no_state_writes(self):
        self.enable()
        before = self.store.db.total_changes
        self.assertEqual(self.run_model(), self.answer)
        self.assertEqual(len(self.sockets), 2)
        for sock, path in zip(self.sockets, ("show", "chat")):
            sent = b"".join(call.args[0] for call in sock.sendall.call_args_list).decode()
            self.assertTrue(sent.startswith("POST /api/" + path + " "))
            body = sent.split("\r\n\r\n", 1)[1]
            self.assertNotIn(self.workspace, body)
            self.assertNotIn("raw output", body)
            self.assertNotIn("do-not-send", body)
            self.assertLessEqual(len(body.encode()), 12000)
            request = json.loads(body)
            if path == "show":
                self.assertEqual(request, {"model": self.model})
            else:
                self.assertIs(request["stream"], False)
                self.assertEqual(request["format"], "json")
                self.assertNotIn("tools", request)
                rows = json.loads(request["messages"][1]["content"])
                self.assertEqual([row["index"] for row in rows], [0, 1])
        self.assertEqual(self.store.db.total_changes, before)

    def test_chinese_question_and_tentative_explanation(self):
        self.enable()
        self.lessons[0]["title"] = "切换账号后偏好仍然存在"
        result = {"headline": "检查缓存的生命周期", "insights": [
            {"title": "切换账号后重新加载偏好", "why": "缓存可能跨会话存活。", "principle": "让缓存跟随会话。",
             "try_next": "用两个账号测试切换。", "question": "何时应该清空缓存？", "sources": [0]}]}
        self.assertEqual(self.run_model(result), result)
        with self.assertRaisesRegex(RuntimeErrorBase, "language"):
            self.run_model()

    def test_remote_metadata_and_redirects_never_receive_lesson_content(self):
        self.enable()
        for status, extra in ((302, {}), (200, {"remote_host": "remote"}), (200, {"remote_model": "other"}),
                              (200, {"details": {}}), (500, {"error": "private error"})):
            self.queue(dict({"details": {"format": "gguf"}}, **extra), status)
            with self.assertRaises(RuntimeErrorBase) as error:
                synthesize(self.store, self.workspace, self.lessons)
            self.assertNotIn("private error", str(error.exception))
            self.assertEqual(len(self.sockets), 1)
            self.sockets.clear()

    def test_private_or_held_source_aborts_before_transport(self):
        self.enable()
        for field in ({"title": "test@example.com"}, {"title": "Read local/source.py"}, {"why": "token=secret"}, {"why": "/Users/name/log"},
                      {"takeaway": "Settings at C:\\private\\profile"}, {"needs_correction": True}):
            with self.subTest(field=field), self.assertRaises(RuntimeErrorBase):
                synthesize(self.store, self.workspace, [dict(self.lessons[0], **field)])
        self.connections.assert_not_called()

    def test_refuse_missing_sources_overclaims_tools_and_unsafe_prose(self):
        self.enable()
        for change in ({"sources": []}, {"sources": [False]}, {"sources": [0, 0]}, {"sources": [-1]},
                       {"sources": [2]}, {"why": "A stale cache caused this."}, {"why": "May leak user@test.org"},
                       {"sources": [0], "principle": "Across cases, compare the two paths."},
                       {"title": "Always clear all caches"}, {"question": "x" * 200},
                       {"try_next": "<script>untrusted</script>"}, {"tools": ["write"]}):
            with self.subTest(change=change), self.assertRaises(RuntimeErrorBase):
                self.run_model(dict(self.answer, insights=[dict(self.idea, **change)]))
        for kwargs in ({"done": False}, {"done_reason": "length"}, {"message": {"role": "assistant",
                       "tool_calls": [{"name": "call"}], "content": canonical(self.answer)}},
                       {"message": {"role": "assistant", "content": "x" * 34000}}):
            with self.assertRaises(RuntimeErrorBase):
                self.run_model(**kwargs)

    def test_settings_change_before_generation_stops_the_request(self):
        self.enable()
        config = local_config(self.store, self.workspace)
        self.queue({"details": {"format": "gguf"}})
        with patch("local_learning_runtime.semantic.local_config", side_effect=[config, None]):
            with self.assertRaisesRegex(RuntimeErrorBase, "settings changed"):
                synthesize(self.store, self.workspace, self.lessons)
        self.assertEqual(len(self.sockets), 1)

    def test_transport_errors_are_bounded_and_sanitized(self):
        self.enable()
        self.connections.side_effect = socket.timeout("private diagnostic")
        with self.assertRaises(RuntimeErrorBase) as error:
            synthesize(self.store, self.workspace, self.lessons)
        self.assertNotIn("private diagnostic", str(error.exception))
        self.connections.assert_called_once()

    def loopback(self):
        """Run a local-only HTTP fixture and retain request bodies only for this test."""
        self.network.stop()
        requests = []
        info = {"details": {"format": "gguf"}, "capabilities": ["completion"]}
        chat = {"done": True, "done_reason": "stop", "model": self.model,
                "message": {"role": "assistant", "content": canonical(self.answer)}}
        slow = threading.Event()
        stop = threading.Event()

        class Fixture(ThreadingHTTPServer):
            # Avoid even a reverse-DNS lookup in the standard HTTPServer.server_bind.
            def server_bind(self):
                socketserver.TCPServer.server_bind(self)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, data))
                reply = info if self.path == "/api/show" else chat
                body = canonical(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.path == "/api/chat" and slow.is_set():
                    # Each byte arrives within the socket timeout, but the whole response exceeds it.
                    for byte in body:
                        if stop.wait(0.10):
                            break
                        try:
                            self.wfile.write(bytes([byte]))
                        except OSError:
                            break
                else:
                    self.wfile.write(body)

        server = Fixture(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.addCleanup(stop.set)
        self.port = server.server_address[1]
        self.enable()
        return requests, info, chat, slow

    def test_loopback_round_trip_and_provider_boundaries(self):
        requests, info, chat, _ = self.loopback()
        self.assertEqual(synthesize(self.store, self.workspace, self.lessons), self.answer)
        self.assertEqual([path for path, _ in requests], ["/api/show", "/api/chat"])
        self.assertEqual(requests[0][1], {"model": self.model})
        self.assertNotIn("/Users/", canonical(requests))
        self.assertEqual(requests[1][1]["options"]["num_predict"], 1200)
        # Even complete-looking JSON cannot justify accepting a token-limited response.
        for reason in ("length", "limit", None):
            chat["done_reason"] = reason
            with self.assertRaises(RuntimeErrorBase):
                synthesize(self.store, self.workspace, self.lessons)
        del chat["done_reason"]
        with self.assertRaises(RuntimeErrorBase):
            synthesize(self.store, self.workspace, self.lessons)
        for change in ({"remote_host": "example.invalid"}, {"remote_model": "other"},
                       {"details": {"format": "cloud"}}, {"capabilities": ["embedding"]}):
            requests.clear()
            with patch.dict(info, change), self.assertRaises(RuntimeErrorBase):
                synthesize(self.store, self.workspace, self.lessons)
            self.assertEqual(requests, [("/api/show", {"model": self.model})])

    def test_loopback_shared_wall_deadline_stops_trickled_data(self):
        from local_learning_runtime import semantic
        self.assertEqual(semantic._TIMEOUT, 30)
        requests, _, _, slow = self.loopback()
        slow.set()
        started = time.monotonic()
        with patch.object(semantic, "_TIMEOUT", 0.6), self.assertRaises(RuntimeErrorBase):
            synthesize(self.store, self.workspace, self.lessons)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual([path for path, _ in requests], ["/api/show", "/api/chat"])
