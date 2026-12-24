"""One reader request, one reviewed exchange, entirely in temporary local state."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from local_learning_runtime import host_dream, study, tutor
from local_learning_runtime.core import RuntimeErrorBase, Store, canonical, file_digest
from local_learning_runtime.feedback import record_feedback
from local_learning_runtime.learning import authorize, forget_workspace
from local_learning_runtime.memos import propose_memo


class TutorTests(unittest.TestCase):
    ws = "example/generic"
    other = "second/generic"
    question = "What changes when switching users?"
    answer = "A cached preference may survive a switch when it belongs to the device."

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.store = Store(base / "state")
        self.addCleanup(self.store.close)
        for ws in (self.ws, self.other):
            path = base / ws
            path.mkdir(parents=True)
            self.store.register(ws, path, "generic")
        authorize(self.store, [self.ws, self.other], True)
        source = base / self.ws / "hidden-file.py"
        source.write_text("class Preferences: pass", encoding="utf-8")
        spec = {"schema": "llr.memo.v2", "workspace": self.ws, "id": "private-memo", "kind": "rule",
                "title": "Inspect preferences across sessions", "when": "Changing accounts",
                "rule": "Reload preferences.", "trap": "Reusing cached values.",
                "lesson": {"basis": "inferred", "why": "A preference may outlive its session.",
                           "transfer": "Test two accounts in one session."},
                "verification": {"method": "source_symbol_contract", "summary": "PRIVATE SUMMARY",
                                 "anchors": [{"path": source.name, "sha256": file_digest(source),
                                              "symbols": ["class Preferences"]}]}}
        propose_memo(self.store, spec, 0, True)
        report = {"headline": "Cache ownership matters", "insights": [{
            "title": "Where does the cache live?", "why": "State may outlive the user.",
            "principle": "Match cache lifetime with its owner.", "try_next": "Compare two accounts.",
            "question": "When should a cache be cleared?", "sources": [1]}]}
        self.lesson = study.save_from_memos(self.store, self.ws, report,
                                            [{"id": "private-memo", "version": 1}], True)["explanation_ids"][0]

    def enabled(self):
        host_dream.configure(self.store, self.ws, "codex", "auto", True)
        return tutor.ask(self.store, self.ws, self.lesson, self.question, True)["request_id"]

    def test_private_question_and_explicit_confirmation(self):
        self.assertEqual(tutor.state(self.store, self.ws, self.lesson)["status"], "DISABLED")
        with self.assertRaises(RuntimeErrorBase):
            tutor.ask(self.store, self.ws, self.lesson, self.question, True)
        rid = self.enabled()
        self.assertEqual(self.enabled(), rid)
        self.assertTrue(tutor.has_pending(self.store, self.ws, "codex"))
        self.assertFalse(tutor.has_pending(self.store, self.ws, "copilot"))
        with self.assertRaises(RuntimeErrorBase):
            tutor.pending(self.store, self.ws, "copilot")
        changes = self.store.db.total_changes
        prompt = tutor.pending(self.store, self.ws, "codex")
        self.assertEqual(self.store.db.total_changes, changes)
        for field in (self.ws, self.lesson, "hidden-file.py", "PRIVATE SUMMARY", "private-memo"):
            self.assertNotIn(field, canonical(prompt))
        self.assertEqual(prompt["question"], self.question)
        self.assertEqual(prompt["request_id"], rid)
        receipt = tutor.reply(self.store, self.ws, "codex", rid, self.answer)
        self.assertEqual(receipt, {"status": "DRAFT", "request_id": rid})
        self.assertEqual(receipt, tutor.reply(self.store, self.ws, "codex", rid, self.answer))
        self.assertFalse(tutor.has_pending(self.store, self.ws, "codex"))
        self.assertEqual(tutor.state(self.store, self.ws, self.lesson)["reply"], self.answer)
        with self.assertRaises(RuntimeErrorBase):
            tutor.reply(self.store, self.ws, "codex", rid, "Another answer")
        with self.assertRaises(RuntimeErrorBase):
            tutor.finish(self.store, self.ws, self.lesson, True, False)
        self.assertEqual(study.detail(self.store, self.ws, self.lesson)["events"], [])
        tutor.finish(self.store, self.ws, self.lesson, True, True, request_id=rid)
        details = study.detail(self.store, self.ws, self.lesson)
        self.assertEqual([(e["event"], e["value"]) for e in details["events"]],
                         [("follow_up", self.question), ("response", self.answer)])
        self.assertEqual(tutor.state(self.store, self.ws, self.lesson)["status"], "EMPTY")
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM memos").fetchone()[0], 1)

    def test_invalid_data_wrong_scope_and_cancellation(self):
        rid = self.enabled()
        with self.assertRaises(RuntimeErrorBase):
            tutor.ask(self.store, self.ws, self.lesson, "New question?", False)
        for field in ("", "a@b.example", "file/task.txt", "x" * 900, "token=private"):
            with self.assertRaises(RuntimeErrorBase):
                tutor.reply(self.store, self.ws, "codex", rid, field)
        host_dream.configure(self.store, self.other, "codex", "auto", True)
        with self.assertRaises(RuntimeErrorBase):
            tutor.reply(self.store, self.other, "codex", rid, self.answer)
        with self.assertRaises(RuntimeErrorBase):
            tutor.finish(self.store, self.ws, self.lesson, True, True)
        tutor.finish(self.store, self.ws, self.lesson, False, True)
        new_id = self.enabled()
        self.assertNotEqual(rid, new_id)
        with self.assertRaises(RuntimeErrorBase):
            tutor.reply(self.store, self.ws, "codex", rid, self.answer)
        with self.assertRaises(RuntimeErrorBase):
            tutor.finish(self.store, self.ws, self.lesson, False, True, request_id=rid)
        self.assertEqual(study.detail(self.store, self.ws, self.lesson)["events"], [])

    def test_new_policy_held_lesson_and_forget_block_late_answers(self):
        rid = self.enabled()
        host_dream.configure(self.store, self.ws, None, None, True)
        self.assertEqual(tutor.pending(self.store, self.ws, "codex")["status"], "DISABLED")
        self.enabled()
        with self.assertRaises(RuntimeErrorBase):
            tutor.reply(self.store, self.ws, "codex", rid, self.answer)
        rid = tutor.pending(self.store, self.ws, "codex")["request_id"]
        record_feedback(self.store, self.ws, "private-memo", 1, "needs_correction", True)
        self.assertFalse(tutor.has_pending(self.store, self.ws, "codex"))
        with self.assertRaises(RuntimeErrorBase):
            tutor.reply(self.store, self.ws, "codex", rid, self.answer)
        forget_workspace(self.store, self.ws, True)
        self.assertFalse(self.store.db.execute("SELECT * FROM state WHERE key LIKE 'tutor:%'").fetchall())

    def test_failure_on_second_write_rolls_back_both(self):
        rid = self.enabled()
        tutor.reply(self.store, self.ws, "codex", rid, self.answer)
        real = study.record

        def partial(*args):
            if args[3] == "response":
                raise RuntimeErrorBase("test interruption")
            return real(*args)

        with patch.object(study, "record", side_effect=partial), self.assertRaises(RuntimeErrorBase):
            tutor.finish(self.store, self.ws, self.lesson, True, True)
        self.assertEqual(study.detail(self.store, self.ws, self.lesson)["events"], [])
        self.assertEqual(tutor.state(self.store, self.ws, self.lesson)["status"], "DRAFT")
