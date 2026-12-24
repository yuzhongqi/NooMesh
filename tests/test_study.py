"""Integration tests with a private, synthetic workspace. No external model calls."""

import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from local_learning_runtime import study
from local_learning_runtime.core import RuntimeErrorBase, Store, canonical, file_digest, now
from local_learning_runtime.feedback import record_feedback
from local_learning_runtime.learning import authorize, forget_workspace
from local_learning_runtime.lifecycle import parsed
from local_learning_runtime.memos import propose_memo, revise_memo
from local_learning_runtime.teaching import explore, learning_home, migrate_legacy, save_explanation


class StudyTests(unittest.TestCase):
    ws = "demo/generic"
    other = "other/generic"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo = root / self.ws
        self.store = Store(root / "state")
        self.addCleanup(self.store.close)
        for workspace in (self.ws, self.other):
            folder = root / workspace
            folder.mkdir(parents=True)
            self.store.register(workspace, folder, "generic")
        authorize(self.store, [self.ws, self.other], True)
        self.seed("language")
        self.seed("theme")

    def seed(self, key):
        path = self.repo / (key + ".py")
        path.write_text("class Preferences: pass", encoding="utf-8")
        spec = {"id": key, "workspace": self.ws, "schema": "llr.memo.v2", "kind": "rule",
                "title": "Refresh the selected " + key + " when switching accounts",
                "when": "Switch accounts", "rule": "Reload data", "trap": "Showing stale values",
                "lesson": {"basis": "inferred", "why": "The process may outlive the session.",
                           "transfer": "Check the cache after a change of user."},
                "verification": {"method": "source_symbol_contract", "summary": "Preferences class",
                                 "anchors": [{"path": path.name, "sha256": file_digest(path),
                                              "symbols": ["class Preferences"]}]}}
        propose_memo(self.store, spec, 0, True)

    def report(self, key="language"):
        return {"headline": "Check cache ownership for " + key, "insights": [
            {"title": "Inspect the cache for " + key, "why": "A cache may outlive the active user.",
             "principle": "Keep the lifetime of the cache within that of its owner.",
             "try_next": "Switch between two users.", "question": "What can be shared?", "sources": [1]}]}

    def save(self, key="language"):
        brief = explore(self.store, self.ws, 7, key)
        payload = dict(self.report(key), revision=brief["revision"], workspace=self.ws, subject=key, days=7)
        return save_explanation(self.store, self.ws, payload, True)["explanation_ids"][0]

    def test_multiple_lessons_keep_only_cited_dependencies(self):
        first = self.save()
        second = self.save("theme")
        self.assertNotEqual(first, second)
        self.assertEqual(self.save(), first)
        self.seed("alerts")
        page = learning_home(self.store, self.ws, 7)
        self.assertEqual({i["explanation_id"] for i in page["insights"]}, {first, second})
        self.assertEqual(len(page["highlights"]), 3)
        revise_memo(self.store, self.ws, "theme", 1, {"why": "This is a different cause"}, True)
        self.assertEqual(study.detail(self.store, self.ws, first)["status"], "READY")
        self.assertEqual(study.detail(self.store, self.ws, second)["status"], "NEEDS_REVIEW")
        updated = learning_home(self.store, self.ws, 7)
        self.assertEqual([i["explanation_id"] for i in updated["insights"]], [first])
        self.assertEqual(len(updated["weekly_changes"]), 1)
        record_feedback(self.store, self.ws, "language", 1, "needs_correction", True)
        with self.assertRaises(RuntimeErrorBase):
            study.follow_up(self.store, self.ws, first, "why")
        self.assertEqual(study.history(self.store, self.other)["items"], [])
        with self.assertRaises(RuntimeErrorBase):
            study.detail(self.store, self.other, first)

    def test_dream_refresh_only_holds_explanations_using_the_changed_source(self):
        from local_learning_runtime.dream import dream_pass
        first = self.save()
        second = self.save("theme")
        path = self.repo / "theme.py"
        path.write_text("class Preferences: pass  # unrelated line", encoding="utf-8")
        dream_pass(self.store, self.ws, apply=True, approve=True)
        self.assertEqual(study.detail(self.store, self.ws, first)["status"], "READY")
        self.assertEqual(study.detail(self.store, self.ws, second)["status"], "NEEDS_REVIEW")
        self.assertEqual(study.detail(self.store, self.ws, second)["citations"][0]["version"], 1)

    def test_history_survives_out_of_window_sources_and_supports_symbol_search(self):
        first = self.save()
        old = (parsed(now()) - timedelta(days=10)).isoformat()
        with self.store.transaction():
            self.store.db.execute("UPDATE explanations SET created_at=? WHERE id=?", (old, first))
            self.store.db.execute("UPDATE memory_events SET occurred_at=? WHERE subject='language'", (old,))
        for i in range(102):
            study.save_from_memos(self.store, self.ws, self.report(str(i)), [{"id": "theme", "version": 1}], True)
        page = study.history(self.store, self.ws, limit=100)
        self.assertEqual(page["next_cursor"], 100)
        end = study.history(self.store, self.ws, cursor=100)
        self.assertEqual(len(end["items"]), 3)
        self.assertEqual(end["items"][-1]["id"], first)
        self.assertIsNone(end["next_cursor"])
        for query in ("Preferences", "language.py"):
            found = study.history(self.store, self.ws, query=query, subject="language", until=old)
            self.assertEqual([r["id"] for r in found["items"]], [first])
        self.assertFalse(study.history(self.store, self.ws, category="unrelated")["items"])
        self.assertEqual(study.detail(self.store, self.ws, first)["citations"][0]["version"], 1)
        (self.repo / "language.py").write_text("class Removed: pass", encoding="utf-8")
        self.assertEqual(study.detail(self.store, self.ws, first)["status"], "NEEDS_REVIEW")

    def test_answer_before_reveal_and_self_reports_do_not_grant_mastery(self):
        key = self.save()
        def record(event, value, request):
            return study.record(self.store, self.ws, key, event, value, request, True)
        self.assertNotIn("principle", study.follow_up(self.store, self.ws, key, "quiz"))
        self.assertIn("principle", study.follow_up(self.store, self.ws, key, "counterexample"))
        with self.assertRaises(RuntimeErrorBase):
            record("reveal", "show", "early")
        self.assertTrue(record("self_rating", "question", "q")["due"])
        self.assertEqual(learning_home(self.store, self.ws)["review_queue"][0]["id"], key)
        self.assertFalse(record("self_rating", "question", "q")["changed"])
        with self.assertRaises(RuntimeErrorBase):
            record("self_rating", "understood", "q")
        self.assertEqual(record("self_rating", "understood", "u")["practice"]["mastery"], "UNASSESSED")
        self.assertEqual(record("answer", "Device preferences", "try")["practice"]["attempt_id"], "try")
        with self.assertRaises(RuntimeErrorBase):
            record("result", "correct", "early-result")
        self.assertIn("reference", record("reveal", "show", "reveal"))
        self.assertEqual(record("result", "correct", "first")["practice"]["delayed_correct"], 0)
        later = (parsed(now()) + timedelta(hours=25)).isoformat()
        with patch("local_learning_runtime.study.now", return_value=later):
            record("answer", "A shared setting may belong to a device", "try2")
            record("reveal", "show", "reveal2")
            stats = record("result", "correct", "second")["practice"]
            self.assertEqual(stats["attempts"], 2)
            self.assertEqual(stats["delayed_attempts"], 1)
            self.assertEqual(stats["delayed_correct"], 1)
            self.assertEqual(stats["mastery"], "UNASSESSED")

    def test_q_and_a_private_and_separate_from_rule_feedback(self):
        key = self.save()
        with self.assertRaises(RuntimeErrorBase):
            study.record(self.store, self.ws, key, "response", "No question", "e", True)
        with self.assertRaises(RuntimeErrorBase):
            study.record(self.store, self.ws, key, "follow_up", "Email person@example.com", "q", True)
        with self.store.transaction():
            study.record(self.store, self.ws, key, "follow_up", "Can this be shared?", "q", True)
            study.record(self.store, self.ws, key, "response", "Some device preferences may be shared.", "a", True)
        row = study.detail(self.store, self.ws, key)
        self.assertEqual([e["event"] for e in row["events"]], ["follow_up", "response"])
        self.assertNotIn("Can this be shared?", str(study.history(self.store, self.ws)))
        study.record(self.store, self.ws, key, "feedback", "needs_correction", "f", True)
        self.assertEqual(study.detail(self.store, self.ws, key)["status"], "NEEDS_REVIEW")
        self.assertTrue(explore(self.store, self.ws, 1, "language")["sources"])
        forget_workspace(self.store, self.ws, True)
        for table in ("explanations", "study_events"):
            self.assertEqual(self.store.db.execute("SELECT count(*) FROM " + table).fetchone()[0], 0)

    def test_reviewed_memo_draft_pins_current_version_and_is_atomic(self):
        refs = [{"kind": "memo", "id": "language", "version": 1}]
        with self.assertRaises(RuntimeErrorBase):
            study.save_from_memos(self.store, self.ws, self.report(), refs, False)
        with self.assertRaises(RuntimeErrorBase):
            with self.store.transaction():
                study.save_from_memos(self.store, self.ws, self.report(), refs, True)
                raise RuntimeErrorBase("outer rollback")
        self.assertEqual(study.history(self.store, self.ws)["items"], [])
        revise_memo(self.store, self.ws, "language", 1, {"why": "New source"}, True)
        with self.assertRaises(RuntimeErrorBase):
            study.save_from_memos(self.store, self.ws, self.report(), refs, True)

    def test_legacy_migration_keeps_unresolved_sources_on_hold(self):
        brief = explore(self.store, self.ws, 7, "language")
        cached = {"subject": "language", "fingerprint": brief["revision"], "result": self.report()}
        cached["result"]["insights"][0]["sources"] = [0]
        with self.store.transaction():
            for days in (7, 1):
                if days == 1:
                    cached["fingerprint"] = "outdated"
                self.store.db.execute("INSERT INTO state VALUES (?,?)", (f"teaching_host:{days}:{self.ws}",
                                                                         canonical(cached)))
        with self.assertRaises(RuntimeErrorBase):
            migrate_legacy(self.store, self.ws, False)
        result = migrate_legacy(self.store, self.ws, True)
        self.assertEqual((result["imported"], result["needs_review"]), (1, 1))
        self.assertEqual({item["status"] for item in study.history(self.store, self.ws)["items"]},
                         {"READY", "NEEDS_REVIEW"})
        self.assertEqual(migrate_legacy(self.store, self.ws, True)["imported"], 0)
