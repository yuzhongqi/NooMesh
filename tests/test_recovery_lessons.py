"""Repeated tool signals are tentative local reading aids, never proof of a task outcome."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from local_learning_runtime.core import RuntimeErrorBase, Store, canonical, file_digest
from local_learning_runtime.dream import dream_pass, recovery_candidates
from local_learning_runtime.learning import authorize, begin_task, record_tool_trace
from local_learning_runtime.memos import get_memo, propose_memo


class RecoveryLessonTests(unittest.TestCase):
    workspace = "sample/generic"
    other = "different/generic"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / "state")
        self.addCleanup(self.store.close)
        for ws in (self.workspace, self.other):
            repo = self.root / ws
            repo.mkdir(parents=True)
            self.store.register(ws, repo, "generic")
        authorize(self.store, [self.workspace, self.other], True)
        self.end = datetime.now(timezone.utc)
        self.start = self.end - timedelta(hours=24)
        self.seq = 0

    def trace(self, task, tool, result, workspace=None, at=None):
        ws = workspace or self.workspace
        task_id = begin_task(self.store, ws, "session", task, "PRIVATE-TASK-TITLE")
        self.seq += 1
        stamp = at or self.start + timedelta(minutes=self.seq)
        with patch("local_learning_runtime.learning.now", return_value=stamp.isoformat()):
            record_tool_trace(self.store, ws, task_id, tool, result, self.seq, "PRIVATE-OUTPUT")

    def pair(self, task, tool="bash", workspace=None):
        self.trace(task, tool, "failure", workspace)
        self.trace(task, tool, "success", workspace)

    def candidates(self):
        return recovery_candidates(self.store, self.workspace, self.start.isoformat(), self.end.isoformat())

    def test_unrelated_success_task_pass_and_later_failure_do_not_qualify(self):
        for task in ("one", "two"):
            self.trace(task, "bash", "failure")
            self.trace(task, "edit", "success")
            self.pair(task, "unknown")
            self.pair(task, "test")
            self.trace(task, "test", "failure")
        with self.store.transaction():
            self.store.db.execute("UPDATE task_runs SET state='PASS'")
        report = dream_pass(self.store, self.workspace)
        self.assertEqual(report["turnaround_episodes"], [])
        self.assertEqual(report["recovery_candidates"], [])

    def test_distinct_tasks_within_workspace_and_interval_only(self):
        self.pair("one")
        self.pair("one")
        self.pair("other", workspace=self.other)
        self.trace("early", "bash", "failure", at=self.start - timedelta(seconds=1))
        self.trace("early", "bash", "success")
        self.trace("late", "bash", "failure")
        self.trace("late", "bash", "success", at=self.end + timedelta(seconds=1))
        self.assertEqual(self.candidates(), [])
        self.trace("two", "bash", "failure", at=self.end)
        self.trace("two", "bash", "success", at=self.end)
        signal, = self.candidates()
        self.assertEqual(signal["task_count"], 2)
        with self.assertRaises(RuntimeErrorBase):
            recovery_candidates(self.store, self.workspace, self.end.isoformat(), self.start.isoformat())

    def test_review_card_never_contains_raw_fields_or_publishes(self):
        self.pair("one", "PRIVATE-TOOL")
        self.pair("two", "PRIVATE-OTHER")
        self.assertEqual(self.candidates(), [])
        self.pair("three", "PRIVATE-TOOL")
        before = self.store.db.total_changes
        signal, = self.candidates()
        self.assertEqual(self.store.db.total_changes, before)
        self.assertEqual(signal["basis"], "tool_signal")
        self.assertEqual(signal["status"], "FOR_REVIEW")
        self.assertNotIn("PRIVATE", canonical(signal))
        self.assertIn("待核实", signal["notice"])
        for apply in (False, True):
            report = dream_pass(self.store, self.workspace, apply=apply, approve=apply)
            self.assertEqual(report["recovery_candidates"], [signal])
            self.assertEqual(report["model_calls"], 0)
            self.assertEqual(report["turnaround_episodes"][0]["basis"], "tool_signal")
            self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM memos").fetchone()[0], 0)

    def test_three_distinct_titles_at_most_and_most_frequent_first(self):
        for tool in ("read", "edit", "build", "bash", "run_in_terminal", "test"):
            for task in ("one", "two"):
                self.pair(task, tool)
        self.pair("three", "test")
        result = self.candidates()
        self.assertEqual([item["task_count"] for item in result], [3, 2, 2])
        self.assertEqual(len({item["title"] for item in result}), 3)
        self.assertEqual(result, self.candidates())

    def test_review_holds_survive_dream_and_do_not_seed_comparisons(self):
        source = self.root / self.workspace / "settings.py"
        source.write_text("class Settings: pass", encoding="utf-8")
        for mid in ("one", "two"):
            spec = {"schema": "llr.memo.v1", "id": mid, "workspace": self.workspace,
                    "title": "Reload settings during an account switch", "tags": ["settings"],
                    "kind": "rule", "when": "Switching accounts", "rule": "Reload settings",
                    "trap": "Stale settings", "verification": {"method": "source_symbol_contract",
                        "summary": "Settings declaration", "anchors": [{"path": source.name,
                            "sha256": file_digest(source), "symbols": ["class Settings"]}]}}
            propose_memo(self.store, spec, 0, True)
        source.write_text("# Comment\nclass Settings: pass", encoding="utf-8")
        for state in ("REVIEW_REQUIRED", "BLOCKED"):
            with patch("local_learning_runtime.dream.assess", return_value={"status": state}):
                report = dream_pass(self.store, self.workspace, apply=True, approve=True)
            self.assertEqual(report["reanchored"], [])
            self.assertEqual(report["held_memo_count"], 2)
            self.assertEqual(report["broken_anchors"], [])
            self.assertEqual(report["unmapped_verified_count"], 0)
            self.assertEqual(report["compare_lessons"], [])
            self.assertEqual(get_memo(self.store, self.workspace, "one")["version"], 1)
        active = {"status": "FRESH", "review_due": False}
        held = {"status": "REVIEW_REQUIRED"}
        with patch("local_learning_runtime.dream.assess", side_effect=[active, held, active, held]):
            report = dream_pass(self.store, self.workspace, apply=True, approve=True)
        self.assertFalse(report["reanchored"])
        self.assertEqual(report["held_memo_count"], 2)
