import io
import json
import hashlib
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from local_learning_runtime.cli import main
from local_learning_runtime.clients import hook
from local_learning_runtime.core import RuntimeErrorBase, Store, file_digest
from local_learning_runtime.discovery import register_alias
from local_learning_runtime.inbox import register_live_session, set_session_display_title
from local_learning_runtime.investigation import mark_time, record_time, time_report, time_summary
from local_learning_runtime.learning import authorize, forget_workspace, ingest, search
from local_learning_runtime.lifecycle import record as record_usage
from local_learning_runtime.menubar import (_clean_task_title, _task_guide, humanize_knowledge_title,
                                            menubar_hits_detail, menubar_item_detail, menubar_list,
                                            menubar_snapshot, open_live_portal,
                                            probe_menubar_running)
from local_learning_runtime.memos import get_memo, invalidate_memo, propose_memo
from local_learning_runtime.solutions import execute_solution, invalidate_solution, propose_solution
from local_learning_runtime.tokens import record_token_baseline


class MenuBarDashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mono_root = self.root / "monorepo"
        self.android_repo = self.mono_root / "android"
        self.ios_repo = self.mono_root / "ios"
        self.android_repo.mkdir(parents=True)
        self.ios_repo.mkdir(parents=True)
        self.anchor_file = self.android_repo / "Initializer.kt"
        self.anchor_file.write_text("object Initializer {\n    fun boot() = true\n}\n", encoding="utf-8")

        self.store = Store(self.root / "state")
        self.store.register("demo/android", self.android_repo, "android")
        self.store.register("demo/ios", self.ios_repo, "ios")
        register_alias(self.store, "demo/android", self.mono_root, True, True)
        register_alias(self.store, "demo/ios", self.mono_root, True, True)
        authorize(self.store, ["demo/android", "demo/ios"], True, auto_dream_source=True)

        propose_memo(self.store, {
            "schema": "llr.memo.v1",
            "id": "boot-once-guard",
            "workspace": "demo/android",
            "kind": "trap",
            "title": "Initializer one-shot boot guard",
            "when": "Calling Initializer.boot() on warm intent re-entry",
            "rule": "Reset state explicitly or pass refreshed config before re-routing.",
            "trap": "Initializer.boot() is a no-op on subsequent calls and leaves stale state.",
            "tags": ["initializer", "boot", "intent"],
            "verification": {
                "method": "source_symbol_contract",
                "summary": "Verified Initializer.boot guard in source",
                "anchors": [{
                    "path": "Initializer.kt",
                    "sha256": file_digest(self.anchor_file),
                    "symbols": ["Initializer", "boot"],
                }],
            },
        }, expected_version=0, approve=True)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_menubar_snapshot_tracks_active_tasks_and_resolved_knowledge_hits(self):
        # Record a descriptive task run via the real IDE hook followed by a 2-char confirmation.
        hook(self.store, "copilot", "userPromptSubmitted", {
            "sessionId": "sess12345678",
            "cwd": str(self.android_repo),
            "prompt": "Fix warm intent routing regression in Initializer",
        })
        register_live_session(
            self.store, "sess12345678", "copilot-sdk",
            str(self.android_repo), "继续", state="active",
        )

        # Trigger a search from the shared monorepo root using explicit platform condition
        # (without repeating 'android' in the query string).
        found = search(
            self.store, self.mono_root,
            "Initializer boot warm intent",
            "sess12345678",
            actual={"platform": "android"},
        )
        self.assertEqual(found["status"], "FOUND")
        self.assertTrue(any(m["id"] == "boot-once-guard" for m in found["matches"]))

        snap = menubar_snapshot(self.store)
        self.assertEqual(snap["schema"], "llr.menubar.v1")
        self.assertEqual(snap["primary_workspace"], "demo/android")
        self.assertTrue(snap["host"]["auto_dream"])
        self.assertFalse(snap["host"]["online"])
        self.assertTrue(snap["just_hit_knowledge"])
        self.assertGreaterEqual(snap["totals"]["today_hits"], 1)
        self.assertEqual(snap["totals"]["memos"], 1)
        self.assertEqual(snap["totals"]["active_sessions"], 1)

        self.assertEqual(len(snap["live_sessions"]), 1)
        live = snap["live_sessions"][0]
        self.assertEqual(live["session_short"], "#sess1234")
        self.assertEqual(live["state"], "active")
        # Short reply "继续" falls back to the descriptive task title from task_runs.
        self.assertIn("Fix warm intent routing regression", live["title"])
        self.assertTrue(any(
            k["subject"] == "boot-once-guard" and k["title"] == "Initializer one-shot boot guard"
            for k in live["knowledge_used"]
        ))

        self.assertTrue(any(
            act["subject"] == "boot-once-guard"
            and act["kind"] == "memo"
            and "Fix warm intent routing regression" in act["task_title"]
            for act in snap["recent_activity"]
        ))

    def test_open_live_portal_exports_html_and_probe_menubar_handles_clean_state(self):
        portal_res = open_live_portal(self.store, workspace="demo/android", open_browser=False)
        self.assertEqual(portal_res["status"], "PORTAL_READY")
        self.assertTrue(Path(portal_res["html"]).is_file())

        probed = probe_menubar_running(self.store.home)
        self.assertFalse(probed["running"])
        self.assertIsNone(probed["pid"])

    def test_session_shows_candidate_and_userbot_recalls_without_claiming_verified_savings(self):
        session, workspace = "legacy-session", "demo/android"
        event = {
            "schema": "llr.milestone.v1", "workspace": workspace, "session": "original-session",
            "task": "build-task", "milestone": "build-case", "title": "APK installation recovery",
            "kind": "user_evidence", "outcome": "PARTIAL", "conditions": {},
            "operations": [], "observation": {"summary": "Restore the missing build inputs."},
            "checks": [], "anchors": [], "uncertainties": ["Historical evidence only"],
        }
        candidate = ingest(self.store, event)["event_id"]
        for _ in range(2):
            found = search(self.store, self.android_repo, "APK installation recovery", session)
            self.assertIn(candidate, [item["id"] for item in found["matches"]])
        register_live_session(self.store, session, "copilot", str(self.android_repo),
                              "Create the Android feature PR", state="active")

        user_home = self.root / "user"
        userbot = user_home / ".userbot"
        revision = "a" * 24
        nodes = {
            workspace + ":section:" + str(i): {
                "id": workspace + ":section:" + str(i), "workspace_id": workspace,
                "title": "APK build recovery step " + str(i), "body": "Historical repair instructions",
                "source": "case.md",
            }
            for i in range(5)
        }
        state_dir = userbot / "sessions"
        state_dir.mkdir(parents=True)
        view_dir = userbot / "views" / revision
        view_dir.mkdir(parents=True)
        key = hashlib.sha256(json.dumps(session).encode()).hexdigest()[:24]
        state_path = state_dir / (key + ".json")
        state_path.write_text(json.dumps({"revision": revision, "workspace_id": workspace,
                                         "read": list(nodes)}))
        (view_dir / "view.json").write_text(json.dumps({"nodes": nodes}))
        writes_before = self.store.db.total_changes
        with patch("local_learning_runtime.menubar.Path.home", return_value=user_home):
            snap = menubar_snapshot(self.store)
            items = snap["live_sessions"][0]["knowledge_used"]
            self.assertEqual(len(items), 6)
            self.assertEqual(sum(item["subject"] == candidate for item in items), 1)
            self.assertEqual({item["kind"] for item in items}, {"candidate", "legacy"})
            self.assertTrue(all("saved_tokens" not in item for item in items))
            for item in items:
                detail = menubar_item_detail(self.store, item["kind"], item["subject"], workspace)
                self.assertEqual(detail["integrity_status"], "UNVERIFIED")
                self.assertTrue(detail["reading"]["guide"][0]["body"])
                self.assertEqual(detail["tokens"]["cumulative_saved_tokens"], 0)
                self.assertEqual(detail["tokens"]["acquisition_tokens"], 0)
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["--home", str(self.store.home), "menubar-item",
                                       "--kind", "candidate", "--subject", candidate,
                                       "--workspace", workspace]), 0)
            self.assertEqual(json.loads(output.getvalue())["id"], candidate)
            state_path.write_text(json.dumps({"revision": revision, "workspace_id": "demo/ios",
                                             "read": list(nodes)}))
            self.assertEqual(len(menubar_snapshot(self.store)["live_sessions"][0]["knowledge_used"]), 1)
        self.assertEqual(snap["totals"]["today_hits"], 0)
        self.assertEqual(snap["live_sessions"][0]["saved_tokens"], 0)
        self.assertEqual(self.store.db.total_changes, writes_before)

    def test_session_keeps_old_hits_after_newer_activity_in_other_sessions(self):
        session = "older-live-session"
        register_live_session(self.store, session, "copilot", str(self.android_repo),
                              "Investigate the boot guard", state="active")
        record_usage(self.store, "demo/android", "memo", "boot-once-guard", 1,
                     "retrieved", session, "search:original")
        for i in range(245):
            record_usage(self.store, "demo/android", "memo", "boot-once-guard", 1,
                         "retrieved", "other-session", "search:newer-" + str(i))
        items = menubar_snapshot(self.store)["live_sessions"][0]["knowledge_used"]
        self.assertEqual([item["subject"] for item in items], ["boot-once-guard"])

    def test_userbot_read_missing_revision_reports_error_instead_of_hiding_hits(self):
        session = "missing-userbot-view"
        register_live_session(self.store, session, "copilot", str(self.android_repo), state="active")
        user_home = self.root / "user"
        state_dir = user_home / ".userbot" / "sessions"
        state_dir.mkdir(parents=True)
        key = hashlib.sha256(json.dumps(session).encode()).hexdigest()[:24]
        (state_dir / (key + ".json")).write_text(json.dumps({
            "revision": "b" * 24, "workspace_id": "demo/android", "read": ["missing-node"]}))
        with patch("local_learning_runtime.menubar.Path.home", return_value=user_home):
            with self.assertRaisesRegex(RuntimeErrorBase, "Userbot read revision is unavailable"):
                menubar_snapshot(self.store)

    def test_home_requires_independent_active_sessions_within_30_days_on_the_current_version(self):
        ws, subject = "demo/android", "boot-once-guard"
        title = "应用重复启动：先刷新配置"
        spec = get_memo(self.store, ws, subject)["spec"]
        propose_memo(self.store, dict(spec, title=title), 1, True)
        clock = datetime.now(timezone.utc).replace(microsecond=0)

        def receipt(session, source, event="retrieved", days=0, version=2):
            record_usage(self.store, ws, "memo", subject, version, event, session, source,
                         occurred_at=(clock - timedelta(days=days)).isoformat())

        with patch("local_learning_runtime.menubar.datetime", wraps=datetime) as local_clock:
            local_clock.now.return_value = clock
            for idx in range(8):
                receipt("first-session", f"search:query-{idx}")
            receipt("second-session", "context:explicit-detail", "expanded")
            receipt("passive-start", "session_index:pointer")
            receipt("passive-context", "context:suggested")
            receipt("bundle-import", "search:import")
            receipt("outside-window", "search:old", days=31)
            receipt("future", "search:future", days=-1)
            receipt("old-version", "search:old-version", version=1)
            self.assertEqual(menubar_snapshot(self.store)["frequent_knowledge"], [])
            receipt("third-session", "search:boundary", days=30)
            before = self.store.db.total_changes
            snap = menubar_snapshot(self.store)
            self.assertEqual(snap["frequent_knowledge"], [{
                "kind": "memo", "workspace": ws, "subject": subject, "title": title, "sessions_count": 3}])
            self.assertIn("gas_gauge", snap)
            self.assertEqual(self.store.db.total_changes, before)
            invalidate_memo(self.store, ws, subject, 2, "stale", "Needs review", True)
            self.assertEqual(menubar_snapshot(self.store)["frequent_knowledge"], [])

    def test_home_filters_titles_before_ranking_but_all_knowledge_keeps_every_record(self):
        ws = "demo/android"
        spec = get_memo(self.store, ws, "boot-once-guard")["spec"]
        for subject, title, count in [
                ("raw", "Check RAW_INTERNAL_STATE_42", 9),
                ("opaque", "build-trace-88fc09e54f101104", 8),
                ("generic", "Fix the issue", 7),
                ("frequent", "App restart: refresh the cached settings", 6),
                ("alpha", "Check available disk space", 4),
                ("beta", "Compare saved settings", 4),
                ("fourth", "Reset the application cache", 3),
                ("rare", "Refresh the app configuration", 2)]:
            propose_memo(self.store, dict(spec, id=subject, title=title), 0, True)
            for index in range(count):
                record_usage(self.store, ws, "memo", subject, 1, "retrieved", f"session-{index}", "search:query")
        # A same-ID memo in another workspace must not borrow this item's sessions.
        (self.ios_repo / "Initializer.kt").write_bytes(self.anchor_file.read_bytes())
        propose_memo(self.store, dict(spec, id="rare", workspace="demo/ios", title="Refresh the app configuration"), 0, True)
        record_usage(self.store, "demo/ios", "memo", "rare", 1, "retrieved", "ios-session", "search:query")
        home = menubar_snapshot(self.store)["frequent_knowledge"]
        self.assertEqual([(i["subject"], i["sessions_count"]) for i in home],
                         [("frequent", 6), ("alpha", 4), ("beta", 4)])
        self.assertEqual(menubar_snapshot(self.store)["frequent_knowledge"], home)
        all_items = menubar_list(self.store, "memo")["items"]
        self.assertTrue({"raw", "opaque", "generic", "rare", "fourth"} <= {i["subject"] for i in all_items})
        self.assertEqual(sum(i["subject"] == "rare" for i in all_items), 2)

    def _publish_claim_and_propose_solution(self):
        conds = {"platform": "android", "artifact_sha256": file_digest(self.anchor_file)}
        ev = self.store.observe(
            "ev-init-1", "demo/android", conds,
            b'{"verified": true, "flag": "warm_reset"}', "application/json",
        )
        proposed_claim = self.store.propose({
            "id": "warm-intent-claim",
            "workspace": "demo/android",
            "task_type": "intent-routing",
            "statement": "Warm intent re-entry must refresh configuration before routing.",
            "conditions": conds,
            "anchors": [{
                "path": "Initializer.kt",
                "sha256": file_digest(self.anchor_file),
                "symbols": ["Initializer", "boot"],
            }],
            "checks": [{
                "kind": "json_equals",
                "evidence_id": ev["evidence_id"],
                "pointer": "/verified",
                "expected": True,
            }],
            "dependencies": [],
            "provenance": {
                "title": "Warm intent config refresh claim",
                "kind": "source_audit",
                "task": "Audit warm intent",
            },
        })
        self.store.accept(proposed_claim["candidate_id"], 0, None, True)

        propose_solution(self.store, {
            "schema": "llr.solution.v1",
            "id": "check-init-baseline",
            "workspace": "demo/android",
            "problem": {
                "intent": "init-baseline",
                "goal": "Verify Initializer.kt baseline digest",
                "patterns": ["check Initializer baseline"],
            },
            "parameters": {},
            "preconditions": [{
                "kind": "file_sha256",
                "path": "Initializer.kt",
                "expected": file_digest(self.anchor_file),
            }],
            "steps": [{"id": "s1", "op": "inspect_file", "path": "Initializer.kt"}],
            "postconditions": [{
                "step": "s1",
                "pointer": "/sha256",
                "expected": file_digest(self.anchor_file),
            }],
            "result": {"ok": True},
            "boundaries": ["Only checks file digest"],
        }, expected_version=0, approve=True)

    def test_menubar_list_matches_counts_and_opens_details_without_hits_or_execution(self):
        self._publish_claim_and_propose_solution()
        self.assertEqual(menubar_list(self.store, "solution")["items"], [])
        execute_solution(self.store, "demo/android", "check-init-baseline", "test", "trial",
                         {}, {}, verify_candidate=True, approve=True)
        writes_before = self.store.db.total_changes
        totals = menubar_snapshot(self.store)["totals"]
        for kind, title in (("memo", "Initializer one-shot boot guard"),
                            ("claim", "Warm intent config refresh claim"),
                            ("solution", "Verify Initializer.kt baseline digest")):
            with self.subTest(kind=kind):
                result = menubar_list(self.store, kind)
                self.assertEqual(result["kind"], kind)
                self.assertEqual(len(result["items"]), totals[kind + "s"])
                item, = result["items"]
                self.assertEqual(item["title"], title)
                detail = menubar_item_detail(self.store, kind, item["subject"], workspace=item["workspace"])
                self.assertEqual(detail["title"], title)
                self.assertTrue(detail["sections"])
        self.assertEqual(self.store.db.total_changes, writes_before)

        self.store.invalidate("warm-intent-claim", "Retired", "stale", 1, self.store.revision(), True)
        invalidate_solution(self.store, "demo/android", "check-init-baseline", 1, "superseded", True)
        self.assertEqual(menubar_list(self.store, "claim")["items"], [])
        self.assertEqual(menubar_list(self.store, "solution")["items"], [])

    def test_home_shows_verified_task_after_real_calls_not_training_or_just_being_registered(self):
        self._publish_claim_and_propose_solution()
        ws, subject = "demo/android", "check-init-baseline"
        for idx in range(3):
            execute_solution(self.store, ws, subject, f"validation-{idx}", "trial", {}, {},
                             verify_candidate=True, approve=True)
            record_usage(self.store, ws, "claim", "warm-intent-claim", 1, "retrieved", f"lookup-{idx}", "search:claim")
        self.assertEqual(menubar_snapshot(self.store)["frequent_knowledge"], [])
        for idx in range(3):
            execute_solution(self.store, ws, subject, f"real-{idx}", "run", {}, {})
        item, = menubar_snapshot(self.store)["frequent_knowledge"]
        self.assertEqual((item["kind"], item["subject"], item["sessions_count"]), ("solution", subject, 3))
        self.assertEqual(item["title"], menubar_list(self.store, "solution")["items"][0]["display_title"])
        self.assertEqual(len(menubar_list(self.store, "claim")["items"]), 1)

    def test_menubar_list_keeps_workspace_scoped_ids_distinct_and_bypasses_the_host(self):
        subject = "boot-once-guard"
        spec = get_memo(self.store, "demo/android", subject)["spec"]
        (self.ios_repo / "Initializer.kt").write_bytes(self.anchor_file.read_bytes())
        propose_memo(self.store, dict(spec, workspace="demo/ios", title="App re-entry: refresh the boot config"),
                     expected_version=0, approve=True, acquisition_tokens=4200)
        record_token_baseline(self.store, "demo/android", "memo", subject, 2100)
        search(self.store, self.android_repo, "Initializer boot guard", "test-catalog")
        out = io.StringIO()
        with patch("local_learning_runtime.host.call", side_effect=AssertionError("Catalog must be local")), \
                redirect_stdout(out):
            self.assertEqual(main(["--home", str(self.store.home), "menubar-list", "--kind", "memo"]), 0)
        items = json.loads(out.getvalue())["items"]
        self.assertEqual([(i["workspace"], i["subject"]) for i in items],
                         [("demo/ios", subject), ("demo/android", subject)])
        self.assertEqual(menubar_snapshot(self.store)["totals"]["memos"], len(items))
        for item, cost in zip(items, [4200, 2100]):
            detail = menubar_item_detail(self.store, "memo", subject, workspace=item["workspace"])
            self.assertEqual(detail["title"], item["title"])
            self.assertEqual(detail["tokens"]["acquisition_tokens"], cost)
            self.assertEqual(detail["usage"]["hit_count"] > 0, item["workspace"] == "demo/android")
        invalidate_memo(self.store, "demo/android", subject, 1, "stale", "Retired", True)
        self.assertEqual(menubar_list(self.store, "memo")["items"], items[:1])

    def test_investigation_ledger_excludes_pauses_parallel_time_and_unconfirmed_hits(self):
        ws, subject = "demo/android", "boot-once-guard"

        def mark(episode, seconds, lane, start):
            with patch("local_learning_runtime.investigation._clock_ms", return_value=seconds * 1000):
                mark_time(self.store, ws, episode, lane, start)

        def settle(role, episode, seconds, estimate=None, endpoint="diagnosis", case=None):
            with patch("local_learning_runtime.investigation._clock_ms", return_value=seconds * 1000):
                return record_time(self.store, ws, episode, role, "memo", subject, 1, endpoint,
                                   case or {}, estimate, True)

        mark("original", 10, "agent-a", True)
        mark("original", 490, "agent-b", True)
        mark("original", 730, "agent-a", False)
        mark("original", 910, "agent-b", False)
        mark("original", 4510, "agent-a", True)
        self.assertEqual(settle("baseline", "original", 5050)["active_ms"], 1440000)

        mark("repeat", 6010, "agent-a", True)
        search(self.store, self.android_repo, "Initializer boot guard", "session-a")
        self.assertEqual(time_report(self.store)["records"], [])
        self.assertIsNone(time_summary(self.store)["timed_net_ms"])
        self.assertEqual(settle("reuse", "repeat", 6370)["net_ms"], 1080000)  # 24m - 6m
        self.assertEqual(settle("reuse", "repeat", 9000)["status"], "NOOP")
        with self.assertRaises(RuntimeErrorBase):
            settle("reuse", "repeat", 9000, endpoint="resolution")
        with self.assertRaises(RuntimeErrorBase):
            record_time(self.store, ws, "repeat", "reuse", "claim", "another-item", 1, "diagnosis", {}, None, True)
        self.assertEqual(settle("reuse", "slower", 9999, estimate=26*60)["net_ms"], -120000)
        self.assertIsNone(settle("reuse", "different-endpoint", 9999, 60, "resolution")["net_ms"])
        self.assertIsNone(settle("reuse", "different-case", 9999, 60, case={"cold": True})["net_ms"])
        self.assertIsNone(settle("reuse", "no-current-clock", 9999)["net_ms"])
        with self.assertRaises(RuntimeErrorBase):
            settle("baseline", "new-baseline", 9999, 9000)
        self.assertEqual(menubar_snapshot(self.store)["investigation_time"], {
            "compared": 2, "unknown": 3, "timed_net_ms": 1080000, "estimated_net_ms": -120000})
        detail = menubar_item_detail(self.store, "memo", subject, ws)["investigation_time"]
        self.assertEqual({r["episode"] for r in detail["records"]},
                         {"original", "repeat", "slower", "different-endpoint", "different-case", "no-current-clock"})
        forget_workspace(self.store, ws, True)
        self.assertEqual(time_report(self.store)["records"], [])
        self.assertFalse(self.store.db.execute("SELECT 1 FROM investigation_spans").fetchone())

    def test_investigation_contract_requires_local_production_success_and_same_item_version(self):
        self._publish_claim_and_propose_solution()
        ws, sid = "demo/android", "check-init-baseline"
        training = execute_solution(self.store, ws, sid, "trainer", "trial", {}, {}, True, True)
        record_time(self.store, ws, "first", "baseline", "solution", sid, 1, "resolution", {}, 600, True)
        with self.assertRaises(RuntimeErrorBase):
            record_time(self.store, ws, "not-reuse", "reuse", "solution", sid, 1, "resolution", {},
                        None, True, training["run_id"])
        with patch("local_learning_runtime.investigation._clock_ms", return_value=int(time.time()*1000)-60000):
            mark_time(self.store, ws, "issue-1", "main", True)
        result = execute_solution(self.store, ws, sid, "session", "run-1", {}, {}, time_episode="issue-1")
        receipt = result["investigation_time"]
        self.assertEqual(receipt["basis"], "timed")
        self.assertGreaterEqual(receipt["active_ms"], 59000)
        self.assertEqual(receipt["net_ms"], 600000 - receipt["active_ms"])
        self.assertEqual(execute_solution(self.store, ws, sid, "session", "run-1", {}, {},
                                          time_episode="issue-1")["investigation_time"]["status"], "NOOP")
        with self.assertRaises(RuntimeErrorBase):
            record_time(self.store, ws, "another-issue", "reuse", "solution", sid, 1, "resolution", {},
                        20, True, result["run_id"])
        with self.assertRaises(RuntimeErrorBase):
            record_time(self.store, ws, "wrong-version", "reuse", "solution", sid, 2, "resolution", {}, 60, True)
        self.anchor_file.write_text("changed", encoding="utf-8")
        failed = execute_solution(self.store, ws, sid, "session", "run-2", {}, {}, time_episode="failed")
        self.assertNotEqual(failed["status"], "LOCAL_SOLVED")
        self.assertEqual(len(time_report(self.store)["records"]), 1)

    def test_menubar_item_detail_returns_complete_memo_claim_and_solution_without_hit_inflation(self):
        self._publish_claim_and_propose_solution()
        hits_before = menubar_snapshot(self.store)["totals"]["today_hits"]

        # Append an unrelated comment to Initializer.kt to trigger SOFT_DRIFT while keeping symbols.
        self.anchor_file.write_text(
            "// unrelated doc note\nobject Initializer {\n    fun boot() = true\n}\n",
            encoding="utf-8",
        )

        memo_detail = menubar_item_detail(
            self.store, "memo", "boot-once-guard", workspace="demo/android"
        )
        self.assertEqual(memo_detail["schema"], "llr.menubar_item.v1")
        self.assertEqual(memo_detail["integrity_status"], "SOFT_DRIFT")
        self.assertEqual(len(memo_detail["sections"]), 4)
        self.assertIn("is a no-op on subsequent calls", memo_detail["sections"][2]["body"])
        self.assertEqual(memo_detail["anchors"][0]["full_path"], str(self.anchor_file.resolve()))
        self.assertIn("Initializer", memo_detail["anchors"][0]["symbols"])
        self.assertIn("# [经验] Initializer one-shot boot guard", memo_detail["copy_markdown"])
        reading = memo_detail["reading"]
        self.assertEqual([section["body"] for section in reading["guide"]],
                         [section["body"] for section in memo_detail["sections"][:3]])
        self.assertIn("不会自动执行", reading["note"])
        self.assertIn("Verified Initializer.boot", reading["supporting"][0]["body"])
        self.assertEqual([c["subject"] for c in reading["related_claims"]], ["warm-intent-claim"])
        self.assertLess(memo_detail["copy_markdown"].index("下一步怎么做"), memo_detail["copy_markdown"].index("Token 账本"))

        claim_detail = menubar_item_detail(self.store, "claim", "warm-intent-claim")
        self.assertEqual(claim_detail["integrity_status"], "SOFT_DRIFT")
        self.assertIn("Warm intent re-entry must refresh", claim_detail["sections"][0]["body"])
        self.assertIn("warm_reset", claim_detail["sections"][2]["body"])
        self.assertEqual(claim_detail["reading"]["guide"][0]["body"], claim_detail["sections"][0]["body"])
        self.assertIn("warm_reset", claim_detail["reading"]["supporting"][1]["body"])

        sol_detail = menubar_item_detail(
            self.store, "solution", "check-init-baseline", workspace="demo/android"
        )
        self.assertEqual(sol_detail["kind"], "solution")
        self.assertIn("Verify Initializer.kt baseline digest", sol_detail["title"])
        self.assertIn("Only checks file digest", sol_detail["sections"][3]["body"])
        guide = {section["label"]: section["body"] for section in sol_detail["reading"]["guide"]}
        self.assertIn("Initializer.kt", guide["机器会做什么"])
        self.assertIn("不修改工作区文件", guide["会不会改文件"])
        self.assertIn("内容一致", guide["怎样算完成"])
        self.assertIn("Only checks file digest", guide["不保证什么"])
        self.assertEqual(sol_detail["reading"]["ask"], "check Initializer baseline")
        self.assertEqual(sol_detail["integrity_status"], "BLOCKED")  # Still a candidate, not an offer to run.

        hits_after = menubar_snapshot(self.store)["totals"]["today_hits"]
        self.assertEqual(hits_before, hits_after)

    def test_similar_titles_files_and_other_workspaces_are_not_supporting_evidence(self):
        self._publish_claim_and_propose_solution()
        original = get_memo(self.store, "demo/android", "boot-once-guard")["spec"]
        claim_title = "Warm intent config refresh claim"
        isolated = dict(original, id="independent-rule", title=claim_title)
        anchor, = original["verification"]["anchors"]
        isolated["verification"] = dict(original["verification"], anchors=[dict(anchor, symbols=["true"])])
        propose_memo(self.store, isolated, 0, True)
        (self.ios_repo / "Initializer.kt").write_bytes(self.anchor_file.read_bytes())
        propose_memo(self.store, dict(original, workspace="demo/ios"), 0, True)
        for workspace, subject in (("demo/android", "independent-rule"), ("demo/ios", "boot-once-guard")):
            reading = menubar_item_detail(self.store, "memo", subject, workspace)["reading"]
            self.assertEqual(reading["related_claims"], [])
        self.anchor_file.write_text("// New revision\n" + self.anchor_file.read_text())
        newer = dict(original, verification=dict(original["verification"],
                     anchors=[dict(anchor, sha256=file_digest(self.anchor_file))]))
        propose_memo(self.store, newer, 1, True)
        reading = menubar_item_detail(self.store, "memo", original["id"], "demo/android")["reading"]
        self.assertEqual(reading["related_claims"], [])
        self.assertEqual([item["subject"] for item in menubar_list(self.store, "claim")["items"]], ["warm-intent-claim"])

    def test_numbered_rule_shows_first_action_without_losing_remaining_steps(self):
        memo = get_memo(self.store, "demo/android", "boot-once-guard")["spec"]
        actions = ["Check current state", "Refresh configuration", "Verify the result"]
        rule = f"1) {actions[0]}; 2) {actions[1]}；3) {actions[2]}"
        propose_memo(self.store, dict(memo, rule=rule), 1, True)
        detail = menubar_item_detail(self.store, "memo", memo["id"], "demo/android")
        self.assertEqual(detail["reading"]["guide"][1]["body"], actions[0])
        self.assertEqual(detail["reading"]["steps"], actions)
        self.assertIn("3. " + actions[-1], detail["copy_markdown"])
        self.assertEqual(detail["sections"][1]["body"], rule)

    def test_contract_preview_accounts_for_conditional_validators(self):
        self._publish_claim_and_propose_solution()
        spec = json.loads(self.store.db.execute("SELECT body FROM solutions WHERE id='check-init-baseline'").fetchone()[0])
        spec["steps"].append({"op": "branch", "id": "which", "step": "s1", "pointer": "/bytes", "expected": 0,
                              "then": [], "else": [{"op": "run_validator", "id": "run", "runner": "rebuild"}]})
        guide = {sec["label"]: sec["body"] for sec in _task_guide(spec)}
        self.assertIn("可能调用外部验证器", guide["会不会改文件"])
        self.assertNotIn("不修改工作区文件", guide["会不会改文件"])

    def test_menubar_hits_detail_aggregates_24h_channels_top_items_and_queries(self):
        # 1) Session index L0 hook injection hit
        hook(self.store, "copilot", "sessionStart", {
            "sessionId": "sess-alpha-1111",
            "cwd": str(self.android_repo),
            "initialPrompt": "Fix Initializer boot on warm intent",
        })
        # 2) Explicit search hit in another session (search() records retrieval receipt automatically)
        hook(self.store, "copilot", "userPromptSubmitted", {
            "sessionId": "sess-beta-2222",
            "cwd": str(self.android_repo),
            "prompt": "Audit warm intent re-entry in Initializer",
        })
        search(
            self.store, self.android_repo,
            "Initializer boot warm intent re-entry",
            "sess-beta-2222",
            actual={"platform": "android"},
        )

        snap = menubar_snapshot(self.store)
        report = menubar_hits_detail(self.store, hours=24)
        self.assertEqual(report["schema"], "llr.menubar_hits.v1")
        self.assertEqual(report["window_hits"], snap["totals"]["today_hits"])
        self.assertGreaterEqual(report["window_hits"], 2)
        self.assertEqual(report["distinct_items"], 1)
        self.assertEqual(report["distinct_sessions"], 2)
        self.assertEqual(report["by_kind"]["memo"], report["window_hits"])

        top = report["top_items"][0]
        self.assertEqual(top["subject"], "boot-once-guard")
        self.assertEqual(top["hit_count"], report["window_hits"])
        self.assertEqual(top["sessions_count"], 2)

        channel_keys = {c["key"] for c in report["channels"]}
        self.assertIn("search", channel_keys)
        self.assertIn("session_index", channel_keys)

        self.assertTrue(any(
            ev["query"] == "Initializer boot warm intent re-entry"
            and "Audit warm intent re-entry" in ev["task_title"]
            and ev["saved_tokens"] > 0
            for ev in report["events"]
        ))
        self.assertIn("# 近 24 小时本地知识命中与 Token 节省报告", report["copy_markdown"])

    def test_token_gas_gauge_measured_baseline_and_shared_anchor_dedup(self):
        # Record an explicit measured acquisition token cost for boot-once-guard (12,000 tokens).
        rec = record_token_baseline(
            self.store, "demo/android", "memo", "boot-once-guard",
            acquisition_tokens=12_000, injected_tokens=200, basis="measured",
        )
        self.assertEqual(rec["reusable_saved_tokens"], 11_800)

        # Also publish a paired Claim anchored to the EXACT same Initializer.kt file.
        conds = {"platform": "android", "artifact_sha256": file_digest(self.anchor_file)}
        ev = self.store.observe(
            "ev-shared-anchor", "demo/android", conds,
            b'{"verified": true}', "application/json",
        )
        cand = self.store.propose({
            "id": "boot-once-claim",
            "workspace": "demo/android",
            "task_type": "boot-guard",
            "statement": "Initializer boot must not run stale warm intents.",
            "conditions": conds,
            "anchors": [{
                "path": "Initializer.kt",
                "sha256": file_digest(self.anchor_file),
                "symbols": ["Initializer", "boot"],
            }],
            "checks": [{
                "kind": "json_equals",
                "evidence_id": ev["evidence_id"],
                "pointer": "/verified",
                "expected": True,
            }],
            "dependencies": [],
            "provenance": {"title": "Initializer boot once claim", "acquisition_tokens": 12_000},
        })
        self.store.accept(cand["candidate_id"], 0, None, True)

        # Retrieve BOTH in a single search call; shared Initializer.kt must NOT double-count 12k * 2.
        found = search(
            self.store, self.android_repo,
            "Initializer boot warm intent",
            "sess-dedup-9999",
            actual=conds,
        )
        self.assertEqual(found["status"], "FOUND")

        snap = menubar_snapshot(self.store)
        gauge = snap["gas_gauge"]
        # Primary item saves ~11,800; secondary shared-anchor item only gets bounded marginal credit (< 1,000).
        self.assertGreaterEqual(gauge["total_saved_tokens"], 11_800)
        self.assertLess(gauge["total_saved_tokens"], 14_000)
        self.assertGreater(gauge["fill_ratio"], 0.0)

        detail = menubar_item_detail(self.store, "memo", "boot-once-guard", workspace="demo/android")
        self.assertEqual(detail["tokens"]["basis"], "measured")
        self.assertEqual(detail["tokens"]["acquisition_tokens"], 12_000)
        self.assertEqual(detail["tokens"]["saved_per_hit"], 11_800)

        forget_workspace(self.store, "demo/android", approve=True)
        remaining = self.store.db.execute(
            "SELECT count(*) FROM token_baselines WHERE workspace='demo/android'"
        ).fetchone()[0]
        self.assertEqual(remaining, 0)

    def test_live_sessions_order_stays_stable_across_out_of_order_heartbeats(self):
        import time
        # Register 8 idle sessions sequentially so each has a distinct initial updated_at.
        session_ids = [f"sess-order-{i:02d}" for i in range(8)]
        for idx, sid in enumerate(session_ids):
            register_live_session(
                self.store, sid, "copilot", str(self.android_repo),
                f"Task description number {idx}", state="idle",
            )
            time.sleep(0.002)

        baseline_order = [s["session"] for s in menubar_snapshot(self.store)["live_sessions"]]
        # All 8 open sessions are returned (no 6-item thrashing), newest first.
        self.assertEqual(len(baseline_order), 8)
        self.assertEqual(baseline_order, list(reversed(session_ids)))

        # Simulate background heartbeats arriving in scrambled/reverse order WITH unchanged titles!
        for sid in [session_ids[0], session_ids[3], session_ids[1], session_ids[5], session_ids[2]]:
            idx = int(sid.split("-")[-1])
            register_live_session(
                self.store, sid, "copilot", str(self.android_repo),
                f"Task description number {idx}", state="idle",
            )
            time.sleep(0.002)

        after_hb_order = [s["session"] for s in menubar_snapshot(self.store)["live_sessions"]]
        self.assertEqual(after_hb_order, baseline_order)

        # Submitting a genuinely new user prompt in sess-order-00 promotes ONLY sess-order-00 to #1.
        hook(self.store, "copilot", "userPromptSubmitted", {
            "sessionId": "sess-order-00",
            "cwd": str(self.android_repo),
            "prompt": "Brand new user task in session 00",
        })
        promoted_order = [s["session"] for s in menubar_snapshot(self.store)["live_sessions"]]
        self.assertEqual(promoted_order[0], "sess-order-00")
        self.assertEqual(promoted_order[1:], [s for s in baseline_order if s != "sess-order-00"])

    def test_search_salience_blocks_stopword_and_generic_filler_false_hits(self):
        # Publish an unrelated Kotlin hygiene rule containing 'no-op', 'PR', and 'debug'.
        propose_memo(self.store, {
            "schema": "llr.memo.v1",
            "id": "kotlin-abi-hygiene",
            "workspace": "demo/android",
            "kind": "rule",
            "title": "Kotlin contracts and PR review hygiene",
            "when": "Preparing a Kotlin PR in debug or release builds",
            "rule": "Revert no-op diffs and member reorderings before opening a PR.",
            "trap": "Leaving no-op edits creates noisy diffs.",
            "tags": ["kotlin", "abi"],
            "acquisition_tokens": 18_500,
            "verification": {
                "method": "source_symbol_contract",
                "summary": "Verified Initializer contract",
                "anchors": [{
                    "path": "Initializer.kt",
                    "sha256": file_digest(self.anchor_file),
                    "symbols": ["Initializer"],
                }],
            },
        }, expected_version=0, approve=True)

        # 1) Query with 'no' ('no network') and unrelated DNS terms must NOT false-match 'no-op'!
        miss_dns = search(
            self.store, self.android_repo,
            "emulator simulator DNS no network paywall",
            "sess-salience-1",
            actual={"platform": "android"},
        )
        self.assertEqual(miss_dns["status"], "NO_MATCH")
        self.assertEqual(miss_dns["matches"], [])

        # 2) Query sharing ONLY generic filler words ('PR', 'debug') must NOT false-match either!
        miss_generic = search(
            self.store, self.android_repo,
            "X64 Debug LKG pipeline PR SyncTo failure",
            "sess-salience-2",
            actual={"platform": "android"},
        )
        self.assertEqual(miss_generic["status"], "NO_MATCH")

        # 3) Publishing the real emulator DNS trap memo matches immediately as #1!
        propose_memo(self.store, {
            "schema": "llr.memo.v1",
            "id": "emulator-dns-deadlock",
            "workspace": "demo/android",
            "kind": "trap",
            "title": "Android emulator DNS deadlock on network switch",
            "when": "Switching host Wi-Fi networks causes emulator no network or paywall timeout",
            "rule": "Turn private_dns_mode off, stop orphan netsimd, and pass active host nameserver.",
            "trap": "Orphan netsimd keeps forwarding DNS to stale router gateway.",
            "tags": ["emulator", "dns", "netsimd", "paywall", "network"],
            "acquisition_tokens": 22_000,
            "verification": {
                "method": "incident_fix",
                "summary": "Verified across host Wi-Fi transitions",
                "anchors": [{
                    "path": "Initializer.kt",
                    "sha256": file_digest(self.anchor_file),
                    "symbols": ["Initializer"],
                }],
            },
        }, expected_version=0, approve=True)

        hit_dns = search(
            self.store, self.android_repo,
            "emulator simulator DNS no network paywall",
            "sess-salience-3",
            actual={"platform": "android"},
        )
        self.assertEqual(hit_dns["status"], "FOUND")
        self.assertEqual([m["id"] for m in hit_dns["matches"]], ["emulator-dns-deadlock"])

    def test_human_friendly_titles_for_sessions_and_knowledge_items(self):
        # 1) Codex wrapper & ADO PR/Bug URL compaction in _clean_task_title
        codex_raw = (
            "# Files mentioned by the user\n- /tmp/foo.kt\n"
            "## My request for Codex:\n"
            "https://dev.azure.com/org/proj/_git/repo/pullrequest/6092968 pipeline fail fix一下"
        )
        self.assertEqual(_clean_task_title(codex_raw), "PR #6092968 pipeline fail fix一下")

        # 2) Machine-generated UI acceptance statement turns into human-readable Chinese summary
        raw_stmt = (
            "In this recorded run, the unique enabled UI node "
            "com.example.app:id/nav_bottom_bar was observed before and after app restart."
        )
        self.assertEqual(
            humanize_knowledge_title(None, raw_stmt, "acceptance-1"),
            "UI 节点实测校验：nav_bottom_bar 启动前后唯一且可用",
        )

        # 3) Memo authoring rejects bare URL or raw predicate dump as title
        with self.assertRaises(RuntimeErrorBase):
            propose_memo(self.store, {
                "schema": "llr.memo.v1",
                "id": "bad-url-title",
                "workspace": "demo/android",
                "kind": "trap",
                "title": "https://example.com/raw/url",
                "when": "When testing",
                "rule": "Use human summary title",
                "trap": "Unreadable URL title",
                "verification": {
                    "method": "incident_fix",
                    "summary": "Checked",
                    "anchors": [{"path": "Initializer.kt", "sha256": file_digest(self.anchor_file)}],
                },
            }, expected_version=0, approve=True)

        # 4) Curated session display_title persists across subsequent short follow-up prompts
        register_live_session(self.store, "sess-curated-1", "copilot", str(self.android_repo), "初始输入")
        set_session_display_title(
            self.store, "sess-curated-1",
            "Android 模拟器没网：原因系残留旧 netsimd 与私人 DNS 死锁",
        )
        register_live_session(self.store, "sess-curated-1", "copilot", str(self.android_repo), "继续", state="active")
        snap = menubar_snapshot(self.store)
        matched_sess = next(s for s in snap["live_sessions"] if s["session"] == "sess-curated-1")
        self.assertEqual(
            matched_sess["title"],
            "Android 模拟器没网：原因系残留旧 netsimd 与私人 DNS 死锁",
        )

    def test_recent_activity_folds_same_session_subject_burst_across_events(self):
        # Simulate a single reuse turn emitting retrieved -> selected -> executed -> verified_success
        # across a minute boundary, plus a later reuse >5m later, a second session, and a training run.
        rows = [
            ("ev-1", "demo/android", "solution", "cfg-check", 1, "", "retrieved",
             "sess-reuse-1", "search", "", "2026-11-25T12:53:30+00:00"),
            ("ev-2", "demo/android", "solution", "cfg-check", 1, "", "selected",
             "sess-reuse-1", "route", "", "2026-11-25T12:53:54+00:00"),
            ("ev-3", "demo/android", "solution", "cfg-check", 1, "", "executed",
             "sess-reuse-1", "run-1", "", "2026-11-25T12:54:34.430+00:00"),
            ("ev-4", "demo/android", "solution", "cfg-check", 1, "", "verified_success",
             "sess-reuse-1", "run-1", "", "2026-11-25T12:54:34.434+00:00"),
            # Same session reusing again 10 minutes later should remain a separate card
            ("ev-5", "demo/android", "solution", "cfg-check", 1, "", "executed",
             "sess-reuse-1", "run-2", "", "2026-11-25T13:05:00+00:00"),
            # Different session should remain a separate card
            ("ev-6", "demo/android", "solution", "cfg-check", 1, "", "selected",
             "sess-reuse-2", "route", "", "2026-11-25T12:54:10+00:00"),
            # Training session prefers verified_success (验证沉淀)
            ("ev-7", "demo/android", "solution", "cfg-check", 1, "", "executed",
             "training", "train-1", "", "2026-11-25T12:00:00.000+00:00"),
            ("ev-8", "demo/android", "solution", "cfg-check", 1, "", "verified_success",
             "training", "train-1", "", "2026-11-25T12:00:00.005+00:00"),
        ]
        with self.store.transaction():
            self.store.db.executemany(
                "INSERT INTO memory_events "
                "(id,workspace,kind,subject,version,case_key,event,session,source,reason,occurred_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                rows,
            )

        snap = menubar_snapshot(self.store)
        feed = [item for item in snap["recent_activity"] if item["subject"] == "cfg-check"]
        self.assertEqual(len(feed), 4)

        # Newest: 13:05 reuse in sess-reuse-1
        self.assertEqual(feed[0]["session_short"], "#sess-reu")
        self.assertEqual(feed[0]["action"], "零模型执行")
        self.assertEqual(feed[0]["merged_count"], 1)

        # Next: 12:53:30..12:54:34.434 burst in sess-reuse-1 folded into ONE 零模型执行 card
        self.assertEqual(feed[1]["occurred_at"], "2026-11-25T12:54:34.434+00:00")
        self.assertEqual(feed[1]["action"], "零模型执行")
        self.assertEqual(feed[1]["event_type"], "hit")
        self.assertEqual(feed[1]["merged_count"], 4)

        # Next: sess-reuse-2 remains separate
        self.assertEqual(feed[2]["action"], "路由匹配")
        self.assertEqual(feed[2]["merged_count"], 1)

        # Oldest: training session folds executed+verified_success into 验证沉淀
        self.assertEqual(feed[3]["action"], "验证沉淀")
        self.assertEqual(feed[3]["event_type"], "learned")
        self.assertEqual(feed[3]["merged_count"], 2)

    def test_update_noomesh_handles_dirty_up_to_date_and_fast_forward(self):
        import os
        import subprocess
        from unittest import mock
        from local_learning_runtime.menubar import update_noomesh

        git_env = dict(os.environ, GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="t@example.com",
                       GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="t@example.com")
        origin = self.root / "origin.git"
        work = self.root / "work-repo"
        pusher = self.root / "pusher-repo"
        subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(origin), str(work)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "checkout", "-b", "main"], check=True, capture_output=True)
        (work / "README.md").write_text("v1\n")
        subprocess.run(["git", "-C", str(work), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "v1"], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True, capture_output=True)

        # 1) Already up-to-date
        res_ok = update_noomesh(self.store.home, approve=True, repo_root=work, rebuild_menubar=False)
        self.assertEqual(res_ok["status"], "UP_TO_DATE")
        self.assertEqual(res_ok["commits_pulled"], 0)

        # 2) Dirty worktree is refused safely without discarding edits
        (work / "README.md").write_text("local edit\n")
        res_dirty = update_noomesh(self.store.home, approve=True, repo_root=work, rebuild_menubar=False)
        self.assertEqual(res_dirty["status"], "DIRTY_WORKTREE")
        (work / "README.md").write_text("v1\n")

        # 3) Push a new commit from another clone and fast-forward update cleanly
        subprocess.run(["git", "clone", str(origin), str(pusher)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(pusher), "checkout", "main"], check=True, capture_output=True)
        (pusher / "README.md").write_text("v2\n")
        subprocess.run(["git", "-C", str(pusher), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(pusher), "commit", "-m", "v2"], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", str(pusher), "push", "origin", "main"], check=True, capture_output=True)

        orig_run = subprocess.run
        def fake_run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and len(cmd) >= 3 and cmd[1:3] == ["-m", "pip"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return orig_run(cmd, *args, **kwargs)
        with mock.patch("local_learning_runtime.menubar.subprocess.run", side_effect=fake_run), \
             mock.patch("local_learning_runtime.host.stop_host"), \
             mock.patch("local_learning_runtime.host.ensure_host"):
            res_upd = update_noomesh(self.store.home, approve=True, repo_root=work, rebuild_menubar=False)
        self.assertEqual(res_upd["status"], "UPDATED")
        self.assertEqual(res_upd["commits_pulled"], 1)
        self.assertNotEqual(res_upd["before_sha"], res_upd["after_sha"])
        self.assertEqual((work / "README.md").read_text(), "v2\n")

    def test_update_noomesh_switches_non_main_branch_to_main_before_updating(self):
        import os
        import subprocess
        from unittest import mock
        from local_learning_runtime.menubar import update_noomesh

        git_env = dict(os.environ, GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="t@example.com",
                       GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="t@example.com")
        origin = self.root / "origin-switch.git"
        work = self.root / "work-switch"
        pusher = self.root / "pusher-switch"
        subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(origin), str(work)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "checkout", "-b", "main"], check=True, capture_output=True)
        (work / "README.md").write_text("v1\n")
        subprocess.run(["git", "-C", str(work), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "v1"], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True, capture_output=True)

        # Create a feature branch whose upstream is later pruned/gone
        subprocess.run(["git", "-C", str(work), "checkout", "-b", "feat/old-pr"], check=True, capture_output=True)
        (work / "FEATURE.txt").write_text("wip\n")
        subprocess.run(["git", "-C", str(work), "add", "FEATURE.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "feat"], check=True, capture_output=True, env=git_env)

        # Dirty worktree on non-main branch must still be refused without switching branches
        (work / "FEATURE.txt").write_text("dirty\n")
        res_dirty = update_noomesh(self.store.home, approve=True, repo_root=work, rebuild_menubar=False)
        self.assertEqual(res_dirty["status"], "DIRTY_WORKTREE")
        cur_branch = subprocess.run(
            ["git", "-C", str(work), "rev-parse", "--abbrev-ref", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        self.assertEqual(cur_branch, "feat/old-pr")
        (work / "FEATURE.txt").write_text("wip\n")

        # Push v2 to origin/main from another clone
        subprocess.run(["git", "clone", str(origin), str(pusher)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(pusher), "checkout", "main"], check=True, capture_output=True)
        (pusher / "README.md").write_text("v2\n")
        subprocess.run(["git", "-C", str(pusher), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(pusher), "commit", "-m", "v2"], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", str(pusher), "push", "origin", "main"], check=True, capture_output=True)

        orig_run = subprocess.run
        def fake_run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and len(cmd) >= 3 and cmd[1:3] == ["-m", "pip"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return orig_run(cmd, *args, **kwargs)

        # 1) Non-main branch with existing local main -> checks out main and fast-forwards
        with mock.patch("local_learning_runtime.menubar.subprocess.run", side_effect=fake_run), \
             mock.patch("local_learning_runtime.host.stop_host") as mock_stop, \
             mock.patch("local_learning_runtime.host.ensure_host") as mock_ensure:
            res = update_noomesh(self.store.home, approve=True, repo_root=work, rebuild_menubar=False)
        self.assertEqual(res["status"], "UPDATED")
        self.assertEqual(res["branch"], "main")
        self.assertEqual(res["switched_from_branch"], "feat/old-pr")
        self.assertEqual(res["commits_pulled"], 1)
        self.assertTrue(res["host_restarted"])
        self.assertIn("切换至 main", res["message"])
        self.assertEqual((work / "README.md").read_text(), "v2\n")
        mock_stop.assert_called_once()
        mock_ensure.assert_called_once()

        # 2) Non-main branch when local main is already up-to-date with origin/main -> switches to main and still marks UPDATED
        subprocess.run(["git", "-C", str(work), "checkout", "feat/old-pr"], check=True, capture_output=True)
        with mock.patch("local_learning_runtime.menubar.subprocess.run", side_effect=fake_run), \
             mock.patch("local_learning_runtime.host.stop_host") as mock_stop2, \
             mock.patch("local_learning_runtime.host.ensure_host") as mock_ensure2:
            res2 = update_noomesh(self.store.home, approve=True, repo_root=work, rebuild_menubar=False)
        self.assertEqual(res2["status"], "UPDATED")
        self.assertEqual(res2["branch"], "main")
        self.assertEqual(res2["switched_from_branch"], "feat/old-pr")
        self.assertEqual(res2["commits_pulled"], 0)
        self.assertNotEqual(res2["before_sha"], res2["after_sha"])
        self.assertTrue(res2["host_restarted"])
        mock_stop2.assert_called_once()
        mock_ensure2.assert_called_once()

        # 3) Non-main branch when local main branch does not exist -> creates tracking main from origin/main
        subprocess.run(["git", "-C", str(work), "checkout", "feat/old-pr"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "branch", "-D", "main"], check=True, capture_output=True)
        with mock.patch("local_learning_runtime.menubar.subprocess.run", side_effect=fake_run), \
             mock.patch("local_learning_runtime.host.stop_host"), \
             mock.patch("local_learning_runtime.host.ensure_host"):
            res3 = update_noomesh(self.store.home, approve=True, repo_root=work, rebuild_menubar=False)
        self.assertEqual(res3["status"], "UPDATED")
        self.assertEqual(res3["branch"], "main")
        self.assertEqual(res3["switched_from_branch"], "feat/old-pr")
        self.assertEqual((work / "README.md").read_text(), "v2\n")

    def test_hook_auto_settles_investigation_time_like_gas_gauge(self):
        from datetime import datetime, timezone

        def iso_at(sec: int) -> str:
            return datetime.fromtimestamp(1_700_000_000 + sec, tz=timezone.utc).isoformat()

        # 1) Session A discovers the DNS deadlock over 420s of active Hook work and publishes a Memo.
        with patch("local_learning_runtime.clients.now", side_effect=[iso_at(0), iso_at(180), iso_at(360), iso_at(420), iso_at(420)]):
            hook(self.store, "copilot", "userPromptSubmitted", {
                "sessionId": "sess-discover-dns",
                "cwd": str(self.android_repo),
                "prompt": "Emulator paywall has no network after Wi-Fi switch",
                "timestamp": 1,
            })
            hook(self.store, "copilot", "postToolUse", {
                "sessionId": "sess-discover-dns",
                "cwd": str(self.android_repo),
                "toolName": "view",
                "toolResult": {"resultType": "success", "textResultForLlm": "ok"},
                "timestamp": 2,
            })
            hook(self.store, "copilot", "postToolUse", {
                "sessionId": "sess-discover-dns",
                "cwd": str(self.android_repo),
                "toolName": "bash",
                "toolResult": {"resultType": "success", "textResultForLlm": "ok"},
                "timestamp": 3,
            })

        with patch("local_learning_runtime.memos.now", return_value=iso_at(410)), \
             patch("local_learning_runtime.lifecycle.now", return_value=iso_at(410)):
            propose_memo(self.store, {
                "schema": "llr.memo.v1",
                "id": "emulator-dns-deadlock",
                "workspace": "demo/android",
                "kind": "trap",
                "title": "Android emulator DNS deadlock on Wi-Fi switch",
                "when": "Switching host Wi-Fi leaves emulator offline with private DNS deadlock",
                "rule": "Turn private_dns_mode off, stop orphan netsimd, and pass active nameserver.",
                "trap": "Orphan netsimd keeps forwarding DNS to stale router gateway.",
                "tags": ["emulator", "dns", "netsimd", "paywall"],
                "verification": {
                    "method": "incident_fix",
                    "summary": "Verified on emulator",
                    "anchors": [{
                        "path": "Initializer.kt",
                        "sha256": file_digest(self.anchor_file),
                        "symbols": ["Initializer"],
                    }],
                },
            }, expected_version=0, approve=True, session="sess-discover-dns")

        with patch("local_learning_runtime.clients.now", return_value=iso_at(420)):
            hook(self.store, "copilot", "agentStop", {
                "sessionId": "sess-discover-dns",
                "cwd": str(self.android_repo),
                "timestamp": 4,
            })

        # Authoring session alone has 0 reuses so far.
        self.assertEqual(menubar_snapshot(self.store)["investigation_time"]["compared"], 0)

        # 2) Session B hits the Memo via search at +15s, starts editing at +35s, and finishes build at +260s.
        #    Auto-timing must stop the diagnosis clock at the edit (+35s), NOT include the +225s build!
        with patch("local_learning_runtime.clients.now", return_value=iso_at(1000)), \
             patch("local_learning_runtime.learning.now", return_value=iso_at(1000)):
            hook(self.store, "copilot", "userPromptSubmitted", {
                "sessionId": "sess-reuse-dns",
                "cwd": str(self.android_repo),
                "prompt": "Fix emulator DNS paywall timeout after switching Wi-Fi",
                "timestamp": 10,
            })
        with patch("local_learning_runtime.learning.now", return_value=iso_at(1015)), \
             patch("local_learning_runtime.lifecycle.now", return_value=iso_at(1015)):
            hit = search(
                self.store, self.android_repo,
                "emulator DNS netsimd paywall deadlock",
                "sess-reuse-dns",
                actual={"platform": "android"},
            )
            self.assertEqual(hit["matches"][0]["id"], "emulator-dns-deadlock")
        with patch("local_learning_runtime.clients.now", return_value=iso_at(1035)), \
             patch("local_learning_runtime.learning.now", return_value=iso_at(1035)):
            hook(self.store, "copilot", "postToolUse", {
                "sessionId": "sess-reuse-dns",
                "cwd": str(self.android_repo),
                "toolName": "edit",
                "toolResult": {"resultType": "success", "textResultForLlm": "patched"},
                "timestamp": 11,
            })
        with patch("local_learning_runtime.clients.now", return_value=iso_at(1260)):
            hook(self.store, "copilot", "agentStop", {
                "sessionId": "sess-reuse-dns",
                "cwd": str(self.android_repo),
                "timestamp": 12,
            })

        snap_now = menubar_snapshot(self.store)
        summary = snap_now["investigation_time"]
        tg = snap_now["time_gauge"]
        self.assertEqual(summary["compared"], 1)
        self.assertEqual(summary["unknown"], 0)
        # Both discovery (360s..410s capped by receipts = 410_000ms) and reuse diagnosis (35_000ms) are timed!
        self.assertIsNotNone(summary["timed_net_ms"])
        self.assertGreater(summary["timed_net_ms"], 300_000)
        self.assertEqual(tg["compared"], 1)
        self.assertGreater(tg["speedup_multiple"], 5.0)
        self.assertGreater(tg["fill_ratio"], 0.06)
        self.assertTrue(tg["total_net_formatted"].endswith("分"))
        rows = time_report(self.store)["records"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["active_ms"], 35_000)
        self.assertTrue(rows[0]["proof"].startswith("hook:"))

    def test_feishu_snapshot_keeps_pairing_secrets_private_and_teams_independent(self):
        from local_learning_runtime.feishu import configure_feishu, pair_feishu, read_config

        state = menubar_snapshot(self.store)["host"]["feishu"]
        self.assertFalse(state["enabled"])
        self.assertFalse(state["paired"])
        configure_feishu(self.store, True, app_id="cli_demo", app_secret="private-token", enabled=True)
        ticket = pair_feishu(self.store, True)
        cfg = read_config(self.store.home)
        with patch("local_learning_runtime.feishu.sdk_available", return_value=True):
            host = menubar_snapshot(self.store)["host"]
        self.assertTrue(host["feishu"]["enabled"])
        self.assertFalse(host["feishu"]["paired"])
        self.assertEqual(host["feishu"]["app_id"], "cli_demo")
        self.assertEqual(host["feishu"]["approval_mode"], "manual")
        self.assertEqual(host["feishu"]["status"], "connecting")
        self.assertFalse(host["teams_connected"])
        for value in (cfg["app_secret"], ticket["code"], cfg["pair"]["hash"], cfg["connection"]):
            self.assertNotIn(value, json.dumps(host["feishu"]))
        self.assertEqual(cfg, read_config(self.store.home))
        configure_feishu(self.store, True, enabled=False)
        self.assertEqual(menubar_snapshot(self.store)["host"]["feishu"]["status"], "disabled")

    def test_host_snapshot_reports_teams_connected_private_ip_pause_and_override(self):
        from local_learning_runtime.cli import dispatch, parser
        from local_learning_runtime.inbox import configure_inbox, poll_proactive_inbox
        from local_learning_runtime.notifier import configure_notifier, maybe_notify_mission
        from local_learning_runtime.relay import configure_relay, send_interactive_relay

        host0 = menubar_snapshot(self.store)["host"]
        self.assertFalse(host0["teams_connected"])
        self.assertFalse(host0["teams_configured"])
        self.assertFalse(host0["teams_paused_private_ip"])
        self.assertFalse(host0["teams_relay"])
        self.assertFalse(host0["teams_inbox"])
        self.assertFalse(host0["teams_notify"])

        cloud_relay_url = (
            "https://example.api.powerplatform.com/powerautomate/automations/direct/"
            "workflows/abc/triggers/manual/paths/invoke"
        )
        cloud_inbox_url = (
            "https://example.api.powerplatform.com/powerautomate/automations/direct/"
            "workflows/reader/triggers/manual/paths/invoke"
        )
        configure_relay(
            self.store,
            approve=True,
            webhook_url=cloud_relay_url,
            environment_id="env-1",
            flow_id="flow-1",
            away_only=False,
            away_idle_seconds=45,
        )
        configure_inbox(
            self.store,
            approve=True,
            reader_url=cloud_inbox_url,
            poll_seconds=6,
        )
        configure_notifier(
            self.store,
            approve=True,
            webhook_url=cloud_relay_url,
            min_duration_seconds=30,
        )

        # 1) On router/home private IP (no public IP), all cloud Teams channels auto-pause by default
        with patch("local_learning_runtime.notifier.detect_local_network", return_value={
            "local_ip": "192.168.110.157",
            "has_public_ip": False,
            "is_private_lan": True,
        }):
            host_priv = menubar_snapshot(self.store)["host"]
            self.assertTrue(host_priv["teams_configured"])
            self.assertTrue(host_priv["teams_relay_configured"])
            self.assertTrue(host_priv["teams_inbox_configured"])
            self.assertTrue(host_priv["teams_notify_configured"])
            self.assertTrue(host_priv["teams_paused_private_ip"])
            self.assertFalse(host_priv["teams_connected"])
            self.assertFalse(host_priv["teams_relay"])
            self.assertFalse(host_priv["teams_inbox"])
            self.assertFalse(host_priv["teams_notify"])
            self.assertEqual(host_priv["teams_local_ip"], "192.168.110.157")
            self.assertIn("无公网 IP", host_priv["teams_pause_reason"])
            self.assertIn("Private 隧道", host_priv["teams_pause_reason"])

            # Verify runtime execution of inbox poll, relay send, and mission notifier are all blocked cleanly
            self.assertEqual(poll_proactive_inbox(self.store)["status"], "PAUSED_PRIVATE_NETWORK")
            self.assertEqual(
                send_interactive_relay(self.store, "s1", "Done", "Summary")["status"],
                "PAUSED_PRIVATE_NETWORK",
            )
            self.assertEqual(
                maybe_notify_mission(self.store, "nonexistent", sync=True)["status"],
                "PAUSED_PRIVATE_NETWORK",
            )

            # 2) One-click manual override enables Teams channels while behind router NAT
            allow_args = parser().parse_args(["teams-network", "--allow-private-ip", "--approve"])
            dispatch(self.store, allow_args)
            host_forced = menubar_snapshot(self.store)["host"]
            self.assertTrue(host_forced["teams_allow_private_network"])
            self.assertFalse(host_forced["teams_paused_private_ip"])
            self.assertTrue(host_forced["teams_connected"])
            self.assertTrue(host_forced["teams_relay"])
            self.assertTrue(host_forced["teams_inbox"])
            self.assertTrue(host_forced["teams_notify"])
            self.assertEqual(host_forced["teams_away_idle_seconds"], 45)
            self.assertIn("demo/android", host_forced["authorized_workspaces"])

            # 3) Restoring auto-pause returns to paused state without losing saved channel configs
            pause_args = parser().parse_args(["teams-network", "--auto-pause-private-ip", "--approve"])
            dispatch(self.store, pause_args)
            host_restored = menubar_snapshot(self.store)["host"]
            self.assertFalse(host_restored["teams_allow_private_network"])
            self.assertTrue(host_restored["teams_paused_private_ip"])
            self.assertFalse(host_restored["teams_connected"])
            self.assertTrue(host_restored["teams_configured"])

        # 4) On a public routable IP, Teams connects automatically without requiring override
        with patch("local_learning_runtime.notifier.detect_local_network", return_value={
            "local_ip": "20.190.151.10",
            "has_public_ip": True,
            "is_private_lan": False,
        }):
            host_pub = menubar_snapshot(self.store)["host"]
            self.assertFalse(host_pub["teams_paused_private_ip"])
            self.assertTrue(host_pub["teams_connected"])
            self.assertTrue(host_pub["teams_relay"])
            self.assertFalse(host_pub["teams_away_only"])

        # 5) Disabling all channels drops teams_configured and teams_paused_private_ip back to False
        configure_relay(self.store, approve=True, enabled=False)
        configure_inbox(self.store, approve=True, enabled=False)
        configure_notifier(self.store, approve=True, enabled=False)
        host2 = menubar_snapshot(self.store)["host"]
        self.assertFalse(host2["teams_connected"])
        self.assertFalse(host2["teams_configured"])
        self.assertFalse(host2["teams_paused_private_ip"])
        self.assertFalse(host2["teams_relay"])

    def test_host_snapshot_reports_auto_dream_toggle_and_metadata(self):
        from local_learning_runtime.cli import dispatch, parser

        host_on = menubar_snapshot(self.store)["host"]
        self.assertTrue(host_on["auto_dream"])
        self.assertEqual(host_on["dream_interval_seconds"], 43200)
        self.assertEqual(host_on["last_dream_ago"], "尚无记录")
        self.assertIn("demo/android", host_on["authorized_workspaces"])

        # Toggle auto-dream off without repeating --workspace flags
        off_args = parser().parse_args(["authorize-local", "--no-auto-dream-source", "--approve"])
        dispatch(self.store, off_args)
        host_off = menubar_snapshot(self.store)["host"]
        self.assertFalse(host_off["auto_dream"])
        self.assertIn("demo/android", host_off["authorized_workspaces"])

        # Toggle auto-dream back on
        on_args = parser().parse_args(["authorize-local", "--auto-dream-source", "--approve"])
        dispatch(self.store, on_args)
        host_back = menubar_snapshot(self.store)["host"]
        self.assertTrue(host_back["auto_dream"])

    def test_menubar_workspace_add_lights_up_first_handles_duplicates_and_collisions(self):
        fresh_home = self.root / "fresh-state"
        fresh_store = Store(fresh_home)
        try:
            snap0 = menubar_snapshot(fresh_store)
            self.assertEqual(snap0["totals"]["workspaces"], 0)
            self.assertEqual(snap0["workspaces"], [])

            # 1) First folder drop lights up the workspace ("已点亮工作区：...") and auto-detects Android
            team_a_app = self.root / "team-a" / "mobile-app"
            (team_a_app / "app" / "src" / "main").mkdir(parents=True)
            (team_a_app / "app" / "src" / "main" / "AndroidManifest.xml").write_text("<manifest/>")
            fresh_store.close()

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc1 = main(["--home", str(fresh_home), "menubar-workspace-add", "--root", str(team_a_app), "--approve"])
            self.assertEqual(rc1, 0)
            out1 = json.loads(buf.getvalue())
            self.assertEqual(out1["status"], "ADDED")
            self.assertEqual(out1["total_workspaces"], 1)
            self.assertIn("已点亮工作区：mobile-app/android", out1["message"])

            # 2) Dropping the same folder again is idempotent
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = main(["--home", str(fresh_home), "menubar-workspace-add", "--root", str(team_a_app), "--approve"])
            self.assertEqual(rc2, 0)
            out2 = json.loads(buf2.getvalue())
            self.assertEqual(out2["status"], "ALREADY_REGISTERED")
            self.assertEqual(out2["total_workspaces"], 1)

            # 3) Dropping another checkout with the same leaf folder name disambiguates cleanly
            team_b_app = self.root / "team-b" / "mobile-app"
            (team_b_app / "app" / "src" / "main").mkdir(parents=True)
            (team_b_app / "app" / "src" / "main" / "AndroidManifest.xml").write_text("<manifest/>")
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = main(["--home", str(fresh_home), "menubar-workspace-add", "--root", str(team_b_app), "--approve"])
            self.assertEqual(rc3, 0)
            out3 = json.loads(buf3.getvalue())
            self.assertEqual(out3["status"], "ADDED")
            self.assertEqual(out3["added"][0]["workspace"], "team-b-mobile-app/android")
            self.assertEqual(out3["total_workspaces"], 2)

            # 4) Dropping a regular file returns structured FAILED (exit code 2) for toast display
            some_file = team_a_app / "README.md"
            some_file.write_text("hi\n")
            buf4 = io.StringIO()
            with redirect_stdout(buf4):
                rc4 = main(["--home", str(fresh_home), "menubar-workspace-add", "--root", str(some_file), "--approve"])
            self.assertEqual(rc4, 2)
            out4 = json.loads(buf4.getvalue())
            self.assertEqual(out4["status"], "FAILED")
            self.assertIn("请拖入项目文件夹", out4["message"])

            fresh_store = Store(fresh_home)
            snap_after = menubar_snapshot(fresh_store)
            self.assertEqual(snap_after["totals"]["workspaces"], 2)
            ws_ids = [w["id"] for w in snap_after["workspaces"]]
            self.assertIn("mobile-app/android", ws_ids)
            self.assertIn("team-b-mobile-app/android", ws_ids)
            self.assertTrue(all(w["authorized"] and w["exists"] for w in snap_after["workspaces"]))
        finally:
            fresh_store.close()

    def test_menubar_snapshot_surfaces_noop_auto_dream_pass_timestamp(self):
        from local_learning_runtime.core import canonical, now

        ts = now()
        with self.store.transaction():
            self.store.db.execute(
                "INSERT INTO client_receipts VALUES (?,?,?,?,?,?,?)",
                ("r-autodream-noop", "host-idle", "host-idle", "autoDreamPass",
                 "sample/android", canonical({"reanchored": 0, "theme_repairs": 0}), ts),
            )
        snap = menubar_snapshot(self.store)
        self.assertEqual(snap["host"]["last_dream_at"], ts)
        self.assertNotEqual(snap["host"]["last_dream_ago"], "尚无记录")

    def test_menubar_snapshot_surfaces_autonomous_learning_dpo_candidates_and_watchlist(self):
        from local_learning_runtime.dpo_metabolism import synthesize_rulepack_candidates
        from local_learning_runtime.learning import authorize
        from local_learning_runtime.repo_post_training import (
            extract_dpo_pair_from_hunks,
            ingest_preference_pairs,
        )
        from local_learning_runtime.self_pr_retrospect import watch_self_pull_request

        authorize(self.store, ["demo/android"], True)
        pairs = [
            extract_dpo_pair_from_hunks(
                f"gh-pr-{i}",
                "app/src/main/java/Demo.kt",
                f"Do not call GlobalScope.launch directly in Demo (PR {i}); use viewModelScope.",
                line=10,
                rejected_snippet=f"GlobalScope.launch {{ run{i}() }}",
                chosen_snippet=f"viewModelScope.launch {{ run{i}() }}",
                origin="self_pr_rework" if i == 1 else "team_pr",
                completed_at=f"2026-12-2{i}T00:00:00Z",
            )
            for i in range(1, 4)
        ]
        ingest_preference_pairs(
            self.store,
            "demo/android",
            {"schema": "llr.preference_pair_batch.v1", "pairs": pairs},
            approve=True,
        )
        synthesize_rulepack_candidates(self.store, "demo/android", min_support_prs=3, apply=True)
        watch_self_pull_request(self.store, "demo/android", "github.com/acme/demo", 55, initial_head_sha="a" * 40)

        snap = menubar_snapshot(self.store)
        auto = snap["autonomous_learning"]
        self.assertEqual(auto["dpo_active_total"], 3)
        self.assertEqual(auto["dpo_self_rework_total"], 1)
        self.assertGreaterEqual(auto["pending_candidates_total"], 1)
        self.assertEqual(auto["open_watched_prs_total"], 1)
        self.assertEqual(auto["watched_prs"][0]["pr_number"], 55)
        self.assertTrue(auto["pending_candidates"][0]["spec_sha256"])
        self.assertEqual(auto["pending_candidates"][0]["rule_kind"], "forbidden_pattern_in_layer")
        self.assertIn("GlobalScope", auto["pending_candidates"][0]["rule_pattern"])
        self.assertTrue(auto["pending_candidates"][0]["layer_paths"])
        self.assertEqual(auto["recent_pairs_24h"], 3)
        self.assertEqual(len(auto["recent_pairs_preview"]), 3)
        self.assertTrue(auto["recent_pairs_preview"][0]["has_code_contrast"])
        self.assertIn("indexed_files_total", auto)
        self.assertIn("module_priors_total", auto)

        # Verify What We Learned (`learning-home`) surfaces all 3 repo-understanding pillars & today's PR contrasts!
        from local_learning_runtime.cli import dispatch, parser
        from local_learning_runtime.repo_post_training import summarize_review_critique
        self.assertEqual(
            summarize_review_critique("### ⚠️ MAJOR · `logic` · **Blocking** Avoid GlobalScope.launch** > detail"),
            "Avoid GlobalScope.launch",
        )
        lh_args = parser().parse_args(["--home", str(self.store.home), "learning-home", "--workspace", "demo/android", "--days", "1"])
        lh = dispatch(self.store, lh_args)
        rl = lh["repo_learning"]
        self.assertEqual(rl["pillars"]["active_pairs_total"], 3)
        self.assertEqual(rl["pillars"]["recent_pairs_count"], 3)
        self.assertEqual(rl["pillars"]["recent_prs_count"], 3)
        self.assertEqual(rl["pillars"]["self_rework_total"], 1)
        self.assertEqual(len(rl["recent_pairs"]), 3)
        self.assertTrue(all(p["has_code_contrast"] for p in rl["recent_pairs"]))
        self.assertTrue(all("GlobalScope.launch" in p["rejected_snippet"] for p in rl["recent_pairs"]))
        self.assertTrue(all("viewModelScope.launch" in p["chosen_snippet"] for p in rl["recent_pairs"]))

        # When a workspace has 0 new Memos today but newly harvested PR contrasts, headline reflects PR contrasts!
        ios_dir = self.root / "ios-pr-only"
        ios_dir.mkdir()
        self.store.register("demo-pr/ios", ios_dir, "ios")
        authorize(self.store, ["demo/android", "demo-pr/ios"], True)
        ingest_preference_pairs(
            self.store,
            "demo-pr/ios",
            {"schema": "llr.preference_pair_batch.v1", "pairs": [
                extract_dpo_pair_from_hunks(
                    "ado-pr-9001", "Sources/App.swift",
                    "Avoid DispatchQueue.main.sync in MainActor context.",
                    rejected_snippet="DispatchQueue.main.sync { update() }",
                    chosen_snippet="await MainActor.run { update() }",
                ),
            ]},
            approve=True,
        )
        lh_ios = dispatch(
            self.store,
            parser().parse_args(["--home", str(self.store.home), "learning-home", "--workspace", "demo-pr/ios", "--days", "1"]),
        )
        self.assertEqual(lh_ios["count"], 0)
        self.assertIn("自动学到 1 条 PR 评审对照（来自 1 个 PR）", lh_ios["headline"])

        ws_entry = next(w for w in snap["workspaces"] if w["id"] == "demo/android")
        self.assertEqual(ws_entry["dpo_active"], 3)
        self.assertEqual(ws_entry["dpo_self_rework"], 1)
        self.assertGreaterEqual(ws_entry["pending_rulepack_candidates"], 1)
        self.assertEqual(ws_entry["open_watched_prs"], 1)
        self.assertFalse(ws_entry["pr_collector_enabled"])
        self.assertIn("workspace_evolutions", snap["autonomous_learning"])
        self.assertIn("principles_total", snap["autonomous_learning"])
        self.assertIn("consolidated_fragments_total", snap["autonomous_learning"])

        # Verify file:// screenshot link cleanup and stale >30min active session downgrade
        self.assertEqual(
            _clean_task_title("[Screenshot 2026-12-25 at 23.16.26.png](file:///var/folders/tmp/Screenshot.png)"),
            "附截图对话",
        )
        self.assertEqual(
            _clean_task_title("[Screenshot.png](file:///tmp/a.png) 帮我看下这个报错"),
            "帮我看下这个报错",
        )
        old_ts = (datetime.now(timezone.utc) - timedelta(days=4)).isoformat()
        fresh_hb = datetime.now(timezone.utc).isoformat()
        with self.store.transaction():
            self.store.db.execute(
                "INSERT INTO live_sessions (session, client, workspace, cwd, title, state, updated_at, heartbeat_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("zombie-sess-1", "copilot", "demo/android", str(self.android_repo),
                 "[Shot.png](file:///tmp/Shot.png)", "active", old_ts, fresh_hb),
            )
        snap2 = menubar_snapshot(self.store)
        z = next(s for s in snap2["live_sessions"] if s["session"] == "zombie-sess-1")
        self.assertEqual(z["state"], "idle")
        self.assertEqual(z["title"], "附截图对话")

    def test_probe_turn_tokens_reverse_tail_scan_matches_forward_reference_and_utf8_boundaries(self):
        import time as _time
        from local_learning_runtime.tokens import _probe_turn_tokens_from_file

        def forward_ref(events_file: Path):
            if not events_file.is_file() or events_file.stat().st_size > 32 * 1024 * 1024:
                return None
            turn_tokens = 0
            prev_inp = 0
            saw_usage = False
            with events_file.open("r", encoding="utf-8", errors="ignore") as handle:
                for line in handle:
                    if '"user.message"' in line:
                        try:
                            ev = json.loads(line)
                            if ev.get("type") == "user.message":
                                turn_tokens = 0
                                saw_usage = False
                        except ValueError:
                            continue
                    elif '"session.usage_record"' in line:
                        try:
                            ev = json.loads(line)
                            if ev.get("type") == "session.usage_record":
                                usage = ev.get("data", {}).get("usage", {})
                                inp = int(usage.get("inputTokens", 0) or 0)
                                cached = int(usage.get("cacheReadTokens", 0) or 0)
                                out = int(usage.get("outputTokens", 0) or 0)
                                step_delta = (
                                    max(0, inp - prev_inp)
                                    if (prev_inp > 0 and inp >= prev_inp)
                                    else min(max(0, inp - cached), 24_000)
                                )
                                non_cached = max(0, inp - cached) if cached > 0 else step_delta
                                incremental = min(non_cached, step_delta) + max(0, out)
                                prev_inp = inp
                                turn_tokens += incremental
                                saw_usage = True
                        except (TypeError, ValueError):
                            continue
            return turn_tokens if (saw_usage and 200 <= turn_tokens <= 120_000) else None

        def u_msg(text):
            return json.dumps({"type": "user.message", "data": {"text": text}}, ensure_ascii=False)

        def u_rec(inp, cached, out, note=""):
            return json.dumps({
                "type": "session.usage_record",
                "data": {"note": note, "usage": {"inputTokens": inp, "cacheReadTokens": cached, "outputTokens": out}},
            }, ensure_ascii=False)

        cases = {
            "empty": [],
            "single_turn": [
                u_msg("排查网络问题"),
                u_rec(10_000, 7_000, 400),
            ],
            "multi_turn_prev_inp_and_cjk_chunk_splits": [
                u_msg("第一轮中文问题" * 12),
                u_rec(12_000, 8_000, 500, "第一轮备注" * 15),
                u_msg("第二轮对齐问题，包含超长多字节中文以跨越128字节块边界" * 8),
                u_rec(15_500, 11_000, 650, "步骤一中文说明" * 10),
                u_rec(17_200, 14_000, 320, "步骤二中文说明" * 10),
            ],
            "trailing_user_message_no_usage_yet": [
                u_msg("turn 1"),
                u_rec(8_000, 4_000, 300),
                u_msg("turn 2 waiting"),
            ],
            "no_user_message_at_all": [
                u_rec(5_000, 2_000, 300),
                u_rec(6_500, 4_500, 250),
            ],
        }
        for name, lines in cases.items():
            f = self.root / f"events-{name}.jsonl"
            f.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
            expected = forward_ref(f)
            # Tiny 128-byte chunks force splits right through multi-byte UTF-8 and JSON lines!
            actual = _probe_turn_tokens_from_file(f, chunk_size=128)
            self.assertEqual(actual, expected, f"Mismatch on case {name}: got {actual}, expected {expected}")

        # Large 4 MiB historical log with fresh tail turn: exact match + fast (< 0.25s)
        big = self.root / "events-big.jsonl"
        filler = json.dumps({"type": "tool.execution", "data": {"blob": "x" * 2000}}) + "\n"
        with big.open("w", encoding="utf-8") as fh:
            fh.write(u_msg("old turn") + "\n")
            fh.write(u_rec(20_000, 15_000, 400) + "\n")
            for _ in range(2000):
                fh.write(filler)
            fh.write(u_msg("latest turn") + "\n")
            fh.write(u_rec(22_400, 19_000, 350) + "\n")
        t0 = _time.monotonic()
        big_actual = _probe_turn_tokens_from_file(big)
        elapsed = _time.monotonic() - t0
        self.assertEqual(big_actual, forward_ref(big))
        self.assertLess(elapsed, 0.25)

    def test_live_session_knowledge_uses_real_acquisition_tokens(self):
        from local_learning_runtime.learning import search

        propose_memo(self.store, {
            "schema": "llr.memo.v1",
            "id": "custom-acq-memo",
            "workspace": "demo/android",
            "kind": "rule",
            "title": "Measured token memo: verify exact live session acquisition tokens",
            "when": "Testing live session acquisition_tokens lookup",
            "rule": "Use the 2-tuple (kind, subject) lookup into tok_profiles.",
            "trap": "3-tuple lookup silently drops to fallback_profile.",
            "tags": ["tokens", "measured"],
            "acquisition_tokens": 18_500,
            "verification": {
                "method": "source_symbol_contract",
                "summary": "Verified Initializer.kt",
                "anchors": [{
                    "path": "Initializer.kt",
                    "sha256": file_digest(self.anchor_file),
                }],
            },
        }, expected_version=0, approve=True)

        sid = "sess-real-acq-1234"
        register_live_session(self.store, sid, "copilot", str(self.android_repo), "Check measured tokens", state="active")
        search(self.store, self.android_repo, "Measured token memo live session acquisition", sid)

        snap = menubar_snapshot(self.store)
        live = next(s for s in snap["live_sessions"] if s["session"] == sid)
        used = next(k for k in live["knowledge_used"] if k["subject"] == "custom-acq-memo")
        self.assertEqual(used["acquisition_tokens"], 18_500)

    def test_detect_project_stack_identifies_common_ecosystems(self):
        from local_learning_runtime.discovery import detect_project_stack

        cases = [
            ("pyrepo", {"pyproject.toml": "[project]\nname='x'\n"}, "generic", "Python"),
            ("tsrepo", {"tsconfig.json": "{}", "package.json": "{}"}, "generic", "TypeScript"),
            ("noderepo", {"package.json": "{}"}, "generic", "Node.js"),
            ("rustrepo", {"Cargo.toml": "[package]\n"}, "generic", "Rust"),
            ("gorepo", {"go.mod": "module example.com/x\n"}, "generic", "Go"),
            ("swiftrepo", {"Package.swift": "// swift\n"}, "generic", "Swift"),
            ("dotnetrepo", {"App.csproj": "<Project/>\n"}, "generic", ".NET"),
            ("androidrepo", {}, "android", "Android"),
            ("iosrepo", {}, "ios", "iOS"),
            ("plainrepo", {"README.md": "# hi\n"}, "generic", "通用"),
        ]
        for dirname, files, plat, expected in cases:
            d = self.root / dirname
            d.mkdir(exist_ok=True)
            for fname, content in files.items():
                (d / fname).write_text(content, encoding="utf-8")
            self.assertEqual(detect_project_stack(d, plat), expected, msg=dirname)

    def test_auto_discover_rejects_temp_dirs_and_lights_up_active_git_repos(self):
        from unittest.mock import patch
        from local_learning_runtime.clients import hook
        from local_learning_runtime.discovery import observe_active_repo
        from local_learning_runtime.menubar import menubar_add_workspaces, menubar_remove_workspace

        # 1. Temp directory git repos must be rejected by default anti-pollution guard.
        py_repo = self.root / "my-python-tool"
        (py_repo / ".git").mkdir(parents=True)
        (py_repo / "pyproject.toml").write_text("[project]\nname='my-python-tool'\n", encoding="utf-8")
        (py_repo / "app.py").write_text("print('hi')\n", encoding="utf-8")
        self.assertIsNone(observe_active_repo(self.store, py_repo, signal="edit"))

        with patch("local_learning_runtime.discovery._is_temp_or_ephemeral_dir", return_value=False):
            # A repository outside the user-selected scope stays unregistered by default.
            for i in range(2):
                hook(self.store, "copilot", "userPromptSubmitted", {
                    "cwd": str(py_repo), "sessionId": "unscoped", "prompt": "look at this", "timestamp": i})
            self.assertIsNone(observe_active_repo(self.store, py_repo, signal="edit"))
            self.assertIsNone(self.store.db.execute("SELECT id FROM workspaces WHERE root=?",
                                                   (str(py_repo.resolve()),)).fetchone())
            policy = self.store.home / "automation.json"
            policy.write_text(json.dumps(dict(json.loads(policy.read_text()), auto_discover_workspaces=True)))
            # 2. Prompt signal requires >= 2 turns before lighting up.
            hook(self.store, "copilot", "userPromptSubmitted", {
                "cwd": str(py_repo), "sessionId": "s-py-1", "prompt": "check app.py",
            })
            self.assertEqual(self.store.db.execute("SELECT count(*) FROM workspaces WHERE root=?",
                                                   (str(py_repo.resolve()),)).fetchone()[0], 0)

            hook(self.store, "copilot", "userPromptSubmitted", {
                "cwd": str(py_repo), "sessionId": "s-py-1", "prompt": "refactor app.py",
            })
            row = self.store.db.execute("SELECT id FROM workspaces WHERE root=?",
                                        (str(py_repo.resolve()),)).fetchone()
            self.assertIsNotNone(row)
            ws_id = row["id"]
            self.assertEqual(ws_id, "my-python-tool/generic")

            snap = menubar_snapshot(self.store)
            py_ws = next(w for w in snap["workspaces"] if w["id"] == ws_id)
            self.assertEqual(py_ws["stack_label"], "Python")
            self.assertTrue(py_ws["auto_discovered"])
            self.assertTrue(py_ws["authorized"])

            # 3. Cross-repo file edit from an already-registered workspace lights up the edited repo immediately.
            go_repo = self.root / "go-service"
            (go_repo / ".git").mkdir(parents=True)
            (go_repo / "go.mod").write_text("module example.com/svc\n", encoding="utf-8")
            go_main = go_repo / "main.go"
            go_main.write_text("package main\n", encoding="utf-8")
            hook(self.store, "copilot", "postToolUse", {
                "cwd": str(py_repo),
                "sessionId": "s-cross-edit",
                "toolName": "edit",
                "toolArgs": {"path": str(go_main)},
                "toolResult": {"resultType": "success"},
            })
            snap2 = menubar_snapshot(self.store)
            go_ws = next(w for w in snap2["workspaces"] if w["id"] == "go-service/generic")
            self.assertEqual(go_ws["stack_label"], "Go")
            self.assertTrue(go_ws["auto_discovered"])

            # 4. Removing a workspace deletes its DB/policy records and blocks re-auto-discovery.
            rm = menubar_remove_workspace(self.store, "go-service/generic", approve=True)
            self.assertEqual(rm["status"], "REMOVED")
            self.assertTrue(rm["ignored_for_auto_discovery"])
            self.assertIsNone(self.store.db.execute("SELECT 1 FROM workspaces WHERE id=?",
                                                    ("go-service/generic",)).fetchone())
            # Source files on disk remain untouched.
            self.assertTrue(go_main.is_file())
            # Subsequent edit does NOT re-auto-add the dismissed workspace.
            self.assertIsNone(observe_active_repo(self.store, go_main, signal="edit"))

            # 5. Explicitly re-adding via HUD clears the ignore entry.
            readd = menubar_add_workspaces(self.store, [go_repo], approve=True)
            self.assertEqual(readd["status"], "ADDED")
            self.assertIsNotNone(self.store.db.execute("SELECT 1 FROM workspaces WHERE id=?",
                                                       ("go-service/generic",)).fetchone())

            # 6. Removing an unknown workspace returns NOT_FOUND cleanly.
            nf = menubar_remove_workspace(self.store, "missing/generic", approve=True)
            self.assertEqual(nf["status"], "NOT_FOUND")

    def test_menubar_remove_workspace_is_single_transaction_without_vacuum_and_routes_when_host_running(self):
        from unittest.mock import patch
        from local_learning_runtime.cli import main as cli_main
        from local_learning_runtime.menubar import menubar_remove_workspace

        # Verify menubar_remove_workspace passes vacuum=False and delete_workspace_row=True atomically
        repo = self.root / "atomic-rm"
        repo.mkdir()
        self.store.register("atomic-rm/generic", repo, "generic")
        authorize(self.store, ["atomic-rm/generic"], True)
        with patch("local_learning_runtime.learning.forget_workspace", wraps=__import__(
            "local_learning_runtime.learning", fromlist=["forget_workspace"]
        ).forget_workspace) as spy_forget:
            out = menubar_remove_workspace(self.store, "atomic-rm/generic", approve=True)
        self.assertEqual(out["status"], "REMOVED")
        self.assertTrue(spy_forget.called)
        _, kwargs = spy_forget.call_args
        self.assertFalse(kwargs.get("vacuum", True))
        self.assertTrue(kwargs.get("delete_workspace_row", False))
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM workspaces WHERE id='atomic-rm/generic'").fetchone())

        # Verify CLI routes menubar-workspace-remove through Host when Host is online
        with patch("local_learning_runtime.menubar.probe_host_running", return_value={"online": True}), \
                patch("local_learning_runtime.host.call", return_value={"status": "REMOVED"}) as mock_call, \
                patch("sys.stdout", new_callable=__import__("io").StringIO):
            rc = cli_main(["--home", str(self.store.home), "menubar-workspace-remove",
                           "--workspace", "atomic-rm/generic", "--approve"])
        self.assertEqual(rc, 0)
        mock_call.assert_called_once()

    def test_codex_notify_registers_live_session_survives_4h_window_and_install_enables_feature(self):
        from datetime import datetime, timedelta, timezone
        from local_learning_runtime.clients import (
            _ensure_codex_hooks_feature, _has_codex_hooks_feature, hook, install_codex_hooks
        )

        # 1. Codex notify registers live_sessions with input-messages title
        codex_sid = "01a27cae-38f1-78a1-9ce7-8c87a06b6912"
        hook(self.store, "codex", "notify", {
            "thread-id": codex_sid,
            "cwd": str(self.android_repo),
            "input-messages": ["Review PR architecture boundaries"],
        })
        snap = menubar_snapshot(self.store)
        codex_card = next((s for s in snap["live_sessions"] if s["session"] == codex_sid), None)
        self.assertIsNotNone(codex_card)
        self.assertEqual(codex_card["client"], "Codex")
        self.assertIn("Review PR architecture boundaries", codex_card["title"])

        # 2. Codex sessions remain visible after 10 minutes (>90s), while stale Copilot (>90s) expires
        ten_min_ago = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        with self.store.transaction():
            self.store.db.execute(
                "UPDATE live_sessions SET heartbeat_at=? WHERE session=?",
                (ten_min_ago, codex_sid),
            )
            self.store.db.execute(
                "INSERT INTO live_sessions (session,client,cwd,workspace,title,state,heartbeat_at,updated_at,display_title) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                ("stale-copilot-sess", "copilot", str(self.android_repo), "demo/android",
                 "Old VS Code tab", "idle", ten_min_ago, ten_min_ago, ""),
            )
        snap2 = menubar_snapshot(self.store)
        visible_ids = {s["session"] for s in snap2["live_sessions"]}
        self.assertIn(codex_sid, visible_ids)
        self.assertNotIn("stale-copilot-sess", visible_ids)

        # 3. install_codex_hooks automatically sets [features] codex_hooks = true without clobbering existing keys
        codex_profile = self.root / "codex_prof"
        codex_profile.mkdir()
        cfg = codex_profile / "config.toml"
        cfg.write_text("[features]\nstandalone_web_search = true\n\n[desktop]\nfoo = 1\n", encoding="utf-8")
        self.assertFalse(_has_codex_hooks_feature(cfg))
        res = install_codex_hooks(self.store, Path(__file__).resolve().parents[1], codex_profile, True)
        self.assertTrue(res["codex_hooks_feature_enabled"])
        self.assertTrue(res["codex_config_updated"])
        self.assertTrue(_has_codex_hooks_feature(cfg))
        final_cfg = cfg.read_text(encoding="utf-8")
        self.assertIn("standalone_web_search = true", final_cfg)
        self.assertIn("foo = 1", final_cfg)
        # Idempotent second run
        self.assertFalse(_ensure_codex_hooks_feature(cfg))


if __name__ == "__main__":
    unittest.main()
