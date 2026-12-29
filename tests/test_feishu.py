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
from unittest.mock import Mock, patch

from local_learning_runtime import cli, feishu, feishu_sessions, feishu_ws, host
from local_learning_runtime.core import RuntimeErrorBase, Store
from local_learning_runtime.feishu_cards import handle_click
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
        mock = patch("local_learning_runtime.feishu_codex.list_codex_threads", return_value=[])
        self.recents = mock.start()
        self.addCleanup(mock.stop)

    def recent(self, sid, name="Demo", cwd=None):
        return {"id": sid, "name": name, "cwd": str(cwd or self.home), "status": {"type": "notLoaded"}}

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

    def test_approval_mode_only_changes_locally_for_current_pairing(self):
        self.enable()
        def configure(*args):
            return cli.dispatch(self.store, cli.parser().parse_args(["feishu-config", *args]))
        with self.assertRaises(RuntimeErrorBase):
            configure("--auto-review", "--approve")
        self.pair()
        with self.assertRaises(RuntimeErrorBase):
            configure("--auto-review")
        self.receive(self.event("/auto-review"))
        self.assertEqual(feishu.feishu_status(self.store)["approval_mode"], "manual")
        self.receive(self.event("initial prompt"))
        before = feishu.read_config(self.home)
        self.assertEqual(configure("--auto-review", "--approve")["approval_mode"], "auto_review")
        self.assertEqual(feishu.read_config(self.home), dict(before, approval_mode="auto_review"))
        self.assertIn("自动审核", self.receive(self.event("/status"))["text"])
        self.assertTrue(self.store.db.execute("SELECT 1 FROM feishu_jobs").fetchone())
        self.assertEqual(configure("--manual-review", "--approve")["approval_mode"], "manual")
        configure("--auto-review", "--approve")
        feishu.unpair_feishu(self.store, True)
        self.pair()
        self.assertEqual(feishu.feishu_status(self.store)["approval_mode"], "manual")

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
        self.recents.return_value = [self.recent(first, "第一个任务")]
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

    @staticmethod
    def button(card, label):
        return next(e["behaviors"][0]["value"] for e in card["body"]["elements"]
                    if e["tag"] == "button" and label in e["text"]["content"])

    def click(self, value, *, user="ou_owner", chat="oc_personal", tenant="tenant1"):
        self.serial += 1
        return {"schema": "2.0", "header": {"event_type": "card.action.trigger", "app_id": "cli_demo",
                                          "tenant_key": tenant, "event_id": f"ev_{self.serial}",
                                          "create_time": str(int(time.time() * 1_000_000))},
                "event": {"operator": {"open_id": user, "tenant_key": tenant}, "host": "im_message",
                          "context": {"open_chat_id": chat, "open_message_id": "om_card"},
                          "action": {"tag": "button", "value": value}}}

    def test_native_recents_order_titles_direct_chat_and_unavailable_directory(self):
        self.enable()
        self.pair()
        first, direct, missing, old = [f"01905555-abcd-7000-0000-{i:012d}" for i in range(4)]
        register_live_session(self.store, first, "codex", str(self.home), "Last prompt, not the title")
        register_live_session(self.store, old, "codex", str(self.home), "Hook only")
        register_live_session(self.store, "vs-item", "copilot", str(self.home), "Editor title")
        heartbeat(self.store, "vs-item", False)
        with feishu._locked(self.store) as cfg:
            cfg.update(dialog="a" * 32, direct_thread=direct, session=first)
            feishu._save(self.store, cfg)
        folder = self.home / "feishu-chats" / cfg["dialog"]
        folder.mkdir(parents=True)
        self.recents.return_value = [self.recent(first, "Native title"),
                                    dict(self.recent(direct, None, folder), preview="My first message"),
                                    self.recent(missing, "Past test", self.home / "gone"),
                                    self.recent(first, "Duplicate")]
        card = self.receive(self.event("/sessions"))["card"]
        elements = card["body"]["elements"]
        self.assertEqual([el["text"]["content"] for el in elements[:6:2]],
                         ["Native title", "My first message", "Past test"])
        self.assertNotIn("Editor title", json.dumps(card))
        self.assertTrue(elements[5]["disabled"])
        self.assertIn("不可用", self.receive(self.event("/use " + missing))["text"])
        self.assertEqual(feishu.feishu_status(self.store)["session_id"], first)
        tab = self.click(self.button(card, "VS Code"))
        editor = handle_click(self.store, tab, self.connection)["card"]["data"]
        self.assertEqual(editor["body"]["elements"][0]["text"]["content"], "Editor title")
        self.assertEqual(feishu.feishu_status(self.store)["session_id"], first)
        click = self.click(self.button(card, "#" + direct))
        back = handle_click(self.store, click, self.connection)
        self.assertEqual(back["toast"]["type"], "success")
        self.assertFalse(feishu.feishu_status(self.store)["session_id"])
        self.assertIn("飞书专属", self.receive(self.event("/status"))["text"])
        self.assertEqual(feishu.read_config(self.home)["direct_thread"], direct)
        self.recents.return_value = None
        self.assertNotIn("Hook only", self.receive(self.event("/sessions"))["text"])
        self.assertEqual(handle_click(self.store, self.click(self.button(card, "#" + first)),
                                      self.connection)["toast"]["type"], "warning")

    def test_new_button_requires_paired_account_and_is_idempotent(self):
        self.enable()
        self.pair()
        sid = "01905555-abcd-7000-0000-000000000001"
        self.recents.return_value = [self.recent(sid)]
        self.receive(self.event("/use " + sid))
        card = self.receive(self.event("/sessions"))["card"]
        value = self.button(card, "新建 Codex 会话")
        self.assertIsNone(self.receive(self.event("/new other", user="ou_other")))
        bad = handle_click(self.store, self.click(value, user="ou_other"), self.connection)
        self.assertEqual(bad["toast"]["type"], "warning")
        self.assertEqual(feishu.feishu_status(self.store)["session_id"], sid)
        event = self.click(value)
        result = handle_click(self.store, event, self.connection)
        self.assertEqual(result["toast"]["type"], "success")
        cfg = feishu.read_config(self.home)
        self.assertIn("dialog", cfg)
        self.assertNotIn("session", cfg)
        self.assertFalse(self.store.db.execute("SELECT 1 FROM feishu_jobs").fetchone())
        handle_click(self.store, event, self.connection)
        self.assertEqual(cfg, feishu.read_config(self.home))
        msg = self.event("/new 开始任务")
        self.receive(msg)
        self.assertIsNone(self.receive(msg))
        self.assertEqual([r[0] for r in self.store.db.execute("SELECT text FROM feishu_jobs")], ["开始任务"])

    def test_click_selects_exact_session_and_pages_without_submitting_prompts(self):
        self.enable()
        self.pair()
        ids = [f"01905555-abcd-7000-0000-{i:012d}" for i in range(8)]
        self.recents.return_value = [self.recent(sid, "test-secret password=private123") for sid in reversed(ids)]
        listing = self.receive(self.event("/sessions"))
        card = listing["card"]
        self.assertEqual(card["schema"], "2.0")
        self.assertFalse(card["config"]["enable_forward"])
        for protected in ("test-secret", "private123", listing["binding"], str(self.home)):
            self.assertNotIn(protected, json.dumps(card))
        more = self.button(card, "下一页")
        page2 = handle_click(self.store, self.click(more), self.connection)["card"]["data"]
        self.assertIn("2/2", page2["header"]["title"]["content"])
        self.assertFalse(feishu.feishu_status(self.store)["session_id"])
        choose = self.click(self.button(page2, "#" + ids[0]))
        response = handle_click(self.store, choose, self.connection)
        self.assertEqual(response["toast"]["type"], "success")
        self.assertEqual(feishu.feishu_status(self.store)["session_id"], ids[0])
        self.assertIn(ids[0], self.receive(self.event("/status"))["text"])
        selected = response["card"]["data"]
        self.assertIn("✓ #" + ids[0], json.dumps(selected, ensure_ascii=False))
        direct = self.click(self.button(selected, "飞书专属"))
        handle_click(self.store, direct, self.connection)
        handle_click(self.store, choose, self.connection)  # retry of the first click
        self.assertFalse(feishu.feishu_status(self.store)["session_id"])
        self.assertFalse(self.store.db.execute("SELECT 1 FROM feishu_jobs").fetchone())

    def test_card_rejects_stale_and_unbound_actions(self):
        self.enable()
        self.pair()
        sid = "01905555-abcd-7000-0000-000000000001"
        register_live_session(self.store, sid, "copilot", str(self.home), "Copilot")
        heartbeat(self.store, sid, False)
        card = self.receive(self.event("/list"))["card"]
        tab = self.click(self.button(card, "VS Code"))
        pane = handle_click(self.store, tab, self.connection)["card"]["data"]
        button = self.button(pane, "#" + sid[:13])
        stale = self.click(button)
        stale["header"]["create_time"] = "1"
        for event in (self.click(button, user="ou_other"), self.click(button, chat="oc_other"),
                      self.click(button, tenant="other"), self.click({"noomesh": "/use " + sid}), {}, stale):
            self.assertEqual(handle_click(self.store, event, self.connection)["toast"]["type"], "warning")
        with self.store.transaction():
            self.store.db.execute("DELETE FROM live_sessions WHERE session=?", (sid,))
        other = sid[:-1] + "2"
        self.recents.return_value = [self.recent(other, "Shares prefix")]
        self.assertEqual(handle_click(self.store, self.click(button), self.connection)["toast"]["type"], "warning")
        feishu.unpair_feishu(self.store, True)
        self.pair()
        self.recents.return_value = [self.recent(sid, "Same ID")]
        self.assertEqual(handle_click(self.store, self.click(button), self.connection)["toast"]["type"], "warning")
        self.assertFalse(feishu.feishu_status(self.store)["session_id"])

    @unittest.skipUnless(importlib.util.find_spec("lark_oapi"), "optional Feishu SDK")
    def test_sdk_interactive_delivery_callback_and_text_fallback(self):
        self.enable()
        self.pair()
        sid = "01905555-abcd-7000-0000-000000000001"
        register_live_session(self.store, sid, "copilot", str(self.home), "Demo")
        heartbeat(self.store, sid, False)
        events = queue.Queue()
        ws, api = feishu_ws._clients(feishu.read_config(self.home), events, self.home)
        handler = ws._event_handler
        handler._do_without_validation(json.dumps(self.event("/sessions")).encode())
        ack = self.receive(events.get_nowait())
        with patch.object(api.im.v1.message, "create") as create:
            create.return_value.success.return_value = True
            self.assertTrue(feishu_ws._send(self.store, api, self.connection, ack))
            request = create.call_args[0][0].request_body
            self.assertEqual(request.msg_type, "interactive")
            self.assertEqual(request.receive_id, "oc_personal")
            tab = self.click(self.button(json.loads(request.content), "VS Code"))
            pane = handler._do_without_validation(json.dumps(tab).encode()).card.data
            button = self.button(pane, "#" + sid[:13])
            event = self.click(button)
            event["header"]["create_time"] = str(int(time.time() * 1000))
            result = handler._do_without_validation(json.dumps(event).encode())
            self.assertEqual(result.toast.type, "success")
            self.assertEqual(result.card.type, "raw")
            self.assertEqual(feishu.feishu_status(self.store)["session_id"], sid)
            self.assertIn("VS Code", self.receive(self.event("下一条指令"))["text"])
            self.assertEqual(heartbeat(self.store, sid, True)["prompt"], "下一条指令")
            create.return_value.success.side_effect = [False, True]
            self.assertTrue(feishu_ws._send(self.store, api, self.connection, ack))
            self.assertEqual(create.call_args[0][0].request_body.msg_type, "text")
            self.assertIn("/use", create.call_args[0][0].request_body.content)

    def test_loading_migration_preserves_legacy_jobs_and_accepts_new_prompts(self):
        self.enable()
        binding = self.pair()["binding"]
        legacy = ("feishu:om_old", binding, feishu.DIRECT, "codex", str(self.home),
                  "queued", "等待处理", "2026-01-01T00:00:00+00:00")
        with self.store.transaction():
            self.store.db.execute("DROP TABLE IF EXISTS feishu_jobs")
            self.store.db.execute("""CREATE TABLE feishu_jobs (
                message_id TEXT PRIMARY KEY, binding TEXT NOT NULL, session TEXT NOT NULL,
                client TEXT NOT NULL, cwd TEXT NOT NULL, state TEXT NOT NULL,
                text TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            self.store.db.execute("INSERT INTO feishu_jobs VALUES (?,?,?,?,?,?,?,?)", legacy)
        ack = self.receive(self.event("新消息"))
        old, new = self.store.db.execute(
            "SELECT message_id,binding,session,client,cwd,state,text,updated_at,"
            "reaction_id,loading_message_id,reply_offset FROM feishu_jobs ORDER BY rowid")
        self.assertEqual(tuple(old), legacy + ("", "", 0))
        self.assertEqual((new["message_id"], new["state"], new["text"]), (ack["message_id"], "queued", "新消息"))
        self.assertEqual(tuple(new)[8:], ("", "", 0))

    def finish_direct(self, ack, text):
        with self.store.transaction():
            job = feishu_sessions._claim(self.store, ack["binding"], "codex")
        self.assertEqual(job["message_id"], ack["message_id"])
        feishu_sessions.reply(self.store, feishu.DIRECT, job["message_id"], text)
        reply, = feishu_sessions.collect_replies(self.store)
        return reply

    @unittest.skipUnless(importlib.util.find_spec("lark_oapi"), "optional Feishu SDK")
    def test_typing_on_silent_followup_survives_restart_and_clears_after_delivery(self):
        self.enable()
        self.pair()
        api = Mock()
        reactions, messages = api.im.v1.message_reaction, api.im.v1.message
        reactions.create.return_value.success.return_value = True
        reactions.create.return_value.data.reaction_id = "reaction_1"
        messages.create.return_value.success.return_value = True
        command = self.receive(self.event("/new"))
        self.assertTrue(feishu_ws._send(self.store, api, self.connection, command))
        reactions.create.assert_not_called()
        messages.create.reset_mock()
        cfg = feishu.read_config(self.home)
        feishu.remember_direct_thread(self.store, cfg["binding"], "thread_1", cfg["dialog"])
        event = self.event("继续")
        ack = self.receive(event)
        self.assertEqual(ack["text"], "")
        self.assertTrue(feishu_ws._send(self.store, api, self.connection, ack))
        self.assertIsNone(self.receive(event))
        reactions.create.assert_called_once()
        request = reactions.create.call_args.args[0]
        self.assertEqual(request.message_id, event["event"]["message"]["message_id"])
        self.assertEqual(request.request_body.reaction_type.emoji_type, "Typing")
        messages.create.assert_not_called()
        self.store.close()
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        reply = self.finish_direct(ack, "字" * 2997 + "test-secret" + "结束")
        reactions.delete.assert_not_called()
        reactions.delete.side_effect = TimeoutError
        self.assertTrue(feishu_ws._send(self.store, api, self.connection, reply))
        self.assertEqual(messages.create.call_count, 2)
        body = "".join(json.loads(c.args[0].request_body.content)["text"] for c in messages.create.call_args_list)
        self.assertEqual(body, "字" * 2997 + "[已隐藏]结束")
        reactions.delete.assert_called_once()
        delete = reactions.delete.call_args.args[0]
        self.assertEqual((delete.message_id, delete.reaction_id), (request.message_id, "reaction_1"))

    @unittest.skipUnless(importlib.util.find_spec("lark_oapi"), "optional Feishu SDK")
    def test_typing_denied_edits_placeholder_or_sends_answer_on_rejection(self):
        self.enable()
        self.pair()
        for accepted in (True, False):
            with self.subTest(edit_accepted=accepted):
                api = Mock()
                reactions, messages = api.im.v1.message_reaction, api.im.v1.message
                reactions.create.return_value.success.return_value = False
                messages.create.return_value.success.return_value = True
                messages.create.return_value.data.chat_id = "oc_personal"
                messages.create.return_value.data.message_id = "om_loading"
                messages.update.return_value.success.return_value = accepted
                ack = self.receive(self.event("/new 帮我看看"))
                self.assertTrue(feishu_ws._send(self.store, api, self.connection, ack))
                reactions.create.assert_called_once()
                messages.create.assert_called_once()
                self.assertIn("⏳", json.loads(messages.create.call_args.args[0].request_body.content)["text"])
                reply = self.finish_direct(ack, "完成 test-secret")
                self.assertTrue(feishu_ws._send(self.store, api, self.connection, reply))
                messages.update.assert_called_once()
                edit = messages.update.call_args.args[0]
                self.assertEqual(edit.message_id, "om_loading")
                self.assertEqual(json.loads(edit.request_body.content)["text"], "完成 [已隐藏]")
                self.assertEqual(messages.create.call_count, 1 if accepted else 2)
                if not accepted:
                    self.assertEqual(json.loads(messages.create.call_args.args[0].request_body.content)["text"],
                                     "完成 [已隐藏]")
                reactions.delete.assert_not_called()
                feishu_sessions.mark_sent(self.store, reply["message_id"])

    @unittest.skipUnless(importlib.util.find_spec("lark_oapi"), "optional Feishu SDK")
    def test_placeholder_retry_after_edit_timeout_and_partial_delivery(self):
        self.enable()
        self.pair()
        api = Mock()
        api.im.v1.message_reaction.create.return_value.success.return_value = False
        messages = api.im.v1.message
        messages.create.return_value.success.side_effect = [True, False, True]
        messages.create.return_value.data.chat_id = "oc_personal"
        messages.create.return_value.data.message_id = "om_pending"
        ack = self.receive(self.event("继续"))
        self.assertTrue(feishu_ws._send(self.store, api, self.connection, ack))
        reply = self.finish_direct(ack, "字" * 3000 + "末段")
        messages.update.side_effect = TimeoutError
        self.assertFalse(feishu_ws._send(self.store, api, self.connection, reply))
        messages.create.assert_called_once()  # No duplicate after an uncertain edit.
        messages.update.side_effect = None
        messages.update.return_value.success.return_value = True
        self.assertFalse(feishu_ws._send(self.store, api, self.connection, reply))
        self.assertEqual(json.loads(messages.update.call_args.args[0].request_body.content)["text"], "字" * 3000)
        self.receive(self.event("/new"))  # Changes the session label before the retry.
        retry, = feishu_sessions.collect_replies(self.store)
        self.assertTrue(feishu_ws._send(self.store, api, self.connection, retry))
        self.assertEqual(messages.update.call_count, 2)
        attempts = [call.args[0].request_body for call in messages.create.call_args_list[1:]]
        self.assertEqual([json.loads(body.content)["text"] for body in attempts], ["末段", "末段"])
        self.assertEqual(attempts[0].uuid, attempts[1].uuid)

    @unittest.skipUnless(importlib.util.find_spec("lark_oapi"), "optional Feishu SDK")
    def test_queued_copilot_timeout_keeps_target_and_clears_only_its_own_reaction(self):
        self.enable()
        self.pair()
        register_live_session(self.store, "copilot-1", "copilot", str(self.home), state="active")
        heartbeat(self.store, "copilot-1", False)
        api = Mock()
        reactions, messages = api.im.v1.message_reaction, api.im.v1.message
        reactions.create.return_value.success.return_value = True
        messages.create.return_value.success.return_value = True
        for number in (1, 2):
            reactions.create.return_value.data.reaction_id = f"r{number}"
            ack = self.receive(self.event(f"#copilot-1 排队{number}"))
            self.assertTrue(feishu_ws._send(self.store, api, self.connection, ack))
            self.assertIn("VS Code Copilot #copilot-1", messages.create.call_args.args[0].request_body.content)
        with self.store.transaction():
            self.store.db.execute("UPDATE feishu_jobs SET updated_at='2000' WHERE reaction_id='r1'")
        expired, = feishu_sessions.collect_replies(self.store)
        messages.create.return_value.success.return_value = False
        self.assertFalse(feishu_ws._send(self.store, api, self.connection, expired))
        reactions.delete.assert_not_called()
        messages.create.return_value.success.return_value = True
        self.assertTrue(feishu_ws._send(self.store, api, self.connection, expired))
        self.assertIn("排队已超时", messages.create.call_args.args[0].request_body.content)
        reactions.delete.assert_called_once()
        self.assertEqual(reactions.delete.call_args.args[0].reaction_id, "r1")
        feishu.unpair_feishu(self.store, True)
        self.pair()
        self.assertFalse(feishu_ws._send(self.store, api, self.connection, expired))
        reactions.delete.assert_called_once()

    def test_host_supervises_one_listener_only_while_enabled(self):
        listener = feishu_ws.FeishuListener()
        with patch("subprocess.Popen") as spawn, patch.object(feishu_ws, "sdk_available", return_value=True):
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
        ws, api = feishu_ws._clients(feishu.read_config(self.home), events, self.home)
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
