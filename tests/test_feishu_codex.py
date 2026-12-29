import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from local_learning_runtime import feishu_codex as bridge


SESSION = "80000000-1111-4222-8333-444444444444"
PROMPT = "测试消息\n第二行"
ANSWER = {"type": "agentMessage", "phase": "final_answer", "text": "测试答复甲"}
# Exercise real pipes and process cleanup without starting Codex or invoking a model.
_FAKE_SERVER = r"""
import json, sys
print('private stderr', file=sys.stderr)
with open(sys.argv[2], 'wb', buffering=0) as log:
    for event in json.loads(sys.argv[1]):
        if event == 'read':
            log.write(sys.stdin.buffer.readline())
        elif event == 'bad':
            print('private malformed response')
            break
        else:
            print(json.dumps(event), flush=True)
    for line in sys.stdin.buffer:
        log.write(line)
"""


def item(content, thread=SESSION, turn="t"):
    return {"method": "item/completed", "params": {"threadId": thread, "turnId": turn, "item": content}}


def completed(status="completed", items=None, turn="t"):
    return {"method": "turn/completed", "params": {"threadId": SESSION,
            "turn": {"id": turn, "status": status, "items": items or []}}}


class FeishuCodexTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.cwd = str(self.root / "chat")
        Path(self.cwd).mkdir()
        self.resume = {"thread": {"id": SESSION, "cwd": self.cwd, "status": {"type": "idle"}, "ephemeral": False},
                       "cwd": self.cwd, "sandbox": {"type": "readOnly"}, "approvalPolicy": "untrusted"}

    def run_fake(self, events, *, resume=None, timeout=4, session=SESSION, on_started=None):
        log = self.root / "received.jsonl"
        log.write_bytes(b"")
        script = ["read", {"id": 1, "result": {}}, "read", "read",
                  {"id": 2, "result": self.resume} if resume is None else resume]
        if events is not None:
            script += ["read", {"id": 3, "result": {"turn": {"id": "t", "status": "inProgress"}}}, *events]
        popen = subprocess.Popen

        def launch(command, **kwargs):
            self.assertEqual(command, ["fake-codex", "app-server", "--listen", "stdio://"])
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
            self.assertNotIn("FAKE_UNRELATED_KEY", kwargs["env"])
            self.assertEqual(kwargs["cwd"], Path(self.cwd))
            self.proc = popen([sys.executable, "-I", "-u", "-c", _FAKE_SERVER, json.dumps(script), str(log)], **kwargs)
            return self.proc

        with patch.object(bridge, "_binary", return_value="fake-codex"), \
                patch.object(bridge, "_TIMEOUT_SECONDS", timeout), \
                patch.dict(os.environ, {"FAKE_UNRELATED_KEY": "not for child"}), \
                patch.object(bridge.subprocess, "Popen", side_effect=launch):
            result = bridge.run_codex(session, self.cwd, PROMPT, on_started=on_started)
        self.assertIsNotNone(self.proc.poll())
        lines = log.read_text(encoding="utf-8").splitlines()
        self.messages = [json.loads(line) for line in lines]
        return result

    def test_direct_chat_creates_once_and_resumes_bound_thread(self):
        started = []
        events = [item(ANSWER), completed()]
        self.assertEqual(self.run_fake(events, session=None, on_started=started.append), ANSWER["text"])
        self.assertEqual(started, [SESSION])
        self.assertEqual([m["method"] for m in self.messages],
                         ["initialize", "initialized", "thread/start", "turn/start"])
        self.assertEqual(self.messages[2]["params"], {"cwd": self.cwd, "ephemeral": False, "approvalsReviewer": "user"})
        self.assertEqual(self.messages[3]["params"]["threadId"], SESSION)
        self.assertEqual(self.messages[3]["params"]["sandboxPolicy"], {"type": "readOnly", "networkAccess": False})
        (Path(self.cwd) / "created_after_start").touch()
        self.assertEqual(self.run_fake(events, session=started[0], on_started=started.append), ANSWER["text"])
        self.assertEqual(self.messages[2]["method"], "thread/resume")
        self.assertEqual(started, [SESSION])

    def test_direct_chat_rejects_unverified_workspace_or_new_thread(self):
        started = []
        for change in ({"ephemeral": True}, {"id": "bad-id"}, {"cwd": "/other"},
                       {"turns": [{"id": "prior"}]}, {"parentThreadId": SESSION}, {"forkedFromId": SESSION}):
            with self.subTest(change=change):
                thread = dict(self.resume["thread"], **change)
                response = {"id": 2, "result": dict(self.resume, thread=thread)}
                result = self.run_fake(None, session=None, resume=response, on_started=started.append)
                self.assertTrue(result.startswith("Codex 未完成"))
                self.assertEqual([m["method"] for m in self.messages], ["initialize", "initialized", "thread/start"])
        self.assertEqual(started, [])
        with patch.object(bridge.subprocess, "Popen") as launch:
            (self.root / ".git").mkdir()
            self.assertIn("独立的空目录", bridge.run_codex(None, self.cwd, PROMPT))
            (self.root / ".git").rmdir()
            (Path(self.cwd) / ".existing").touch()
            self.assertIn("独立的空目录", bridge.run_codex(None, self.cwd, PROMPT))
            launch.assert_not_called()

    def test_failed_first_turn_does_not_bind_or_forward_intermediate_text(self):
        started = []
        for status in ("failed", "interrupted"):
            result = self.run_fake([item(ANSWER), completed(status)], session=None, on_started=started.append)
            self.assertTrue(result.startswith("Codex 未完成"))
            self.assertEqual(started, [])

        def fail_to_bind(session):
            started.append(session)
            raise ValueError("private cause")

        result = self.run_fake([item(ANSWER), completed()], session=None, on_started=fail_to_bind)
        self.assertEqual(started, [SESSION])
        self.assertNotIn("private", result)
        self.assertNotIn(ANSWER["text"], result)
        self.assertIn("无法保存", result)

    def test_resumes_only_selected_thread_and_returns_only_its_final_answer(self):
        events = [item(ANSWER), item(dict(ANSWER, text="another thread"), thread="other"),
                  item(dict(ANSWER, text="another turn"), turn="other"), completed("failed", turn="other"),
                  item(dict(ANSWER, phase="commentary", text="commentary")),
                  item(dict(ANSWER, type="reasoning", text="private")), completed()]
        self.assertEqual(self.run_fake(events), ANSWER["text"])
        self.assertEqual([m["method"] for m in self.messages],
                         ["initialize", "initialized", "thread/resume", "turn/start"])
        self.assertEqual(self.messages[2]["params"], {"threadId": SESSION, "excludeTurns": True})
        params = self.messages[3]["params"]
        self.assertEqual(params["threadId"], SESSION)
        self.assertEqual(params["input"], [{"type": "text", "text": PROMPT}])
        self.assertEqual(params["sandboxPolicy"], {"type": "readOnly", "networkAccess": False})
        self.assertNotIn("approvalPolicy", params)
        self.assertEqual(params["approvalsReviewer"], "user")

    def test_caps_writes_to_verified_workspace(self):
        for mode in ("workspaceWrite", "dangerFullAccess"):
            with self.subTest(mode=mode):
                self.resume["sandbox"] = {"type": mode, "networkAccess": True, "writableRoots": ["/other"]}
                self.assertEqual(self.run_fake([completed(items=[ANSWER])]), ANSWER["text"])
                self.assertEqual(self.messages[3]["params"]["sandboxPolicy"], {
                    "type": "workspaceWrite", "networkAccess": False, "writableRoots": [],
                    "excludeSlashTmp": True, "excludeTmpdirEnvVar": True})

    def test_no_prompt_on_missing_mismatched_busy_or_unverified_thread(self):
        thread = self.resume["thread"]
        for override in ({"thread": dict(thread, id="other")}, {"cwd": "/different"},
                         {"thread": dict(thread, cwd="/different")}, {"sandbox": None},
                         {"sandbox": {"type": "externalSandbox"}}, {"thread": dict(thread, status={"type": "active"})},
                         None):
            with self.subTest(override=override):
                response = ({"id": 2, "result": dict(self.resume, **override)} if override else
                            {"id": 2, "error": {"message": "private error"}})
                result = self.run_fake(None, resume=response)
                self.assertTrue(result.startswith("Codex 未完成"))
                self.assertNotIn("private", result)
                self.assertEqual([m["method"] for m in self.messages], ["initialize", "initialized", "thread/resume"])

    def test_rejects_all_approval_and_unknown_requests(self):
        requests = ["item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                    "item/permissions/requestApproval", "mcpServer/elicitation/request",
                    "applyPatchApproval", "execCommandApproval", "unknown/request"]
        events = []
        for i, method in enumerate(requests, 1):
            events += [{"id": i, "method": method, "params": {}}, "read"]
        self.assertEqual(self.run_fake(events + [item(ANSWER), completed()]), ANSWER["text"])
        replies = self.messages[4:]
        self.assertEqual([m["id"] for m in replies], list(range(1, 8)))
        self.assertEqual([m["result"] for m in replies[:-1]], [
            {"decision": "decline"}, {"decision": "decline"}, {"permissions": {}, "scope": "turn"},
            {"action": "decline", "content": None}, {"decision": "abort"}, {"decision": "abort"}])
        self.assertIn("error", replies[-1])

    def test_failed_partial_or_invalid_turn_returns_no_content(self):
        for events in ([item(ANSWER), completed("failed")], [item(ANSWER), completed("interrupted")],
                       [item(dict(ANSWER, phase="partial_answer")), completed()],
                       [item(dict(ANSWER, moderation={"moderated": True})), completed()], ["bad"]):
            with self.subTest(events=events):
                result = self.run_fake(events)
                self.assertTrue(result.startswith("Codex 未完成"))
                self.assertNotIn("private", result)
                self.assertNotIn(ANSWER["text"], result)

    def test_missing_phase_requires_terminal_message_and_success(self):
        first = {"type": "agentMessage", "text": "intermediate"}
        final = dict(ANSWER, phase=None)
        self.assertEqual(self.run_fake([item(first), item(final), completed()]), ANSWER["text"])
        unmarked = {"type": "agentMessage", "text": ANSWER["text"]}
        self.assertEqual(self.run_fake([completed(items=[unmarked])]), ANSWER["text"])
        self.assertTrue(self.run_fake([item(first), completed("failed")]).startswith("Codex 未完成"))
        for following in ({"type": "commandExecution"}, dict(ANSWER, phase="commentary"),
                          dict(ANSWER, delivery="async")):
            result = self.run_fake([item(first), item(following), completed()])
            self.assertTrue(result.startswith("Codex 未完成"))
            self.assertNotIn("intermediate", result)

    def test_timeout_does_not_forward_unconfirmed_answer(self):
        self.assertEqual(self.run_fake([item(ANSWER)], timeout=0.5), bridge._TIMED_OUT)

    def test_invalid_input_or_missing_binary_never_starts_process(self):
        with patch.object(bridge.subprocess, "Popen") as launch, \
                patch.object(bridge, "_binary", return_value=None) as binary:
            for args in (("--last", self.cwd, PROMPT), (SESSION, ".", PROMPT), (SESSION, self.cwd, " ")):
                self.assertTrue(bridge.run_codex(*args).startswith("Codex 未完成"))
            binary.assert_not_called()
            self.assertIn("未找到", bridge.run_codex(SESSION, self.cwd, PROMPT))
            launch.assert_not_called()
