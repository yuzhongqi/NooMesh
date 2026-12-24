"""Codex notify records a task boundary, never a verified result."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from local_learning_runtime.clients import codex_notify, hook
from local_learning_runtime.core import Store
from local_learning_runtime.discovery import discover, register_alias
from local_learning_runtime.learning import authorize, status


class NotifyTaskTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.store = Store(self.root / "state")
        self.addCleanup(self.store.close)
        self.store.register("demo/generic", self.repo, "generic")
        authorize(self.store, ["demo/generic"], True)
        self.base = {"cwd": str(self.repo), "thread-id": "session", "turn-id": "one"}

    def notify(self, prompt="Check draft", **changes):
        codex_notify(self.store, {**self.base, "input-messages": [prompt], **changes})

    def submit(self, turn):
        message = {"session_id": "session", "cwd": str(self.repo), "prompt": "Check draft", "timestamp": 10}
        if turn:
            message["turn_id"] = turn
        hook(self.store, "codex-hooks", "userPromptSubmitted", message)
        return message

    def tasks(self):
        return status(self.store)["tasks"]

    def test_notify_only_minimizes_and_deduplicates_by_turn(self):
        prompt = "Review token=private-value user@example.org " + "x" * 260 + "private-tail"
        self.notify(prompt, **{"last-assistant-message": "I passed everything"})
        first, = self.tasks()
        self.assertEqual(first["state"], "AWAITING_EVIDENCE")
        self.assertLessEqual(len(first["title"]), 200)
        self.assertIn("[private:", first["title"])
        self.assertFalse(first["milestones"])
        self.assertIsNone(self.store.revision())
        for value in ("private-value", "user@example.org", "private-tail", "I passed everything"):
            self.assertNotIn(value, json.dumps(first))
        codex_notify(self.store, {"cwd": str(self.repo), "thread_id": "session", "turn_id": "one",
                                  "input_messages": [prompt], "timestamp": 20})
        self.assertEqual(self.tasks(), [first])
        self.notify({"role": "user", "content": prompt}, **{"turn-id": "two"})
        self.assertEqual(len(self.tasks()), 2)

    def test_stop_then_notify_preserves_existing_task(self):
        start = self.submit("one")
        hook(self.store, "codex-hooks", "agentStop", start)
        before = self.tasks()
        self.notify(timestamp=30)
        self.assertEqual(self.tasks(), before)
        self.assertEqual(len(before), 1)

    def test_older_hook_without_turn_id_does_not_duplicate(self):
        start = self.submit(None)
        hook(self.store, "codex-hooks", "agentStop", start)
        self.notify(timestamp=30)
        self.assertEqual(len(self.tasks()), 1)

    def test_delayed_notify_cannot_end_or_teach_a_newer_turn(self):
        self.notify("Older request")
        self.submit("two")
        before = self.tasks()
        with patch("local_learning_runtime.episodes.capture_turn") as capture:
            self.notify("Older request")
            self.notify("Unmatched request", **{"turn-id": "late"})
            capture.assert_not_called()
        self.assertEqual(self.tasks(), before)
        self.assertEqual(before[0]["state"], "in_progress")
        row = self.store.db.execute("SELECT title,state FROM live_sessions WHERE session='session'").fetchone()
        self.assertEqual(tuple(row), ("Check draft", "active"))

    def test_requires_user_text_and_stable_turn(self):
        self.notify(" ")
        self.notify({"role": "assistant", "text": "Not a user request"})
        self.notify({"content": ["structured"]})
        self.notify("<system_notification>internal")
        self.notify(**{"turn-id": None})
        self.notify(turn_id="different-id")
        self.assertFalse(self.tasks())

    def test_unknown_irrelevant_and_cross_workspace_notifications_are_not_captured(self):
        self.notify(cwd=str(self.root))
        receipt = self.store.db.execute("SELECT body FROM client_receipts WHERE event='notify'").fetchone()
        self.assertEqual(json.loads(receipt[0])["gated"], "unknown_workspace")
        self.assertNotIn("Check draft", receipt[0])
        register_alias(self.store, "demo/generic", self.root, False, True)
        self.notify("Unrelated question", cwd=str(self.root))
        self.assertFalse(self.tasks())
        self.notify()
        other = self.root / "other"
        other.mkdir()
        self.store.register("other/generic", other, "generic")
        authorize(self.store, ["other/generic"], True)
        self.notify(cwd=str(other))
        task, = self.tasks()
        self.assertEqual(task["workspace"], "demo/generic")

    def test_ambiguous_notify_cannot_use_previous_platform_to_select_a_workspace(self):
        self.notify()
        self.store.register("demo/android", self.repo, "android")
        authorize(self.store, ["demo/android"], True)
        self.notify("New task", **{"turn-id": "two"})
        self.assertEqual(len(self.tasks()), 1)

    def test_worktree_does_not_execute_solution_on_canonical_checkout(self):
        policy = self.store.home / "automation.json"
        policy.write_text(json.dumps(dict(json.loads(policy.read_text()), local_first_readonly=True)))
        found = discover(self.store, self.repo, "session")
        with patch("local_learning_runtime.clients.discover", return_value=dict(found, via_worktree=True)), \
                patch("local_learning_runtime.solutions.route") as route:
            self.submit("one")
            route.assert_not_called()
        self.assertEqual(len(self.tasks()), 1)
