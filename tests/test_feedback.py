import json
import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.bundle import export_bundle, inspect_bundle
from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.clients import _select_hook_guardrails
from local_learning_runtime.core import RuntimeErrorBase, Store, file_digest
from local_learning_runtime.dream import dream_pass
from local_learning_runtime.feedback import rating_for, record_feedback
from local_learning_runtime.learning import authorize, begin_task, record_tool_trace, search
from local_learning_runtime.lifecycle import assess
from local_learning_runtime.mcp import respond
from local_learning_runtime.memos import get_memo, propose_memo, revise_memo
from local_learning_runtime.menubar import menubar_item_detail, open_live_portal
from local_learning_runtime.reflection import learning_digest


class FeedbackTests(unittest.TestCase):
    ws = "demo/generic"
    key = "session-settings"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / "state")
        self.addCleanup(self.store.close)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.source = self.repo / "settings.py"
        self.source.write_text("def refresh(): pass", encoding="utf-8")
        self.store.register(self.ws, self.repo, "generic")
        authorize(self.store, [self.ws], True)
        spec = {"schema": "llr.memo.v2", "workspace": self.ws, "id": self.key,
                "title": "Reload settings at each account switch", "kind": "rule",
                "when": "Account switch", "rule": "Reload settings", "trap": "Old settings persist",
                "lesson": {"basis": "inferred", "why": "Account data may differ", "transfer": "Try two users"},
                "verification": {"method": "source_symbol_contract", "summary": "Found refresh",
                                 "anchors": [{"path": self.source.name, "sha256": file_digest(self.source),
                                              "symbols": ["def refresh"]}]}}
        propose_memo(self.store, spec, 0, True)

    def rate(self, value):
        args = parser().parse_args(["memo-feedback", self.key, "--workspace", self.ws,
                                    "--expected-version", "1", "--rating", value, "--approve"])
        return dispatch(self.store, args)

    def detail(self):
        return menubar_item_detail(self.store, "memo", self.key, self.ws)

    def test_active_version_is_held_until_corrected(self):
        def hook():
            return _select_hook_guardrails(self.store, "abc", 1, self.ws, "settings", [self.source.name], "postToolUse")

        self.assertEqual(self.detail()["reading"]["feedback"], "none")
        self.assertTrue(hook())
        receipt = self.rate("needs_correction")
        self.assertEqual(receipt["status"], "RECORDED")
        self.assertIsNone(hook())
        self.assertEqual(self.detail()["reading"]["feedback"], "needs_correction")
        result = search(self.store, self.repo, "settings", "abc")["matches"][0]
        self.assertEqual(result["reuse"], "BLOCKED")
        self.assertEqual(assess(self.store, self.ws, "memo", self.key)["status"], "REVIEW_REQUIRED")
        bundle = self.root / "out.noomesh"
        export_bundle(self.store, self.ws, bundle, approve=True)
        self.assertEqual(inspect_bundle(bundle)["titles"]["memos"], [])
        self.source.write_text("# moved\ndef refresh(): pass", encoding="utf-8")
        self.assertFalse(dream_pass(self.store, self.ws, True, True)["reanchored"])
        self.source.write_text("def refresh(): pass", encoding="utf-8")
        revise_memo(self.store, self.ws, self.key, 1, {"rule": "Refresh only on account change"}, True)
        self.assertEqual(self.detail()["reading"]["feedback"], "none")
        self.assertTrue(hook())
        with self.assertRaisesRegex(RuntimeErrorBase, "version conflict"):
            self.rate("helpful")

    def test_only_live_same_source_lessons_are_shown_and_history_is_explained(self):
        spec = get_memo(self.store, self.ws, self.key)["spec"]
        title = "Compare preferences across two sessions"
        propose_memo(self.store, dict(spec, id="second", title=title), 0, True)
        self.assertIn(title, self.detail()["copy_markdown"])
        record_feedback(self.store, self.ws, "second", 1, "needs_correction", True)
        self.assertNotIn(title, self.detail()["copy_markdown"])
        revise_memo(self.store, self.ws, self.key, 1, {"why": "Look at the active account"}, True)
        self.assertIn("修订了原因", self.detail()["copy_markdown"])

    def test_votes_are_private_idempotent_and_never_execution_results(self):
        with self.assertRaisesRegex(RuntimeErrorBase, "approval"):
            record_feedback(self.store, self.ws, self.key, 1, "helpful", False)
        with self.assertRaises(RuntimeErrorBase):
            record_feedback(self.store, self.ws, self.key, 1, "publish", True)
        before = assess(self.store, self.ws, "memo", self.key)["last_verified_at"]
        self.assertTrue(self.rate("helpful")["changed"])
        self.assertFalse(self.rate("helpful")["changed"])
        self.rate("not_applicable")
        self.assertEqual(rating_for(self.store, "other", self.key, 1), "none")
        self.assertEqual(rating_for(self.store, self.ws, self.key, 1), "not_applicable")
        health = assess(self.store, self.ws, "memo", self.key)
        self.assertEqual(health["status"], "FRESH")
        self.assertEqual(health["last_verified_at"], before)
        self.assertIsNone(health["usage"]["success_rate"])
        digest = learning_digest(self.store, self.ws)
        self.assertEqual(digest["review"]["feedback"], {"helpful": 0, "needs_correction": 0, "not_applicable": 1})
        self.assertFalse(any(digest["review"]["solution_runs"].values()))
        self.assertEqual(digest["counts"], {"new": 1, "revised": 0})

    def test_review_projection_is_read_only_and_invalidates_live_portal(self):
        initial = open_live_portal(self.store, self.ws, False)["html"]
        self.rate("helpful")
        for key in ("first", "second"):
            task_id = begin_task(self.store, self.ws, "demo", key, "private task title")
            for n, state in enumerate(("failure", "success")):
                record_tool_trace(self.store, self.ws, task_id, "test", state, n, "private log")
        changes = self.store.db.total_changes
        content = respond(self.store, {"method": "tools/call", "params": {
            "name": "local_learning_digest", "arguments": {"workspace": self.ws}}})["content"][0]["text"]
        self.assertEqual(self.store.db.total_changes, changes)
        self.assertNotIn("private log", content)
        self.assertEqual(json.loads(content)["review"]["recovery_candidates"][0]["task_count"], 2)
        current = open_live_portal(self.store, self.ws, False)["html"]
        self.assertNotEqual(initial, current)
        html = Path(current).read_text(encoding="utf-8")
        self.assertIn("有帮助 1", html)
        self.assertIn("值得复盘的重复现象", html)
        self.assertNotIn("private log", html)
