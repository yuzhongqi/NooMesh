"""Live source status for both primary anchors and supporting precedents."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from local_learning_runtime.context import packet
from local_learning_runtime.core import Store, file_digest
from local_learning_runtime.dream import dream_pass
from local_learning_runtime.learning import authorize
from local_learning_runtime.lifecycle import usage
from local_learning_runtime.memos import get_memo, propose_memo, verify_memo_spec


class LessonFreshnessTests(unittest.TestCase):
    ws = "demo/generic"
    subject = "refresh-settings"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        self.source = self.repo / "settings.py"
        self.reference = self.repo / "preferences.py"
        self.source.write_text("class Settings: pass", encoding="utf-8")
        self.reference.write_text("class Preferences: pass", encoding="utf-8")
        self.store = Store(Path(tmp.name) / "state")
        self.addCleanup(self.store.close)
        self.store.register(self.ws, self.repo, "generic")
        authorize(self.store, [self.ws], True)
        self.spec = {
            "schema": "llr.memo.v2", "workspace": self.ws, "id": self.subject, "kind": "rule",
            "title": "Refresh settings when the active account changes", "when": "Switching accounts",
            "rule": "Refresh settings", "trap": "Keeping a previous user's settings",
            "lesson": {"basis": "inferred", "why": "Settings may outlive the account.",
                       "transfer": "Check the account switch path."},
            "verification": {"method": "source_symbol_contract", "summary": "Settings declaration",
                             "anchors": [{"path": self.source.name, "sha256": file_digest(self.source),
                                          "symbols": ["class Settings"]}]},
            "precedents": [{"path": self.reference.name, "role": "Comparable preferences lifecycle",
                            "sha256": file_digest(self.reference), "symbols": ["class Preferences"]}],
        }
        propose_memo(self.store, self.spec, 0, True)
        summary = packet(self.store, self.repo, "settings", "read", 2)
        self.node = summary["items"][0]["id"]
        self.revision = summary["revision"]

    def detail(self, cursor=0):
        result = packet(self.store, self.repo, "settings", "read", 3, self.node, self.revision,
                        cursor=cursor, budget=2600)
        self.assertTrue(result["items"])
        return result

    def test_precedent_refresh_retains_lesson_and_blocks_old_revision(self):
        self.reference.write_text("# Comment\nclass Preferences: pass", encoding="utf-8")
        dry = dream_pass(self.store, self.ws)
        self.assertEqual(dry["reanchorable"][0]["drifted_files"], [self.reference.name])
        self.assertEqual(get_memo(self.store, self.ws, self.subject)["version"], 1)
        report = dream_pass(self.store, self.ws, apply=True, approve=True)
        self.assertEqual(report["broken_anchors"], [])
        current = get_memo(self.store, self.ws, self.subject)
        self.assertEqual(current["version"], 2)
        updated = dict(self.spec["precedents"][0], sha256=file_digest(self.reference))
        self.assertEqual(current["spec"], dict(self.spec, precedents=[updated]))
        counts = usage(self.store, self.ws, "memo", self.subject, 2)["counts"]
        self.assertEqual(counts["anchor_refreshed"], 1)
        self.assertEqual(counts["verified_success"], 0)
        for item in self.detail()["items"]:
            self.assertEqual(item["memory"]["status"], "BLOCKED")
            self.assertIn("Pinned version", item["memory"]["reasons"][0])

    def test_l3_rechecks_anchors_across_pages_even_without_a_version_change(self):
        first = self.detail()
        self.assertIsNotNone(first["next_cursor"])
        self.assertTrue(all(i["memory"]["status"] == "FRESH" for i in first["items"]))
        self.reference.write_text("# Comment\nclass Preferences: pass", encoding="utf-8")
        second = self.detail(first["next_cursor"])
        self.assertTrue(all(i["reuse"] == "SOFT_DRIFT" for i in second["items"]))
        self.source.write_text("class Renamed: pass", encoding="utf-8")
        blocked = self.detail(first["next_cursor"])
        for item in blocked["items"]:
            self.assertEqual(item["reuse"], "BLOCKED")
            self.assertEqual(item["memory"]["status"], "BLOCKED")
            self.assertIn(self.source.name, item["memory"]["reasons"][0])

    def test_source_changed_during_refresh_does_not_abort_other_memos(self):
        propose_memo(self.store, dict(self.spec, id="second", precedents=[]), 0, True)
        self.source.write_text("# Comment\nclass Settings: pass", encoding="utf-8")

        def recheck(store, spec, require_exact=False):
            if require_exact and spec["id"] == self.subject:
                self.reference.write_text("class Renamed: pass", encoding="utf-8")
            return verify_memo_spec(store, spec, require_exact=require_exact)

        with patch("local_learning_runtime.dream.verify_memo_spec", side_effect=recheck):
            report = dream_pass(self.store, self.ws, apply=True, approve=True)
        self.assertEqual([item["id"] for item in report["broken_anchors"]], [self.subject])
        self.assertEqual([item["id"] for item in report["reanchored"]], ["second"])
        self.assertEqual(get_memo(self.store, self.ws, self.subject)["version"], 1)
