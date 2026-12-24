"""A closed turn may suggest a lesson but cannot attest success or publish a rule."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from local_learning_runtime import episodes, growth, host_dream
from local_learning_runtime.chat_lessons import stage_lesson
from local_learning_runtime.core import RuntimeErrorBase, Store, canonical, file_digest
from local_learning_runtime.history import record_task
from local_learning_runtime.learning import HISTORY, authorize, begin_task, ingest, record_tool_trace


class ChatLessonTests(unittest.TestCase):
    ws = "project/generic"
    other = "other/generic"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = Store(root / "state")
        self.addCleanup(self.store.close)
        for workspace in (self.ws, self.other):
            repo = root / workspace
            repo.mkdir(parents=True)
            self.store.register(workspace, repo, "generic")
        self.source = root / self.ws / "core.py"
        self.source.write_text("class Core: pass", encoding="utf-8")
        authorize(self.store, [self.ws, self.other], True)
        self.run_id = begin_task(self.store, self.ws, "chat", "first", "Private task title")
        self.summary = {"signal": "review", "title": "Keep feature options outside shared code",
                        "when": "Introducing a feature", "decision": "Depend on a common interface",
                        "why": "Options can evolve independently.", "trap": "Coupling unrelated choices",
                        "transfer": "Add another option.", "path": "core.py", "symbols": ["class Core"]}

    def trace(self, tool, result, run=None):
        stamp = self.store.db.execute("SELECT count(*) FROM tool_traces").fetchone()[0]
        record_tool_trace(self.store, self.ws, run or self.run_id, tool, result, stamp, "Private diagnostic")

    def stage(self, summary=None):
        return stage_lesson(self.store, self.ws, self.run_id, summary)

    def test_same_run_same_named_check_only_and_no_raw_output(self):
        newer = begin_task(self.store, self.ws, "chat", "second", "Another private title")
        self.trace("bash", "failure")
        self.trace("bash", "success")
        self.trace("test", "failure")
        self.trace("build", "success")
        self.trace("test", "success", newer)
        self.assertEqual(self.stage()["status"], "INSUFFICIENT")
        self.assertEqual(stage_lesson(self.store, self.ws, newer)["status"], "INSUFFICIENT")
        self.trace("test", "success")
        self.trace("test", "failure")
        self.assertEqual(self.stage()["status"], "INSUFFICIENT")
        self.trace("test", "success")
        with patch.object(growth, "queue_turn") as enqueue:
            receipt = self.stage()
            self.assertEqual(self.stage()["status"], "NOOP")
            enqueue.assert_not_called()
        self.assertEqual((receipt["status"], receipt["dream"]), ("CAPTURED", "DISABLED"))
        row, = episodes.episode_list(self.store, self.ws)["items"]
        self.assertEqual((row["task"], row["status"], row["verification"]), ("first", "PENDING", "UNVERIFIED"))
        self.assertNotIn("Private", canonical([receipt, row]))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM task_runs").fetchone()[0], 2)
        for table in ("memos", "claims", "milestones", "memory_events"):
            self.assertFalse(self.store.db.execute("SELECT 1 FROM " + table).fetchone())

    def test_summary_validated_and_can_enrich_only_the_original_question(self):
        self.trace("run_tests", "failure")
        self.trace("run_tests", "success")
        first = self.stage()
        host_dream.configure(self.store, self.ws, "codex", "auto", True)
        with patch.object(growth, "queue_turn", wraps=growth.queue_turn) as enqueue:
            result = self.stage(self.summary)
            self.assertEqual((result["id"], result["version"], result["dream"]), (first["id"], 2, "QUEUED"))
            for duplicate in (None, self.summary, dict(self.summary, why="Another explanation")):
                self.assertEqual(self.stage(duplicate)["status"], "NOOP")
            enqueue.assert_called_once_with(self.store, self.ws)
        self.assertNotIn("task", self.summary)
        self.assertNotIn(self.summary["title"], canonical(result))
        self.assertEqual(host_dream.status(self.store, self.ws)["status"], "QUEUED")
        self.assertEqual(host_dream.status(self.store, self.other)["status"], "DISABLED")
        row = episodes.get_episode(self.store, self.ws, result["id"])
        self.assertEqual((row["title"], row["status"]), (self.summary["title"], "PENDING"))

    def test_reader_edits_and_ignored_questions_are_preserved(self):
        self.trace("build", "failure")
        self.trace("build", "success")
        key = self.stage()["id"]
        episodes.review_episode(self.store, self.ws, key, 1, "edit", True, {"title": "Review both build targets"})
        self.assertEqual(self.stage(self.summary)["status"], "NOOP")
        self.assertEqual(episodes.get_episode(self.store, self.ws, key)["title"], "Review both build targets")
        episodes.review_episode(self.store, self.ws, key, 2, "ignore", True)
        self.assertEqual(self.stage(self.summary)["status"], "NOOP")
        self.assertEqual(episodes.get_episode(self.store, self.ws, key)["status"], "IGNORED")

    def test_closed_candidate_and_revoked_scope_cannot_queue(self):
        first = self.stage(self.summary)
        episodes.review_episode(self.store, self.ws, first["id"], 1, "publish", True)
        host_dream.configure(self.store, self.ws, "codex", "auto", True)
        with patch.object(growth, "queue_turn") as enqueue:
            self.assertEqual(self.stage(self.summary)["status"], "NOOP")
            (self.store.home / "automation.json").write_text("{}")
            with self.assertRaises(RuntimeErrorBase):
                self.stage()
            enqueue.assert_not_called()
        self.assertEqual(episodes.get_episode(self.store, self.ws, first["id"])["status"], "PUBLISHED")

    def test_invalid_inputs_and_unverified_history_cannot_stage(self):
        for summary in (dict(self.summary, task="wrong"), dict(self.summary, why="user@example.org"),
                        dict(self.summary, outcome="PASS"), dict(self.summary, path="../outside"), {}):
            with self.assertRaises(RuntimeErrorBase):
                self.stage(summary)
        with self.assertRaises(RuntimeErrorBase):
            stage_lesson(self.store, self.other, self.run_id, self.summary)
        with self.assertRaises(RuntimeErrorBase):
            stage_lesson(self.store, self.ws, "missing", self.summary)
        note = record_task(self.store, self.ws, "note", "An explicit note", True)
        self.assertEqual(stage_lesson(self.store, self.ws, note["task_run"], self.summary)["status"], "INSUFFICIENT")
        with self.store.transaction():
            self.store.db.execute("UPDATE task_runs SET state=? WHERE id=?", (HISTORY, self.run_id))
        self.assertEqual(self.stage(self.summary)["status"], "INSUFFICIENT")
        self.assertFalse(episodes.episode_list(self.store, self.ws)["items"])

    def test_claim_must_belong_to_the_exact_run_even_for_reused_task_names(self):
        event = {"schema": "llr.milestone.v1", "workspace": self.ws, "session": "another", "task": "first",
                 "milestone": "first", "title": "Observe shared state", "kind": "runtime_observation",
                 "outcome": "PASS", "conditions": {"artifact_sha256": file_digest(self.source)}, "operations": [],
                 "observation": {"visible": True}, "checks": [{"pointer": "/visible", "expected": True}],
                 "anchors": [], "uncertainties": []}
        result = ingest(self.store, event, trusted=True)
        summary = dict(self.summary, claim_id="learned-" + result["event_id"])
        with self.assertRaisesRegex(RuntimeErrorBase, "another task run"):
            self.stage(summary)
        self.assertEqual(stage_lesson(self.store, self.ws, result["tasks"][0]["id"], summary)["status"], "CAPTURED")
