"""End-to-end checks using isolated workspaces and a synthetic local model response."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.core import RuntimeErrorBase, Store, file_digest
from local_learning_runtime.dream import dream_pass, run_idle_dreams
from local_learning_runtime.feedback import record_feedback
from local_learning_runtime.learning import authorize, forget_workspace, ingest
from local_learning_runtime.mcp import respond
from local_learning_runtime.memos import propose_memo, revise_memo
from local_learning_runtime.menubar import menubar_snapshot
from local_learning_runtime.reflection import learning_digest
from local_learning_runtime.semantic import configure, local_config
from local_learning_runtime.teaching import (explore, generate, idle_teaching, learning_home,
                                              open_learning, today_summary)
from local_learning_runtime.topics import category


class TeachingTests(unittest.TestCase):
    ws = "demo/generic"
    other = "separate/generic"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = Store(root / "state")
        self.addCleanup(self.store.close)
        for workspace in (self.ws, self.other):
            folder = root / workspace
            folder.mkdir(parents=True)
            self.store.register(workspace, folder, "generic")
        self.file = root / self.ws / "settings.py"
        self.file.write_text("class Settings: pass", encoding="utf-8")
        authorize(self.store, [self.ws, self.other], True, auto_dream_source=True)
        self.answer = {"headline": "Investigate the lifetime of cached preferences", "insights": [
            {"title": "Check the cache owner", "why": "A cache may outlive the active user.",
             "principle": "Keep data within the lifetime of its owner.", "try_next": "Switch twice.",
             "question": "When should these values expire?", "sources": [0, 1]}]}

    def seed(self, key="language", title="Reload language settings on account switch"):
        spec = {"schema": "llr.memo.v2", "id": key, "workspace": self.ws, "kind": "rule", "title": title,
                "when": "Switching accounts", "rule": "Reload preferences", "trap": "Old values remain",
                "lesson": {"basis": "inferred", "why": "The object may outlive the session.",
                           "transfer": "Try switching twice."},
                "verification": {"method": "source_symbol_contract", "summary": "Found the Settings class",
                                 "anchors": [{"path": self.file.name, "sha256": file_digest(self.file),
                                              "symbols": ["class Settings"]}]}}
        propose_memo(self.store, spec, 0, True)

    def two(self):
        self.seed()
        self.seed("theme", "Reset cached theme when changing accounts")

    def cli(self, *args):
        return dispatch(self.store, parser().parse_args(list(args)))

    def test_host_explanation_is_bound_to_exact_source_numbers_and_revision(self):
        self.two()
        brief = self.cli("learning-explore", "--workspace", self.ws)
        payload = {"workspace": self.ws, "days": 1, "revision": brief["revision"],
                   "headline": self.answer["headline"], "insights": [dict(self.answer["insights"][0], sources=[2, 1])]}
        file = self.store.home / "host.json"
        args = ["learning-save", str(file), "--workspace", self.ws]
        file.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(RuntimeErrorBase):
            self.cli(*args)
        for invalid in ([0], [1, 1], [3], [True]):
            bad = dict(payload, insights=[dict(payload["insights"][0], sources=invalid)])
            file.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(RuntimeErrorBase):
                self.cli(*args, "--approve")
        file.write_text(json.dumps(payload), encoding="utf-8")
        self.assertEqual(self.cli(*args, "--approve")["status"], "SAVED")
        view = learning_home(self.store, self.ws)
        self.assertEqual(view["provider"], "host")
        self.assertEqual(view["insights"][0]["sources"], [1, 0])
        self.assertEqual(learning_home(self.store, self.other)["mode"], "local")
        self.assertNotIn(self.answer["headline"], str(learning_digest(self.store, self.ws)))
        record_feedback(self.store, self.ws, "language", 1, "needs_correction", True)
        self.assertEqual(learning_home(self.store, self.ws)["mode"], "local")
        with self.assertRaisesRegex(RuntimeErrorBase, "Sources changed"):
            self.cli(*args, "--approve")
        forget_workspace(self.store, self.ws, True)
        self.assertFalse(self.store.db.execute("SELECT * FROM state WHERE key LIKE 'teaching%'").fetchall())

    def test_today_is_local_calendar_day_and_legacy_window_is_rolling(self):
        self.two()
        at = datetime.now().replace(hour=9, minute=5, second=0, microsecond=0)
        start = at.replace(hour=0, minute=0)
        def utc(t):
            return t.astimezone(timezone.utc).isoformat()
        with self.store.transaction():
            for key, stamp in (("theme", start), ("language", start - timedelta(seconds=1))):
                self.store.db.execute("UPDATE memory_events SET occurred_at=? WHERE subject=?", (utc(stamp), key))
        with patch("local_learning_runtime.reflection.now", return_value=utc(at)):
            self.assertEqual(len(learning_digest(self.store, self.ws)["items"]), 2)
        today = learning_home(self.store, self.ws, at=at)
        self.assertEqual([item["subject"] for item in today["items"]], ["theme"])
        self.assertEqual(today["date"], at.date().isoformat())
        self.assertEqual(learning_home(self.store, self.ws, 7, at=at)["count"], 2)
        self.assertEqual(learning_home(self.store, self.ws, at=at + timedelta(days=1))["count"], 0)
        self.assertEqual(learning_home(self.store, self.other, 7, at=at)["count"], 0)

    def test_snapshot_native_home_and_offline_page_never_infer(self):
        self.two()
        configure(self.store, self.ws, "demo", 11434, True)
        before = self.store.db.total_changes
        with patch("local_learning_runtime.semantic.synthesize") as model:
            overview = menubar_snapshot(self.store)["learning_today"]
            self.assertEqual(overview["count"], 2)
            self.assertIn("状态", overview["headline"])
            home = self.cli("learning-home", "--workspace", self.ws)
            self.assertEqual(home["mode"], "local")
            self.assertEqual(home["insights"][0]["sources"], [0, 1])
            self.assertEqual(home["items"][0]["category"], "状态与生命周期")
            self.assertTrue(all(row["title"] in row["question"] for row in home["items"]))
            page = self.cli("learning-open", "--workspace", self.ws, "--days", "7", "--no-open")
            self.assertFalse(page["opened"])
            self.assertIn(home["items"][0]["title"], Path(page["html"]).read_text(encoding="utf-8"))
            self.assertEqual(self.store.db.total_changes, before)
            self.assertEqual(dream_pass(self.store, self.ws)["model_calls"], 0)
            model.assert_not_called()
        self.assertIsNone(today_summary(self.store, None))

    def test_idle_dream_teaches_only_configured_workspace_and_preserves_provenance(self):
        self.two()
        self.cli("learning-model", "--workspace", self.ws, "--model", "example", "--approve")
        with patch("local_learning_runtime.semantic.synthesize", return_value=self.answer) as model:
            reports = {row["workspace"]: row for row in run_idle_dreams(self.store)}
            self.assertEqual(reports[self.ws]["teaching"]["status"], "GENERATED")
            self.assertEqual(reports[self.other]["teaching"]["status"], "DISABLED")
            self.assertEqual(reports[self.ws]["model_calls"], 1)
            self.assertEqual(self.cli("learning-generate", "--workspace", self.ws, "--approve")["status"], "CACHED")
            model.assert_called_once()
            self.assertNotIn("verification", model.call_args.args[-1][0])
        for days in (1, 7):
            view = learning_home(self.store, self.ws, days)
            self.assertEqual(view["mode"], "model")
            self.assertIn("推断", view["headline"])
            self.assertEqual(view["insights"][0]["sources"], [0, 1])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM memos").fetchone()[0], 2)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM claims").fetchone()[0], 0)
        record_feedback(self.store, self.ws, "theme", 1, "needs_correction", True)
        held = learning_home(self.store, self.ws)
        self.assertEqual(held["mode"], "local")
        self.assertEqual([held["items"][i]["subject"] for i in held["insights"][0]["sources"]], ["language"])
        with self.assertRaises(RuntimeErrorBase):
            explore(self.store, self.ws, 1, "theme")
        revise_memo(self.store, self.ws, "theme", 1, {"why": "Session changes clear the cache."}, True)
        self.assertEqual(learning_home(self.store, self.ws)["mode"], "local")
        self.assertEqual(idle_teaching(self.store, self.ws)["status"], "ALREADY_ATTEMPTED")

    def test_refused_by_default_and_failure_produces_offline_guidance(self):
        self.two()
        with self.assertRaises(RuntimeErrorBase):
            generate(self.store, self.ws, 1, True)
        self.assertEqual(idle_teaching(self.store, self.ws)["status"], "DISABLED")
        configure(self.store, self.ws, "demo", 11434, True)
        with self.assertRaises(RuntimeErrorBase):
            generate(self.store, self.ws, 1, False)
        with patch("local_learning_runtime.semantic.synthesize", side_effect=RuntimeErrorBase("PRIVATE_TEXT")) as model:
            self.assertEqual(idle_teaching(self.store, self.ws)["status"], "FALLBACK")
            self.assertEqual(idle_teaching(self.store, self.ws)["attempts"], 0)
            model.assert_called_once()
        view = learning_home(self.store, self.ws)
        self.assertEqual(view["mode"], "fallback")
        self.assertTrue(view["insights"][0]["try_next"])
        self.assertNotIn("PRIVATE_TEXT", str(view))
        self.cli("learning-model", "--workspace", self.ws, "--disable", "--approve")
        self.assertEqual(learning_home(self.store, self.ws)["mode"], "local")

    def test_changed_source_during_generation_discards_answer(self):
        self.two()
        configure(self.store, self.ws, "demo", 11434, True)
        def change(*args):
            self.assertFalse(self.store.db.in_transaction)
            self.assertEqual(generate(self.store, self.ws, 7, True)["status"], "BUSY")
            self.file.write_text("class Settings: pass # new version", encoding="utf-8")
            return self.answer
        with patch("local_learning_runtime.semantic.synthesize", side_effect=change):
            self.assertEqual(generate(self.store, self.ws, 1, True)["status"], "DISCARDED")
        self.assertFalse(learning_home(self.store, self.ws)["insights"])
        self.assertEqual(generate(self.store, self.ws, 1, True)["status"], "NO_SOURCES")

    def test_correction_during_idle_teaching_discards_and_prevents_repeat(self):
        self.two()
        configure(self.store, self.ws, "demo", 11434, True)
        before = today_summary(self.store, self.ws)

        def revise(*_):
            revise_memo(self.store, self.ws, "language", 1, {"why": "A revised lesson."}, True)
            return self.answer

        with patch("local_learning_runtime.semantic.synthesize", side_effect=revise) as model:
            self.assertEqual(idle_teaching(self.store, self.ws)["status"], "DISCARDED")
            self.assertEqual(idle_teaching(self.store, self.ws)["status"], "ALREADY_ATTEMPTED")
            model.assert_called_once()
        self.assertNotEqual(before["revision"], today_summary(self.store, self.ws)["revision"])
        self.assertNotIn(self.answer["headline"], str(learning_home(self.store, self.ws)))

    def test_forget_during_render_cannot_restore_an_old_page(self):
        self.two()
        def forget(*args, **kwargs):
            forget_workspace(self.store, self.ws, True)
            return "discard me"
        with patch("local_learning_runtime.learning_page.render_page", side_effect=forget):
            with self.assertRaisesRegex(RuntimeErrorBase, "changed during rendering"):
                open_learning(self.store, self.ws, 1, False)
        self.assertFalse(list((self.store.home / "learning-home").iterdir()))

    def test_teaching_is_private_and_removed_on_forget(self):
        self.two()
        configure(self.store, self.ws, "demo", 11434, True)
        with patch("local_learning_runtime.semantic.synthesize", return_value=self.answer):
            generate(self.store, self.ws, 1, True)
        page = Path(open_learning(self.store, self.ws, 1, False)["html"])
        self.assertIn(self.answer["headline"], page.read_text(encoding="utf-8"))
        self.assertNotIn(self.answer["headline"], str(learning_digest(self.store, self.ws)))
        forget_workspace(self.store, self.ws, True)
        self.assertFalse(page.exists())
        self.assertIsNone(local_config(self.store, self.ws))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM state WHERE key LIKE 'teaching%'").fetchone()[0], 0)

    def test_classification_and_bounded_follow_up(self):
        for text, expected in (("避免反向依赖", "架构设计"), ("Debug a failed request", "调试排障"),
                               ("Reduce CPU overhead", "性能优化"), ("构建失败", "构建与发布"),
                               ("Add a regression test", "测试验证"), ("Improve layout", "产品体验")):
            self.assertEqual(category({"title": text, "kind": "memo"}), expected)
        for i in range(11):
            self.seed(f"case-{i}", f"Reload settings on session change number {i}")
        msg = {"method": "tools/call", "params": {"name": "local_learning_explore",
               "arguments": {"workspace": self.ws, "subject": "case-0"}}}
        raw = respond(self.store, msg)["content"][0]["text"]
        self.assertLessEqual(len(raw.encode()), 12000)
        self.assertEqual(json.loads(raw)["sources"][0]["subject"], "case-0")
        with self.assertRaises(RuntimeErrorBase):
            explore(self.store, self.other, 7, "case-0")
        self.assertLessEqual(len(explore(self.store, self.ws)["sources"]), 8)

    def test_claim_has_a_readable_explanation_without_inventing_a_cause(self):
        ingest(self.store, {"schema": "llr.milestone.v1", "workspace": self.ws, "session": "example",
               "task": "switch", "milestone": "panel", "title": "Switching language",
               "kind": "runtime_observation", "outcome": "PASS", "conditions": {"artifact_sha256": "e" * 64},
               "operations": [{"action": "verify"}], "observation": {"visible": True}, "anchors": [],
               "checks": [{"pointer": "/visible", "expected": True}], "uncertainties": []}, trusted=True)
        view = learning_home(self.store, self.ws)
        self.assertIn("没有确认原因", view["items"][0]["why"])
        self.assertEqual(view["items"][0]["kind"], "claim")
        self.assertNotIn("predicate_", str(view))
