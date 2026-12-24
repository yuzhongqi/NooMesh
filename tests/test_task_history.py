"""History remains local and never attests a task result."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.core import RuntimeErrorBase, Store
from local_learning_runtime.dream import dream_pass, run_idle_dreams
from local_learning_runtime.history import git_history, task_counts
from local_learning_runtime.knowledge import catalog
from local_learning_runtime.learning import HISTORY, authorize, begin_task, forget_workspace, status
from local_learning_runtime.mcp import respond


class HistoryTests(unittest.TestCase):
    ws = "demo/generic"
    other = "other/generic"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.repo = root / "my project"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "local@example.org")
        self.store = Store(root / "private")
        self.addCleanup(self.store.close)
        self.store.register(self.ws, self.repo, "generic")
        sub = self.repo / "sub"
        sub.mkdir()
        self.store.register(self.other, sub, "generic")
        authorize(self.store, [self.ws], True, auto_dream_source=True)

    def git(self, *args):
        return subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=disabled", *args],
                              cwd=self.repo, capture_output=True, check=True, text=True).stdout.strip()

    def commit(self, title, *opts):
        self.git("commit", "--allow-empty", "-q", "-m", title, "-m", "private message body", *opts)
        return self.git("rev-parse", "HEAD")

    def cli(self, command, *args):
        return dispatch(self.store, parser().parse_args([command, "--workspace", self.ws, *args]))

    def test_preview_apply_and_replay_are_scoped_private_and_idempotent(self):
        sha = self.commit("Add a stable source for lessons")
        stamp = datetime.fromtimestamp(int(self.git("show", "-s", "--format=%ct", "HEAD")), timezone.utc)
        self.commit("Check token=private_value")
        self.commit("Fix mail for private@example.com")
        self.commit("Unrelated project", "--author=Other <someone@example.org>")
        before = self.store.db.total_changes
        preview = self.cli("git-history", "preview")
        self.assertEqual((preview["scanned"], preview["matched"], preview["added"]), (4, 3, 0))
        self.assertEqual(self.store.db.total_changes, before)
        self.assertFalse((self.store.home / "privacy.key").exists())
        with patch.dict(os.environ, GIT_DIR=str(self.store.home)):
            first = self.cli("git-history", "import", "--approve")
        self.assertEqual(first["added"], 3)
        self.assertFalse(first["git_enabled"])
        self.assertEqual(self.cli("git-history", "import", "--approve")["added"], 0)
        scoped = self.cli("task-status")["tasks"]
        self.assertEqual(len(scoped), 3)
        self.assertFalse(status(self.store)["tasks"])
        self.assertEqual(len(catalog(self.store, self.ws)["tasks"]), 3)
        self.assertFalse(catalog(self.store, self.other)["tasks"])
        row = next(r for r in scoped if r["commit"] == sha)
        self.assertEqual(row["updated_at"], stamp.isoformat())
        self.assertTrue(all(r["state"] == HISTORY and r["source"] == "git" and not r["task_end_detected"]
                            and not r["milestones"] and not r["tool_trace_count"] for r in scoped))
        for value in ("private_value", "example.", "private message body", "Unrelated project"):
            self.assertNotIn(value, json.dumps([preview, scoped]))
        for table in ("milestones", "tool_traces", "claims", "memos", "memory_events"):
            self.assertEqual(self.store.db.execute("SELECT count(*) FROM " + table).fetchone()[0], 0)
        self.assertEqual(self.cli("dream-status")["task_history"]["git_commits"], 3)

    def test_only_explicit_opt_in_allows_applied_or_idle_dream_to_sync(self):
        self.commit("First change")
        self.commit("Second change")
        with patch("local_learning_runtime.history._git") as git:
            self.assertIn("preview", self.cli("dream-status")["task_history"])
            dream_pass(self.store, self.ws, True, True)
            git.assert_not_called()
        first = self.cli("git-history", "enable", "--limit", "1", "--approve")
        self.assertEqual(first["added"], 1)
        self.commit("Third change")
        with patch("local_learning_runtime.history._git") as git:
            self.assertEqual(dream_pass(self.store, self.ws)["task_history"]["git_commits"], 1)
            git.assert_not_called()
        result, = run_idle_dreams(self.store)
        self.assertEqual(result["task_history"]["added"], 1)
        self.assertEqual(result["model_calls"], 0)
        self.assertEqual(dream_pass(self.store, self.ws, True, True)["task_history"]["added"], 0)
        self.cli("git-history", "disable", "--approve")
        self.commit("Newer change")
        report = dream_pass(self.store, self.ws, True, True)
        self.assertEqual(report["task_history"], {"git_enabled": False, "recorded_tasks": 0, "task_notes": 0, "git_commits": 2})
        self.assertFalse(report["episode_patterns"])
        self.assertFalse(report["recovery_candidates"])

    def test_rechecks_author_and_scope_and_forgets_consent(self):
        self.commit("Original change")
        for action in ("import", "enable", "disable"):
            with self.assertRaises(RuntimeErrorBase):
                self.cli("git-history", action)
        for limit in (0, 501):
            with self.assertRaises(RuntimeErrorBase):
                git_history(self.store, self.ws, limit=limit)
        with self.assertRaises(RuntimeErrorBase):
            git_history(self.store, self.other)
        authorize(self.store, [self.other], True)
        with self.assertRaises(RuntimeErrorBase):
            git_history(self.store, self.other)
        self.cli("git-history", "enable", "--approve")
        self.git("config", "user.email", "another@example.com")
        self.commit("A new author")
        report = dream_pass(self.store, self.ws, True, True)
        self.assertEqual(report["task_history"]["status"], "SKIPPED")
        self.assertEqual(report["task_history"]["git_commits"], 1)
        forget_workspace(self.store, self.ws, True)
        self.assertEqual(task_counts(self.store, self.ws),
                         {"git_enabled": False, "recorded_tasks": 0, "task_notes": 0, "git_commits": 0})

    def test_mixed_session_note_and_catalog_filter_before_limit(self):
        args = ["--task", "history-fix", "--title", "Check worktree discovery for dev@example.org"]
        with self.assertRaises(RuntimeErrorBase):
            self.cli("task-note", *args)
        first = self.cli("task-note", *args, "--approve")
        self.assertEqual(self.cli("task-note", *args, "--approve")["added"], 0)
        with self.assertRaises(RuntimeErrorBase):
            self.cli("task-note", "--task", "history-fix", "--title", "Another title", "--approve")
        authorize(self.store, [self.other], True)
        for index in range(55):
            begin_task(self.store, self.other, "other-session", str(index), "Other workspace")
        task, = catalog(self.store, self.ws)["tasks"]
        self.assertEqual(task["id"], first["task_run"])
        self.assertEqual(task["source"], "task_note")
        self.assertFalse(task["task_end_detected"])
        self.assertEqual(task_counts(self.store, self.ws)["task_notes"], 1)
        self.assertEqual(task["state"], "AWAITING_EVIDENCE")
        self.assertNotIn("dev@example.org", task["title"])
        self.assertFalse(status(self.store, task["id"], self.other)["tasks"])
        self.assertEqual(self.cli("dream-status")["task_history"]["recorded_tasks"], 1)
        message = {"method": "tools/call", "params": {"name": "local_learning_status",
                   "arguments": {"workspace": self.ws}}}
        self.assertEqual(json.loads(respond(self.store, message)["content"][0]["text"])["tasks"], [task])
