import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from local_learning_runtime.bundle import export_bundle, import_bundle
from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.context import packet, session_index
from local_learning_runtime.core import RuntimeErrorBase, Store, file_digest
from local_learning_runtime.dream import dream_pass
from local_learning_runtime.knowledge import export_portal
from local_learning_runtime.learning import authorize, search
from local_learning_runtime.memos import get_memo, invalidate_memo, propose_memo, revise_memo
from local_learning_runtime.menubar import menubar_item_detail, menubar_list
from local_learning_runtime.reflection import learning_digest


class SharedLearningTests(unittest.TestCase):
    ws = "sample/android"
    key = "switch-settings"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.file = self.repo / "Settings.kt"
        self.file.write_text("class Settings", encoding="utf-8")
        self.store = Store(self.root / "runtime")
        self.addCleanup(self.store.close)
        self.store.register(self.ws, self.repo, "android")
        authorize(self.store, [self.ws], True)
        self.spec = {
            "schema": "llr.memo.v2", "workspace": self.ws, "id": self.key, "kind": "trap",
            "title": "切换账户后应重新读取缓存配置", "when": "Switching account settings",
            "rule": "Refresh settings after switching.", "trap": "Using the old snapshot.",
            "lesson": {"why": "<script>Old cache</script> outlives the account.",
                       "basis": "inferred", "transfer": "Compare the cache lifetime to the session."},
            "verification": {"method": "source_symbol_contract", "summary": "Settings declaration",
                             "anchors": [{"path": self.file.name, "sha256": file_digest(self.file),
                                          "symbols": ["class Settings"]}]},
        }

    def publish(self, **fields):
        return propose_memo(self.store, dict(self.spec, **fields), 0, True)

    def cli(self, *args):
        return dispatch(self.store, parser().parse_args(list(args)))

    def test_one_explanation_in_reader_portal_search_and_pinned_detail(self):
        self.publish()
        lesson = self.spec["lesson"]
        detail = menubar_item_detail(self.store, "memo", self.key, self.ws)
        self.assertIn("原因推断", detail["copy_markdown"])
        self.assertIn(lesson["why"], detail["copy_markdown"])
        self.assertIn(lesson["transfer"], menubar_list(self.store, "memo")["items"][0]["preview"])
        export_portal(self.store, self.ws, self.root / "site")
        html = (self.root / "site/index.html").read_text(encoding="utf-8")
        self.assertIn("&lt;script&gt;Old cache", html)
        self.assertNotIn("<script>Old cache", html)
        self.assertIn("原因推断", html)
        self.assertIn(lesson["transfer"], html)
        hit = search(self.store, self.repo, "settings snapshot", "test")["matches"][0]
        self.assertEqual(hit["lesson"], lesson)
        index = session_index(self.store, self.repo, "settings snapshot", "test")
        self.assertEqual(index["top_hits"][0]["basis"], "inferred")
        two = packet(self.store, self.repo, "settings", "test", 2)
        self.assertEqual(two["items"][0]["basis"], "inferred")
        node = two["items"][0]["id"]
        three = packet(self.store, self.repo, "settings", "test", 3, node, two["revision"])
        self.assertIn({"section": "lesson", "value": lesson}, [i["detail"] for i in three["items"]])
        self.cli("memo-revise", self.key, "--workspace", self.ws, "--expected-version", "1",
                 "--why", "The old account was still selected.", "--basis", "observed", "--approve")
        self.assertIn("old account", menubar_item_detail(self.store, "memo", self.key, self.ws)["copy_markdown"])
        self.assertEqual(search(self.store, self.repo, "settings", "new")["matches"][0]["lesson"]["basis"], "observed")
        old = packet(self.store, self.repo, "settings", "test", 3, node, two["revision"])
        self.assertTrue(old["items"] and all(i["memory"]["status"] == "BLOCKED" for i in old["items"]))

    def test_versioned_correction_guards_and_v1_upgrade(self):
        lesson = self.spec.pop("lesson")
        self.publish(schema="llr.memo.v1")
        args = (self.store, self.ws, self.key, 1, lesson)
        with self.assertRaisesRegex(RuntimeErrorBase, "approval"):
            revise_memo(*args, False)
        self.assertEqual(revise_memo(*args, True)["version"], 2)
        with self.assertRaisesRegex(RuntimeErrorBase, "version conflict"):
            revise_memo(*args, True)
        self.file.write_text("class Settings // changed", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeErrorBase, "anchor changed"):
            revise_memo(self.store, self.ws, self.key, 2, {"why": "Check this again"}, True)
        self.assertEqual(get_memo(self.store, self.ws, self.key)["version"], 2)

    def test_lesson_quality_and_privacy(self):
        for title in ("Fix Model Effort", self.key, "https://example.org/test", "a" * 64, "New\nline here"):
            with self.subTest(title=title), self.assertRaises(RuntimeErrorBase):
                self.publish(title=title)
        for change in ({"basis": "proved"}, {"why": " "}, {"transfer": "a" * 601},
                       {"why": "Send to example@example.org"}, {"debug": "trace"}):
            with self.subTest(change=change), self.assertRaises(RuntimeErrorBase):
                self.publish(lesson=dict(self.spec["lesson"], **change))
        with self.assertRaises(RuntimeErrorBase):
            self.publish(schema="llr.memo.v1")
        with self.assertRaises(RuntimeErrorBase):
            self.spec.pop("lesson")
            self.publish()

    def test_bundle_preserves_lesson(self):
        self.publish()
        path = self.root / "sample.noomesh"
        export_bundle(self.store, self.ws, path, approve=True)
        other = Store(self.root / "other")
        self.addCleanup(other.close)
        other.register(self.ws, self.repo, "android")
        import_bundle(other, path, approve=True)
        self.assertEqual(get_memo(other, self.ws, self.key)["spec"]["lesson"], self.spec["lesson"])
        self.assertEqual(learning_digest(other, self.ws)["items"], [])

    def test_digest_uses_local_publication_time_and_scope(self):
        self.publish()
        other = "other/android"
        repo = self.root / "other"
        repo.mkdir()
        (repo / self.file.name).write_bytes(self.file.read_bytes())
        self.store.register(other, repo, "android")
        self.publish(workspace=other, title="Other workspace settings have a different lifetime")
        result = self.cli("learning-digest", "--workspace", self.ws)
        self.assertEqual(result["counts"], {"new": 1, "revised": 0})
        self.assertEqual(result["items"][0]["title"], self.spec["title"])
        self.assertEqual(len(self.cli("menubar-list", "--kind", "memo", "--days", "1")["items"]), 2)
        revise_memo(self.store, self.ws, self.key, 1, {"transfer": "Review at every switch"}, True)
        revised = learning_digest(self.store, self.ws)
        self.assertEqual(revised["counts"], {"new": 0, "revised": 1})
        self.assertEqual(revised["items"][0]["takeaway"], "Review at every switch")
        self.file.write_text("class Settings // minor edit", encoding="utf-8")
        dream_pass(self.store, self.ws, True, True)
        search(self.store, self.repo, "settings", "recall")
        later = datetime.now(timezone.utc) + timedelta(days=2)
        with patch("local_learning_runtime.reflection.now", return_value=later.isoformat()):
            self.assertEqual(learning_digest(self.store, self.ws)["items"], [])
            weekly = learning_digest(self.store, self.ws, 7)
            self.assertEqual(weekly["counts"], revised["counts"])
            self.assertEqual(weekly["items"][0]["published_at"], revised["items"][0]["published_at"])
        invalidate_memo(self.store, self.ws, self.key, 3, "stale", "Replaced", True)
        self.assertEqual(learning_digest(self.store, self.ws)["items"], [])

    def test_dream_groups_distinct_lessons_without_promoting_them(self):
        self.publish(tags=["Cache", "cache"])
        self.assertEqual(dream_pass(self.store, self.ws)["compare_lessons"], [])
        self.publish(id="other", title="Check settings when the session changes", tags=["cache"])
        groups = dream_pass(self.store, self.ws)["compare_lessons"]
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["status"], "FOR_REVIEW")
        self.assertEqual(groups[0]["count"], 2)
        self.assertEqual(get_memo(self.store, self.ws, self.key)["version"], 1)
        export_portal(self.store, self.ws, self.root / "review")
        html = (self.root / "review/index.html").read_text(encoding="utf-8")
        self.assertIn('href="#memo-switch-settings"', html)
        self.assertIn("近 7 天新增和修订", html)
        self.assertIn("共同标签只供对照", html)
