import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import ANY, patch

from local_learning_runtime import feishu, feishu_sessions as sessions
from local_learning_runtime.clients import hook
from local_learning_runtime.core import RuntimeErrorBase, Store
from local_learning_runtime.inbox import claim_proactive_message, register_live_session


CODEX = "01940000-1000-7000-8000-000000000001"
VSCODE = "01940000-1000-7000-8000-000000000002"


class FeishuSessionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cwd = Path(temp.name).resolve()
        self.store = Store(self.cwd / "state")
        self.addCleanup(self.store.close)
        feishu.configure_feishu(self.store, True, "cli_demo", "dummy")
        self.connection = feishu.read_config(self.store.home)["connection"]
        self.counter = 0
        mock = patch("local_learning_runtime.feishu_codex.list_codex_threads", return_value=[{
            "id": CODEX, "name": "Codex title", "cwd": str(self.cwd), "status": {"type": "notLoaded"}}])
        self.recents = mock.start()
        self.addCleanup(mock.stop)
        code = feishu.pair_feishu(self.store, True)["code"]
        self.assertIn("配对成功", self.dm("/pair " + code))
        register_live_session(self.store, CODEX, "codex-hooks", str(self.cwd), "Codex title")
        register_live_session(self.store, VSCODE, "copilot", str(self.cwd), "Copilot title")

    def dm(self, text):
        self.counter += 1
        event = {"header": {"event_type": "im.message.receive_v1", "app_id": "cli_demo", "tenant_key": "tenant"},
                 "event": {"sender": {"sender_type": "user", "sender_id": {"open_id": "ou_demo"}},
                           "message": {"chat_id": "test", "message_type": "text", "chat_type": "p2p",
                                       "create_time": str(int(time.time() * 1000)),
                                       "message_id": "om_" + str(self.counter),
                                       "content": json.dumps({"text": text})}}}
        return feishu.handle_event(self.store, event, self.connection)["text"]

    def wait_reply(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            replies = sessions.collect_replies(self.store)
            if replies:
                sessions.mark_sent(self.store, replies[0]["message_id"])
                return replies[0]
            time.sleep(0.01)
        self.fail("No reply from direct Codex worker")

    def test_auto_review_routes_all_codex_requests_without_mobile_callbacks(self):
        feishu.configure_feishu(self.store, True, approval_mode="auto_review")
        with patch("local_learning_runtime.feishu_codex.run_codex", return_value="done") as run, \
                patch("local_learning_runtime.feishu_approval.ask") as ask:
            for prompt in ("one", "#" + CODEX + " two", "/new three"):
                self.dm(prompt)
                self.assertEqual(self.wait_reply()["text"], "done")
            self.assertIn("已选择", self.dm("/use " + CODEX))
            self.assertIn("自动审核", self.dm("/status"))
            self.dm("four")
            self.assertEqual(self.wait_reply()["text"], "done")
            self.assertEqual(run.call_count, 4)
            for invocation in run.call_args_list:
                self.assertTrue(invocation.kwargs["auto_review"])
                self.assertNotIn("on_approval", invocation.kwargs)
            ask.assert_not_called()

    def test_direct_codex_is_dedicated_serial_and_survives_restart(self):
        direct = "01940000-0999-7000-8000-000000000012"
        self.assertIn("飞书专属", self.dm("/status"))
        self.assertIn("Mac 上的 Codex", self.dm("你好"))
        self.assertIn("上一条", self.dm("继续"))
        self.assertIn("已选择", self.dm("/use " + CODEX))
        seen = []

        def run(session, cwd, prompt, *, on_started, workspace_write, on_approval):
            self.assertIs(workspace_write, session is None)
            self.assertTrue(callable(on_approval))
            seen.append((session, cwd, prompt))
            if session is None:
                on_started(direct)
            return "答复" + prompt

        with patch("local_learning_runtime.feishu_codex.run_codex", side_effect=run):
            self.assertEqual(self.wait_reply()["text"], "答复你好")
            self.assertEqual(self.wait_reply()["text"], "答复继续")
            self.assertEqual(feishu.feishu_status(self.store)["session_id"], CODEX)
            self.assertIn("专属", self.dm("/codex"))
            self.store.close()
            self.store = Store(self.cwd / "state")
            self.addCleanup(self.store.close)
            self.assertEqual(self.dm("还记得吗"), "")
            self.assertEqual(self.wait_reply()["text"], "答复还记得吗")
        folder = seen[0][1]
        self.assertEqual(Path(folder).parent, self.store.home / "feishu-chats")
        self.assertEqual(seen, [(None, folder, "你好"), (direct, folder, "继续"), (direct, folder, "还记得吗")])
        register_live_session(self.store, direct, "codex", folder, "私人对话")
        self.assertNotIn("私人对话", self.dm("/sessions"))
        self.assertTrue(sessions.owns_turn(self.store, direct, folder))
        feishu.unpair_feishu(self.store, True)
        config = feishu.read_config(self.store.home)
        self.assertNotIn("direct_thread", config)
        self.assertNotIn("dialog", config)

    def test_direct_without_live_sessions_and_no_transfer_after_unpair(self):
        self.recents.return_value = []
        with self.store.transaction():
            self.store.db.execute("DELETE FROM live_sessions")
        old = feishu.feishu_binding(self.store)
        self.assertIn("Mac 上的 Codex", self.dm("测试"))
        with patch("local_learning_runtime.feishu_codex.run_codex", return_value="未能启动") as run:
            self.assertEqual(self.wait_reply()["text"], "未能启动")
            self.assertIsNone(run.call_args[0][0])
        self.assertNotIn("direct_thread", feishu.read_config(self.store.home))
        feishu.unpair_feishu(self.store, True)
        self.dm("/pair " + feishu.pair_feishu(self.store, True)["code"])
        feishu.remember_direct_thread(self.store, old, CODEX, "f" * 32)
        self.assertNotIn("direct_thread", feishu.read_config(self.store.home))
        self.assertIn("Mac 上的 Codex", self.dm("新对话"))

    def test_new_chat_preserves_the_previous_chat_and_starts_in_an_empty_folder(self):
        first = "01940000-1234-7000-8000-000000000011"
        second = "01940000-1234-7000-8000-000000000022"
        calls = []

        def run(sid, cwd, prompt, *, on_started=None, on_approval=None, workspace_write=False):
            calls.append((sid, cwd, prompt))
            if sid is None:
                if any(Path(cwd).iterdir()):
                    raise ValueError("Not an empty directory")
                on_started(first if len(calls) == 1 else second)
            return "answer"

        with patch("local_learning_runtime.feishu_codex.run_codex", side_effect=run):
            self.dm("one")
            self.assertEqual(self.wait_reply()["text"], "answer")
            self.assertIn("已选择", self.dm("/use " + CODEX))
            self.assertIn("新会话", self.dm("/new"))
            config = feishu.read_config(self.store.home)
            self.assertNotIn("session", config)
            self.assertNotIn("direct_thread", config)
            self.assertFalse(self.store.db.execute("SELECT 1 FROM feishu_jobs").fetchone())
            self.assertIn("新会话", self.dm("/status"))
            self.dm("two")
            self.assertEqual(self.wait_reply()["text"], "answer")
            self.assertNotEqual(calls[0][1], calls[1][1])
            self.assertEqual(feishu.read_config(self.store.home)["direct_thread"], second)
            self.recents.return_value = [
                {"id": first, "name": "previous", "cwd": calls[0][1], "status": {"type": "idle"}},
                {"id": second, "name": "latest", "cwd": calls[1][1], "status": {"type": "idle"}}]
            self.assertIn("previous", self.dm("/sessions"))
            self.assertIn("已选择", self.dm("/use " + first))
            self.dm("again")
            self.wait_reply()
            self.dm("/codex")
            self.dm("continue")
            self.wait_reply()
            self.assertEqual([c[0] for c in calls], [None, None, first, second])
            self.assertEqual([c[2] for c in calls], ["one", "two", "again", "continue"])
        feishu.configure_feishu(self.store, True, enabled=False)
        feishu.configure_feishu(self.store, True, enabled=True)
        self.assertEqual(len(sessions.list_sessions(self.store)), 2)
        feishu.unpair_feishu(self.store, True)
        self.assertEqual(sessions.list_sessions(self.store), [])
        self.assertFalse(self.store.db.execute("SELECT 1 FROM state WHERE key GLOB 'feishu:dialog:*'").fetchone())

    def test_new_inline_never_moves_pending_prompts_or_binds_late_answers_to_new_chat(self):
        self.dm("previous")
        self.dm("follow up")
        cfg = feishu.read_config(self.store.home)
        self.assertIn("4000", self.dm("/new " + "x" * 4001))
        self.assertEqual(feishu.read_config(self.store.home), cfg)
        self.assertIn("新 Codex 会话", self.dm("/new first line\nsecond line"))
        with self.store.transaction():
            old = sessions._claim(self.store, cfg["binding"], "codex")
            new = sessions._claim(self.store, cfg["binding"], "codex")
            self.assertIsNone(sessions._claim(self.store, cfg["binding"], "codex"))
        self.assertEqual((old["text"], new["text"]), ("previous", "first line\nsecond line"))
        self.assertNotEqual(old["cwd"], new["cwd"])
        first = "01940000-1234-7000-8000-000000000011"
        second = "01940000-1234-7000-8000-000000000022"
        seen = []
        def run(sid, cwd, prompt, *, on_started, on_approval, workspace_write):
            seen.append(sid)
            if sid is None:
                on_started(first if cwd == old["cwd"] else second)
            return "result"
        with patch("local_learning_runtime.feishu_codex.run_codex", side_effect=run):
            sessions._codex_turn(self.store.home, new)
            sessions._codex_turn(self.store.home, old)
            with self.store.transaction():
                follow_up = sessions._claim(self.store, cfg["binding"], "codex")
            sessions._codex_turn(self.store.home, follow_up)
        self.assertEqual(seen, [None, None, first])
        self.assertEqual(feishu.read_config(self.store.home)["direct_thread"], second)
        replies = {r["message_id"]: r for r in sessions.collect_replies(self.store)}
        self.assertEqual(replies[old["message_id"]]["session"], first)
        self.assertEqual(replies[new["message_id"]]["session"], feishu.DIRECT)

    def test_capable_adapter_and_exact_addressing_required(self):
        self.assertNotIn("Copilot title", self.dm("/sessions"))
        self.assertIsNone(sessions.heartbeat(self.store, VSCODE, True))
        listing = self.dm("/sessions")
        self.assertIn(VSCODE, listing)
        self.assertIn(CODEX, listing)
        self.assertNotIn(str(self.cwd), listing)
        self.assertIn("不唯一", self.dm("/use " + VSCODE[:13]))
        self.assertIn("已选择", self.dm("/use #" + VSCODE))
        self.assertIn("Codex", self.dm("#" + CODEX + " hello"))
        self.assertIn("VS Code", self.dm("继续当前任务"))
        self.assertEqual(claim_proactive_message(self.store, VSCODE)["status"], "EMPTY")
        self.assertIsNone(sessions.heartbeat(self.store, CODEX, True))
        claimed = sessions.heartbeat(self.store, VSCODE, True)
        self.assertEqual(claimed["prompt"], "继续当前任务")
        self.assertEqual(claimed["source"], "feishu")
        with self.store.transaction():
            self.store.db.execute("UPDATE state SET value='2000' WHERE key GLOB 'feishu_adapter:*'")
        self.assertNotIn("Copilot title", self.dm("/sessions"))
        self.assertIn("请先", self.dm("不要自动换到其他会话"))

    def test_live_copilot_stays_visible_among_many_recent_codex_threads(self):
        sessions.heartbeat(self.store, VSCODE, False)
        for i in range(40):
            session = f"01940000-1001-7000-8000-{i:012d}"
            self.recents.return_value.append({"id": session, "name": "Test", "cwd": str(self.cwd),
                                              "status": {"type": "idle"}})
        available = sessions.list_sessions(self.store)
        self.assertEqual(len(available), 42)
        self.assertEqual(available[-1]["session"], VSCODE)
        self.assertEqual(available[0]["client"], "codex")

    def test_copilot_order_private_reply_and_single_delivery(self):
        sessions.heartbeat(self.store, VSCODE, False)
        for i in (1, 2):
            sessions.dispatch(self.store, VSCODE, f"feishu:{i}", f"test{i}")
        self.assertIsNone(sessions.heartbeat(self.store, VSCODE, False))
        self.assertEqual(sessions.heartbeat(self.store, VSCODE, True)["prompt"], "test1")
        self.assertIsNone(sessions.heartbeat(self.store, VSCODE, True))
        self.assertEqual(sessions.reply(self.store, CODEX, "feishu:1", "wrong")["status"], "IGNORED")
        self.assertEqual(sessions.collect_replies(self.store), [])
        with patch("local_learning_runtime.clients.maybe_notify_turn_end") as notify:
            hook(self.store, "copilot", "agentStop", {"sessionId": VSCODE, "cwd": str(self.cwd)})
            notify.assert_not_called()
        self.assertEqual(sessions.reply(self.store, VSCODE, "feishu:1", "token=secret123")["status"], "READY")
        self.assertEqual(sessions.reply(self.store, VSCODE, "feishu:1", "wrong")["status"], "IGNORED")
        first, = sessions.collect_replies(self.store)
        self.assertNotIn("secret123", first["text"])
        self.assertIn("[private:", first["text"])
        self.assertEqual(first["binding"], feishu.feishu_binding(self.store))
        self.assertEqual(sessions.collect_replies(self.store), [first])
        sessions.mark_sent(self.store, first["message_id"])
        self.assertFalse(sessions.collect_replies(self.store))
        self.assertEqual(sessions.heartbeat(self.store, VSCODE, True)["prompt"], "test2")

    def test_disable_or_repair_discards_work(self):
        sessions.heartbeat(self.store, VSCODE, False)
        sessions.dispatch(self.store, VSCODE, "feishu:a", "first")
        sessions.heartbeat(self.store, VSCODE, True)
        sessions.dispatch(self.store, VSCODE, "feishu:b", "second")
        feishu.configure_feishu(self.store, True, enabled=False)
        self.assertIsNone(sessions.heartbeat(self.store, VSCODE, True))
        with self.assertRaises(RuntimeErrorBase):
            sessions.dispatch(self.store, CODEX, "feishu:c", "paused")
        feishu.configure_feishu(self.store, True, enabled=True)
        self.assertIsNone(sessions.heartbeat(self.store, VSCODE, True))
        self.assertEqual(sessions.reply(self.store, VSCODE, "feishu:a", "private")["status"], "IGNORED")
        sessions.dispatch(self.store, CODEX, "feishu:d", "pending")
        feishu.unpair_feishu(self.store, True)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM feishu_jobs").fetchone()[0], 0)

    def test_codex_without_hook_uses_the_native_working_directory(self):
        with self.store.transaction():
            self.store.db.execute("DELETE FROM live_sessions")
        self.assertIn("已选择", self.dm("/use " + CODEX))
        with patch("local_learning_runtime.feishu_codex.run_codex", return_value="完成") as run:
            self.assertIn("Codex", self.dm("原会话"))
            self.assertEqual(self.wait_reply()["text"], "完成")
            run.assert_called_once_with(CODEX, str(self.cwd), "原会话", on_approval=ANY)
        self.assertFalse(self.store.db.execute("SELECT 1 FROM live_sessions").fetchone())
        self.recents.return_value = []
        self.assertIn("离线", self.dm("不要转移"))

    def test_no_access_to_another_pairings_private_chat(self):
        folder = self.store.home / "feishu-chats" / ("f" * 32)
        folder.mkdir(parents=True)
        self.recents.return_value[0]["cwd"] = str(folder)
        self.assertNotIn("Codex title", self.dm("/sessions"))
        self.assertIn("下线", self.dm("/use " + CODEX))

    def test_busy_codex_turn_resumes_in_its_own_directory_once(self):
        register_live_session(self.store, CODEX, "codex", str(self.cwd), state="active")
        self.assertIn("等当前任务", self.dm("#" + CODEX + " 测试"))
        with patch("local_learning_runtime.feishu_codex.run_codex", return_value="完成") as run:
            self.assertEqual(sessions.collect_replies(self.store), [])
            run.assert_not_called()
            register_live_session(self.store, CODEX, "codex", str(self.cwd), state="idle")
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                result = sessions.collect_replies(self.store)
                if result:
                    break
                time.sleep(0.01)
            run.assert_called_once_with(CODEX, str(self.cwd), "测试", on_approval=ANY)
            self.assertEqual(result[0]["text"], "完成")
            self.assertEqual(result[0]["session"], CODEX)

    def test_expiry_and_directory_change_never_retarget(self):
        with patch("local_learning_runtime.feishu_sessions.threading.Thread") as task:
            sessions.dispatch(self.store, CODEX, "feishu:1", "check")
            register_live_session(self.store, CODEX, "codex", str(self.store.home))
            self.assertEqual(sessions.collect_replies(self.store), [])
            with self.store.transaction():
                self.store.db.execute("UPDATE feishu_jobs SET updated_at='2000'")
            self.assertIn("超时", sessions.collect_replies(self.store)[0]["text"])
            task.assert_not_called()

    @unittest.skipUnless(shutil.which("node"), "Node.js required for the Copilot adapter")
    def test_extension_matches_prompts_and_never_mirrors_feishu_to_teams(self):
        root = Path(__file__).resolve().parents[1]
        extension = (root / "adapters" / "teams-remote-extension.mjs").read_text(encoding="utf-8")
        # Run the actual extension with a synthetic session and an in-process IPC stub.
        extension = extension.replace('import { joinSession } from "@github/copilot-sdk/extension";', '')
        extension = extension.replace('function runLlr(', 'function unusedRunLlr(')
        driver = (root / "tests" / "feishu_adapter.mjs").read_text(encoding="utf-8")
        path = self.cwd / "extension.mjs"
        path.write_text(driver.replace("// ADAPTER", extension), encoding="utf-8")
        # Resolve the Copilot configuration against the fixture, never the developer's profile.
        env = dict(os.environ, HOME=str(self.cwd), USERPROFILE=str(self.cwd))
        subprocess.run([shutil.which("node"), str(path)], cwd=self.cwd, env=env, check=True, timeout=10)
