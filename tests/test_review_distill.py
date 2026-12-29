import json
import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.activity import activity_cooccurrences
from local_learning_runtime.core import Store, file_digest
from local_learning_runtime.learning import authorize, forget_workspace
from local_learning_runtime.mcp import respond
from local_learning_runtime.memos import propose_memo
from local_learning_runtime.repo_reviews import normalize_ado_pr, normalize_github_pr, normalize_pr_bundle
from local_learning_runtime.review_distill import (
    REVIEW_BATCH_SCHEMA,
    audit_change_readiness,
    build_review_checklist,
    classify_review_comment,
    distill_review_lessons,
    evaluate_diff_replay,
    evaluate_walk_forward,
    ingest_review_batch,
    suggest_rulepack_promotions,
    verify_checklist_attestation,
)
from local_learning_runtime.rulepacks import RULEPACK_SCHEMA, set_rulepack


class ReviewDistillTests(unittest.TestCase):
    def test_classifier_keeps_confirmed_edit_feedback_and_drops_noise_and_rejected_comments(self):
        # Confirmed edit comment
        ok = classify_review_comment({
            "id": "1", "author_kind": "human", "status": "fixed", "caused_edit": True,
            "path": "core/Session.kt",
            "text": "Please clear cached state on account switch reset to avoid stale quota banners.",
        })
        self.assertTrue(ok["actionable"])
        self.assertEqual(ok["evidence_strength"], "confirmed_edit")
        self.assertEqual(ok["category"], "invariant_and_lifecycle")

        # Noise / rejected cases must all be excluded
        for bad in (
            {"author_kind": "system", "status": "fixed", "caused_edit": True, "text": "Policy status has been updated"},
            {"author_kind": "bot_noise", "status": "fixed", "caused_edit": True, "text": "Code Ownership Status check"},
            {"author_kind": "human", "status": "wont_fix", "caused_edit": False, "text": "Split this oversized feature into smaller PRs"},
            {"author_kind": "human", "status": "by_design", "caused_edit": False, "text": "We keep legacy behavior intentionally here"},
            {"author_kind": "human", "status": "fixed", "caused_edit": False, "text": "LGTM!"},
            {"author_kind": "human", "status": "active", "caused_edit": False, "text": "Unresolved discussion without any confirmed edit yet"},
        ):
            res = classify_review_comment(bad)
            self.assertFalse(res["actionable"], msg=f"Should reject: {bad}")

    def test_core_review_distill_works_in_non_code_workspace_with_dedup_and_forget(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            docs = base / "product_specs"
            docs.mkdir()
            (docs / "prd.md").write_text("# Quarterly PRD\nLaunch criteria.\n", encoding="utf-8")
            (docs / "metrics.md").write_text("# Success Metrics\nConversion KPI.\n", encoding="utf-8")
            (docs / "secret.env").write_text("API_KEY=secret\n", encoding="utf-8")
            store = Store(base / "state")
            try:
                ws = "product_specs/generic"
                reg = store.register(ws, docs, "generic")
                self.assertEqual(reg["learning_capabilities"], [])  # Non-code workspace!
                authorize(store, [ws], True)

                batch = {
                    "schema": REVIEW_BATCH_SCHEMA,
                    "reviews": [
                        {
                            "review_id": "doc-rev-1", "completed_at": "2026-10-01T10:00:00Z",
                            "title": "Q4 Launch PRD",
                            "artifacts": ["prd.md", "metrics.md", "secret.env"],
                            "comments": [
                                {"id": "c1", "author_kind": "human", "status": "fixed", "caused_edit": True,
                                 "path": "prd.md",
                                 "text": "Always pair launch criteria in prd.md with measurable guardrail metrics in metrics.md."},
                                {"id": "c2", "author_kind": "human", "status": "closed", "caused_edit": False,
                                 "path": "prd.md", "text": "Looks good!"},
                            ],
                        },
                        {
                            "review_id": "doc-rev-2", "completed_at": "2026-10-15T10:00:00Z",
                            "title": "Q1 Expansion PRD",
                            "artifacts": ["prd.md", "metrics.md"],
                            "comments": [
                                {"id": "c3", "author_kind": "human", "status": "fixed", "caused_edit": True,
                                 "path": "prd.md",
                                 "text": "Launch criteria in prd.md again omitted guardrail metrics updates in metrics.md."},
                            ],
                        },
                    ],
                }
                ing = ingest_review_batch(store, ws, batch)
                self.assertEqual(ing["reviews_processed"], 2)
                self.assertEqual(ing["actionable_stored"], 2)
                self.assertEqual(ing["confirmed_edit"], 2)

                # Core companion graph populated with secret.env filtered out!
                co = activity_cooccurrences(store, ws)
                self.assertEqual([e["path"] for e in co["prd.md"]], ["metrics.md"])
                self.assertNotIn("secret.env", co)

                # Clustering groups both recurring reviews into 1 top cluster + 1 Memo candidate!
                dist = distill_review_lessons(store, ws, min_recurrence=2)
                self.assertEqual(len(dist["clusters"]), 1)
                self.assertEqual(dist["clusters"][0]["distinct_reviews"], 2)
                self.assertEqual(len(dist["memo_candidates"]), 1)
                self.assertTrue(dist["memo_candidates"][0]["anchor_exists_locally"])

                # MCP local_review_distill returns the same read-only distillation!
                mcp_res = json.loads(respond(store, {"method": "tools/call", "params": {
                    "name": "local_review_distill",
                    "arguments": {"workspace": ws, "min_recurrence": 2},
                }})["content"][0]["text"])
                self.assertEqual(mcp_res["clusters"][0]["distinct_reviews"], 2)

                # Adding a Verified Memo marks the cluster already covered.
                propose_memo(store, {
                    "schema": "llr.memo.v2", "id": "memo-prd-metrics", "workspace": ws,
                    "kind": "rule", "title": "Launch criteria in prd.md must update guardrail metrics.md",
                    "when": "Editing prd.md launch criteria",
                    "rule": "Always update measurable guardrail metrics in metrics.md alongside prd.md",
                    "trap": "Omitting guardrail metrics blocks sign-off",
                    "lesson": {"basis": "observed", "why": "Two PRD reviews caught missing metrics",
                               "transfer": "Update both docs together"},
                    "verification": {"method": "source_symbol_contract", "summary": "Checked",
                                     "anchors": [{"path": "prd.md", "sha256": file_digest(docs / "prd.md"),
                                                  "symbols": ["Quarterly PRD"]}]},
                }, 0, True)
                dist2 = distill_review_lessons(store, ws, min_recurrence=2)
                self.assertEqual(dist2["clusters"][0]["already_covered_by"], "memo-prd-metrics")
                self.assertEqual(dist2["memo_candidates"], [])

                forget_workspace(store, ws, True)
                self.assertEqual(distill_review_lessons(store, ws)["total_actionable"], 0)
            finally:
                store.close()

    def test_ado_and_github_normalizers_and_walk_forward_evaluator(self):
        ado_pr = {
            "pullRequestId": 1001, "title": "Add billing gate", "closedDate": "2026-11-01T00:00:00Z",
            "changedFilesSummary": {
                "secondComparingIteration": 4,
                "changeEntries": [
                    {"item": {"path": "/sdk/core/GateProvider.kt"}},
                    {"item": {"path": "/sdk/core/generated-gates.json"}},
                    {"item": {"path": "/other/Ignored.kt"}},
                ],
            },
        }
        ado_threads = [
            {
                "id": 10, "status": 2,
                "threadContext": {"filePath": "/sdk/core/GateProvider.kt", "rightFileStart": {"line": 22}},
                "pullRequestThreadContext": {"iterationContext": {"secondComparingIteration": 2}},
                "comments": [
                    {"author": {"displayName": "Alice"}, "commentType": 1,
                     "content": "Do not add @Deprecated(HIDDEN) compatibility overloads for internal constructors."},
                    {"author": {"displayName": "Bob"}, "commentType": 1, "content": "Removed in iteration 3."},
                ],
            },
            {
                "id": 11, "status": 3,
                "threadContext": {"filePath": "/sdk/core/GateProvider.kt", "rightFileStart": {"line": 30}},
                "comments": [{"author": {"displayName": "Alice"}, "commentType": 1,
                              "content": "Optional split suggestion marked wont fix."}],
            },
            {
                "id": 12, "status": 2,
                "comments": [{"author": {"displayName": "ownership-bot"}, "commentType": 1,
                              "content": "Code Ownership Status: missing owners"}],
            },
        ]
        norm_ado = normalize_ado_pr(ado_pr, ado_threads, path_prefix="sdk")
        self.assertEqual(norm_ado["artifacts"], ["core/GateProvider.kt", "core/generated-gates.json"])
        fixed = [c for c in norm_ado["comments"] if c["caused_edit"]]
        self.assertEqual(len(fixed), 1)
        self.assertEqual(fixed[0]["id"], "10")

        gh_norm = normalize_github_pr(
            {"number": 42, "title": "Fix cache reset", "merged_at": "2026-11-10T00:00:00Z", "head": {"sha": "abc2"}},
            reviews=[{"id": 1, "state": "CHANGES_REQUESTED", "user": {"login": "reviewer"},
                      "body": "Reset mutable cache map on profile switch to prevent stale responses."}],
            review_comments=[
                {"id": 2, "path": "core/Cache.kt", "original_commit_id": "abc1", "commit_id": "abc2",
                 "user": {"login": "reviewer"}, "line": 14,
                 "body": "Clear cache entries when profile changes inside resetForContextChange."},
                {"id": 3, "path": "core/Cache.kt", "user": {"login": "dependabot[bot]"},
                 "body": "Bump dependency version"},
            ],
            files=[{"filename": "core/Cache.kt"}, {"filename": "core/generated-gates.json"}],
        )
        self.assertEqual(sum(1 for c in gh_norm["comments"] if c["caused_edit"]), 2)

        # Temporal walk-forward evaluation on 4 chronological reviews (3 train, 1 holdout)
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "repo"
            repo.mkdir()
            (repo / "core").mkdir()
            (repo / "core/GateProvider.kt").write_text("object Gates\n", encoding="utf-8")
            (repo / "core/generated-gates.json").write_text("{}\n", encoding="utf-8")
            store = Store(base / "state")
            try:
                ws = "demo/generic"
                store.register(ws, repo, "generic")
                authorize(store, [ws], True)
                batch = {
                    "schema": REVIEW_BATCH_SCHEMA,
                    "reviews": [
                        {
                            "review_id": f"pr-{i}", "completed_at": f"2026-11-0{i}T00:00:00Z",
                            "artifacts": ["core/GateProvider.kt", "core/generated-gates.json"],
                            "comments": [
                                {"id": f"c{i}", "author_kind": "human", "status": "fixed", "caused_edit": True,
                                 "path": "core/GateProvider.kt",
                                 "text": "Remove hidden @Deprecated compatibility constructor overload on internal class."}
                            ],
                        }
                        for i in range(1, 5)
                    ],
                }
                ev = evaluate_walk_forward(store, ws, batch, split_index=3)
                self.assertEqual(ev["train_reviews"], 3)
                self.assertEqual(ev["holdout_reviews"], 1)
                self.assertEqual(ev["metrics"]["companion_recall_at_k"], 1.0)
                self.assertEqual(ev["metrics"]["actionable_coverage_rate"], 1.0)
                self.assertEqual(ev["metrics"]["buckets"]["covered_by_prior_review"], 1)
                self.assertEqual(normalize_pr_bundle(batch, fmt="canonical")["schema"], REVIEW_BATCH_SCHEMA)
            finally:
                store.close()

    def test_audit_change_readiness_rulepack_promotion_and_level2_diff_replay(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "repo"
            repo.mkdir()
            (repo / "core").mkdir()
            (repo / "core/Session.kt").write_text("class Session { fun reset() {} }\n", encoding="utf-8")
            (repo / "core/generated-gates.json").write_text("{}\n", encoding="utf-8")
            store = Store(base / "state")
            try:
                ws = "demo/generic"
                store.register(ws, repo, "generic")
                authorize(store, [ws], True)

                # Seed 2 historical reviews establishing companion co-change & recurring reset feedback
                batch = {
                    "schema": REVIEW_BATCH_SCHEMA,
                    "reviews": [
                        {
                            "review_id": f"pr-{i}", "completed_at": f"2026-11-0{i}T00:00:00Z",
                            "artifacts": ["core/Session.kt", "core/generated-gates.json"],
                            "comments": [
                                {"id": f"c{i}", "author_kind": "human", "status": "fixed", "caused_edit": True,
                                 "path": "core/Session.kt",
                                 "text": "Clear mutable state in reset on account switch to prevent stale cache."}
                            ],
                        }
                        for i in (1, 2)
                    ],
                }
                ingest_review_batch(store, ws, batch)
                propose_memo(store, {
                    "schema": "llr.memo.v2", "id": "memo-reset-state", "workspace": ws,
                    "kind": "rule", "title": "切号状态全量归零：新增缓存字段必在 reset 中清理",
                    "when": "在 Session 新增状态字段时",
                    "rule": "所有可变缓存字段必须在切号 reset 中清理归零",
                    "trap": "漏清理会导致旧账号陈旧状态泄漏",
                    "lesson": {"basis": "observed", "why": "历史 PR 多次出现漏清理", "transfer": "修改 Session 时核对 reset"},
                    "verification": {"method": "source_symbol_contract", "summary": "Checked",
                                     "anchors": [{"path": "core/Session.kt",
                                                  "sha256": file_digest(repo / "core/Session.kt"),
                                                  "symbols": ["Session", "reset"]}]},
                }, 0, True)

                # Pre-review readiness audit on Iter 1 (missing generated-gates.json!) catches companion + Memo + signal
                audit_iter1 = audit_change_readiness(
                    store, ws, ["core/Session.kt"],
                    diff_text="+ private var cachedAccountState = mutableMapOf<String, String>()\n",
                )
                self.assertEqual([c["path"] for c in audit_iter1["missing_companions"]], ["core/generated-gates.json"])
                self.assertEqual(audit_iter1["matched_memos"][0]["id"], "memo-reset-state")
                self.assertTrue(audit_iter1["review_signals"])

                # MCP local_review_audit returns the same structured readiness report
                mcp_res = json.loads(respond(store, {"method": "tools/call", "params": {
                    "name": "local_review_audit",
                    "arguments": {"workspace": ws, "changed_files": ["core/Session.kt"],
                                  "diff_text": "+ private var cachedState = null"},
                }})["content"][0]["text"])
                self.assertEqual(mcp_res["schema"], "llr.change_readiness.v1")
                self.assertEqual(mcp_res["missing_companions"][0]["path"], "core/generated-gates.json")

                # Rulepack promotion recommends reset_method_completeness!
                prom = suggest_rulepack_promotions(store, ws, min_recurrence=2)
                self.assertIn("reset_method_completeness", {s["suggested_rule_kind"] for s in prom["suggestions"]})

                # Level 2 Diff Replay verifies Iter 1 intercepts both the comment & missing companion, and Final clears it!
                replay = evaluate_diff_replay(store, ws, [{
                    "review_id": "pr-3",
                    "initial_files": ["core/Session.kt"],
                    "initial_diff": "+ private var cachedState = mutableMapOf<String, Any>()",
                    "final_files": ["core/Session.kt", "core/generated-gates.json"],
                    "final_diff": "+ private var cachedState = mutableMapOf<String, Any>()\n+ cachedState.clear()",
                    "actionable_comments": [
                        {"id": "c9", "author_kind": "human", "status": "fixed", "caused_edit": True,
                         "path": "core/Session.kt",
                         "text": "Reset cachedState on account switch so stale state does not leak."}
                    ],
                }])
                self.assertEqual(replay["metrics"]["iter1_comment_intercept_rate"], 1.0)
                self.assertEqual(replay["metrics"]["iter1_companion_confirmed_added_in_final"], 1)
                self.assertEqual(replay["metrics"]["final_residual_companion_alerts"], 0)
            finally:
                store.close()

    def test_unified_review_checklist_and_strict_attestation_gate(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "repo"
            repo.mkdir()
            (repo / "ui/src/main").mkdir(parents=True)
            (repo / "ui/src/main/AlertBanner.kt").write_text(
                "package demo.ui\nfun AlertBanner(avail: Flow<Boolean> = flowOf(true)) {}\n",
                encoding="utf-8",
            )
            store = Store(base / "state")
            try:
                ws = "demo/generic"
                store.register(ws, repo, "generic")
                authorize(store, [ws], True)
                set_rulepack(store, {
                    "schema": RULEPACK_SCHEMA,
                    "id": "demo-gates",
                    "workspace": ws,
                    "layers": [{"name": "ui_layer", "path_any_contains": ["ui/src/main/"]}],
                    "rules": [{
                        "id": "no_alpha_fade",
                        "kind": "forbidden_pattern_in_layer",
                        "severity": "ERROR",
                        "layer": "ui_layer",
                        "forbidden_regex": r"Modifier\.alpha\(",
                        "file_extensions": [".kt"],
                        "message": "Do not fade entire card with Modifier.alpha().",
                    }],
                }, approve=True, expected_version=0)

                bad_diff = (
                    "diff --git a/ui/src/main/AlertBanner.kt b/ui/src/main/AlertBanner.kt\n"
                    "+++ b/ui/src/main/AlertBanner.kt\n"
                    "@@ -1,2 +1,3 @@\n"
                    "+fun AlertBanner(avail: Flow<Boolean> = flowOf(true)) {\n"
                    "+    Box(Modifier.alpha(0.6f))\n"
                    "+}\n"
                )
                chk = build_review_checklist(store, ws, ["ui/src/main/AlertBanner.kt"], diff_text=bad_diff, cwd=repo)
                self.assertEqual(chk["schema"], "llr.review_checklist.v1")
                sources = [it["source"] for it in chk["items"]]
                self.assertEqual(sources[0], "STRUCTURAL_GATE")
                self.assertTrue(chk["items"][0]["blocking"])
                self.assertIn("DIFF_INVARIANT", sources)

                # MCP local_review_checklist matches
                mcp_chk = json.loads(respond(store, {"method": "tools/call", "params": {
                    "name": "local_review_checklist",
                    "arguments": {"workspace": ws, "changed_files": ["ui/src/main/AlertBanner.kt"],
                                  "diff_text": bad_diff, "cwd": str(repo)},
                }})["content"][0]["text"])
                self.assertEqual(mcp_chk["checklist_id"], chk["checklist_id"])

                # Verbal waiver of a blocking ERROR structural gate MUST fail verification!
                waive_attempt = {
                    "checklist_id": chk["checklist_id"],
                    "verdicts": [
                        {"item_id": it["item_id"], "verdict": "PASS",
                         "proof": "ui/src/main/AlertBanner.kt:2 checked manually"}
                        for it in chk["items"]
                    ],
                }
                v_fail = verify_checklist_attestation(chk, waive_attempt)
                self.assertEqual(v_fail["verdict"], "FAIL")
                self.assertTrue(any("cannot waive" in r for r in v_fail["blocking_reasons"]))

                # After fixing the diff (removing Modifier.alpha), structural gate clears; vague PASS still fails!
                clean_diff = (
                    "diff --git a/ui/src/main/AlertBanner.kt b/ui/src/main/AlertBanner.kt\n"
                    "+++ b/ui/src/main/AlertBanner.kt\n"
                    "@@ -1,2 +1,3 @@\n"
                    "+fun AlertBanner(avail: Flow<Boolean> = flowOf(true)) {\n"
                    "+    Box(Modifier.padding(8.dp))\n"
                    "+}\n"
                )
                chk_clean = build_review_checklist(store, ws, ["ui/src/main/AlertBanner.kt"], diff_text=clean_diff, cwd=repo)
                self.assertFalse(any(it["blocking"] for it in chk_clean["items"]))

                vague = {
                    "checklist_id": chk_clean["checklist_id"],
                    "verdicts": [{"item_id": it["item_id"], "verdict": "PASS", "proof": "looks good"}
                                 for it in chk_clean["items"]],
                }
                self.assertEqual(verify_checklist_attestation(chk_clean, vague)["verdict"], "FAIL")

                # Concrete path:line evidence passes cleanly!
                solid = {
                    "checklist_id": chk_clean["checklist_id"],
                    "verdicts": [
                        {"item_id": it["item_id"], "verdict": "PASS",
                         "proof": "ui/src/main/AlertBanner.kt:2 verified dismiss button >=48dp and initial state matches flowOf(true)"}
                        for it in chk_clean["items"]
                    ],
                }
                v_ok = verify_checklist_attestation(chk_clean, solid)
                self.assertEqual(v_ok["verdict"], "PASS")
                self.assertEqual(v_ok["passed"], len(chk_clean["items"]))
            finally:
                store.close()

    def test_pr44_owner_state_shared_surface_semantic_companions_and_pass2_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            repo = root / "repo"
            (repo / "src" / "main").mkdir(parents=True)
            (repo / "docs").mkdir(parents=True)
            (repo / "src" / "main" / "PickerState.kt").write_text(
                "package demo\nclass PickerState {\n"
                "    private val turnOwners = mutableMapOf<String, String>()\n"
                "}\n",
                encoding="utf-8",
            )
            (repo / "docs" / "feature_gates.md").write_text("# Feature Gates\n", encoding="utf-8")
            (repo / "docs" / "picker_metrics.kql").write_text(
                "Events | where Event == 'PickerMetricEvent' | project PickerState\n",
                encoding="utf-8",
            )
            store = Store(home)
            try:
                ws = "demo/pr44"
                store.register(ws, repo, "generic")
                authorize(store, [ws], True)
                diff_v1 = (
                    "diff --git a/src/main/PickerState.kt b/src/main/PickerState.kt\n"
                    "+++ b/src/main/PickerState.kt\n"
                    "@@ -1,2 +1,7 @@\n"
                    "+@Composable fun PickerSheet() {\n"
                    "+    val turnOwners = mutableMapOf<String, String>()\n"
                    "+    turnOwners[reqId] = turnId\n"
                    "+    val flag = \"EnablePickerMetricsCG\"\n"
                    "+    log(\"PickerMetricEvent\")\n"
                    "+}\n"
                )
                chk = build_review_checklist(
                    store, ws, ["src/main/PickerState.kt"], diff_text=diff_v1, cwd=repo, max_items=16,
                )
                self.assertIsNotNone(chk["diff_sha256"])
                ref_ids = {it.get("ref_id") for it in chk["items"]}
                self.assertIn("inv-owner-bound-state-and-revalidation", ref_ids)
                self.assertIn("inv-shared-surface-opt-in-and-degradation", ref_ids)
                self.assertTrue(any(it["source"] == "SEMANTIC_COMPANION" for it in chk["items"]))

                base_verdicts = [
                    {"item_id": it["item_id"], "verdict": "PASS",
                     "proof": "src/main/PickerState.kt:3 verified owner map reuse and UI degradation"}
                    for it in chk["items"]
                ]

                # 1. fixes_applied=True at review_pass=1 MUST fail and require Pass-2 re-check
                pass1_with_fixes = {
                    "checklist_id": chk["checklist_id"],
                    "diff_sha256": chk["diff_sha256"],
                    "fixes_applied": True,
                    "review_pass": 1,
                    "verdicts": base_verdicts,
                }
                res_p1 = verify_checklist_attestation(chk, pass1_with_fixes, current_diff_text=diff_v1)
                self.assertEqual(res_p1["verdict"], "FAIL")
                self.assertTrue(any("Pass-2 required" in r for r in res_p1["blocking_reasons"]))

                # 1b. Invalid fixes_applied string ("true") and omitted diff_sha256 on modern attestation MUST fail
                res_bad_type = verify_checklist_attestation(chk, {
                    "checklist_id": chk["checklist_id"],
                    "fixes_applied": "true",
                    "review_pass": 1,
                    "verdicts": base_verdicts,
                }, current_diff_text=diff_v1)
                self.assertEqual(res_bad_type["verdict"], "FAIL")
                self.assertTrue(any("Invalid fixes_applied" in r for r in res_bad_type["blocking_reasons"]))
                self.assertTrue(any("Missing attestation diff_sha256" in r for r in res_bad_type["blocking_reasons"]))

                # 2. Mutating the diff after review invalidates stale attestation via current_diff_text
                diff_v2 = diff_v1 + "+// post-fix edit\n"
                res_stale = verify_checklist_attestation(chk, {
                    "checklist_id": chk["checklist_id"],
                    "diff_sha256": chk["diff_sha256"],
                    "fixes_applied": True,
                    "review_pass": 2,
                    "verdicts": base_verdicts,
                }, current_diff_text=diff_v2)
                self.assertEqual(res_stale["verdict"], "FAIL")
                self.assertTrue(any("Diff changed" in r for r in res_stale["blocking_reasons"]))

                # 3. Regenerating checklist on diff_v2 and attesting with review_pass=2 PASSES cleanly!
                chk_v2 = build_review_checklist(
                    store, ws, ["src/main/PickerState.kt"], diff_text=diff_v2, cwd=repo, max_items=16,
                )
                v2_verdicts = [
                    {"item_id": it["item_id"], "verdict": "PASS",
                     "proof": "src/main/PickerState.kt:3 verified on post-fix diff_v2 in Pass 2"}
                    for it in chk_v2["items"]
                ]
                res_p2 = verify_checklist_attestation(chk_v2, {
                    "checklist_id": chk_v2["checklist_id"],
                    "diff_sha256": chk_v2["diff_sha256"],
                    "fixes_applied": True,
                    "review_pass": 2,
                    "verdicts": v2_verdicts,
                }, current_diff_text=diff_v2)
                self.assertEqual(res_p2["verdict"], "PASS")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
