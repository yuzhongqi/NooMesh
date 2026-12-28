"""Offline tests for the Feishu transport, local pairing and session selection."""

import contextlib
import importlib.util
import io
import json
import os
import queue
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from local_learning_runtime import cli, feishu, feishu_ws, host
from local_learning_runtime.core import RuntimeErrorBase, Store
from local_learning_runtime.feishu_sessions import heartbeat
from local_learning_runtime.inbox import register_live_session


class FeishuTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name))
        self.addCleanup(self.store.close)
        self.home = self.store.home
        self.config = self.home / "feishu.json"
        self.serial = 0

    def enable(self):
        feishu.configure_feishu(self.store, True, "cli_demo", "test-secret", True)
        self.connection = feishu.read_config(self.home)["connection"]

    def event(self, text, user="ou_owner", chat="oc_personal"):
        self.serial += 1
        return {"schema": "2.0", "header": {"event_type": "im.message.receive_v1",
                                              "app_id": "cli_demo", "tenant_key": "tenant1"},
                "event": {"sender": {"sender_id": {"open_id": user}, "sender_type": "user"},
                          "message": {"message_id": f"om_{self.serial}", "chat_id": chat,
                                      "chat_type": "p2p", "message_type": "text",
                                      "create_time": str(int(time.time() * 1000)),
                                      "content": json.dumps({"text": text})}}}

    def receive(self, event):
        return feishu.handle_event(self.store, event, self.connection)

    def pair(self):
        ticket = feishu.pair_feishu(self.store, True)
        ack = self.receive(self.event("/pair " + ticket["code"]))
        self.assertIn("配对成功", ack["text"])
        return ack

    def test_cli_ipc_secret_is_not_an_argument_and_configuration_is_private(self):
        def local_call(home, method, payload):
            self.assertNotIn("test-secret", repr(payload["argv"]))
            return host.dispatch_request(home, {"method": method, "payload": payload})

        with patch.object(host, "call", side_effect=local_call), patch("sys.stdin") as stdin:
            stdin.buffer = io.BytesIO(b"test-secret\n")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = cli.main(["--home", str(self.home), "feishu-config", "--app-id", "cli_demo",
                                 "--secret-stdin", "--enable", "--approve"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out.getvalue())["has_secret"])
        self.assertNotIn("test-secret", out.getvalue())
        if os.name == "posix":
            self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(RuntimeErrorBase):
            feishu.configure_feishu(self.store, True, "cli_other")
        for fn in (feishu.configure_feishu, feishu.pair_feishu, feishu.unpair_feishu):
            with self.assertRaises(RuntimeErrorBase):
                fn(self.store, False)
        cfg = feishu.read_config(self.home)
        for malformed in ("{", "[]", json.dumps(dict(cfg, connection="\0")),
                          json.dumps(dict(cfg, user="ou_unbound")), json.dumps(dict(cfg, pair=[]))):
            self.config.write_text(malformed, encoding="utf-8")
            self.assertEqual(feishu.feishu_status(self.store)["status"], "error")
            self.assertFalse(feishu.feishu_binding(self.store))
            self.assertFalse(feishu_ws.FeishuListener().tick(self.store))

    def test_standalone_pairing_digits_are_private_and_never_routed_as_prompts(self):
        self.enable()
        with patch.object(feishu.secrets, "randbelow", return_value=1234):
            code = feishu.pair_feishu(self.store, True)["code"]
        self.assertEqual(code, "00001234")
        group = self.event(code)
        group["event"]["message"]["chat_type"] = "group"
        self.assertIsNone(self.receive(group))
        self.assertIsNone(self.receive(self.event("1234")))
        self.assertIsNone(self.receive(self.event("12345678")))
        self.assertEqual(feishu.read_config(self.home)["pair"]["remaining"], 4)
        accepted = self.receive(self.event("  " + code + "  "))
        self.assertIn("配对成功", accepted["text"])
        self.assertNotIn(code, accepted["text"])
        self.assertNotIn("pair", feishu.read_config(self.home))
        self.assertIn("已配对", self.receive(self.event(code))["text"])
        self.assertIsNone(self.receive(self.event(code, user="ou_other")))

    def test_pairing_requires_current_code_and_exact_private_chat_identity(self):
        self.enable()
        ticket = feishu.pair_feishu(self.store, True)
        command = "/pair " + ticket["code"]
        self.assertNotIn(ticket["code"], self.config.read_text(encoding="utf-8"))
        with patch("time.time", return_value=ticket["expires_at"] + 1):
            self.assertIsNone(self.receive(self.event(command)))
        for key, value in (("chat_type", "group"), ("message_type", "post"), ("create_time", "1")):
            event = self.event(command)
            event["event"]["message"][key] = value
            self.assertIsNone(self.receive(event))
        self.assertIsNone(self.receive({}))
        for i in range(5):
            wrong = "11111111" if ticket["code"] != "11111111" else "22222222"
            self.assertIsNone(self.receive(self.event("/pair " + wrong)))
        self.assertIsNone(self.receive(self.event(command)))
        self.pair()
        self.assertNotIn("pair", feishu.read_config(self.home))
        self.assertNotIn("ou_owner", json.dumps(feishu.feishu_status(self.store)))
        self.assertIsNone(self.receive(self.event("/sessions", user="ou_else")))
        self.assertIsNone(self.receive(self.event("/sessions", chat="oc_else")))
        for key, value in (("app_id", "cli_other"), ("tenant_key", "other")):
            event = self.event("/sessions")
            event["header"][key] = value
            self.assertIsNone(self.receive(event))
        bot = self.event("/sessions")
        bot["event"]["sender"]["sender_type"] = "app"
        self.assertIsNone(self.receive(bot))
        with self.assertRaises(RuntimeErrorBase):
            feishu.pair_feishu(self.store, True)

    def test_exact_routing_across_clients_and_duplicate_delivery_after_restart(self):
        self.enable()
        self.pair()
        first = "01905555-abcd-7000-0000-000000000001"
        second = "01905555-abcd-7100-0000-000000000002"
        register_live_session(self.store, first, "codex", str(self.home), "第一个任务")
        register_live_session(self.store, second, "copilot", str(self.home), "第二个任务")
        heartbeat(self.store, second, False)
        listing = self.receive(self.event("/sessions"))["text"]
        self.assertIn("#01905555-abcd-70 Codex", listing)
        self.assertIn("#01905555-abcd-71 VS Code", listing)
        self.assertNotIn(str(self.home), listing)
        self.assertIn("不唯一", self.receive(self.event("/use 01905555"))["text"])
        self.assertIn("至少", self.receive(self.event("#019 继续"))["text"])
        self.assertIn("Mac 上的 Codex", self.receive(self.event("测试"))["text"])
        self.assertIn("已选择", self.receive(self.event("/use #01905555-abcd-71"))["text"])
        self.assertIn("Codex", self.receive(self.event("#01905555-abcd-70 临时"))["text"])
        self.assertEqual(feishu.feishu_status(self.store)["session_id"], second)
        msg = self.event("继续")
        self.assertIn("VS Code", self.receive(msg)["text"])
        with contextlib.closing(Store(self.home)) as other:
            self.assertIsNone(feishu.handle_event(other, msg, self.connection))
        self.assertEqual(heartbeat(self.store, second, True)["prompt"], "继续")
        self.assertIsNone(heartbeat(self.store, second, True))
        self.store.db.execute("DELETE FROM live_sessions WHERE session=?", (second,))
        self.store.db.commit()
        self.assertIn("请先", self.receive(self.event("不要转移到另一会话"))["text"])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM feishu_jobs").fetchone()[0], 3)
        old = feishu.feishu_binding(self.store)
        feishu.configure_feishu(self.store, True, enabled=False)
        self.assertFalse(feishu.feishu_binding(self.store))
        self.assertFalse(self.store.db.execute("SELECT 1 FROM feishu_jobs").fetchone())
        feishu.configure_feishu(self.store, True, enabled=True)
        self.assertNotEqual(feishu.feishu_binding(self.store), old)
        self.assertIsNone(self.receive(self.event("/help")))  # stale WS process
        feishu.configure_feishu(self.store, True, app_secret="changed-secret")
        self.assertFalse(feishu.feishu_status(self.store)["paired"])

    def test_host_supervises_one_listener_only_while_enabled(self):
        listener = feishu_ws.FeishuListener()
        with patch("subprocess.Popen") as spawn, patch("importlib.util.find_spec", return_value=object()):
            spawn.return_value.poll.return_value = None
            self.assertFalse(listener.tick(self.store))
            self.enable()
            self.assertTrue(listener.tick(self.store))
            self.assertTrue(listener.tick(self.store))
            spawn.assert_called_once()
            self.assertNotIn("test-secret", str(spawn.call_args))
            spawn.return_value.poll.return_value = 1
            self.assertTrue(listener.tick(self.store))
            self.assertEqual(feishu.feishu_status(self.store)["status"], "error")
            listener.retry_at = 0
            spawn.return_value.poll.return_value = None
            self.assertTrue(listener.tick(self.store))
            self.assertEqual(spawn.call_count, 2)
            feishu.configure_feishu(self.store, True, enabled=False)
            self.assertFalse(listener.tick(self.store))
            spawn.return_value.terminate.assert_called_once()

    @unittest.skipUnless(importlib.util.find_spec("lark_oapi"), "optional Feishu SDK")
    def test_real_sdk_offline_dispatch_and_bound_chunked_delivery(self):
        self.enable()
        ticket = feishu.pair_feishu(self.store, True)
        events = queue.Queue()
        ws, api = feishu_ws._clients(feishu.read_config(self.home), events)
        envelope = self.event("/pair " + ticket["code"])
        ws._event_handler._do_without_validation(json.dumps(envelope).encode())
        ack = self.receive(events.get_nowait())
        with patch.object(api.im.v1.message, "create") as create:
            create.return_value.success.return_value = True
            self.assertTrue(feishu_ws._send(self.store, api, self.connection, ack))
            body = create.call_args[0][0].request_body
            self.assertEqual(body.receive_id, "oc_personal")
            self.assertIn("配对成功", json.loads(body.content)["text"])
            reply = dict(ack, session="abc", text="字" * 2993 + "test-secret" + "字" * 1000)
            self.assertTrue(feishu_ws._send(self.store, api, self.connection, reply))
            self.assertEqual(len({call[0][0].request_body.uuid for call in create.call_args_list}), 3)
            body = "".join(json.loads(call[0][0].request_body.content)["text"] for call in create.call_args_list)
            self.assertNotIn("test-secret", body)
            self.assertIn("[已隐藏]", body)
            feishu.unpair_feishu(self.store, True)
            self.pair()
            self.assertFalse(feishu_ws._send(self.store, api, self.connection, reply))
            self.assertEqual(create.call_count, 3)
