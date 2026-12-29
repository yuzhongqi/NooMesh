import subprocess
import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.core import RuntimeErrorBase, Store
from local_learning_runtime.learning import authorize, forget_workspace
from local_learning_runtime.mcp import respond
from local_learning_runtime.repo_full_graph import (audit_module_boundaries,
                                                    has_materialized_graph,
                                                    query_module_dag,
                                                    query_scope_sql,
                                                    query_symbol_sql,
                                                    sync_repo)
from local_learning_runtime.repo_index import extract_topology
from local_learning_runtime.review_distill import build_review_checklist


class RepoFullGraphTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "polyrepo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(self.repo), check=True)

        # Nested Gradle workspace under mobile/settings.gradle.kts with quoted // path and comments
        self._write(
            "mobile/settings.gradle.kts",
            """
            rootProject.name = "demo"
            // include(":commented-out")
            include(":core:contracts")
            include(":core:runtime")
            include(":services:sync")
            include(":features:billing")
            project(":features:billing").projectDir = file("features//billing") // inline comment
            include(":features:search")
            include(":app")
            """,
        )
        self._write("mobile/core/contracts/consumer-rules.pro", "-keep class demo.contracts.** { *; }\n")
        self._write("mobile/core/contracts/build.gradle.kts", "dependencies {}\n")
        self._write(
            "mobile/core/contracts/src/main/java/demo/contracts/QuotaPolicy.kt",
            """
            package demo.contracts

            interface QuotaPolicy {
                fun remaining(): Int
            }
            """,
        )
        self._write(
            "mobile/core/runtime/build.gradle.kts",
            """
            dependencies {
                api(project(":core:contracts"))
            }
            """,
        )
        self._write(
            "mobile/core/runtime/src/main/java/demo/runtime/DefaultQuotaPolicy.kt",
            """
            package demo.runtime

            import demo.contracts.QuotaPolicy

            class DefaultQuotaPolicy : QuotaPolicy {
                override fun remaining(): Int = 100
            }
            """,
        )
        self._write(
            "mobile/services/sync/build.gradle.kts",
            """
            dependencies {
                implementation(projects.core.runtime)
            }
            """,
        )
        self._write(
            "mobile/services/sync/src/main/java/demo/sync/SyncEngine.kt",
            """
            package demo.sync

            import demo.contracts.QuotaPolicy
            import demo.runtime.DefaultQuotaPolicy

            class SyncEngine(private val policy: QuotaPolicy = DefaultQuotaPolicy()) {
                fun sync(): Int = policy.remaining()
            }
            """,
        )
        self._write(
            "mobile/features/billing/build.gradle.kts",
            """
            dependencies {
                implementation(project(":core:contracts"))
                testImplementation(project(":core:runtime"))
            }
            """,
        )
        self._write(
            "mobile/features/billing/src/main/java/demo/billing/BillingViewModel.kt",
            """
            package demo.billing

            import demo.contracts.QuotaPolicy
            import demo.search.SearchHelper

            class BillingViewModel(private val policy: QuotaPolicy) {
                fun load(): Int {
                    SearchHelper.ping()
                    return policy.remaining()
                }
            }
            """,
        )
        self._write(
            "mobile/features/search/build.gradle.kts",
            """
            dependencies {
                implementation(project(":core:contracts"))
            }
            """,
        )
        self._write(
            "mobile/features/search/src/main/java/demo/search/SearchHelper.kt",
            """
            package demo.search

            object SearchHelper {
                fun ping(): Int = 1
            }
            """,
        )
        self._write(
            "mobile/app/build.gradle.kts",
            """
            dependencies {
                implementation(project(":features:billing"))
                implementation(project(":features:search"))
                implementation(project(":services:sync"))
            }
            """,
        )
        self._write(
            "mobile/app/src/main/java/demo/app/MainActivity.kt",
            """
            package demo.app

            import demo.billing.BillingViewModel
            import demo.runtime.DefaultQuotaPolicy

            class MainActivity {
                fun onCreate() {
                    BillingViewModel(DefaultQuotaPolicy()).load()
                }
            }
            """,
        )

        self.store = Store(self.root / "state")
        self.store.register("poly/android", self.repo, "android")
        authorize(self.store, ["poly/android"], True)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _write(self, rel: str, content: str) -> Path:
        p = self.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content.strip() + "\n", encoding="utf-8")
        return p

    def test_nested_gradle_manifest_typed_edges_and_quote_safe_comments(self):
        topo = extract_topology(self.repo)
        self.assertEqual(topo["kind"], "gradle")
        self.assertEqual(topo["manifests"], ["mobile/settings.gradle.kts"])
        by_name = {m["name"]: m for m in topo["modules"]}
        self.assertNotIn(":commented-out", by_name)
        self.assertEqual(
            set(by_name.keys()),
            {":core:contracts", ":core:runtime", ":services:sync",
             ":features:billing", ":features:search", ":app"},
        )
        # Double-slash quoted path with trailing // comment resolved cleanly
        self.assertEqual(by_name[":features:billing"]["path"], "mobile/features/billing")
        # Typed api vs implementation vs test deps
        self.assertEqual(by_name[":core:runtime"]["api_deps"], [":core:contracts"])
        self.assertIn(":core:contracts", by_name[":core:runtime"]["deps"])
        self.assertEqual(by_name[":services:sync"]["deps"], [":core:runtime"])
        self.assertEqual(by_name[":features:billing"]["deps"], [":core:contracts"])
        self.assertEqual(by_name[":features:billing"]["test_deps"], [":core:runtime"])
        # Public surface & layer inference
        self.assertIn("consumer-rules.pro", by_name[":core:contracts"]["public_surface"])
        self.assertEqual(by_name[":core:contracts"]["layer"], "contract")
        self.assertEqual(by_name[":app"]["layer"], "app")

    def test_sync_repo_incremental_resume_delete_and_sqlite_materialization(self):
        # First pass with tight file cap tests resumable incremental sync
        p1 = sync_repo(self.store, "poly/android", max_files=3)
        self.assertEqual(p1["schema"], "llr.repo_sync.v1")
        self.assertTrue(p1["partial"])
        self.assertEqual(p1["parsed_new"], 3)
        self.assertTrue(has_materialized_graph(self.store, "poly/android"))

        # Second pass completes the remaining files without reparsing the first 3
        p2 = sync_repo(self.store, "poly/android")
        self.assertFalse(p2["partial"])
        self.assertGreaterEqual(p2["reused"], 3)
        self.assertGreater(p2["indexed"], 6)
        self.assertEqual(p2["modules"], 6)
        self.assertGreaterEqual(p2["implements_edges"], 1)

        # Third pass with zero edits is an instant no-op reuse pass
        p3 = sync_repo(self.store, "poly/android")
        self.assertEqual(p3["parsed_new"], 0)
        self.assertEqual(p3["removed"], 0)
        self.assertEqual(p3["reused"], p3["discovered"])

        # Add a temporary file, sync, then delete it and verify cleanup
        extra = self._write("mobile/features/search/src/main/java/demo/search/TempHelper.kt",
                            "package demo.search\nclass TempHelper\n")
        p4 = sync_repo(self.store, "poly/android")
        self.assertEqual(p4["parsed_new"], 1)
        extra.unlink()
        p5 = sync_repo(self.store, "poly/android")
        self.assertEqual(p5["removed"], 1)
        leftover = self.store.db.execute(
            "SELECT 1 FROM repo_graph_nodes WHERE workspace='poly/android' AND path LIKE '%TempHelper.kt'"
        ).fetchone()
        self.assertIsNone(leftover)

    def test_sql_module_dag_scope_and_symbol_queries(self):
        sync_repo(self.store, "poly/android")

        # Overview DAG
        overview = query_module_dag(self.store, "poly/android")
        self.assertEqual(overview["total_modules"], 6)
        self.assertGreaterEqual(overview["api_deps_count"], 1)

        # Single module DAG: :core:contracts has direct dependents (:core:runtime, :features:billing, :features:search)
        # and transitive dependents including :services:sync and :app (5 total!)
        contracts = query_module_dag(self.store, "poly/android", ":core:contracts")
        self.assertEqual(contracts["module"]["layer"], "contract")
        self.assertEqual(contracts["dependents"]["direct_count"], 3)
        self.assertEqual(contracts["dependents"]["transitive_count"], 5)
        self.assertTrue(any(s["name"].endswith("QuotaPolicy") and s["implementations"] >= 1
                            for s in contracts["top_symbols"]))

        # Fast SQL scope drilldown returns cross-file implementations
        drill = query_scope_sql(self.store, "poly/android", "mobile/core/contracts", goal="QuotaPolicy")
        self.assertGreaterEqual(drill["files_indexed"], 1)
        self.assertTrue(any(i["name"].endswith("QuotaPolicy") for i in drill["interfaces"]))

        # Fast SQL symbol query resolves QuotaPolicy -> DefaultQuotaPolicy
        sym = query_symbol_sql(self.store, "poly/android", "QuotaPolicy")
        self.assertIsNotNone(sym)
        self.assertEqual(sym["module"]["name"], ":core:contracts")
        self.assertTrue(any(i["name"].endswith("DefaultQuotaPolicy") for i in sym["implementations"]))

    def test_module_boundary_audit_detects_undeclared_edges_allows_api_reexports_and_flags_blast_radius(self):
        sync_repo(self.store, "poly/android")

        # :services:sync -> :core:contracts is ALLOWED via transitive api(:core:contracts) on :core:runtime!
        # :features:billing -> :features:search is UNDECLARED!
        # :core:contracts has 3 direct / 5 transitive dependents + consumer-rules.pro -> HIGH BLAST RADIUS!
        res = audit_module_boundaries(
            self.store,
            "poly/android",
            [
                "mobile/services/sync/src/main/java/demo/sync/SyncEngine.kt",
                "mobile/features/billing/src/main/java/demo/billing/BillingViewModel.kt",
                "mobile/core/contracts/src/main/java/demo/contracts/QuotaPolicy.kt",
            ],
        )
        undeclared = res["undeclared_cross_module_edges"]
        self.assertTrue(
            any(e["source_module"] == ":features:billing" and e["target_module"] == ":features:search"
                for e in undeclared),
            f"Expected undeclared billing->search edge, got: {undeclared}",
        )
        self.assertFalse(
            any(e["source_module"] == ":services:sync" and e["target_module"] == ":core:contracts"
                for e in undeclared),
            "Transitive api() re-export should not be flagged as undeclared",
        )
        self.assertTrue(any(m["name"] == ":core:contracts" for m in res["high_blast_radius"]))

        # Integrated into build_review_checklist
        checklist = build_review_checklist(
            self.store,
            "poly/android",
            [
                "mobile/features/billing/src/main/java/demo/billing/BillingViewModel.kt",
                "mobile/core/contracts/src/main/java/demo/contracts/QuotaPolicy.kt",
            ],
        )
        sources = [it["source"] for it in checklist["items"]]
        self.assertIn("MODULE_BOUNDARY", sources)

    def test_cli_repo_sync_mcp_module_consent_and_forget_workspace_cleanup(self):
        p = parser()
        synced = dispatch(self.store, p.parse_args(["repo-sync", "--workspace", "poly/android"]))
        self.assertEqual(synced["schema"], "llr.repo_sync.v1")
        self.assertEqual(synced["modules"], 6)

        dag = dispatch(self.store, p.parse_args(["repo-graph", "--workspace", "poly/android", "--module", ":core:contracts"]))
        self.assertEqual(dag["module"]["name"], ":core:contracts")

        # MCP local_repo_graph(module=...) requires prior shared repository learning
        with self.assertRaises(RuntimeErrorBase):
            respond(self.store, {
                "method": "tools/call",
                "params": {"name": "local_repo_graph",
                           "arguments": {"workspace": "poly/android", "module": ":core:contracts"}},
            })

        # forget_workspace cleans all 4 new graph tables completely
        forget_workspace(self.store, "poly/android", approve=True)
        for tbl in ("repo_graph_nodes", "repo_graph_edges", "repo_modules", "repo_module_deps"):
            cnt = self.store.db.execute(f"SELECT count(*) FROM {tbl} WHERE workspace='poly/android'").fetchone()[0]
            self.assertEqual(cnt, 0, f"Table {tbl} not cleaned by forget_workspace")

    def test_shared_surface_callers_and_semantic_doc_query_companions(self):
        from local_learning_runtime.repo_full_graph import (
            find_semantic_doc_and_query_companions,
            find_shared_surface_callers,
        )

        # Add docs/ and a .kql analytics query referencing QuotaPolicy + a feature gate doc
        docs_dir = self.repo / "docs"
        docs_dir.mkdir(parents=True, exist_ok=True)
        (docs_dir / "feature_gates.md").write_text(
            "# Feature Gates\n\n| Gate | Default |\n|---|---|\n| ExistingGateCG | on |\n",
            encoding="utf-8",
        )
        (docs_dir / "quota_telemetry.md").write_text(
            "# Quota Telemetry\n\nEmits `QuotaPolicy` decisions and `QuotaExhaustedEvent` rows.\n",
            encoding="utf-8",
        )
        (docs_dir / "quota_p95.kql").write_text(
            "App_QuotaEvents | where Data_EventName == 'QuotaExhaustedEvent' | project Data_QuotaPolicy, LatencyMs\n",
            encoding="utf-8",
        )
        (docs_dir / "unrelated_guide.md").write_text(
            "# Unrelated Guide\n\nNothing to do with billing or gates.\n",
            encoding="utf-8",
        )

        sync_repo(self.store, "poly/android")

        shared = find_shared_surface_callers(
            self.store,
            "poly/android",
            ["mobile/core/contracts/src/main/java/demo/contracts/QuotaPolicy.kt"],
            min_caller_files=2,
        )
        self.assertTrue(
            any("QuotaPolicy" in s["symbol"] and s["caller_files_count"] >= 2
                and set(s["caller_modules"]) >= {":features:billing", ":services:sync"}
                for s in shared),
            f"Expected QuotaPolicy shared surface with >=2 callers across modules, got: {shared}",
        )

        diff = (
            "diff --git a/mobile/core/contracts/src/main/java/demo/contracts/QuotaPolicy.kt "
            "b/mobile/core/contracts/src/main/java/demo/contracts/QuotaPolicy.kt\n"
            "+++ b/mobile/core/contracts/src/main/java/demo/contracts/QuotaPolicy.kt\n"
            "@@ -1,0 +2,3 @@\n"
            "+const val NEW_QUOTA_ROLLOUT_CG = \"NewQuotaRolloutCG\"\n"
            "+const val TELEMETRY_EVENT = \"QuotaExhaustedEvent\"\n"
        )
        companions = find_semantic_doc_and_query_companions(
            self.store,
            "poly/android",
            ["mobile/core/contracts/src/main/java/demo/contracts/QuotaPolicy.kt"],
            diff_text=diff,
        )
        comp_paths = {c["path"] for c in companions}
        self.assertIn("docs/quota_p95.kql", comp_paths)
        self.assertIn("docs/quota_telemetry.md", comp_paths)
        self.assertIn("docs/feature_gates.md", comp_paths)
        self.assertNotIn("docs/unrelated_guide.md", comp_paths)

        # Once a doc is included in changed_files, it is no longer flagged as missing.
        companions_after = find_semantic_doc_and_query_companions(
            self.store,
            "poly/android",
            ["mobile/core/contracts/src/main/java/demo/contracts/QuotaPolicy.kt", "docs/feature_gates.md"],
            diff_text=diff,
        )
        self.assertNotIn("docs/feature_gates.md", {c["path"] for c in companions_after})


if __name__ == "__main__":
    unittest.main()
