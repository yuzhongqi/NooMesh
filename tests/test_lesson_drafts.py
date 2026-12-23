"""Drafts keep the boundary between a checked observation and a reusable rule."""

import json
import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.core import RuntimeErrorBase, Store, canonical, file_digest
from local_learning_runtime.mcp import respond
from local_learning_runtime.menubar import menubar_item_detail
from local_learning_runtime.drafts import draft_from_claim, draft_from_review
from local_learning_runtime.learning import authorize, ingest
from local_learning_runtime.memos import validate_memo, verify_memo_spec


class LessonDraftTests(unittest.TestCase):
    ws = "example/generic"
    other = "other/generic"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.source = self.repo / "settings.py"
        self.source.write_text("class Settings: pass", encoding="utf-8")
        self.store = Store(self.root / "state")
        self.addCleanup(self.store.close)
        self.store.register(self.ws, self.repo, "generic")
        other = self.root / "other"
        other.mkdir()
        self.store.register(self.other, other, "generic")
        authorize(self.store, [self.ws, self.other], True)
        self.review = {
            "id": "refresh-settings", "workspace": self.ws, "review_id": "PR-42",
            "title": "Refresh preferences on account changes", "when": "Switching accounts",
            "decision": "Load preferences for the newly selected user.",
            "trap": "Holding a stale copy of the old settings.",
            "why": "Settings may outlive the original user session.",
            "transfer": "Compare the lifetime of each cache with the active session.",
            "path": self.source.name, "symbols": ["class Settings"], "tags": ["cache"],
        }
        self.event = {
            "schema": "llr.milestone.v1", "workspace": self.ws, "session": "local", "task": "settings",
            "milestone": "check", "title": "Settings after account changes", "outcome": "PASS",
            "kind": "runtime_observation", "conditions": {"artifact_sha256": "a" * 64},
            "operations": [{"action": "read"}], "observation": {"field": "HIDDEN-VALUE", "raw": "RAW-OUTPUT"},
            "checks": [{"pointer": "/field", "expected": "HIDDEN-VALUE"}], "uncertainties": [],
            "anchors": [{"path": self.source.name, "sha256": file_digest(self.source), "symbols": ["class Settings"]}],
        }

    def claim(self, **overrides):
        result = ingest(self.store, dict(self.event, **overrides), trusted=True)
        return "learned-" + result["event_id"]

    def test_cli_review_to_approved_lesson_and_mcp_preview(self):
        review_path = self.repo / "review.json"
        review_path.write_text(canonical(self.review), encoding="utf-8")
        target = self.root / "private-lesson.json"
        args = ["lesson-draft", "--workspace", self.ws, "--review", review_path.name, "--output", str(target)]
        preview = dispatch(self.store, parser().parse_args(args))
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), preview["memo"])
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM memos").fetchone()[0], 0)
        with self.assertRaises(FileExistsError):
            dispatch(self.store, parser().parse_args(args))
        with self.assertRaises(RuntimeErrorBase):
            dispatch(self.store, parser().parse_args(args[:4] + ["../repo/review.json"]))
        publish = ["memo-propose", str(target), "--expected-version", "0"]
        with self.assertRaises(RuntimeErrorBase):
            dispatch(self.store, parser().parse_args(publish))
        dispatch(self.store, parser().parse_args(publish + ["--approve"]))
        detail = menubar_item_detail(self.store, "memo", self.review["id"], self.ws)
        self.assertIn(self.review["why"], detail["copy_markdown"])
        result = respond(self.store, {"method": "tools/call", "params": {"name": "local_learning_draft",
                          "arguments": {"workspace": self.ws, "claim": self.claim()}}})
        draft = json.loads(result["content"][0]["text"])
        self.assertEqual(draft["status"], "DRAFT")
        self.assertIn("lesson.why", draft["missing"])
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM memos").fetchone()[0], 1)

    def test_review_is_ready_for_review_but_never_writes_even_a_key(self):
        before = self.store.db.total_changes
        self.assertFalse((self.store.home / "privacy.key").exists())
        draft = draft_from_review(self.store, self.ws, self.review)
        self.assertEqual(draft["status"], "DRAFT")
        self.assertEqual(draft["missing"], [])
        self.assertEqual(draft["model_calls"], 0)
        memo = draft["memo"]
        self.assertEqual(memo["rule"], self.review["decision"])
        self.assertEqual(memo["lesson"]["basis"], "inferred")
        self.assertEqual(memo["verification"]["anchors"], self.event["anchors"])
        self.assertIn("PR-42", memo["verification"]["summary"])
        self.assertEqual(verify_memo_spec(self.store, memo, require_exact=True)["verdict"], "PASS")
        self.assertNotIn(str(self.root), canonical(draft))
        self.assertEqual(self.store.db.total_changes, before)
        self.assertFalse((self.store.home / "privacy.key").exists())

    def test_review_rejects_unscoped_private_trivial_and_drifted_input(self):
        for edit in ({"path": "../repo/settings.py"}, {"path": str(self.source)}, {"path": "..\\settings.py"},
                     {"workspace": self.other}, {"review_id": "https://example.org/pr/42"},
                     {"symbols": ["MissingSymbol"]}, {"symbols": []}, {"title": "Fix Settings"},
                     {"why": "contact test@example.org"}, {"decision": "todo"}, {"trap": ""},
                     {"tags": ["/Users/private/settings"]}, {"raw": "transcript"}, {"basis": "proved"}):
            with self.subTest(edit=edit), self.assertRaises(RuntimeErrorBase):
                draft_from_review(self.store, self.ws, dict(self.review, **edit))

    def test_review_refuses_symlink_to_unrelated_workspace(self):
        external = self.root / "other/settings.py"
        external.write_text("class Settings: pass", encoding="utf-8")
        try:
            (self.repo / "link.py").symlink_to(external)
        except OSError:
            self.skipTest("Cannot create a symlink on this platform")
        with self.assertRaisesRegex(RuntimeErrorBase, "escapes workspace"):
            draft_from_review(self.store, self.ws, dict(self.review, path="link.py"))

    def test_checked_observation_produces_only_a_fact_and_explicit_gaps(self):
        claim = self.claim()
        before = self.store.db.total_changes
        draft = draft_from_claim(self.store, self.ws, claim)
        self.assertEqual(self.store.db.total_changes, before)
        self.assertEqual(draft["status"], "DRAFT")
        self.assertEqual(draft["source"]["id"], claim)
        self.assertIn(self.event["title"], draft["memo"]["title"])
        self.assertEqual(draft["memo"]["verification"]["anchors"], self.event["anchors"])
        for field in ("rule", "when", "trap", "lesson.why", "lesson.basis", "lesson.transfer"):
            self.assertIn(field, draft["missing"])
        for text in ("HIDDEN-VALUE", "RAW-OUTPUT", "predicate_", str(self.root)):
            self.assertNotIn(text, canonical(draft))
        with self.assertRaises(RuntimeErrorBase):
            validate_memo(self.store, draft["memo"])
        # Another milestone can legitimately refer to the same minimized evidence.
        second = self.claim(milestone="later", anchors=[])
        self.assertIn("verification.anchors", draft_from_claim(self.store, self.ws, second)["missing"])

    def test_wrong_scope_changed_sources_and_corrupt_proofs_are_rejected(self):
        claim = self.claim()
        with self.assertRaises(RuntimeErrorBase):
            draft_from_claim(self.store, self.other, claim)
        self.source.write_text("class Settings: pass  # changed", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeErrorBase, "anchor changed"):
            draft_from_claim(self.store, self.ws, claim)
        self.source.write_text("class Settings: pass", encoding="utf-8")
        evidence_hash = self.store.db.execute("SELECT sha256 FROM evidence").fetchone()[0]
        (self.store.blobs / evidence_hash).write_bytes(b"{}")
        with self.assertRaisesRegex(RuntimeErrorBase, "fingerprint mismatch"):
            draft_from_claim(self.store, self.ws, claim)

    def test_producer_attestation_required_without_regenerating_a_missing_key(self):
        claim = self.claim()
        key = self.store.home / "privacy.key"
        key.unlink()
        with self.assertRaises(RuntimeErrorBase):
            draft_from_claim(self.store, self.ws, claim)
        self.assertFalse(key.exists())

    def test_untrusted_or_altered_milestone_cannot_supply_a_lesson(self):
        untrusted = ingest(self.store, dict(self.event, milestone="untrusted"))
        with self.assertRaises(RuntimeErrorBase):
            draft_from_claim(self.store, self.ws, "learned-" + untrusted["event_id"])
        claim = self.claim()
        with self.store.transaction():
            self.store.db.execute("UPDATE milestones SET body='{}' WHERE claim_id=?", (claim,))
        with self.assertRaisesRegex(RuntimeErrorBase, "altered"):
            draft_from_claim(self.store, self.ws, claim)
