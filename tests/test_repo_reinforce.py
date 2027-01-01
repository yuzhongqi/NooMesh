"""Focused unit tests for V3 Autonomous PR Reinforcement Loop & Held-Out Merged-PR Convergence Benchmark."""

import json
import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.core import RuntimeErrorBase, Store
from local_learning_runtime.learning import authorize, forget_workspace
from local_learning_runtime.repo_atlas import sync_repo_atlas
from local_learning_runtime.repo_atlas_page import export_repo_atlas_page
from local_learning_runtime.repo_full_graph import sync_repo
from local_learning_runtime.repo_reinforce import (
    get_reinforcement_status,
    list_repo_laws,
    record_pr_case_study,
    run_autonomous_reinforcement_tick,
    run_held_out_pr_benchmark,
    split_train_and_holdout_prs,
    synthesize_pr_case_study_auto,
    verify_law_runtime,
)


class RepoReinforcementLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "sample-mobile"
        self.repo.mkdir()
        (self.repo / "settings.gradle.kts").write_text('include(":core", ":ui")\n', encoding="utf-8")
        (self.repo / "core/src/main/kotlin/com/demo/GateService.kt").parent.mkdir(parents=True, exist_ok=True)
        (self.repo / "core/src/main/kotlin/com/demo/GateService.kt").write_text(
            "package com.demo\ninterface GateService { fun isFeatureEnabled(): Boolean }\nclass LegacyGateHelper { fun readRaw(): Boolean = false }\n",
            encoding="utf-8",
        )
        (self.repo / "ui/src/main/kotlin/com/demo/BannerCard.kt").parent.mkdir(parents=True, exist_ok=True)
        (self.repo / "ui/src/main/kotlin/com/demo/BannerCard.kt").write_text(
            "package com.demo\nclass BannerCard(private val gates: GateService) { fun show() = gates.isFeatureEnabled() }\n",
            encoding="utf-8",
        )

        self.store = Store(self.root / "state")
        self.store.register("sample/android", self.repo, "android")
        authorize(self.store, ["sample/android"], True)
        sync_repo(self.store, "sample/android")
        sync_repo_atlas(self.store, "sample/android")

        # Seed 10 chronologically ordered merged PRs (8 training + 2 newest held-out eval PRs)
        with self.store.transaction():
            for idx in range(1, 11):
                pr_id = f"ado-pr-{1000 + idx}"
                ts = f"2026-12-{idx:02d}T10:00:00+00:00"
                self.store.db.execute(
                    "INSERT INTO repo_preference_pairs "
                    "(workspace, pair_id, source_review_id, module_key, path, category, evidence_strength, completed_at, body, created_at, lifecycle, origin) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        "sample/android",
                        f"pair-{idx}",
                        pr_id,
                        ":core",
                        "core/src/main/kotlin/com/demo/GateService.kt",
                        "feature_gate",
                        "high",
                        ts,
                        json.dumps({
                            "critique": "Avoid LegacyGateHelper.readRaw() in production; read GateService.isFeatureEnabled() instead.",
                            "rejected_snippet": "val on = LegacyGateHelper().readRaw()",
                            "chosen_snippet": "val on = gateService.isFeatureEnabled()",
                        }),
                        ts,
                        "active",
                        "team_pr",
                    ),
                )

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_chronological_holdout_split_reinforcement_curve_runtime_verification_and_forget(self):
        # 1) Strict zero-leakage chronological split: newest PRs reserved for held-out evaluation!
        train, holdout = split_train_and_holdout_prs(self.store, "sample/android")
        self.assertGreaterEqual(len(train), 6)
        self.assertGreaterEqual(len(holdout), 2)
        self.assertTrue({p["pr_id"] for p in train}.isdisjoint({p["pr_id"] for p in holdout}))
        # Attempting to auto-study a held-out eval PR must fail closed!
        with self.assertRaises(RuntimeErrorBase):
            synthesize_pr_case_study_auto(self.store, "sample/android", pr_id=holdout[0]["pr_id"])

        # 2) Epoch 1 baseline benchmark BEFORE studying any PRs: 0 laws, low rejected_catch_pct!
        e1 = run_held_out_pr_benchmark(self.store, "sample/android")
        self.assertEqual(e1["studies_count"], 0)
        self.assertEqual(e1["laws_count"], 0)
        self.assertEqual(e1["rejected_catch_pct"], 0.0)
        self.assertEqual(e1["merged_clean_pct"], 100.0)

        # 3) Run autonomous progressive learning ticks over Training PRs -> reinforces laws & improves held-out score!
        t1 = run_autonomous_reinforcement_tick(self.store, "sample/android", max_studies=4, run_benchmark=True)
        self.assertEqual(t1["studies_completed"], 4)
        e2 = t1["benchmark"]
        self.assertIsNotNone(e2)
        self.assertEqual(e2["studies_count"], 4)
        self.assertGreaterEqual(e2["laws_count"], 1)
        self.assertGreater(e2["rejected_catch_pct"], e1["rejected_catch_pct"])
        self.assertEqual(e2["merged_clean_pct"], 100.0)
        self.assertGreater(e2["convergence_score"], e1["convergence_score"])

        # Verify law reinforced across multiple PRs promoted HYPOTHESIS -> CORROBORATED!
        laws = list_repo_laws(self.store, "sample/android")["laws"]
        self.assertTrue(laws)
        top_law = laws[0]
        self.assertEqual(top_law["lifecycle"], "CORROBORATED")
        self.assertGreaterEqual(top_law["support_count"], 2)

        # 4) Law-specific runtime verification promotes CORROBORATED -> RUNTIME_VERIFIED & boosts Epoch 3 score!
        with self.assertRaises(RuntimeErrorBase):
            verify_law_runtime(
                self.store, "sample/android", top_law["law_id"],
                kind="gradle_unit_test", command="./gradlew :core:testDebugUnitTest",
                summary="Verified GateService test", approve=False,
            )
        ver = dispatch(
            self.store,
            parser().parse_args([
                "--home", str(self.store.home), "repo-loop", "verify-law",
                "--workspace", "sample/android",
                "--law", top_law["law_id"],
                "--kind", "gradle_unit_test",
                "--command", "./gradlew :core:testDebugUnitTest --tests '*GateServiceTest'",
                "--summary", "Verified GateService law passes unit tests and rejects LegacyGateHelper.",
                "--passed", "8", "--env", "JDK17", "--approve",
            ]),
        )
        self.assertEqual(ver["lifecycle"], "RUNTIME_VERIFIED")
        e3 = dispatch(
            self.store,
            parser().parse_args([
                "--home", str(self.store.home), "repo-loop", "benchmark",
                "--workspace", "sample/android",
            ]),
        )
        self.assertGreater(e3["convergence_score"], e2["convergence_score"])
        self.assertEqual(e3["runtime_laws_count"], 1)

        # 5) Counter-example refinement bumps law version without destroying history.
        ref = record_pr_case_study(
            self.store, "sample/android", "ado-pr-9999",
            what="Refined gate rule for early cold-boot paths",
            why_architecture="Cold boot runs before GateService DI is initialized",
            candidate_laws=[{
                "refines_law_id": top_law["law_id"],
                "slot_id": "feature_flags",
                "title": "Use GateService except cold-boot early FGs",
                "statement": "Use GateService everywhere except early cold-boot before DI init.",
                "counter_example": "Cold-boot path in Application.onCreate cannot inject GateService",
            }],
        )
        self.assertEqual(ref["laws"][0]["action"], "refined")
        updated_law = next(l for l in list_repo_laws(self.store, "sample/android")["laws"] if l["law_id"] == top_law["law_id"])
        self.assertEqual(updated_law["version"], 2)

        # 6) Offline HTML Atlas embeds Section 04 SVG Convergence Curve & laws!
        out_html = self.root / "v3-atlas.html"
        export_repo_atlas_page(self.store, "sample/android", output=out_html, open_browser=False)
        html = out_html.read_text(encoding="utf-8")
        self.assertIn("自主循环强化曲线与工程定律库", html)
        self.assertIn("Held-Out Merged PR", html)
        status = get_reinforcement_status(self.store, "sample/android")
        self.assertEqual(len(status["convergence_curve"]), 3)

        # 7) forget_workspace cleans up all 3 new V3 tables cleanly.
        forget_workspace(self.store, "sample/android", True)
        for tbl in ("repo_pr_studies", "repo_laws", "repo_benchmark_runs"):
            self.assertEqual(
                self.store.db.execute(f"SELECT COUNT(*) FROM {tbl} WHERE workspace='sample/android'").fetchone()[0],
                0,
            )


if __name__ == "__main__":
    unittest.main()
