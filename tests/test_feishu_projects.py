"""Offline project selection, write scoping and mobile approval integration."""

import importlib.util
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from local_learning_runtime import feishu, feishu_approval, feishu_cards, feishu_sessions, feishu_ws
from local_learning_runtime.core import Store, canonical
from local_learning_runtime.feishu_projects import projects
from local_learning_runtime.learning import authorize


THREAD = "01940000-1000-7000-8000-000000000022"


class ProjectCardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "demo"
        self.root.mkdir()
        (self.root / "README.md").write_text("Demo", encoding="utf-8")
        self.store = Store(self.base / "state")
        self.addCleanup(self.store.close)
        self.addCleanup(feishu_approval.cancel_all, self.store)
        self.store.register("demo/generic", self.root, "generic")
        authorize(self.store, ["demo/generic"], True)
        feishu.configure_feishu(self.store, True, "cli_example", "fake-key-only-for-test")
        self.connection = self.config()["connection"]
        self.seq = 0
        self.dm("/pair " + feishu.pair_feishu(self.store, True)["code"])
        stub = patch("local_learning_runtime.feishu_codex.list_codex_threads", return_value=[])
        self.recents = stub.start()
        self.addCleanup(stub.stop)

    def config(self):
        return feishu.read_config(self.store.home)

    def dm(self, text):
        self.seq += 1
        return feishu.handle_event(self.store, {
            "header": {"event_type": "im.message.receive_v1", "app_id": "cli_example", "tenant_key": "org"},
            "event": {"sender": {"sender_type": "user", "sender_id": {"open_id": "owner"}},
                      "message": {"chat_type": "p2p", "message_type": "text", "chat_id": "chat",
                                  "message_id": f"msg_{self.seq}", "create_time": str(int(time.time() * 1000)),
                                  "content": canonical({"text": text})}}}, self.connection)

    @staticmethod
    def button(card, label):
        return next(el["behaviors"][0]["value"] for el in card["body"]["elements"]
                    if el["tag"] == "button" and label in el["text"]["content"])

    def click(self, value, user="owner", mid="card-1", eid=None):
        self.seq += 1
        return feishu_cards.handle_click(self.store, {
            "header": {"event_type": "card.action.trigger", "app_id": "cli_example", "tenant_key": "org",
                       "create_time": str(int(time.time() * 1000)), "event_id": eid or f"ev_{self.seq}"},
            "event": {"operator": {"open_id": user, "tenant_key": "org"}, "host": "im_message",
                      "context": {"open_chat_id": "chat", "open_message_id": mid},
                      "action": {"tag": "button", "value": value}}}, self.connection)

    def choose(self):
        button = self.button(self.dm("/projects")["card"], "demo/generic")
        self.assertEqual(self.click(button)["toast"]["type"], "success")

    def run_job(self, runner):
        with self.store.transaction():
            job = feishu_sessions._claim(self.store, self.config()["binding"], "codex")
        with patch("local_learning_runtime.feishu_codex.run_codex", side_effect=runner) as mock:
            feishu_sessions._codex_turn(self.store.home, job)
        responses = feishu_sessions.collect_replies(self.store)
        self.assertEqual(len(responses), 1)
        feishu_sessions.mark_sent(self.store, job["message_id"])
        return mock, responses[0]

    def test_project_picker_is_authorized_paginated_and_requires_a_paired_click(self):
        other = self.base / "other"
        other.mkdir()
        self.store.register("other", other, "generic")
        self.store.register("internal", self.store.home, "generic")
        authorize(self.store, ["internal"], True)
        self.assertEqual([p["id"] for p in projects(self.store)], ["demo/generic"])
        for i in range(7):
            path = self.base / f"extra{i}"
            path.mkdir()
            self.store.register(path.name, path, "generic")
            authorize(self.store, [path.name], True)
        menu = self.dm("/sessions")["card"]
        picker = self.click(self.button(menu, "选择项目新建"))["card"]["data"]
        self.assertNotIn(str(self.root), canonical(picker))
        self.assertNotIn("internal", canonical(picker))
        self.assertNotIn("other", canonical(picker))
        second = self.click(self.button(picker, "下一页"))["card"]["data"]
        self.assertIsNotNone(self.button(second, "extra6"))
        button = self.button(picker, "demo/generic")
        self.assertNotIn("demo", canonical(button))
        self.assertEqual(self.click(button, user="someone")["toast"]["type"], "warning")
        self.assertNotIn("dialog", self.config())
        self.click(button, eid="once")
        original = self.config()["dialog"]
        self.click(button, eid="once")
        self.assertEqual(self.config()["dialog"], original)
        self.assertIn("demo/generic", self.dm("/status")["text"])
        self.assertFalse(self.store.db.execute("SELECT 1 FROM feishu_jobs").fetchone())

    def test_replaced_directory_invalidates_card_and_waiting_job(self):
        button = self.button(self.dm("/projects")["card"], "demo/generic")
        self.click(button)
        self.dm("hello")
        self.root.rename(self.base / "original")
        self.root.mkdir()
        self.assertEqual(self.click(button)["toast"]["type"], "warning")
        self.assertIn("重新选择", self.dm("hello")["text"])
        run, response = self.run_job(None)
        run.assert_not_called()
        self.assertIn("重新选择", response["text"])

    def test_new_project_chat_has_scoped_writes_and_reuses_original_id(self):
        self.choose()
        self.dm("hello")
        def first(session, cwd, prompt, *, workspace_write, on_started, on_approval):
            on_started(THREAD)
            return "done"
        run, response = self.run_job(first)
        self.assertEqual(response["text"], "done")
        self.assertEqual(run.call_args.args, (None, str(self.root), "hello"))
        self.assertIs(run.call_args.kwargs["workspace_write"], True)
        self.assertEqual(self.config()["direct_thread"], THREAD)
        self.assertTrue(feishu_sessions.owns_turn(self.store, THREAD, str(self.root)))
        self.assertFalse(feishu_sessions.owns_turn(self.store, "local-only", str(self.root)))
        with self.store.transaction():
            self.store.db.execute("DELETE FROM state WHERE key=?", ("feishu_turn:" + THREAD,))
        self.dm("continue")
        run, _ = self.run_job(lambda *args, **kw: "continued")
        self.assertEqual(run.call_args.args, (THREAD, str(self.root), "continue"))
        self.assertTrue(feishu_sessions.owns_turn(self.store, THREAD, str(self.root)))
        self.assertIs(run.call_args.kwargs["workspace_write"], True)
        self.dm("/new")
        self.assertNotIn("project", self.config())
        self.dm("scratch")
        run, _ = self.run_job(lambda *args, **kw: "scratch done")
        self.assertEqual(Path(run.call_args.args[1]).parent, self.store.home / "feishu-chats")
        self.assertIs(run.call_args.kwargs["workspace_write"], True)

    def test_queued_job_cannot_follow_a_project_switch(self):
        self.choose()
        self.dm("first")
        self.dm("/new")
        def late(session, cwd, prompt, *, on_started, **kw):
            on_started(THREAD)
            return "old"
        run, response = self.run_job(late)
        self.assertEqual(run.call_args.args, (None, str(self.root), "first"))
        self.assertEqual(response["session"], THREAD)
        self.assertNotIn("direct_thread", self.config())
        feishu.unpair_feishu(self.store, True)
        self.assertFalse(self.store.db.execute("SELECT 1 FROM state WHERE key GLOB 'feishu:project:*'").fetchone())

    def test_old_job_schema_migrates_without_dropping_messages(self):
        with self.store.transaction():
            self.store.db.execute("DROP TABLE feishu_jobs")
            self.store.db.execute("CREATE TABLE feishu_jobs (message_id TEXT PRIMARY KEY, binding TEXT, session TEXT, "
                                  "client TEXT, cwd TEXT, state TEXT, text TEXT, updated_at TEXT)")
            self.store.db.execute("INSERT INTO feishu_jobs(message_id, text) VALUES ('old', 'message')")
        self.choose()
        row = self.store.db.execute("SELECT dialog,text FROM feishu_jobs WHERE message_id='old'").fetchone()
        self.assertEqual(tuple(row), ("", "message"))

    @unittest.skipUnless(importlib.util.find_spec("lark_oapi"), "optional Feishu SDK")
    def test_worker_waits_for_bound_sdk_card_then_replies_once(self):
        self.choose()
        self.dm("test review")
        api = Mock()
        create = api.im.v1.message.create
        create.return_value.success.return_value = True
        create.return_value.data.chat_id = "chat"
        create.return_value.data.message_id = "om_review"
        def review(session, cwd, prompt, *, on_approval, **unused):
            request = {"id": 0, "method": "item/commandExecution/requestApproval", "params": {
                "threadId": THREAD, "turnId": "t", "itemId": "i", "command": "pwd", "cwd": cwd}}
            return "allowed" if on_approval(request) else "denied"
        with patch("local_learning_runtime.feishu_codex.run_codex", side_effect=review):
            try:
                feishu_sessions.collect_replies(self.store)
                deadline = time.monotonic() + 5
                while not create.called and time.monotonic() < deadline:
                    self.assertTrue(feishu_ws._deliver_approvals(self.store, api, self.connection))
                    time.sleep(0.01)
                create.assert_called_once()
                body = create.call_args[0][0].request_body
                self.assertEqual(body.msg_type, "interactive")
                allow = self.button(json.loads(body.content), "仅允许本次")
                self.assertEqual(self.click(allow, mid="om_wrong")["toast"]["type"], "warning")
                self.assertEqual(self.click(allow, mid="om_review")["toast"]["type"], "success")
                self.assertEqual(self.click(allow, mid="om_review")["toast"]["type"], "warning")
                while time.monotonic() < deadline:
                    result = feishu_sessions.collect_replies(self.store)
                    if result:
                        break
                    time.sleep(0.01)
                self.assertEqual(result[0]["text"], "allowed")
            finally:
                feishu_approval.cancel_all(self.store)

    @unittest.skipUnless(importlib.util.find_spec("lark_oapi"), "optional Feishu SDK")
    def test_approval_send_failure_never_falls_back_to_plain_text(self):
        api = Mock()
        api.im.v1.message.create.return_value.success.return_value = False
        job = {"message_id": "test", "approval_id": "test", "card": {}, "text": "", "binding": self.config()["binding"]}
        with patch.object(feishu_approval, "pending_cards", return_value=[job]), \
                patch.object(feishu_approval, "delivery_failed") as failed:
            self.assertFalse(feishu_ws._deliver_approvals(self.store, api, self.connection))
            failed.assert_called_once_with("test")
            api.im.v1.message.create.assert_called_once()
