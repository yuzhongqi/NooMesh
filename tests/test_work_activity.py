"""A project can own one tool action without inheriting the launcher session."""

import json
from pathlib import Path
import tempfile
import unittest

from local_learning_runtime.activity import work_activity
from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.clients import hook
from local_learning_runtime.core import RuntimeErrorBase, Store
from local_learning_runtime.discovery import register_alias
from local_learning_runtime.learning import authorize, forget_workspace, status
from local_learning_runtime.mcp import respond


class ActivityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.launcher = self.root / "launcher"
        self.launcher.mkdir()
        self.store = Store(self.root / "state")
        self.addCleanup(self.store.close)
        self.a, self.b = "alpha/generic", "beta/generic"
        self.roots = {}
        for name in (self.a, self.b):
            repo = self.root / name
            repo.mkdir(parents=True)
            (repo / ".git").mkdir()
            (repo / "source.py").write_text("print(1)")
            self.store.register(name, repo, "generic")
            self.roots[name] = repo
        authorize(self.store, [self.a, self.b], True)
        self.base = {"cwd": str(self.launcher), "session_id": "mixed-thread", "turn_id": "a-turn"}

    def invoke(self, name, args, **extra):
        event = dict(self.base, tool_name=name, tool_input=args, tool_use_id="call-1",
                     tool_response={"result_type": "success", "text_result_for_llm": "other project output"})
        event.update(extra)
        return hook(self.store, "codex-hooks", "postToolUse", event)

    def tasks(self, workspace):
        return status(self.store, workspace=workspace)["tasks"]

    def test_actual_workdir_groups_retries_and_leaves_the_launcher_unbound(self):
        hook(self.store, "codex-hooks", "userPromptSubmitted", dict(self.base, prompt="other project text"))
        target = self.roots[self.b]
        for _ in range(2):
            self.invoke("exec_command", {"workdir": str(target), "cmd": "private command"})
        self.invoke("apply_patch", {"input": "*** Begin Patch\n*** Update File: " + str(target / "source.py") +
                                   "\n@@\n+private patch\n*** End Patch"}, tool_use_id="call-2")
        hook(self.store, "codex-hooks", "agentStop", self.base)
        hook(self.store, "codex", "notify", dict(self.base, prompt="other project text"))
        task, = self.tasks(self.b)
        self.assertEqual((task["state"], task["source"], task["tool_trace_count"]),
                         ("AWAITING_EVIDENCE", "workspace_activity", 2))
        self.assertFalse(task["milestones"])
        self.assertFalse(task["task_end_detected"])
        self.assertNotEqual(task["session"], "mixed-thread")
        for table in ("discoveries", "live_sessions"):
            row = self.store.db.execute("SELECT workspace,cwd FROM " + table + " WHERE session='mixed-thread'").fetchone()
            self.assertEqual(tuple(row), (None, str(self.launcher)))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM workspace_aliases").fetchone()[0], 0)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM workspaces").fetchone()[0], 2)
        traces = [tuple(r) for r in self.store.db.execute("SELECT * FROM tool_traces")]
        receipts = [tuple(r) for r in self.store.db.execute("SELECT * FROM client_receipts WHERE workspace=?", (self.b,))]
        self.assertTrue(receipts)
        for text in ("private command", "private patch", "other project", str(self.launcher), "mixed-thread"):
            self.assertNotIn(text, json.dumps([task, traces, receipts]))

    def test_unmatched_launcher_cannot_inherit_an_earlier_project(self):
        hook(self.store, "codex-hooks", "userPromptSubmitted",
             dict(self.base, cwd=str(self.roots[self.a]), turn_id="earlier", prompt="Earlier project"))
        self.invoke("exec_command", {"workdir": str(self.roots[self.b])})
        live = self.store.db.execute("SELECT cwd,workspace,title FROM live_sessions WHERE session='mixed-thread'")
        self.assertEqual(tuple(live.fetchone()), (str(self.launcher), None, ""))
        self.assertEqual(self.tasks(self.a)[0]["tool_trace_count"], 0)
        self.assertEqual(self.tasks(self.b)[0]["tool_trace_count"], 1)

    def test_unrelated_follow_up_and_two_repositories_in_one_turn(self):
        for repo in self.roots.values():
            self.invoke("read_file", {"file_path": str(repo / "source.py")})
        self.assertNotEqual(self.tasks(self.a)[0]["session"], self.tasks(self.b)[0]["session"])
        self.invoke("exec_command", {"cmd": "echo " + str(self.roots[self.b])}, turn_id="unrelated")
        self.invoke("view", {"path": str(self.roots[self.a] / "source.py")}, turn_id="next")
        self.assertEqual((len(self.tasks(self.a)), len(self.tasks(self.b))), (2, 1))
        forget_workspace(self.store, self.a, True)
        self.assertFalse(self.tasks(self.a))
        self.assertEqual(len(self.tasks(self.b)), 1)

    def test_active_launcher_does_not_receive_external_traces_or_lesson(self):
        self.base["cwd"] = str(self.roots[self.a])
        hook(self.store, "codex-hooks", "userPromptSubmitted", dict(self.base, prompt="Alpha question"))
        self.invoke("view", {"path": str(self.roots[self.b] / "source.py")})
        self.invoke("edit", {"files": [str(repo / "source.py") for repo in self.roots.values()]})
        self.invoke("view", {"path": str(self.launcher / "unknown.py")})
        self.invoke("view", {"path": str(self.roots[self.a] / "source.py")}, tool_use_id="own")
        summary = {"signal": "review", "when": "Beta work", "decision": "Keep separate", "title": "A beta decision"}
        hook(self.store, "codex-hooks", "agentStop", dict(self.base, noomesh_episode=summary))
        self.assertEqual(self.tasks(self.a)[0]["tool_trace_count"], 1)
        self.assertEqual(self.tasks(self.b)[0]["tool_trace_count"], 1)
        self.assertFalse(self.store.db.execute("SELECT 1 FROM state WHERE key LIKE 'episodes:%'").fetchone())
        self.assertEqual(self.store.db.execute("SELECT workspace FROM live_sessions WHERE session='mixed-thread'")
                         .fetchone()[0], self.a)
        self.invoke("exec_command", {"workdir": str(self.roots[self.b])}, turn_id="beta-only")
        hook(self.store, "codex", "notify", dict(self.base, turn_id="beta-only", prompt="Beta question"))
        self.assertEqual((len(self.tasks(self.a)), len(self.tasks(self.b))), (1, 2))

    def test_missing_ambiguous_ignored_and_unauthorized_paths_never_route(self):
        repo = self.roots[self.b]
        child = repo / "standalone"
        (child / ".git").mkdir(parents=True)
        self.invoke("exec_command", {"workdir": str(child)})
        self.invoke("view", {"path": str(repo / "missing")})
        self.invoke("exec_command", {"workdir": str(repo)}, **{"turn-id": "conflicting-id"})
        self.invoke("view", {"path": str(repo / "source.py")}, tool_response={"result_type": "failure"})
        self.invoke("edit", {"path": str(repo / "source.py"), "paths": [str(self.launcher)]})
        policy = self.store.home / "automation.json"
        previous = json.loads(policy.read_text())
        for option in ({"ignored_workspace_roots": [str(repo)]}, {"workspaces": [self.a]}):
            policy.write_text(json.dumps(dict(previous, **option)))
            self.invoke("exec_command", {"workdir": str(repo)})
        policy.write_text(json.dumps(previous))
        self.store.register("beta/android", repo, "android")
        self.invoke("exec_command", {"workdir": str(repo)})
        register_alias(self.store, self.a, self.root, False, True)
        with self.assertRaises(RuntimeErrorBase):
            work_activity(self.store, str(self.launcher), "session", "turn", "Title")
        self.assertFalse(status(self.store)["tasks"])

    def test_copilot_uses_prompt_boundaries_when_turn_id_is_absent(self):
        event = {"sessionId": "shared", "cwd": str(self.launcher)}
        for cycle in range(2):
            hook(self.store, "copilot", "userPromptSubmitted", dict(event, timestamp=10*cycle, prompt="A question"))
            for index in (1, 2):
                hook(self.store, "copilot", "postToolUse", dict(event, timestamp=10*cycle+index, toolName="view",
                     toolArgs={"path": str(self.roots[self.b] / "source.py")}, toolResult={"resultType": "success"}))
            hook(self.store, "copilot", "agentStop", dict(event, timestamp=10*cycle+3))
        self.assertEqual([item["tool_trace_count"] for item in self.tasks(self.b)], [2, 2])

    def test_agent_fallback_uses_actual_path_and_enriches_existing_activity(self):
        path = str(self.roots[self.a] / "source.py")
        self.invoke("read_file", {"file_path": path})
        args = {"session": self.base["session_id"], "turn": self.base["turn_id"], "path": path,
                "title": "Check target filtering for user@example.org"}
        result = respond(self.store, {"method": "tools/call", "params": {
            "name": "local_work_activity", "arguments": args}})
        self.assertEqual(json.loads(result["content"][0]["text"])["status"], "EXISTING")
        cli = ["work-activity", "--path", path, "--session", args["session"], "--turn", args["turn"],
               "--title", args["title"]]
        self.assertEqual(dispatch(self.store, parser().parse_args(cli))["workspace"], self.a)
        task, = self.tasks(self.a)
        self.assertIn("Check target filtering", task["title"])
        self.assertNotIn("user@example.org", task["title"])
        self.assertEqual(task["tool_trace_count"], 1)
        with self.assertRaises(RuntimeErrorBase):
            work_activity(self.store, "source.py", "session", "turn", "Title")
        with self.assertRaises(RuntimeErrorBase):
            work_activity(self.store, str(self.launcher), "session", "turn", "Title")
