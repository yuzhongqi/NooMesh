import json
import os
import subprocess
import sys
import tempfile
import threading
import time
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


def item(content, thread=SESSION, turn="t", method="item/completed"):
    return {"method": method, "params": {"threadId": thread, "turnId": turn, "item": content}}


def approval(number=0, method="item/commandExecution/requestApproval", **params):
    request = {"threadId": SESSION, "turnId": "t", "itemId": "action", "startedAtMs": 1234}
    return {"id": number, "method": method, "params": dict(request, **params)}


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

    def run_fake(self, events, *, resume=None, timeout=4, session=SESSION, **options):
        script = ["read", {"id": 1, "result": {}}, "read", "read",
                  {"id": 2, "result": self.resume} if resume is None else resume]
        if events is not None:
            script += ["read", {"id": 3, "result": {"turn": {"id": "t", "status": "inProgress"}}}, *events]
        with patch.object(bridge, "_TIMEOUT_SECONDS", timeout):
            return self.run_server(script, Path(self.cwd),
                                   lambda: bridge.run_codex(session, self.cwd, PROMPT, **options))

    def list_fake(self, events):
        script = ["read", {"id": 1, "result": {}}, "read", "read", *events]
        with patch.object(Path, "home", return_value=self.root):
            return self.run_server(script, self.root, bridge.list_codex_threads)

    def run_server(self, script, expected_directory, invoke):
        log = self.root / "received.jsonl"
        log.write_bytes(b"")
        popen = subprocess.Popen

        def launch(command, **kwargs):
            self.assertEqual(command, ["fake-codex", "app-server", "--listen", "stdio://"])
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
            self.assertNotIn("FAKE_UNRELATED_KEY", kwargs["env"])
            self.assertEqual(kwargs["cwd"], expected_directory)
            self.proc = popen([sys.executable, "-I", "-u", "-c", _FAKE_SERVER, json.dumps(script), str(log)], **kwargs)
            return self.proc

        with patch.object(bridge, "_binary", return_value="fake-codex"), \
                patch.dict(os.environ, {"FAKE_UNRELATED_KEY": "not for child"}), \
                patch.object(bridge.subprocess, "Popen", side_effect=launch) as spawn:
            result = invoke()
            self.assertEqual(spawn.call_count, 1)
        self.proc.wait(timeout=1)
        lines = log.read_text(encoding="utf-8").splitlines()
        self.messages = [json.loads(line) for line in lines]
        return result

    def test_list_requests_one_native_page_and_preserves_order_without_transcripts(self):
        first = dict(self.resume["thread"], source="appServer", name=None, preview="最近的对话", parentThreadId=None,
                     status={"type": "notLoaded"})
        second = dict(first, source="cli", id=SESSION[:-1] + "5", name="桌面会话",
                      status={"type": "active", "activeFlags": ["waitingOnApproval"]})
        third = dict(first, source="vscode", id=SESSION[:-1] + "6", name="编辑器会话")
        rows = [dict(first, turns=[{"text": "private"}], path="private", modelProvider="private"),
                dict(second, status=dict(second["status"], turns=["private"])), third]
        result = self.list_fake([{"id": 2, "method": "item/permissions/requestApproval", "params": {}}, "read",
                                 {"id": 2, "result": {"data": rows, "nextCursor": "do-not-follow"}}])
        self.assertEqual(result, [first, second, third])
        self.assertEqual([m.get("method") for m in self.messages], ["initialize", "initialized", "thread/list", None])
        self.assertEqual(self.messages[2]["params"], {
            "archived": False, "currentAccountOnly": True, "modelProviders": [], "useStateDbOnly": True,
            "sortKey": "recency_at", "sortDirection": "desc", "limit": 50})
        self.assertEqual(self.messages[3], {"id": 2, "result": {"permissions": {}, "scope": "turn"}})

    def test_list_excludes_subagents_ephemeral_and_malformed_rows(self):
        row = dict(self.resume["thread"], source="appServer")
        rejected = [dict(row, source=source) for source in (
            "unknown", "exec", "subAgent", {"custom": "other"}, {"subAgent": {"thread_spawn": {}}}, None)]
        rejected.extend([dict(row, parentThreadId=SESSION), dict(row, ephemeral=True), dict(row, ephemeral=None),
                         dict(row, archived=True), dict(row, id="other"), dict(row, name={"private": True}), None])
        self.assertEqual(self.list_fake([{"id": 2, "result": {"data": rejected}}]), [])
        self.assertEqual(self.list_fake([{"id": 2, "result": {"data": []}}]), [])
        rows = [dict(row, id=SESSION[:-2] + f"{i:02d}") for i in range(51)]
        self.assertEqual(len(self.list_fake([{"id": 2, "result": {"data": rows}}])), 50)

    def test_list_failure_never_retries_with_weaker_filters(self):
        for response in ({"id": 2, "error": {"message": "private"}}, {"id": 2, "result": {"data": None}},
                         {"id": 3, "result": {"data": []}}, "bad"):
            with self.subTest(response=response):
                self.assertIsNone(self.list_fake([response]))
                self.assertEqual([m["method"] for m in self.messages], ["initialize", "initialized", "thread/list"])
        with patch.object(bridge, "_binary", return_value=None):
            self.assertIsNone(bridge.list_codex_threads())

    def test_list_deadline_covers_blocked_pipes_and_slow_startup(self):
        with patch.object(bridge, "_LIST_TIMEOUT_SECONDS", 0.4):
            started = time.monotonic()
            self.assertIsNone(self.list_fake([]))
            self.assertLess(time.monotonic() - started, 1.2)
        stalled = threading.Event()
        with patch.object(bridge, "_LIST_TIMEOUT_SECONDS", 0.1), \
                patch.object(bridge, "_binary", side_effect=lambda: stalled.wait(2)):
            try:
                started = time.monotonic()
                self.assertIsNone(bridge.list_codex_threads())
                self.assertLess(time.monotonic() - started, 0.8)
            finally:
                stalled.set()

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

    def test_opted_in_scratch_and_project_start_and_resume_with_local_only_writes(self):
        self.resume.update(approvalPolicy="on-request", approvalsReviewer="user", sandbox={"type": "workspaceWrite"},
                           runtimeWorkspaceRoots=[self.cwd])
        for project in (False, True):
            if project:
                (Path(self.cwd) / ".git").mkdir()
                (Path(self.cwd) / "existing.txt").touch()
                self.resume["thread"]["gitInfo"] = {"branch": "main"}
            started = []
            for session in (None, SESSION):
                result = self.run_fake([completed(items=[ANSWER])], session=session, workspace_write=True,
                                       on_started=started.append)
                self.assertEqual(result, ANSWER["text"])
                self.assertEqual(started, [SESSION])
                self.assertEqual(self.messages[2]["method"], "thread/resume" if session else "thread/start")
                thread, turn = [message["params"] for message in self.messages[2:4]]
                for params in (thread, turn):
                    self.assertEqual(params["approvalPolicy"], "on-request")
                    self.assertEqual(params["approvalsReviewer"], "user")
                    self.assertEqual(params["runtimeWorkspaceRoots"], [self.cwd])
                self.assertEqual(thread["sandbox"], "workspace-write")
                self.assertEqual(thread["config"]["sandbox_workspace_write"], {
                    "writable_roots": [], "network_access": False, "exclude_tmpdir_env_var": True,
                    "exclude_slash_tmp": True})
                self.assertEqual(turn["sandboxPolicy"], {"type": "workspaceWrite", "networkAccess": False,
                                 "writableRoots": [], "excludeSlashTmp": True, "excludeTmpdirEnvVar": True})

    def test_opted_in_thread_fails_closed_before_prompt_on_policy_or_environment_mismatch(self):
        self.resume.update(approvalPolicy="on-request", approvalsReviewer="user", sandbox={"type": "workspaceWrite"})
        for override in ({"approvalPolicy": "never"}, {"approvalsReviewer": "auto_review"},
                         {"sandbox": {"type": "readOnly"}}, {"sandbox": {"type": "dangerFullAccess"}},
                         {"sandbox": {"type": "workspaceWrite", "networkAccess": True}},
                         {"sandbox": {"type": "workspaceWrite", "writableRoots": [str(self.root)]}},
                         {"runtimeWorkspaceRoots": [self.cwd, str(self.root)]},
                         {"thread": dict(self.resume["thread"], environments=[{"environmentId": "remote"}])}):
            with self.subTest(override=override):
                response = {"id": 2, "result": dict(self.resume, **override)}
                result = self.run_fake(None, resume=response, workspace_write=True)
                self.assertEqual(result, bridge._NO_THREAD)
                self.assertEqual([m["method"] for m in self.messages], ["initialize", "initialized", "thread/resume"])
        with patch.object(bridge.subprocess, "Popen") as launch:
            self.assertEqual(bridge.run_codex(None, self.root.anchor, PROMPT, workspace_write=True), bridge._NO_THREAD)
            self.assertEqual(bridge.run_codex(None, self.cwd, PROMPT, workspace_write="true"), bridge._NO_THREAD)
            launch.assert_not_called()

    def test_native_review_for_new_and_resumed_turns_never_accepts_leftover_requests(self):
        self.resume.update(approvalPolicy="on-request", approvalsReviewer="auto_review")
        for sid, writable in ((None, True), (SESSION, True), (SESSION, False)):
            with self.subTest(sid=sid, writable=writable):
                mode = "workspaceWrite" if writable else "readOnly"
                self.resume["sandbox"] = {"type": mode}
                residual = approval(command="pwd", cwd=self.cwd)
                result = self.run_fake([residual, "read", completed(items=[ANSWER])],
                                       session=sid, workspace_write=writable, auto_review=True)
                self.assertEqual(result, ANSWER["text"])
                self.assertEqual(self.messages[2]["method"], "thread/resume" if sid else "thread/start")
                for m in self.messages[2:4]:
                    self.assertEqual(m["params"]["approvalsReviewer"], "auto_review")
                    self.assertEqual(m["params"]["approvalPolicy"], "on-request")
                sandbox = self.messages[3]["params"]["sandboxPolicy"]
                self.assertEqual(sandbox["type"], mode)
                self.assertFalse(sandbox["networkAccess"])
                self.assertEqual(self.messages[4], {"id": 0, "result": {"decision": "decline"}})

    def test_native_review_fails_closed_without_an_effective_reviewer(self):
        self.resume.update(approvalPolicy="on-request", approvalsReviewer="user")
        result = self.run_fake(None, auto_review=True)
        self.assertIn("未启用自动审核", result)
        self.assertFalse(any(m.get("method") == "turn/start" for m in self.messages))
        with patch.object(bridge, "_app_server") as spawn:
            self.assertEqual(bridge.run_codex(SESSION, self.cwd, PROMPT, on_approval=lambda r: True,
                                               auto_review=True), bridge._NO_THREAD)
            spawn.assert_not_called()

    def test_manual_review_keeps_read_only_and_accepts_only_one_action_per_decision(self):
        self.resume.update(approvalPolicy="on-request", approvalsReviewer="user")
        first = approval(command="pwd", cwd=self.cwd, environmentId="local", proposedExecpolicyAmendment=["pwd"],
                         availableDecisions=["accept", {"acceptWithExecpolicyAmendment": {}}, "cancel"])
        retry = approval(1, command="pwd", cwd=self.cwd, approvalId="retry")
        seen = []

        def review(request):
            seen.append(request)
            return len(seen) == 1

        result = self.run_fake([first, "read", first, "read", retry, "read", completed(items=[ANSWER])],
                               on_approval=review)
        self.assertEqual(result, ANSWER["text"])
        self.assertEqual(seen, [first, retry])
        self.assertTrue(self.messages[0]["params"]["capabilities"]["experimentalApi"])
        self.assertNotIn("sandbox", self.messages[2]["params"])
        self.assertEqual(self.messages[3]["params"]["sandboxPolicy"], {"type": "readOnly", "networkAccess": False})
        self.assertEqual(self.messages[3]["params"]["approvalPolicy"], "on-request")
        self.assertEqual(self.messages[4:], [{"id": 0, "result": {"decision": "accept"}},
                                             {"id": 0, "result": {"decision": "decline"}},
                                             {"id": 1, "result": {"decision": "decline"}}])

    def test_manual_review_rejects_mismatches_hidden_permissions_and_broad_grants(self):
        self.resume.update(approvalPolicy="on-request", approvalsReviewer="user")
        events = []
        for i, change in enumerate(({"threadId": "other"}, {"turnId": "other"}, {"itemId": ""}, {"command": None},
                                    {"kind": "writeStdin"}, {"kind": "humanCommand"}, {"environmentId": "remote"},
                                    {"cwd": str(self.root)}, {"availableDecisions": ["acceptForSession"]},
                                    {"additionalPermissions": {"network": {"enabled": True}}},
                                    {"networkApprovalContext": {"host": "example.org"}}, {"newPermission": True})):
            events += [approval(i, **dict({"command": "pwd", "cwd": self.cwd}, **change)), "read"]
        events += [approval(30, "item/permissions/requestApproval", permissions={"network": {"enabled": True}}), "read"]
        seen = []
        self.assertEqual(self.run_fake(events + [completed(items=[ANSWER])], on_approval=seen.append), ANSWER["text"])
        self.assertEqual(seen, [])
        self.assertTrue(all(m["result"] == {"decision": "decline"} for m in self.messages[4:-1]))
        self.assertEqual(self.messages[-1]["result"], {"permissions": {}, "scope": "turn"})

    def test_manual_review_denies_missing_foreign_expired_and_outside_patch_details(self):
        self.resume.update(approvalPolicy="on-request", approvalsReviewer="user")
        change = {"path": str(Path(self.cwd) / "notes.md"), "kind": {"type": "add"}, "diff": "new text"}
        patch_item = {"id": "action", "type": "fileChange", "status": "inProgress", "changes": [change]}
        start = item(patch_item, method="item/started")
        method = "item/fileChange/requestApproval"
        events = [approval(0, method), "read", item(patch_item, turn="other", method="item/started"),
                  approval(1, method), "read", start, item(patch_item), approval(2, method), "read",
                  start, approval(3, method, grantRoot=self.cwd), "read"]
        for i, invalid in enumerate((dict(change, path="../other"), dict(change, diff=None),
                                     dict(change, kind={"type": "update", "move_path": "../other"})), 4):
            events += [item(dict(patch_item, changes=[change, invalid]), method="item/started"),
                       approval(i, method), "read"]
        final = approval(10, method, grantRoot=None)
        seen = []
        events += [start, final, "read", approval(11, method), "read", completed(items=[ANSWER])]
        self.assertEqual(self.run_fake(events, on_approval=lambda req: seen.append(req) is None), ANSWER["text"])
        self.assertEqual(seen, [dict(final, params=dict(final["params"], cwd=self.cwd, changes=[change]))])
        self.assertEqual([m["id"] for m in self.messages[4:] if m["result"]["decision"] == "accept"], [10])

    def test_manual_review_fails_closed_on_errors_and_non_boolean_consent(self):
        self.resume.update(approvalPolicy="on-request", approvalsReviewer="user")

        def review(request):
            if request["id"] == 0:
                raise ValueError("private details")
            return "yes"

        events = [approval(0, command="pwd", cwd=self.cwd), "read", approval(1, command="pwd", cwd=self.cwd), "read"]
        self.assertEqual(self.run_fake(events + [completed(items=[ANSWER])], on_approval=review), ANSWER["text"])
        self.assertEqual([m["result"]["decision"] for m in self.messages[4:]], ["decline", "decline"])

    def test_manual_review_declines_requests_before_turn_is_confirmed(self):
        self.resume.update(approvalPolicy="on-request", approvalsReviewer="user")
        seen = []
        script = ["read", {"id": 1, "result": {}}, "read", "read", {"id": 2, "result": self.resume}, "read",
                  approval(3, command="pwd", cwd=self.cwd), "read",
                  {"id": 3, "result": {"turn": {"id": "t", "status": "inProgress"}}}, completed(items=[ANSWER])]
        result = self.run_server(script, Path(self.cwd),
                                 lambda: bridge.run_codex(SESSION, self.cwd, PROMPT, on_approval=seen.append))
        self.assertEqual(result, ANSWER["text"])
        self.assertEqual(seen, [])
        self.assertEqual(self.messages[-1], {"id": 3, "result": {"decision": "decline"}})

    @unittest.skipUnless(os.name == "posix", "symlink creation requires special privileges on Windows")
    def test_manual_review_uses_latest_patch_and_rechecks_target_after_waiting(self):
        self.resume.update(approvalPolicy="on-request", approvalsReviewer="user")
        target = Path(self.cwd) / "notes.md"
        proposed = {"path": str(target), "kind": {"type": "add"}, "diff": "first"}
        updated = dict(proposed, diff="second")
        start = item({"id": "action", "type": "fileChange", "status": "inProgress", "changes": [proposed]},
                     method="item/started")
        update = {"method": "item/fileChange/patchUpdated", "params": {
            "threadId": SESSION, "turnId": "t", "itemId": "action", "changes": [updated]}}
        seen = []

        def review(request):
            seen.extend(request["params"]["changes"])
            target.symlink_to(self.root / "outside")
            return True

        events = [start, update, approval(0, "item/fileChange/requestApproval"), "read", completed(items=[ANSWER])]
        self.assertEqual(self.run_fake(events, on_approval=review), ANSWER["text"])
        self.assertEqual(seen, [updated])
        self.assertTrue(target.is_symlink())
        self.assertEqual(self.messages[-1]["result"], {"decision": "decline"})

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
