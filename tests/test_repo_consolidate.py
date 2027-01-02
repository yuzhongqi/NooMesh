import json
from pathlib import Path
import tempfile
import unittest

from local_learning_runtime.core import RuntimeErrorBase, Store, canonical, now
from local_learning_runtime.learning import authorize
from local_learning_runtime.memos import get_memo
from local_learning_runtime.repo_consolidate import (
    commit_abstracted_principles,
    discover_engineering_facets,
    is_foreign_platform_path,
    prepare_facet_consolidation_brief,
    prune_false_positive_laws,
    run_incremental_evolution_tick,
)
from local_learning_runtime.repo_reinforce import (
    list_repo_laws,
    record_pr_case_study,
    run_held_out_pr_benchmark,
    verify_law_runtime,
)


class RepoConsolidateV6Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "core" / "FeatureFlags.kt").parent.mkdir(parents=True, exist_ok=True)
        (self.repo / "core" / "FeatureFlags.kt").write_text(
            "package demo.core\ninterface FeatureFlags { fun isEnabled(): Boolean }\n",
            encoding="utf-8",
        )
        (self.repo / "core" / "TelemetryLogger.kt").write_text(
            "package demo.core\ninterface TelemetryLogger { fun logEvent(name: String) }\n",
            encoding="utf-8",
        )
        self.store = Store(self.home)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.store.close)
        self.ws = "demo/android"
        self.store.register(self.ws, self.repo, "android")
        authorize(self.store, [self.ws], True)
        self._seed_training_and_eval_prs()

    def tearDown(self) -> None:
        pass

    def _seed_training_and_eval_prs(self) -> None:
        # Insert 12 chronological PRs (oldest 4 train + newest 8 eval; wait — min_holdout=8, so insert 16 PRs: 8 train + 8 eval!)
        stamp = now()
        with self.store.transaction():
            for i in range(1, 17):
                day = f"2026-11-{i:02d}T10:00:00+00:00"
                pid = f"ado-pr-{1000 + i}"
                is_fg = (i % 2 == 1)
                path = "core/FeatureFlags.kt" if is_fg else "core/TelemetryLogger.kt"
                cat = "feature_gate" if is_fg else "telemetry_and_privacy"
                mod = ":core:flags" if is_fg else ":core:telemetry"
                rej = "rawFeatureFlagCheck()" if is_fg else "unsafeRawPiiDump(userEmail)"
                cho = "safeCompositeGateCheck(hostConfigProvider)" if is_fg else "safeMaskedTelemetry(eventName)"
                body = {
                    "critique": (
                        "Read composite hostConfigProvider gate instead of rawFeatureFlagCheck"
                        if is_fg
                        else "Never call unsafeRawPiiDump; use safeMaskedTelemetry"
                    ),
                    "rejected_snippet": rej,
                    "chosen_snippet": cho,
                }
                self.store.db.execute(
                    "INSERT INTO repo_preference_pairs "
                    "(workspace, pair_id, source_review_id, module_key, path, category, evidence_strength, completed_at, body, created_at, lifecycle, origin, symbol_anchor, stale_reason, verified_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (self.ws, f"pair-{i}", pid, mod, path, cat, "high", day, canonical(body), stamp, "active", "team_pr", "", "", stamp),
                )

    def test_platform_isolation_blocks_foreign_language_paths(self) -> None:
        self.assertTrue(is_foreign_platform_path("mobile/android", "ios/App/Sources/Chat.swift"))
        self.assertTrue(is_foreign_platform_path("mobile/android", "Sources/Foo.swift"))
        self.assertFalse(is_foreign_platform_path("mobile/android", "android/core/Foo.kt"))
        self.assertFalse(is_foreign_platform_path("mobile/android", "shared/native/Bridge.cpp"))
        self.assertTrue(is_foreign_platform_path("mobile/ios", "android/core/Foo.kt"))
        self.assertFalse(is_foreign_platform_path("mobile/ios", "ios/App/Sources/Chat.swift"))

    def test_verify_law_runtime_rejects_cross_module_gradle_proof(self) -> None:
        res = record_pr_case_study(
            self.store, self.ws, "ado-pr-1001",
            what="Gate fix",
            why_architecture="Use composite gate in :core:flags",
            valuable_comments=["Read composite hostConfigProvider gate"],
            candidate_laws=[{
                "slot_id": "feature_flags",
                "category": "feature_gate",
                "title": ":core:flags · Always read composite hostConfigProvider gate",
                "statement": "Read composite gate instead of raw check.",
                "applies_to_modules": [":core:flags"],
                "preferred_seams": ["safeCompositeGateCheck"],
                "forbidden_patterns": ["rawFeatureFlagCheck"],
            }],
            completed_at="2026-11-01T10:00:00+00:00",
            touched_modules=[":core:flags"],
            touched_files=["core/FeatureFlags.kt"],
        )
        law_id = res["laws"][0]["law_id"]

        # Unrelated module test MUST be rejected when enforce_scope=True!
        with self.assertRaises(RuntimeErrorBase):
            verify_law_runtime(
                self.store, self.ws, law_id,
                kind="gradle_unit_test",
                command="./gradlew :aimodules:unrelated:testDebugUnitTest --rerun-tasks",
                summary="Unrelated module passed",
                passed_count=5,
                approve=True,
            )

        # Matching owning module test MUST succeed!
        ok = verify_law_runtime(
            self.store, self.ws, law_id,
            kind="gradle_unit_test",
            command="./gradlew :core:flags:testDebugUnitTest --rerun-tasks",
            summary="Owning :core:flags unit suite passed",
            passed_count=12,
            approve=True,
        )
        self.assertEqual(ok["lifecycle"], "RUNTIME_VERIFIED")

    def test_zero_fp_pruning_and_abstractive_consolidation_lifecycle(self) -> None:
        # Create 2 fragmented raw HYPOTHESIS laws: one with a noisy FP pattern (`safeCompositeGateCheck` hits clean chosen code!)
        r1 = record_pr_case_study(
            self.store, self.ws, "ado-pr-1001",
            what="Gate fix 1",
            why_architecture="Composite gate",
            valuable_comments=["Avoid rawFeatureFlagCheck"],
            candidate_laws=[{
                "slot_id": "feature_flags",
                "category": "feature_gate",
                "title": ":core:flags · Fragment 1 with noisy FP pattern",
                "statement": "Noisy fragment.",
                "applies_to_modules": [":core:flags"],
                "preferred_seams": ["safeCompositeGateCheck"],
                "forbidden_patterns": ["safeCompositeGateCheck", "rawFeatureFlagCheck"],
            }],
            completed_at="2026-11-01T10:00:00+00:00",
            touched_modules=[":core:flags"],
            touched_files=["core/FeatureFlags.kt"],
        )
        r2 = record_pr_case_study(
            self.store, self.ws, "ado-pr-1002",
            what="Telemetry fix",
            why_architecture="Mask telemetry",
            valuable_comments=["Avoid raw PII dump"],
            candidate_laws=[{
                "slot_id": "observability_privacy",
                "category": "telemetry_and_privacy",
                "title": ":core:telemetry · Fragment 2 purely noisy pattern",
                "statement": "Purely noisy.",
                "applies_to_modules": [":core:telemetry"],
                "preferred_seams": ["safeMaskedTelemetry"],
                "forbidden_patterns": ["safeMaskedTelemetry"],
            }],
            completed_at="2026-11-02T10:00:00+00:00",
            touched_modules=[":core:telemetry"],
            touched_files=["core/TelemetryLogger.kt"],
        )
        lid1 = r1["laws"][0]["law_id"]
        lid2 = r2["laws"][0]["law_id"]

        # 1. Zero-FP pruning strips `safeCompositeGateCheck`, keeps `rawFeatureFlagCheck`, retires purely noisy lid2!
        pruned = prune_false_positive_laws(self.store, self.ws, apply=True, approve=True)
        self.assertEqual(pruned["patterns_stripped"], 2)
        self.assertEqual(pruned["laws_retired"], 1)

        # 2. Discover engineering facets & prepare consolidation brief
        facets = discover_engineering_facets(self.store, self.ws)
        fids = [f["facet_id"] for f in facets["facets"]]
        self.assertIn("exp_and_feature_gates", fids)

        brief = prepare_facet_consolidation_brief(self.store, self.ws, "exp_and_feature_gates")
        self.assertGreaterEqual(brief["train_pr_count"], 4)
        self.assertIn("core/FeatureFlags.kt", brief["anchor_files"])

        # 3. Commit abstracted Master Principle subsuming lid1 (and auto-blocking any FP forbidden_pattern!)
        committed = commit_abstracted_principles(
            self.store, self.ws, "exp_and_feature_gates",
            [{
                "title": "统一复合资格开关：禁止模块绕过 HostConfigProvider 裸读原始 Flag",
                "category": "feature_gate",
                "mechanism_why": "裸读原始 FeatureGate 会绕过账号类型与实验资格约束，导致个人账号误触发企业特性。",
                "scope_variants": ["冷启早段读 EarlyPlatFG", "业务模块读 HostConfigProvider 复合属性"],
                "invariants": ["所有业务层统一读取 safeCompositeGateCheck(hostConfigProvider)", "禁止直接调用 rawFeatureFlagCheck"],
                "anti_patterns": ["rawFeatureFlagCheck 绕过复合资格"],
                "falsifiable_hypothesis": "关闭复合开关后 cold start 不再触发该业务入口且 0 遥测上报",
                "applies_to_modules": [":core:flags"],
                "preferred_seams": ["safeCompositeGateCheck"],
                "forbidden_patterns": ["rawFeatureFlagCheck", "safeCompositeGateCheck"],  # 2nd one MUST be auto-blocked!
                "subsumes_law_ids": [lid1, lid2],
            }],
            publish_memo=True,
            approve=True,
        )
        self.assertEqual(committed["principles_committed"], 1)
        self.assertEqual(committed["raw_fragments_consolidated"], 2)
        self.assertEqual(committed["fp_patterns_blocked"], 1)
        self.assertTrue(committed["memo"]["saved"])

        # Verify subsumed fragment is CONSOLIDATED and excluded from active laws list + held-out benchmark!
        listed = list_repo_laws(self.store, self.ws)
        self.assertEqual(listed["principles_count"], 1)
        self.assertEqual(listed["consolidated_fragments_count"], 2)
        self.assertEqual(len(listed["laws"]), 1)
        self.assertTrue(listed["laws"][0]["is_abstracted_principle"])

        # Verify callable llr.memo.v2 was published cleanly!
        memo = get_memo(self.store, self.ws, committed["memo"]["memo_id"])
        self.assertEqual(memo["spec"]["schema"], "llr.memo.v2")
        self.assertIn("lesson", memo["spec"])

        # Verify held-out benchmark hits 100% Merged Clean Precision and catches rejected code!
        bm = run_held_out_pr_benchmark(self.store, self.ws, record_checkpoint=True)
        self.assertEqual(bm["merged_clean_pct"], 100.0)
        self.assertGreater(bm["rejected_catch_pct"], 0.0)

        # Verify incremental evolution tick surfaces the unverified falsifiable hypothesis and supports graceful fetch_prs!
        ev = run_incremental_evolution_tick(self.store, self.ws, max_studies=2, fetch_prs=True, approve=True)
        self.assertIn("harvest", ev)
        self.assertIsNotNone(ev["next_runtime_hypothesis"])
        self.assertIn("关闭复合开关", ev["next_runtime_hypothesis"]["falsifiable_hypothesis"])


if __name__ == "__main__":
    unittest.main()
