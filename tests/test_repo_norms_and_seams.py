import subprocess
import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.core import Store
from local_learning_runtime.learning import authorize, forget_workspace
from local_learning_runtime.repo_full_graph import (detect_stateful_contracts,
                                                    query_module_dag,
                                                    query_scope_sql,
                                                    sync_repo)
from local_learning_runtime.repo_index import permitted
from local_learning_runtime.repo_norms import (query_applicable_norms,
                                               sync_repo_norms)
from local_learning_runtime.review_distill import build_review_checklist


class RepoNormsAndSeamsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "archrepo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(self.repo), check=True)

        # Workspace-wide root norm, glob-scoped .github instruction, and module-scoped DESIGN.md
        self._write(
            "AGENTS.md",
            """
            # Workspace Engineering Rules
            - Never swallow CancellationException or fatal errors inside helper wrappers.
            - Always keep domain interfaces decoupled from transport wire models.
            """,
        )
        self._write(
            ".github/instructions/transport.instructions.md",
            """
            ---
            description: "Transport layer stateless pipeline rules"
            applyTo: "mobile/services/**"
            ---
            # Transport Pipeline Rules
            - Stream handlers must stay stateless; never store per-session mutable maps in transport handlers.
            - Never read business feature flags inside transport parsers.
            """,
        )
        self._write(
            ".github/workflows/deploy.yml",
            "name: ci\n",
        )
        self._write(
            "mobile/settings.gradle.kts",
            """
            include(":core")
            include(":services:transport")
            include(":features:checkout")
            """,
        )
        self._write("mobile/core/build.gradle.kts", "dependencies {}\n")
        self._write(
            "mobile/core/src/main/java/demo/core/PaymentGateway.kt",
            """
            package demo.core

            interface PaymentGateway {
                fun charge(amount: Int): Boolean
            }
            """,
        )
        self._write(
            "mobile/services/transport/build.gradle.kts",
            """
            dependencies {
                implementation(project(":core"))
            }
            """,
        )
        self._write(
            "mobile/services/transport/src/main/java/demo/transport/HttpPaymentGateway.kt",
            """
            package demo.transport

            import demo.core.PaymentGateway

            @Singleton
            class HttpPaymentGateway @Inject constructor() : PaymentGateway {
                @MainThread
                override fun charge(amount: Int): Boolean = amount > 0
            }
            """,
        )
        self._write(
            "mobile/services/transport/src/main/java/demo/transport/TransportDiModule.kt",
            """
            package demo.transport

            import demo.core.PaymentGateway

            @Module
            @InstallIn(SingletonComponent::class)
            abstract class TransportDiModule {
                @Binds
                abstract fun bindGateway(impl: HttpPaymentGateway): PaymentGateway

                @Provides
                @Singleton
                fun provideGatewayFactory(): PaymentGateway = HttpPaymentGateway()
            }
            """,
        )
        self._write(
            "mobile/features/checkout/DESIGN.md",
            """
            # Checkout Feature Architecture
            - Checkout screens must reuse PaymentGateway through DI and never construct HttpPaymentGateway directly.
            - Always clear pending checkout state inside resetForAccountSwitch().
            """,
        )
        self._write(
            "mobile/features/checkout/build.gradle.kts",
            """
            dependencies {
                implementation(project(":core"))
            }
            """,
        )
        self._write(
            "mobile/features/checkout/src/main/java/demo/checkout/CheckoutCoordinator.kt",
            """
            package demo.checkout

            import demo.core.PaymentGateway

            @Singleton
            class CheckoutCoordinator @Inject constructor(private val gateway: PaymentGateway) {
                fun submit(amount: Int): Boolean = gateway.charge(amount)
            }
            """,
        )

        self.store = Store(self.root / "state")
        self.store.register("arch/android", self.repo, "android")
        authorize(self.store, ["arch/android"], True)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _write(self, rel: str, content: str) -> Path:
        p = self.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content.strip() + "\n", encoding="utf-8")
        return p

    def test_github_allowlist_permits_instructions_only_and_blocks_workflows_and_secrets(self):
        self.assertTrue(permitted(Path(".github/copilot-instructions.md")))
        self.assertTrue(permitted(Path(".github/instructions/transport.instructions.md")))
        self.assertFalse(permitted(Path(".github/workflows/deploy.yml")))
        self.assertFalse(permitted(Path(".github/instructions/secret_token.md")))
        self.assertFalse(permitted(Path(".env")))
        self.assertFalse(permitted(Path(".git/config")))

    def test_scoped_norms_resolve_directory_inheritance_and_applyto_globs_by_specificity(self):
        stats = sync_repo_norms(self.store, "arch/android")
        self.assertEqual(stats["norms"], 3)
        self.assertGreaterEqual(stats["clauses"], 6)

        # Checkout path gets checkout/DESIGN.md FIRST (most specific), inherits AGENTS.md, excludes transport glob
        checkout_norms = query_applicable_norms(
            self.store, "arch/android",
            ["mobile/features/checkout/src/main/java/demo/checkout/CheckoutCoordinator.kt"],
        )
        checkout_paths = [n["path"] for n in checkout_norms]
        self.assertEqual(checkout_paths[0], "mobile/features/checkout/DESIGN.md")
        self.assertIn("AGENTS.md", checkout_paths)
        self.assertNotIn(".github/instructions/transport.instructions.md", checkout_paths)

        # Transport path gets .github/instructions/transport.instructions.md FIRST, excludes checkout/DESIGN.md
        transport_norms = query_applicable_norms(
            self.store, "arch/android",
            ["mobile/services/transport/src/main/java/demo/transport/HttpPaymentGateway.kt"],
        )
        transport_paths = [n["path"] for n in transport_norms]
        self.assertEqual(transport_paths[0], ".github/instructions/transport.instructions.md")
        self.assertIn("AGENTS.md", transport_paths)
        self.assertNotIn("mobile/features/checkout/DESIGN.md", transport_paths)

    def test_jvm_annotations_di_bindings_architectural_hubs_and_canonical_exemplars(self):
        res = sync_repo(self.store, "arch/android")
        self.assertEqual(res["norms"], 3)
        self.assertGreaterEqual(res["di_edges"], 2)

        # Module DAG for :services:transport surfaces norms, DI hubs, @Singleton/@MainThread contracts & exemplars
        dag = query_module_dag(self.store, "arch/android", ":services:transport")
        self.assertTrue(any(n["path"] == ".github/instructions/transport.instructions.md"
                            for n in dag["applicable_norms"]))
        hub_names = {h["name"].split(".")[-1]: h for h in dag["architectural_hubs"]}
        self.assertIn("TransportDiModule", hub_names)
        self.assertIn("Module", hub_names["TransportDiModule"].get("annotations", []))
        self.assertIn("HttpPaymentGateway", hub_names)
        self.assertIn("Singleton", hub_names["HttpPaymentGateway"].get("annotations", []))

        singletons = {s["name"].split(".")[-1]: s["markers"] for s in dag["stateful_singletons"]}
        self.assertIn("Singleton", singletons.get("HttpPaymentGateway", []))
        self.assertIn("MainThread", singletons.get("charge", []))

        exemplar_paths = [e["path"] for e in dag["canonical_exemplars"]]
        self.assertTrue(any(p.endswith("HttpPaymentGateway.kt") for p in exemplar_paths))

        # Scope query also includes norms & exemplars
        sc = query_scope_sql(self.store, "arch/android", "mobile/features/checkout")
        self.assertEqual(sc["applicable_norms"][0]["path"], "mobile/features/checkout/DESIGN.md")

    def test_review_checklist_injects_architecture_norms_and_stateful_singleton_contracts(self):
        sync_repo(self.store, "arch/android")
        changed = [
            "mobile/services/transport/src/main/java/demo/transport/HttpPaymentGateway.kt",
        ]
        stateful = detect_stateful_contracts(self.store, "arch/android", changed)
        self.assertTrue(any("Singleton" in s["markers"] for s in stateful))

        checklist = build_review_checklist(self.store, "arch/android", changed)
        norm_items = [it for it in checklist["items"] if it["source"] == "ARCHITECTURE_NORM"]
        self.assertGreaterEqual(len(norm_items), 1)
        self.assertIn("transport.instructions.md", norm_items[0]["check_question"])
        self.assertTrue(any(it["source"] == "STATEFUL_CONTRACT" for it in checklist["items"]))

    def test_cli_repo_norms_and_forget_workspace_cleanup(self):
        sync_repo(self.store, "arch/android")
        p = parser()
        out = dispatch(self.store, p.parse_args([
            "repo-norms", "--workspace", "arch/android",
            "--path", "mobile/features/checkout/src/main/java/demo/checkout/CheckoutCoordinator.kt",
        ]))
        self.assertEqual(out["schema"], "llr.repo_norms.v1")
        self.assertEqual(out["norms"][0]["path"], "mobile/features/checkout/DESIGN.md")

        forget_workspace(self.store, "arch/android", approve=True)
        cnt = self.store.db.execute("SELECT count(*) FROM repo_norms WHERE workspace='arch/android'").fetchone()[0]
        self.assertEqual(cnt, 0)

    def test_multiline_gradle_deps_hub_leaf_filtering_and_html_badge_stripping(self):
        from local_learning_runtime.repo_index import extract_topology
        from local_learning_runtime.repo_reviews import normalize_ado_pr

        # Multiline Gradle dependency call
        self._write(
            "mobile/features/checkout/build.gradle.kts",
            """
            dependencies {
                api(
                    project(":core")
                )
            }
            """,
        )
        topo = extract_topology(self.repo)
        by_name = {m["name"]: m for m in topo["modules"]}
        self.assertIn(":core", by_name[":features:checkout"]["api_deps"])

        # Generic sealed/helper names (Success/send) should not crowd out real hubs
        self._write(
            "mobile/features/checkout/src/main/java/demo/checkout/CheckoutOutcome.kt",
            """
            package demo.checkout
            sealed class CheckoutOutcome {
                object Success : CheckoutOutcome()
                object Failure : CheckoutOutcome()
                fun send() {}
                fun helper() { send(); send(); send(); send() }
            }
            """,
        )
        sync_repo(self.store, "arch/android")
        dag = query_module_dag(self.store, "arch/android", ":features:checkout")
        hub_shorts = {h["name"].split(".")[-1] for h in dag["architectural_hubs"]}
        self.assertNotIn("send", hub_shorts)
        self.assertIn("CheckoutCoordinator", hub_shorts)

        # Inline HTML badges / footers are stripped from ADO review summaries
        norm = normalize_ado_pr(
            {"pullRequestId": 99, "closedDate": "2026-12-28T00:00:00Z",
             "changedFilesSummary": {"secondComparingIteration": 2, "changeEntries": [{"item": {"path": "/a/Foo.kt"}}]}},
            [{"id": 1, "status": 2,
              "threadContext": {"filePath": "/a/Foo.kt", "rightFileStart": {"line": 10}},
              "pullRequestThreadContext": {"iterationContext": {"secondComparingIteration": 1}},
              "comments": [{"author": {"displayName": "Agency Review"}, "commentType": 1,
                            "content": "<span style='color:red'>Iteration #1</span>\n🤖 AI-generated\n**Blocking** Stop leaked session on cancel\n<sub>Posted by bot</sub><!-- hidden -->"}]}],
        )
        txt = norm["comments"][0]["text"]
        self.assertFalse(txt.startswith("<span"))
        self.assertIn("Stop leaked session on cancel", txt)
        self.assertNotIn("Posted by bot", txt)

    def test_monorepo_root_guidelines_upward_inheritance_and_callee_invariants(self):
        from local_learning_runtime.repo_full_graph import find_cross_module_callees

        mono = self.root / "monorepo"
        sub_android = mono / "apps" / "android"
        sub_android.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=str(mono), check=True)

        # Monorepo-root Android guideline (multiline YAML list applyTo + prose under # rule-slug)
        (mono / ".github" / "guidelines").mkdir(parents=True)
        (mono / ".github" / "guidelines" / "android-checkout.guidelines.md").write_text(
            "---\n"
            "name: android-checkout\n"
            "description: Android checkout concurrency and telemetry guidelines\n"
            "applyTo:\n"
            "  - \"apps/android/mobile/features/checkout/**\"\n"
            "  - \"otherapp/word/**\"\n"
            "---\n"
            "# avoid-blocking-main-thread\n"
            "  - Category: Concurrency\n\n"
            "  Always dispatch native checkout initialization off the main thread and verify cancellation.\n",
            encoding="utf-8",
        )
        # Sibling iOS-only guideline MUST NOT pollute Android workspace
        (mono / ".github" / "guidelines" / "ios-swiftui.guidelines.md").write_text(
            "---\n"
            "name: ios-swiftui\n"
            "description: iOS SwiftUI guidelines\n"
            "applyTo:\n"
            "  - \"apps/ios/**\"\n"
            "---\n"
            "# swiftui-rule\n"
            "  Never mutate SwiftUI state off MainActor.\n",
            encoding="utf-8",
        )
        (sub_android / "mobile" / "features" / "checkout").mkdir(parents=True)

        s2 = Store(self.root / "state2")
        try:
            s2.register("mono/android", sub_android, "android")
            authorize(s2, ["mono/android"], True)
            st = sync_repo_norms(s2, "mono/android")
            self.assertEqual(st["norms"], 1)
            norms = query_applicable_norms(
                s2, "mono/android", ["mobile/features/checkout/src/Checkout.kt"],
            )
            self.assertEqual(len(norms), 1)
            self.assertEqual(norms[0]["path"], "@repo_root/.github/guidelines/android-checkout.guidelines.md")
            self.assertEqual(norms[0]["scope_pattern"], "mobile/features/checkout/**")
            self.assertIn("Always dispatch native checkout initialization", norms[0]["clauses"][0]["text"])
        finally:
            s2.close()

        # Cross-module callee detection + async-cancel & bidirectional-error-isolation invariants
        sync_repo(self.store, "arch/android")
        callees = find_cross_module_callees(
            self.store, "arch/android",
            ["mobile/features/checkout/src/main/java/demo/checkout/CheckoutCoordinator.kt"],
        )
        self.assertTrue(any(c["target_module"] == ":core" and c["target_symbol"].endswith("PaymentGateway.charge")
                            for c in callees), f"Expected :core callee, got {callees}")

        diff_snippet = (
            "+    fun start() = delegate.start().flowOn(Dispatchers.IO.limitedParallelism(1))\n"
            "+    fun onText(raw: String) { try { codec.responseId(raw) } catch (e: Exception) {} }\n"
        )
        chk = build_review_checklist(
            self.store, "arch/android",
            ["mobile/features/checkout/src/main/java/demo/checkout/CheckoutCoordinator.kt"],
            diff_text=diff_snippet,
            max_items=16,
        )
        ref_ids = {it.get("ref_id") for it in chk["items"]}
        self.assertIn("inv-cross-module-callee", ref_ids)
        self.assertIn("inv-async-cancel-and-cleanup", ref_ids)
        self.assertIn("inv-bidirectional-error-isolation", ref_ids)


if __name__ == "__main__":
    unittest.main()
