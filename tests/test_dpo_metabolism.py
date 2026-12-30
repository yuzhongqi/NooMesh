import subprocess
import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.core import RuntimeErrorBase, Store
from local_learning_runtime.dpo_metabolism import (
    approve_rulepack_candidate,
    dismiss_rulepack_candidate,
    list_rulepack_candidates,
    reconcile_dpo_lifecycle,
    synthesize_rulepack_candidates,
)
from local_learning_runtime.dream import dream_pass
from local_learning_runtime.learning import authorize, forget_workspace
from local_learning_runtime.repo_full_graph import sync_repo
from local_learning_runtime.repo_post_training import (
    build_pre_coding_brief,
    extract_dpo_pair_from_hunks,
    ingest_preference_pairs,
    query_preference_pairs,
)
from local_learning_runtime.structural_gates import audit_diff


class DpoMetabolismTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "demo_repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(self.repo), check=True)

        self._write("settings.gradle.kts", 'include(":core")\ninclude(":feature")\n')
        self._write("core/build.gradle.kts", "dependencies {}\n")
        self._write("feature/build.gradle.kts", 'dependencies { implementation(project(":core")) }\n')
        self._write(
            "core/src/main/java/demo/core/SessionStore.kt",
            """
            package demo.core

            class SessionStore {
                fun fetchActive(): String = "ok"
                fun resetSessionState() {}
            }
            """,
        )
        self._write(
            "feature/src/main/java/demo/feature/FeedController.kt",
            """
            package demo.feature

            class FeedController {
                fun refresh() {}
            }
            """,
        )
        self.store = Store(self.root / "state")
        self.store.register("demo/android", self.repo, "android")
        authorize(self.store, ["demo/android"], True)
        sync_repo(self.store, "demo/android")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _write(self, rel: str, content: str) -> Path:
        p = self.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def test_liveness_decay_eviction_auto_heal_and_symbol_staleness(self):
        pair_file = extract_dpo_pair_from_hunks(
            "pr-100",
            "feature/src/main/java/demo/feature/FeedController.kt",
            "Avoid blocking refresh on main thread; dispatch work asynchronously.",
            line=4,
            rejected_snippet="fun refresh() { Thread.sleep(100) }",
            chosen_snippet="suspend fun refresh() { yield() }",
            symbol="refresh",
            completed_at="2026-06-01T00:00:00Z",
        )
        ingest_preference_pairs(
            self.store,
            "demo/android",
            {"schema": "llr.preference_pair_batch.v1", "pairs": [pair_file]},
            approve=True,
        )

        # 1. File exists + symbol `refresh` exists -> active (also verify parameterized Swift-style symbols)
        r1 = reconcile_dpo_lifecycle(self.store, "demo/android", apply=True, now_iso="2026-06-15T00:00:00Z")
        self.assertEqual(r1["active"], 1)
        self.assertEqual(r1["stale"], 0)

        from local_learning_runtime.dpo_metabolism import _normalize_symbol_name
        self.assertEqual(_normalize_symbol_name("FeedController.configure(cell:with:)"), "configure")
        self.assertEqual(_normalize_symbol_name("FeatureFlagProviding.isEnabled()"), "isEnabled")
        self.assertEqual(_normalize_symbol_name("GenericStore<String>.fetch()"), "fetch")

        # 2. Rename symbol `refresh` -> `reloadAll` -> stale(symbol_deleted)
        self._write(
            "feature/src/main/java/demo/feature/FeedController.kt",
            "package demo.feature\nclass FeedController { fun reloadAll() {} }\n",
        )
        sync_repo(self.store, "demo/android")
        r2 = reconcile_dpo_lifecycle(self.store, "demo/android", apply=True, now_iso="2026-06-20T00:00:00Z")
        self.assertEqual(r2["stale"], 1)
        self.assertEqual(r2["transitions"][0]["reason"], "symbol_deleted")

        # 3. Restore symbol -> auto-heals back to active!
        self._write(
            "feature/src/main/java/demo/feature/FeedController.kt",
            "package demo.feature\nclass FeedController { fun refresh() {} }\n",
        )
        sync_repo(self.store, "demo/android")
        r3 = reconcile_dpo_lifecycle(self.store, "demo/android", apply=True, now_iso="2026-06-21T00:00:00Z")
        self.assertEqual(r3["active"], 1)
        self.assertEqual(r3["reactivated"], 1)

        # 4. Delete file WITHOUT re-running sync_repo -> live disk check detects deletion immediately,
        #    and grace period starts at first confirmed absence (NOT historical PR completed_at -> still stale, not prematurely evicted!)
        (self.repo / "feature/src/main/java/demo/feature/FeedController.kt").unlink()
        r4 = reconcile_dpo_lifecycle(self.store, "demo/android", apply=True, now_iso="2026-10-15T00:00:00Z")
        self.assertEqual(r4["stale"], 1)
        self.assertEqual(r4["evicted"], 0)
        self.assertEqual(r4["transitions"][0]["reason"], "path_deleted")

        # 91 days AFTER first confirmed absence -> evicted & excluded from retrieval
        r5 = reconcile_dpo_lifecycle(self.store, "demo/android", apply=True, now_iso="2027-01-15T00:00:00Z")
        self.assertEqual(r5["evicted"], 1)
        hits = query_preference_pairs(
            self.store,
            "demo/android",
            goal="FeedController refresh async",
            target_files=["feature/src/main/java/demo/feature/FeedController.kt"],
        )
        self.assertEqual(hits, [])

        # Re-ingesting the same evicted pair must NOT resurrect it to active!
        ingest_preference_pairs(
            self.store,
            "demo/android",
            {"schema": "llr.preference_pair_batch.v1", "pairs": [pair_file]},
            approve=True,
        )
        life = self.store.db.execute(
            "SELECT lifecycle FROM repo_preference_pairs WHERE workspace=? AND pair_id=?",
            ("demo/android", pair_file["pair_id"]),
        ).fetchone()[0]
        self.assertEqual(life, "evicted")

    def test_experiment3_architecture_migration_supersedes_old_dpo_with_zero_negative_transfer(self):
        # Old era: recommended LegacyClient.fetchSync()
        old_pair = extract_dpo_pair_from_hunks(
            "pr-old-1",
            "core/src/main/java/demo/core/SessionStore.kt",
            "Use LegacyClient.fetchSync() instead of raw socket calls in SessionStore.",
            line=4,
            rejected_snippet="val res = rawSocket.readBlocking()",
            chosen_snippet="val res = LegacyClient.fetchSync(accountId, timeoutMs)",
            completed_at="2026-01-10T00:00:00Z",
        )
        # New era: architecture migrated away from LegacyClient.fetchSync() to AsyncClient.fetch()
        new_pair = extract_dpo_pair_from_hunks(
            "pr-new-2",
            "core/src/main/java/demo/core/SessionStore.kt",
            "Do not use deprecated LegacyClient.fetchSync(); migrate to AsyncClient.fetch() with cancellation.",
            line=4,
            rejected_snippet="val res = LegacyClient.fetchSync(accountId, timeoutMs)",
            chosen_snippet="val res = asyncClient.fetch(accountId, timeoutMs)",
            completed_at="2026-07-01T00:00:00Z",
        )
        ingest_preference_pairs(
            self.store,
            "demo/android",
            {"schema": "llr.preference_pair_batch.v1", "pairs": [old_pair, new_pair]},
            approve=True,
        )

        dream_res = dream_pass(self.store, "demo/android", apply=True, approve=True)
        meta = dream_res["dpo_metabolism"]
        self.assertEqual(meta["active"], 1)
        self.assertEqual(meta["superseded"], 1)

        brief = build_pre_coding_brief(
            self.store,
            "demo/android",
            goal="Fetch session data in SessionStore",
            target_files=["core/src/main/java/demo/core/SessionStore.kt"],
        )
        returned_ids = [p["pair_id"] for p in brief.get("in_context_dpo_pairs", ())]
        self.assertIn(new_pair["pair_id"], returned_ids)
        self.assertNotIn(old_pair["pair_id"], returned_ids)

    def test_self_pr_rework_origin_outranks_team_pr_on_equal_match(self):
        team_pair = extract_dpo_pair_from_hunks(
            "pr-team-1",
            "core/src/main/java/demo/core/SessionStore.kt",
            "Validate session token expiry before caching session state.",
            line=4,
            rejected_snippet="cache[id] = session",
            chosen_snippet="if (!session.isExpired) cache[id] = session",
            origin="team_pr",
            completed_at="2026-12-01T00:00:00Z",
        )
        self_pair = extract_dpo_pair_from_hunks(
            "pr-self-2",
            "core/src/main/java/demo/core/SessionStore.kt",
            "Clear pending session token map before switching account context.",
            line=5,
            rejected_snippet="activeAccount = next",
            chosen_snippet="pendingTokens.clear(); activeAccount = next",
            origin="self_pr_rework",
            completed_at="2026-12-01T00:00:00Z",
        )
        ingest_preference_pairs(
            self.store,
            "demo/android",
            {"schema": "llr.preference_pair_batch.v1", "pairs": [team_pair, self_pair]},
            approve=True,
        )
        ranked = query_preference_pairs(
            self.store,
            "demo/android",
            goal="Update session token state in SessionStore",
            target_files=["core/src/main/java/demo/core/SessionStore.kt"],
            limit=2,
        )
        self.assertEqual(len(ranked), 2)
        self.assertEqual(ranked[0]["origin"], "self_pr_rework")
        self.assertEqual(ranked[0]["pair_id"], self_pair["pair_id"])

    def test_rulepack_candidate_promotion_enforces_zero_fp_backtest_approval_and_enforcement(self):
        # 3 distinct PRs rejecting `GlobalScope.launch` (0 FP in chosen) + 3 distinct PRs with a noisy token `helperCall(`
        # that ALSO appears in a chosen_snippet (must be rejected by zero-FP gate!), plus 3 reset_method PRs.
        pairs = []
        for idx in range(1, 4):
            pairs.append(extract_dpo_pair_from_hunks(
                f"pr-scope-{idx}",
                "core/src/main/java/demo/core/SessionStore.kt",
                f"Do not launch unstructured coroutines with GlobalScope.launch (case {idx}); use injected scope.",
                line=4,
                rejected_snippet=f"GlobalScope.launch {{ work{idx}() }}\nnoisyHelper({idx})",
                chosen_snippet=f"sessionScope.launch {{ work{idx}() }}",
                completed_at=f"2026-11-0{idx}T00:00:00Z",
            ))
            pairs.append(extract_dpo_pair_from_hunks(
                f"pr-reset-{idx}",
                "core/src/main/java/demo/core/SessionStore.kt",
                f"Mutable cache field must be cleared inside resetSessionState() on switch (case {idx}).",
                line=5,
                category="invariant_and_lifecycle",
                rejected_snippet=f"private var cache{idx} = mutableMapOf<String, Int>()",
                chosen_snippet=f"fun resetSessionState() {{ cache{idx}.clear() }}",
                completed_at=f"2026-11-1{idx}T00:00:00Z",
            ))
        # Add one pair whose chosen_snippet uses `noisyHelper(` -> forces FP > 0 for `noisyHelper(`!
        pairs.append(extract_dpo_pair_from_hunks(
            "pr-fp-guard",
            "core/src/main/java/demo/core/SessionStore.kt",
            "Keep using noisyHelper for safe formatting in SessionStore.",
            line=4,
            rejected_snippet="rawFormat(x)",
            chosen_snippet="noisyHelper(x)",
            completed_at="2026-11-20T00:00:00Z",
        ))
        ingest_preference_pairs(
            self.store,
            "demo/android",
            {"schema": "llr.preference_pair_batch.v1", "pairs": pairs},
            approve=True,
        )

        # Agreeing recurring PRs must NOT supersede each other when reconcile runs before promotion scan!
        rec_res = reconcile_dpo_lifecycle(self.store, "demo/android", apply=True)
        self.assertEqual(rec_res["superseded"], 0)

        # Multiple reviews on ONE PR (pr-single-rev-1, pr-single-rev-2, pr-single-rev-3) must NOT count as 3 PRs!
        single_pr_pairs = [
            extract_dpo_pair_from_hunks(
                f"gh-pr-999-rev-{i}",
                "core/src/main/java/demo/core/SessionStore.kt",
                f"Avoid FakeBadApi.run() in SessionStore review round {i}.",
                line=4,
                rejected_snippet=f"FakeBadApi.run({i})",
                chosen_snippet=f"GoodApi.run({i})",
                completed_at=f"2026-11-2{i}T00:00:00Z",
            )
            for i in range(1, 4)
        ]
        ingest_preference_pairs(
            self.store,
            "demo/android",
            {"schema": "llr.preference_pair_batch.v1", "pairs": single_pr_pairs},
            approve=True,
        )

        scan = synthesize_rulepack_candidates(self.store, "demo/android", min_support_prs=3, apply=True)
        cluster_keys = {c["cluster_key"] for c in scan["candidates"]}
        self.assertIn("forbidden_pattern::core:GlobalScope.launch", cluster_keys)
        self.assertIn("reset_completeness:resetSessionState", cluster_keys)
        self.assertNotIn("forbidden_pattern::core:noisyHelper(", cluster_keys)
        self.assertNotIn("forbidden_pattern::core:FakeBadApi.run", cluster_keys)
        self.assertGreaterEqual(scan["skipped_false_positive"], 1)

        listed = list_rulepack_candidates(self.store, "demo/android", status="pending")
        self.assertGreaterEqual(listed["count"], 2)
        gs_cand = next(c for c in listed["candidates"] if "GlobalScope.launch" in c["cluster_key"])
        rst_cand = next(c for c in listed["candidates"] if "resetSessionState" in c["cluster_key"])

        # Approval is fail-closed without approve=True and on stale spec_sha256 mismatch
        with self.assertRaisesRegex(RuntimeErrorBase, "approval"):
            approve_rulepack_candidate(self.store, "demo/android", gs_cand["candidate_id"], approve=False)
        with self.assertRaisesRegex(RuntimeErrorBase, "spec_sha256"):
            approve_rulepack_candidate(
                self.store, "demo/android", gs_cand["candidate_id"],
                approve=True, expected_spec_sha256="0" * 64,
            )

        # Promote via CLI with --severity ERROR + exact reviewed spec_sha256 -> enforced ONLY on `/core/`, NOT `hardcore/`!
        app_args = parser().parse_args([
            "--home", str(self.store.home),
            "rulepack-candidates", "approve", gs_cand["candidate_id"],
            "--workspace", "demo/android", "--severity", "ERROR",
            "--expected-spec-sha256", gs_cand["spec_sha256"], "--approve",
        ])
        app_res = dispatch(self.store, app_args)
        self.assertEqual(app_res["status"], "APPROVED")

        bad_diff = (
            "diff --git a/core/src/main/java/demo/core/SessionStore.kt b/core/src/main/java/demo/core/SessionStore.kt\n"
            "+++ b/core/src/main/java/demo/core/SessionStore.kt\n@@ -4,0 +4,1 @@\n"
            "+    GlobalScope.launch { fetchActive() }\n"
        )
        audit_res = audit_diff(self.store, self.repo, diff_text=bad_diff)
        self.assertEqual(audit_res["verdict"], "FAIL")

        other_mod_diff = (
            "diff --git a/hardcore/src/main/java/demo/hardcore/Other.kt b/hardcore/src/main/java/demo/hardcore/Other.kt\n"
            "+++ b/hardcore/src/main/java/demo/hardcore/Other.kt\n@@ -1,0 +1,1 @@\n"
            "+    GlobalScope.launch { fetchActive() }\n"
        )
        other_res = audit_diff(self.store, self.repo, diff_text=other_mod_diff)
        self.assertEqual(other_res["verdict"], "PASS")

        # Dismiss the reset candidate -> future dream scans do NOT re-propose it
        dismiss_rulepack_candidate(self.store, "demo/android", rst_cand["candidate_id"], approve=True)
        rescan = synthesize_rulepack_candidates(self.store, "demo/android", min_support_prs=3, apply=True)
        self.assertNotIn("reset_completeness:resetSessionState", {c["cluster_key"] for c in rescan["candidates"]})

        # forget_workspace cleans up all Phase 1/2/3 tables without FK constraint error
        forget_workspace(self.store, "demo/android", approve=True)
        self.assertEqual(
            self.store.db.execute("SELECT count(*) FROM repo_rulepack_candidates WHERE workspace=?", ("demo/android",)).fetchone()[0],
            0,
        )


if __name__ == "__main__":
    unittest.main()
