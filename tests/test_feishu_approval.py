import contextlib
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from local_learning_runtime import feishu, feishu_approval as approvals, feishu_sessions
from local_learning_runtime.core import Store, canonical, now
from local_learning_runtime.feishu_cards import handle_click


THREAD = "01940000-1000-7000-8000-000000000001"


class FeishuApprovalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "test-state")
        self.addCleanup(self.store.close)
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.addCleanup(self.pool.shutdown)
        self.addCleanup(approvals.cancel_all, self.store)
        self.cfg = dict(schema="llr.feishu.v1", enabled=True, app_id="cli_test", app_secret="test-app-secret",
                        connection="a" * 32, binding="b" * 32, user="ou_test", chat="oc_test", tenant="test", since=1)
        feishu._save(self.store, self.cfg)
        self.job = self.running_job("feishu:om_1", THREAD)
        self.params = dict(threadId=THREAD, turnId="turn", itemId="step", reason="检查构建产物",
                           command="/bin/zsh -lc 'ls ./build'", cwd=self.job["cwd"])
        self.request = dict(id=0, method="item/commandExecution/requestApproval", params=self.params)

    def running_job(self, message_id, session):
        job = dict(message_id=message_id, binding=self.cfg["binding"], session=session,
                   cwd=str(self.store.home.parent), client="codex", updated_at=now(), text="private prompt")
        with self.store.transaction():
            feishu_sessions._ensure_table(self.store)
            self.store.db.execute(
                "INSERT INTO feishu_jobs(message_id,binding,session,cwd,client,updated_at,state,text) "
                "VALUES(:message_id,:binding,:session,:cwd,:client,:updated_at,'running','')", job)
        return job

    def enqueue(self, job=None, request=None):
        def worker():
            with contextlib.closing(Store(self.store.home)) as state:
                return approvals.ask(state, job or self.job, request or self.request)

        future = self.pool.submit(worker)
        deadline = time.monotonic() + 3
        while not future.done() and time.monotonic() < deadline:
            cards = approvals.pending_cards(self.store)
            if cards:
                self.assertEqual(len(cards), 1)
                self.assertEqual(approvals.pending_cards(self.store), [])
                elements = cards[0]["card"]["body"]["elements"]
                choices = {e["text"]["content"]: e["behaviors"][0]["value"]["noomesh"]
                           for e in elements if e["tag"] == "button"}
                self.assertEqual(set(choices), {"仅允许本次", "拒绝"})
                return future, cards[0], choices["仅允许本次"], choices["拒绝"]
            time.sleep(0.005)
        self.fail("No pending card")

    def click(self, choice, message_id="om_card"):
        return approvals.decide(self.store, feishu.read_config(self.store.home), choice, message_id)

    def test_command_preview_is_complete_single_use_and_not_persisted(self):
        future, reply, yes, no = self.enqueue()
        self.assertEqual(reply["text"], "")
        self.assertNotIn("session", reply)
        self.assertEqual(reply["binding"], self.cfg["binding"])
        card = reply["card"]
        self.assertEqual(card["schema"], "2.0")
        self.assertFalse(card["config"]["enable_forward"])
        texts = [e["text"] for e in card["body"]["elements"] if "text" in e]
        self.assertTrue(all(t["tag"] == "plain_text" for t in texts))
        preview = "\n".join(t["content"] for t in texts)
        for expected in (THREAD, self.params["command"], self.params["cwd"], self.params["reason"],
                         "沙箱外", "网络", "3 分钟"):
            self.assertIn(expected, preview)
        for private in (self.cfg["binding"], self.cfg["connection"], self.cfg["app_secret"], self.job["text"],
                        self.job["message_id"], reply["approval_id"]):
            self.assertNotIn(private, canonical(card))
        self.assertIsNone(self.click("a" * 32))
        self.assertEqual(self.click(yes)["toast"]["type"], "warning")
        self.assertTrue(approvals.delivered(reply["approval_id"], "om_card"))
        self.assertFalse(approvals.delivered(reply["approval_id"], "om_other"))
        self.assertEqual(self.click(yes, "om_other")["toast"]["type"], "warning")
        self.assertEqual(self.click("y" + no[1:])["toast"]["type"], "warning")
        self.assertFalse(future.done())
        result = self.click(yes)
        self.assertEqual(result["toast"]["type"], "success")
        self.assertNotIn("button", canonical(result["card"]))
        self.assertIs(future.result(timeout=2), True)
        for choice in (yes, no):
            self.assertEqual(self.click(choice)["toast"]["type"], "warning")
        persisted = "\n".join(self.store.db.iterdump())
        for private in (yes, no, self.params["command"], self.params["reason"], reply["approval_id"]):
            self.assertNotIn(private, persisted)

    def test_auto_review_does_not_send_or_retroactively_grant_pending_actions(self):
        future, reply, yes, _ = self.enqueue()
        self.assertTrue(approvals.delivered(reply["approval_id"], "om_card"))
        feishu.configure_feishu(self.store, True, approval_mode="auto_review")
        self.assertEqual(self.click(yes)["toast"]["type"], "warning")
        self.assertFalse(future.result(timeout=2))
        self.assertFalse(approvals.ask(self.store, self.job, self.request))
        self.assertEqual(approvals.pending_cards(self.store), [])

    def test_file_changes_include_full_patch_and_move_destination(self):
        job = self.running_job("feishu:om_direct", feishu.DIRECT)
        changes = [{"path": "a.txt", "kind": {"type": "add"}, "diff": "新增一行\n"},
                   {"path": "b.txt", "kind": {"type": "delete"}, "diff": "移除一行\n"},
                   {"path": "c.txt", "kind": {"type": "update", "move_path": "d.txt"}, "diff": "-old\n+new\n"}]
        params = dict(threadId=THREAD, turnId="turn", itemId="step", changes=changes, reason=None, cwd=job["cwd"])
        request = dict(id=1, method="item/fileChange/requestApproval", params=params)
        future, reply, yes, no = self.enqueue(job, request)
        preview = "\n".join(e["text"]["content"] for e in reply["card"]["body"]["elements"] if "text" in e)
        for change in changes:
            self.assertIn(change["path"], preview)
            self.assertIn(change["diff"], preview)
        for expected in (THREAD, "d.txt", "未提供", "删除", "新增", "修改"):
            self.assertIn(expected, preview)
        self.assertTrue(approvals.delivered(reply["approval_id"], "om_card"))
        self.assertEqual(self.click(no)["toast"]["type"], "success")
        self.assertIs(future.result(timeout=2), False)
        self.assertEqual(self.click(yes)["toast"]["type"], "warning")

    def test_deny_unrenderable_sensitive_or_unsupported_actions(self):
        requests = [dict(self.request, method="item/permissions/requestApproval"), {},
                    dict(self.request, params=dict(self.params, threadId="wrong"))]
        for key in ("additionalPermissions", "networkApprovalContext", "grantRoot"):
            requests.append(dict(self.request, params=dict(self.params, **{key: "broad"})))
        for field in ("command", "cwd", "reason"):
            for unsafe in ("x" * 5000, "echo \u202eabc", "sk-" + "a" * 64, "token=private", "email@example.test",
                           self.cfg["app_secret"], self.cfg["binding"], "[private:abc]", "[已隐藏]", "[truncated]",
                           '{"password":"private"}'):
                requests.append(dict(self.request, params=dict(self.params, **{field: unsafe})))
        change = {"path": "a", "kind": {"type": "add"}, "diff": "content"}
        for changes in ([], [dict(change, path=None)], [dict(change, path="a\nb")], [dict(change, path="a ")],
                        [dict(change, diff="")], [dict(change, diff="password=abc")],
                        [change, dict(change, diff="y" * 2500)], [dict(change, diff="字" * 1700)] * 4):
            requests.append(dict(method="item/fileChange/requestApproval", params=dict(self.params, changes=changes)))
        with patch.object(approvals, "_Pending", side_effect=AssertionError("Unsafe request enqueued")):
            for request in requests:
                with self.subTest(method=request.get("method")):
                    self.assertIs(approvals.ask(self.store, self.job, request), False)
        self.assertEqual(approvals.pending_cards(self.store), [])

    def test_delivery_failure_unavailability_timeout_and_shutdown(self):
        for failure in ("network", "no_message_id", "shutdown", "expired", "sleep"):
            with self.subTest(failure=failure):
                future, reply, yes, _ = self.enqueue()
                identifier = reply["approval_id"]
                if failure == "network":
                    approvals.delivery_failed(identifier)
                elif failure == "no_message_id":
                    self.assertFalse(approvals.delivered(identifier, None))
                else:
                    self.assertTrue(approvals.delivered(identifier, "om_card"))
                    if failure == "shutdown":
                        approvals.cancel_all(self.store)
                    else:
                        with patch.object(approvals, "time", wraps=time) as clock:
                            if failure == "sleep":
                                clock.time.return_value = time.time() + 181
                            else:
                                clock.monotonic.return_value = time.monotonic() + 181
                            self.assertEqual(self.click(yes)["toast"]["type"], "warning")
                self.assertIs(future.result(timeout=2), False)
                self.assertEqual(self.click(yes)["toast"]["type"], "warning")
        for deadline in ("_DELIVERY_SECONDS", "_TIMEOUT_SECONDS"):
            with patch.object(approvals, deadline, 0.05):
                self.assertIs(approvals.ask(self.store, self.job, self.request), False)
                self.assertEqual(approvals.pending_cards(self.store), [])

    def test_revoke_change_owner_or_end_job_invalidates_pending(self):
        for change in (dict(enabled=False), dict(connection="c" * 32), dict(binding="d" * 32),
                       dict(chat="oc_other"), dict(user="ou_other"), dict(tenant="other"), dict(app_id="cli_other")):
            with self.subTest(change=change):
                future, reply, yes, _ = self.enqueue()
                self.assertTrue(approvals.delivered(reply["approval_id"], "om_card"))
                feishu._save(self.store, dict(self.cfg, **change))
                self.assertEqual(self.click(yes)["toast"]["type"], "warning")
                self.assertIs(future.result(timeout=2), False)
                feishu._save(self.store, self.cfg)
        future, reply, yes, _ = self.enqueue()
        self.assertTrue(approvals.delivered(reply["approval_id"], "om_card"))
        with self.store.transaction():
            self.store.db.execute("UPDATE feishu_jobs SET state='ready'")
        self.assertEqual(self.click(yes)["toast"]["type"], "warning")
        self.assertIs(future.result(timeout=2), False)
        self.assertIs(approvals.ask(self.store, self.job, self.request), False)
        direct = self.running_job("feishu:om_direct", feishu.DIRECT)
        future, _, _, _ = self.enqueue(direct)
        feishu.unpair_feishu(self.store, True)
        self.assertEqual(approvals.pending_cards(self.store), [])
        self.assertIs(future.result(timeout=2), False)
        self.assertIs(approvals.ask(self.store, direct, self.request), False)

    def test_bounded_registry_keeps_concurrent_jobs_separate(self):
        a, first, yes_a, _ = self.enqueue()
        with patch.object(approvals, "_MAX_PENDING", 1):
            self.assertIs(approvals.ask(self.store, self.job, self.request), False)
        b, second, yes_b, _ = self.enqueue(self.running_job("feishu:om_direct", feishu.DIRECT))
        self.assertNotEqual(first["approval_id"], second["approval_id"])
        self.assertNotEqual(yes_a, yes_b)
        self.assertTrue(approvals.delivered(first["approval_id"], "om_first"))
        self.assertTrue(approvals.delivered(second["approval_id"], "om_second"))
        self.assertEqual(self.click(yes_a, "om_second")["toast"]["type"], "warning")
        approvals.cancel_job(self.store, self.job["message_id"])
        self.assertIs(a.result(timeout=2), False)
        self.assertFalse(b.done())
        self.assertEqual(self.click(yes_b, "om_second")["toast"]["type"], "success")
        self.assertIs(b.result(timeout=2), True)

    def test_callback_needs_the_original_operator_connection_chat_and_message(self):
        future, reply, yes, _ = self.enqueue()
        self.assertTrue(approvals.delivered(reply["approval_id"], "om_card"))
        connection = self.cfg["connection"]
        header = dict(event_type="card.action.trigger", event_id="ev1", app_id=self.cfg["app_id"],
                      tenant_key=self.cfg["tenant"], create_time=str(int(time.time() * 1000)))
        operator = dict(open_id=self.cfg["user"], tenant_key=self.cfg["tenant"])
        context = dict(open_chat_id=self.cfg["chat"], open_message_id="om_card")
        event = dict(operator=operator, context=context, host="im_message",
                     action=dict(tag="button", value={"noomesh": yes}))
        envelope = dict(header=header, event=event)
        for part, key in ((operator, "open_id"), (operator, "tenant_key"), (header, "app_id"), (header, "tenant_key"),
                          (header, "create_time"), (context, "open_chat_id"), (context, "open_message_id")):
            with patch.dict(part, {key: "1"}):
                self.assertEqual(handle_click(self.store, envelope, connection)["toast"]["type"], "warning")
        self.assertEqual(handle_click(self.store, envelope, "stale")["toast"]["type"], "warning")
        self.assertFalse(future.done())
        self.assertEqual(handle_click(self.store, envelope, connection)["toast"]["type"], "success")
        self.assertIs(future.result(timeout=2), True)
        self.assertEqual(handle_click(self.store, envelope, connection)["toast"]["type"], "warning")

    def test_competing_clicks_consume_both_buttons_atomically(self):
        future, reply, yes, no = self.enqueue()
        self.assertTrue(approvals.delivered(reply["approval_id"], "om_card"))
        start = threading.Barrier(2, timeout=2)

        def click(value):
            with contextlib.closing(Store(self.store.home)) as state:
                start.wait()
                return approvals.decide(state, self.cfg, value, "om_card")["toast"]["type"]

        result = list(self.pool.map(click, (yes, no)))
        self.assertCountEqual(result, ["success", "warning"])
        self.assertEqual(future.result(timeout=2), result[0] == "success")
