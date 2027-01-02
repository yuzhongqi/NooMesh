import json
from pathlib import Path
import tempfile
import unittest

from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.core import RuntimeErrorBase, Store, canonical, now
from local_learning_runtime.learning import authorize
from local_learning_runtime.repo_atlas_learner import configure_atlas_auto_learn
from local_learning_runtime.repo_autopilot import (
    register_runtime_probe_profile,
    run_autonomous_repo_learn,
    run_hypothesis_runtime_probe,
)
from local_learning_runtime.repo_consolidate import (
    auto_consolidate_next_facet,
    build_session_consolidation_directive,
    discover_engineering_facets,
)
from local_learning_runtime.repo_reinforce import list_repo_laws, record_pr_case_study


class RepoAutopilotV7Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.repo = self.root / "mobile-repo"
        self.repo.mkdir()
        (self.repo / "settings.gradle.kts").write_text('include(":billing")\n', encoding="utf-8")
        (self.repo / "gradlew").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        (self.repo / "billing" / "src" / "main" / "kotlin" / "BillingQuota.kt").parent.mkdir(parents=True, exist_ok=True)
        (self.repo / "billing" / "src" / "main" / "kotlin" / "BillingQuota.kt").write_text(
            "package demo.billing\nclass BillingQuota { fun checkQuota(): Boolean = true }\n",
            encoding="utf-8",
        )
        self.store = Store(self.home)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.store.close)
        self.ws = "demo/android"
        self.store.register(self.ws, self.repo, "android")
        authorize(self.store, [self.ws], True)
        self._seed_emergent_prs()

    def _seed_emergent_prs(self) -> None:
        stamp = now()
        with self.store.transaction():
            for i in range(1, 15):
                day = f"2026-10-{i:02d}T09:00:00+00:00"
                pid = f"ado-pr-{2000 + i}"
                cats = [
                    ("invariant_and_lifecycle", "rawQuotaCacheRead", "BillingQuotaCoordinator.checkQuota()"),
                    ("feature_gate", "legacyBillingFlag", "BillingQuotaCoordinator.isEnabled()"),
                    ("contract_and_companion", "rawBillingTokenLog", "BillingQuotaCoordinator.logSafe()"),
                    ("architecture_boundary", "directBillingDao", "BillingQuotaCoordinator.fetch()"),
                ]
                cat, bad_pat, good_pat = cats[i % len(cats)]
                body = {
                    "pair_id": f"p-{i}",
                    "path": "billing/src/main/kotlin/BillingQuota.kt",
                    "category": cat,
                    "source_review_id": pid,
                    "critique": f"Use {good_pat} instead of {bad_pat} in billing flow",
                    "principle": f"Use {good_pat} instead of {bad_pat} in billing flow",
                    "rejected_snippet": f"{bad_pat}()",
                    "chosen_snippet": good_pat,
                }
                self.store.db.execute(
                    "INSERT INTO repo_preference_pairs "
                    "(workspace, pair_id, source_review_id, module_key, path, category, evidence_strength, completed_at, body, created_at, lifecycle, origin, symbol_anchor, stale_reason, verified_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        self.ws, f"p-{i}", pid, ":billing",
                        "billing/src/main/kotlin/BillingQuota.kt",
                        cat, "high", day, canonical(body), stamp, "active", "team_pr", "", "", stamp,
                    ),
                )

    def test_emergent_facet_discovery_and_active_session_directive(self) -> None:
        # 1. Emergent repo-specific domain facet `emergent_billing` must be auto-discovered from PR paths!
        frontier = discover_engineering_facets(self.store, self.ws, include_emergent=True)
        fids = [f["facet_id"] for f in frontier["facets"]]
        self.assertIn("emergent_billing", fids)
        self.assertTrue(any(f["is_emergent"] and f["facet_id"] == "emergent_billing" for f in frontier["facets"]))

        # 2. Seed 5 distinct raw HYPOTHESIS fragments and verify active-session directive fires once per epoch
        distinct_cases = [
            ("state_concurrency", "invariant_and_lifecycle", "rawQuotaCacheRead", "Direct quota cache bypass"),
            ("feature_flags", "feature_gate", "legacyBillingFlag", "Unchecked legacy billing flag"),
            ("observability_privacy", "contract_and_companion", "rawBillingTokenLog", "Unmasked billing token log"),
            ("module_boundaries", "architecture_boundary", "directBillingDao", "Direct billing DAO bypass"),
            ("build_test_verify", "test_and_verification", "flakyBillingSleep", "Sleep in billing test"),
        ]
        for idx, (slot, cat, bad_pat, desc) in enumerate(distinct_cases, start=1):
            record_pr_case_study(
                self.store, self.ws, f"ado-pr-{2000 + idx}",
                what=f"Billing fix {idx}: {desc}",
                why_architecture=f"Coordinate billing {desc}",
                valuable_comments=[f"Do not call {bad_pat} in billing"],
                candidate_laws=[{
                    "slot_id": slot,
                    "category": cat,
                    "title": f":billing · {desc} in billing",
                    "statement": f"Use BillingQuotaCoordinator instead of {bad_pat}",
                    "applies_to_modules": [":billing"],
                    "preferred_seams": ["BillingQuotaCoordinator"],
                    "forbidden_patterns": [bad_pat],
                }],
                completed_at=f"2026-10-{idx:02d}T09:00:00+00:00",
                touched_modules=[":billing"],
                touched_files=["billing/src/main/kotlin/BillingQuota.kt"],
            )

        configure_atlas_auto_learn(self.store, self.ws, enabled=True, mode="hybrid", approve=True)
        # Without a background model, auto_consolidate_next_facet cleanly defers to active session
        deferred = auto_consolidate_next_facet(self.store, self.ws, min_raw_laws=3, approve=True)
        self.assertEqual(deferred["status"], "DEFERRED_TO_ACTIVE_SESSION")

        d1 = build_session_consolidation_directive(self.store, self.ws, "sess-1", 1, 1, min_raw_laws=3)
        self.assertIsNotNone(d1)
        self.assertEqual(d1["schema"], "llr.facet_auto_consolidate_directive.v1")
        # Second call in same epoch MUST be deduped!
        d2 = build_session_consolidation_directive(self.store, self.ws, "sess-1", 1, 2, min_raw_laws=3)
        self.assertIsNone(d2)

    def test_end_to_end_autopilot_with_auto_consolidation_and_scoped_runtime_probe(self) -> None:
        # Reject unsafe shell flags in probe-config
        with self.assertRaises(RuntimeErrorBase):
            register_runtime_probe_profile(
                self.store, self.ws, runner_kind="gradle", extra_args=["--foo;rm -rf /"], approve=True,
            )

        cfg = register_runtime_probe_profile(
            self.store, self.ws, runner_kind="gradle", extra_args=["--no-configuration-cache"], approve=True,
        )
        self.assertTrue(cfg["enabled"])

        # Mock authorized model runner returning structured abstracted Master Principle
        def fake_model_runner(brief):
            return json.dumps({
                "principles": [{
                    "title": "统一计费配额协调器：禁止旁路直读缓存",
                    "category": "invariant_and_lifecycle",
                    "mechanism_why": "直读未同步配额缓存会在账号切换或并发刷新期间造成状态撕裂。",
                    "scope_variants": ["billing 模块所有读写经 BillingQuotaCoordinator 串行化"],
                    "invariants": ["统一调用 BillingQuotaCoordinator.checkQuota()", "禁止直接调用 rawQuotaCacheRead()"],
                    "anti_patterns": ["rawQuotaCacheRead 绕过协调器"],
                    "falsifiable_hypothesis": "运行 :billing:testDebugUnitTest --rerun 校验配额并发与缓存一致",
                    "applies_to_modules": [":billing"],
                    "preferred_seams": ["BillingQuotaCoordinator"],
                    "forbidden_patterns": ["rawQuotaCacheRead"],
                    "subsumes_law_ids": [r["law_id"] for r in brief["raw_laws"]],
                }]
            })

        executed_cmds = []

        def fake_probe_executor(cmd, cwd, timeout_s):
            executed_cmds.append(cmd)
            return 0, "BUILD SUCCESSFUL\n14 tests completed, 0 failed"

        res = run_autonomous_repo_learn(
            self.store,
            self.ws,
            max_prs=0,
            max_studies=6,
            max_consolidations=2,
            run_tests=True,
            max_runtime_probes=2,
            approve=True,
            model_runner=fake_model_runner,
            probe_executor=fake_probe_executor,
        )

        self.assertEqual(res["schema"], "llr.repo_autopilot_run.v1")
        self.assertGreaterEqual(res["stages"]["stage3_reinforce_and_prune"]["studies_completed"], 1)
        self.assertIn("emergent_billing", res["stages"]["stage4_facets_and_consolidation"]["emergent_facets"])
        self.assertTrue(
            any(r["status"] == "CONSOLIDATED" for r in res["stages"]["stage4_facets_and_consolidation"]["consolidation_runs"])
        )
        # Verify scoped Gradle command targeted ONLY `:billing:testDebugUnitTest --rerun`!
        self.assertTrue(executed_cmds)
        self.assertIn(":billing:testDebugUnitTest", executed_cmds[0])
        self.assertIn("--rerun", executed_cmds[0])
        self.assertTrue(any(p["status"] == "VERIFIED" for p in res["stages"]["stage5_runtime_verification"]["probes"]))

        laws = list_repo_laws(self.store, self.ws)
        self.assertGreaterEqual(laws["principles_count"], 1)
        self.assertEqual(laws["laws"][0]["lifecycle"], "RUNTIME_VERIFIED")
        self.assertGreater(res["stages"]["stage6_benchmark_and_atlas"]["convergence_score"], 75.0)

        # Verify CLI parser accepts all new V7 subcommands
        p = parser()
        for argv in (
            ["repo-loop", "auto-consolidate", "--workspace", self.ws, "--approve"],
            ["repo-loop", "probe-config", "--workspace", self.ws, "--runner", "gradle", "--approve"],
            ["repo-loop", "verify-auto", "--workspace", self.ws, "--approve"],
            ["repo-loop", "autopilot", "--workspace", self.ws, "--max-prs", "0", "--approve"],
        ):
            ns = p.parse_args(argv)
            self.assertEqual(ns.command, "repo-loop")


if __name__ == "__main__":
    unittest.main()
