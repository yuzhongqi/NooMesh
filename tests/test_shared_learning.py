import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from local_learning_runtime.bundle import export_bundle, import_bundle
from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.clients import _select_hook_guardrails
from local_learning_runtime.context import packet, session_index
from local_learning_runtime.core import RuntimeErrorBase, Store, file_digest
from local_learning_runtime.dream import dream_pass
from local_learning_runtime.knowledge import export_portal
from local_learning_runtime.learning import authorize, ingest, search
from local_learning_runtime.lifecycle import usage
from local_learning_runtime.mcp import respond
from local_learning_runtime.memos import get_memo, invalidate_memo, propose_memo, revise_memo
from local_learning_runtime.menubar import (_readable_home_title, menubar_item_detail,
                                           menubar_list, open_live_portal)
from local_learning_runtime.reflection import learning_digest
from local_learning_runtime.structural_gates import audit_diff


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

    def test_approved_observations_reach_the_reader_without_becoming_memos(self):
        event = {
            "schema": "llr.milestone.v1", "workspace": self.ws, "session": "review",
            "task": "switch", "milestone": "view", "title": "Settings view after switching accounts",
            "kind": "runtime_observation", "outcome": "PASS",
            "conditions": {"artifact_sha256": "a" * 64}, "operations": [{"action": "assert_view"}],
            "observation": {"visible": True, "raw": "never-include"}, "anchors": [],
            "checks": [{"pointer": "/visible", "expected": True}], "uncertainties": ["Only this view"],
        }
        ingest(self.store, dict(event, milestone="assistant"))
        ingest(self.store, dict(event, milestone="failed", outcome="FAIL"), trusted=True)
        self.assertFalse(learning_digest(self.store, self.ws)["items"])
        ingest(self.store, event, trusted=True)
        ingest(self.store, event, trusted=True)
        before = self.store.db.total_changes
        digest = learning_digest(self.store, self.ws)
        self.assertEqual(self.store.db.total_changes, before)
        self.assertEqual(digest["counts"], {"new": 0, "revised": 0})
        self.assertEqual(digest["observation_count"], 1)
        item, = digest["items"]
        self.assertEqual(item["kind"], "claim")
        self.assertIsNone(item["why"])
        self.assertIn(event["title"], item["title"])
        self.assertNotIn("never-include", str(item))
        self.assertNotIn("predicate_", str(item))
        row, = menubar_list(self.store, "memo", days=1)["items"]
        self.assertEqual(row["kind"], "claim")
        detail = menubar_item_detail(self.store, row["kind"], row["subject"], self.ws)
        self.assertIn("草稿", detail["reading"]["ask"])
        self.assertFalse(menubar_list(self.store, "memo")["items"])
        export_portal(self.store, self.ws, self.root / "observations")
        html = (self.root / "observations/index.html").read_text(encoding="utf-8")
        self.assertIn('href="#claim-' + row["subject"] + '"', html)
        self.assertIn('id="claim-' + row["subject"] + '"', html)
        self.assertNotIn('id="memos"', html)

    def test_developer_correction_reaches_same_session_exactly_once(self):
        self.publish()

        def read():
            return _select_hook_guardrails(self.store, "active-session", 1, self.ws, "settings",
                                           [self.file.name], "postToolUse", current_tool_seq=2)

        self.assertTrue(read())
        self.assertIsNone(read())
        revise_memo(self.store, self.ws, self.key, 1, {"rule": "Refresh when the user changes."}, True)
        self.assertEqual(read()["memos"][0]["rule"], "Refresh when the user changes.")
        self.assertIsNone(read())
        item, = learning_digest(self.store, self.ws)["items"]
        self.assertEqual(item["why"], self.spec["lesson"]["why"])
        self.assertEqual(item["verification"], self.spec["verification"]["summary"])

    def test_readable_titles_and_distinct_sources(self):
        self.assertTrue(_readable_home_title("Cache invalidation prevents stale state", "cache"))
        self.assertTrue(_readable_home_title("应用切换时应先读取当前用户偏好", "switch"))
        self.assertFalse(_readable_home_title("修复主题颜色问题", "theme"))
        self.publish(tags=["cache"])
        self.publish(id="copy", tags=["cache"], verification=dict(self.spec["verification"],
                     anchors=self.spec["verification"]["anchors"] * 2))
        group, = dream_pass(self.store, self.ws)["compare_lessons"]
        self.assertNotIn("candidate", group)

    def test_one_explanation_in_reader_portal_search_and_pinned_detail(self):
        self.publish()
        lesson = self.spec["lesson"]
        detail = menubar_item_detail(self.store, "memo", self.key, self.ws)
        self.assertIn("原因推断", detail["copy_markdown"])
        self.assertIn("memo-revise", detail["reading"]["ask"])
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

    def test_hook_and_read_only_digest_keep_uncertainty_and_workspace_scope(self):
        self.publish()
        hook = _select_hook_guardrails(self.store, "session", 1, self.ws, "settings",
                                       [self.file.name], "subagentStart", record_session_dedup=False)
        self.assertEqual(hook["memos"][0]["basis"], "inferred")
        self.assertEqual(hook["memos"][0]["when"], self.spec["when"])
        for i in range(10):
            self.publish(id=f"extra-{i}", lesson=dict(self.spec["lesson"], transfer="验" * 600))
        args = {"workspace": self.ws}
        msg = {"method": "tools/call", "params": {"name": "local_learning_digest", "arguments": args}}
        before = self.store.db.total_changes
        subjects = []
        for _ in range(12):
            raw = respond(self.store, msg)["content"][0]["text"]
            self.assertLessEqual(len(raw.encode()), 12000)
            page = json.loads(raw)
            subjects.extend(i["subject"] for i in page["items"])
            if page["next_cursor"] is None:
                break
            args["cursor"] = page["next_cursor"]
        self.assertEqual(len(set(subjects)), 11)
        self.assertEqual(len(subjects), 11)
        self.assertEqual(self.store.db.total_changes, before)
        args["workspace"] = None
        with self.assertRaises(RuntimeErrorBase):
            respond(self.store, msg)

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
        self.assertEqual(usage(other, self.ws, "memo", self.key, 1)["counts"]["memo_imported"], 1)

    def test_source_refresh_is_not_a_successful_application(self):
        self.publish()
        stats = usage(self.store, self.ws, "memo", self.key, 1)
        self.assertEqual(stats["counts"]["memo_published"], 1)
        self.assertIsNone(stats["success_rate"])
        # An older store can still contain receipts with the original event name.
        with self.store.transaction():
            self.store.db.execute("UPDATE memory_events SET event='verified_success' WHERE kind='memo'")
        self.assertEqual(usage(self.store, self.ws, "memo", self.key, 1)["counts"]["verified_success"], 0)
        self.assertEqual(len(learning_digest(self.store, self.ws)["items"]), 1)
        self.file.write_text("class Settings // unchanged declaration", encoding="utf-8")
        dream_pass(self.store, self.ws, True, True)
        stats = usage(self.store, self.ws, "memo", self.key, 2)
        self.assertEqual(stats["counts"]["anchor_refreshed"], 1)
        self.assertEqual(stats["counts"]["verified_success"], 0)
        self.assertIsNone(stats["success_rate"])

    def test_adapter_reports_failure_even_with_fresh_or_unavailable_memo(self):
        self.publish()
        path = "demo/src/main/java/Settings.kt"
        diff = (f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
                "@@ -1 +1,2 @@\n+import cache.StaticSettings\n class Settings\n")
        pack = {"schema": "llr.rulepack.v1", "workspace": self.ws, "id": "example",
                "layers": [{"name": "core", "path_any_contains": ["demo/src/main/"]}],
                "rules": [{"id": "avoid-cache", "layer": "core", "kind": "forbidden_pattern_in_layer",
                           "forbidden_regex": "import cache[.]StaticSettings", "memo_id": self.key}]}
        result = audit_diff(self.store, self.repo, diff_text=diff, rulepack_override=pack)
        self.assertEqual(result["changed_files"], 1)
        self.assertEqual(result["verdict"], "FAIL")
        link = result["violations"][0]["memo"]
        self.assertEqual(link["source_status"], "EXACT")
        self.assertEqual(link["title"], self.spec["title"])
        self.assertEqual(link["basis"], "inferred")
        self.file.write_text("class Other", encoding="utf-8")
        again = audit_diff(self.store, self.repo, diff_text=diff, rulepack_override=pack)
        self.assertEqual(again["verdict"], "FAIL")
        self.assertEqual(again["violations"][0]["memo"]["source_status"], "UNAVAILABLE")
        self.assertNotIn("title", again["violations"][0]["memo"])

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

    def test_live_portal_refreshes_when_a_lesson_leaves_the_week(self):
        self.publish()
        before = Path(open_live_portal(self.store, self.ws, False)["html"])
        self.assertIn("近 7 天新增和修订", before.read_text(encoding="utf-8"))
        later = datetime.now(timezone.utc) + timedelta(days=8)
        with patch("local_learning_runtime.reflection.now", return_value=later.isoformat()):
            after = Path(open_live_portal(self.store, self.ws, False)["html"])
        self.assertNotEqual(before, after)
        self.assertNotIn("近 7 天新增和修订", after.read_text(encoding="utf-8"))

    def test_dream_groups_distinct_lessons_without_promoting_them(self):
        self.publish(tags=["Cache", "cache"])
        self.assertEqual(dream_pass(self.store, self.ws)["compare_lessons"], [])
        self.publish(id="other", title="Check settings when the session changes", tags=["cache"])
        groups = dream_pass(self.store, self.ws)["compare_lessons"]
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["status"], "FOR_REVIEW")
        self.assertEqual(groups[0]["count"], 2)
        self.assertNotIn("candidate", groups[0])
        second = self.repo / "Preferences.kt"
        second.write_text("class Preferences", encoding="utf-8")
        self.publish(id="profile", title="Reload preferences after a profile change", tags=["cache"],
                     verification=dict(self.spec["verification"], anchors=[{
                         "path": second.name, "sha256": file_digest(second), "symbols": ["class Preferences"]}]))
        grouped = dream_pass(self.store, self.ws)["compare_lessons"][0]
        self.assertEqual(grouped["candidate"], self.spec["lesson"]["transfer"])
        self.assertEqual(grouped["status"], "FOR_REVIEW")
        self.assertEqual(get_memo(self.store, self.ws, self.key)["version"], 1)
        export_portal(self.store, self.ws, self.root / "review")
        html = (self.root / "review/index.html").read_text(encoding="utf-8")
        self.assertIn('href="#memo-switch-settings"', html)
        self.assertIn("近 7 天新增和修订", html)
        self.assertIn("共同标签只供对照", html)
