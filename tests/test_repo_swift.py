import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.core import Store
from local_learning_runtime.learning import authorize
from local_learning_runtime.repo_full_graph import (
    detect_stateful_contracts,
    find_one_hop_callee_and_impl_contracts,
    find_shared_surface_callers,
    sync_repo,
)
from local_learning_runtime.repo_index import extract_topology, role, summarize
from local_learning_runtime.repo_post_training import (
    build_pre_coding_brief,
    show_module_prior,
    synthesize_module_priors,
)
from local_learning_runtime.rulepacks import set_rulepack
from local_learning_runtime.structural_gates import audit_diff


class RepoSwiftEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, base: Path, rel: str, content: str) -> Path:
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def test_swift_parser_handles_protocols_actors_extensions_interpolation_and_conditional_compilation(self):
        swift_src = '''
        import Foundation
        @testable import CoreContracts

        /* Outer /* nested block comment */ end */
        #if os(iOS)
        @MainActor
        public final class SessionCoordinator: CoordinatorProtocol {
        #else
        @MainActor
        public final class SessionCoordinator: DesktopCoordinatorProtocol {
        #endif
            private let billing: any BillingService
            private let rawPattern = #"hello "quoted" \\(not_interp)"#

            public init(billing: any BillingService) {
                self.billing = billing
            }

            public func submit(prompt: String) async throws -> String {
                let msg = "Submitting \\(prompt.replacingOccurrences(of: "\\"", with: "'"))"
                FeatureFlags.shared.record(msg)
                return try await billing.checkQuota(for: prompt)
            }
        }

        public actor QuotaLedger: LedgerProtocol {
            private let lock = OSAllocatedUnfairLock()
            public func reserve() {
                lock.withLock { }
            }
        }

        extension SessionCoordinator: Resettable {
            public func resetState() {
                self.submit(prompt: "reset")
            }
        }
        '''
        summary = summarize(Path("Sources/Core/SessionCoordinator.swift"), swift_src.encode("utf-8"), b"k" * 32)
        self.assertIsNotNone(summary)
        self.assertEqual(summary["parsed"], "swift")

        defs = {name: flags for name, _, _, flags in summary["definitions"]}
        self.assertIn("SessionCoordinator", defs)
        self.assertIn("MainActor", defs["SessionCoordinator"].get("annotations", []))
        self.assertIn("SessionCoordinator.submit", defs)
        self.assertIn("async", defs["SessionCoordinator.submit"].get("structure", {}))
        self.assertIn("throw", defs["SessionCoordinator.submit"].get("structure", {}))
        self.assertIn("QuotaLedger", defs)
        self.assertIn("Actor", defs["QuotaLedger"].get("annotations", []))
        self.assertIn("lock", defs["QuotaLedger.reserve"].get("structure", {}))
        self.assertIn("SessionCoordinator.resetState", defs)
        # Extension must NOT create a duplicate class node for SessionCoordinator
        coord_defs = [d for d in summary["definitions"] if d[0] == "SessionCoordinator"]
        self.assertEqual(len(coord_defs), 1)

        bases = {(src, dst) for src, dst, _ in summary["bases"]}
        self.assertIn(("SessionCoordinator", "CoordinatorProtocol"), bases)
        self.assertIn(("QuotaLedger", "LedgerProtocol"), bases)
        self.assertIn(("SessionCoordinator", "Resettable"), bases)

        calls = {(src, dst) for src, dst, _ in summary["calls"]}
        self.assertIn(("SessionCoordinator.submit", "BillingService.checkQuota"), calls)
        self.assertIn(("SessionCoordinator.submit", "FeatureFlags.record"), calls)
        self.assertIn(("SessionCoordinator.resetState", "SessionCoordinator.submit"), calls)

    def test_objc_parser_extracts_interfaces_protocols_categories_and_message_sends(self):
        header_src = '''
        #import <Foundation/Foundation.h>
        #import "BillingService.h"

        @protocol QuotaProviding <NSObject>
        - (BOOL)hasQuota;
        @end

        @interface SessionController : NSObject <QuotaProviding>
        @property (nonatomic, strong) BillingClient *client;
        - (void)refreshSession;
        @end
        '''
        impl_src = '''
        #import "SessionController.h"

        @interface SessionController ()
        @property (nonatomic, strong) id<QuotaProviding> provider;
        @property (nonatomic, strong) BillingClient *client;
        @end

        @implementation SessionController
        - (void)refreshSession {
            @synchronized(self) {
                [self.provider hasQuota];
                [_client fetchBalance];
                [BillingClient warmCache];
            }
        }
        @end
        '''
        h_sum = summarize(Path("Sources/SessionController.h"), header_src.encode("utf-8"), b"k" * 32)
        m_sum = summarize(Path("Sources/SessionController.m"), impl_src.encode("utf-8"), b"k" * 32)
        self.assertEqual(h_sum["parsed"], "objc")
        self.assertEqual(m_sum["parsed"], "objc")
        h_defs = {name: flags for name, _, _, flags in h_sum["definitions"]}
        self.assertIn("QuotaProviding", h_defs)
        self.assertIn("SessionController", h_defs)
        self.assertIn(("SessionController", "QuotaProviding"), {(s, d) for s, d, _ in h_sum["bases"]})
        m_defs = {name: flags for name, _, _, flags in m_sum["definitions"]}
        self.assertTrue(m_defs["SessionController"].get("objc_impl"))
        self.assertIn("lock", m_defs["SessionController.refreshSession"].get("structure", {}))
        m_calls = {(s, d) for s, d, _ in m_sum["calls"]}
        self.assertIn(("SessionController.refreshSession", "QuotaProviding.hasQuota"), m_calls)
        self.assertIn(("SessionController.refreshSession", "BillingClient.fetchBalance"), m_calls)
        self.assertIn(("SessionController.refreshSession", "BillingClient.warmCache"), m_calls)

    def test_rubber_duck_regressions_malformed_manifest_symlink_scoped_upgrade_objc_selectors_and_test_names(self):
        import time

        # 1. Malformed 32 KB Package.swift does not hang (O(N), << 0.5s)
        bad_repo = self.root / "bad_manifest"
        self._write(bad_repo, "Package.swift", ".target(name: \"A\"\n" * 1800)
        t0 = time.monotonic()
        extract_topology(bad_repo)
        self.assertLess(time.monotonic() - t0, 0.5)

        # 2. Multi-manifest colliding target names are namespaced without overwriting each other
        multi = self.root / "multi_spm"
        self._write(multi, "PkgA/Package.swift", 'let p = Package(name: "A", targets: [.target(name: "Core")])\n')
        self._write(multi, "PkgA/Sources/Core/A.swift", "public struct A {}\n")
        self._write(multi, "PkgB/Package.swift", 'let p = Package(name: "B", targets: [.target(name: "Core")])\n')
        self._write(multi, "PkgB/Sources/Core/B.swift", "public struct B {}\n")
        multi_topo = extract_topology(multi)
        mod_names = {m["name"] for m in multi_topo["modules"]}
        self.assertEqual(mod_names, {"PkgA:Core", "PkgB:Core"})

        # 3. Swift extended regex literal #/[}]/# & multiline generic return preserve enclosing scope
        rx_src = '''
        public final class RegexOwner {
            private let matcher = #/[}]+/#
            public func parse(
                input: String
            ) -> Result<
                String,
                Error
            > {
                Helper.run(input)
                return .success(input)
            }
        }
        '''
        rx_sum = summarize(Path("Sources/RegexOwner.swift"), rx_src.encode("utf-8"), b"k" * 32)
        self.assertIn(("RegexOwner.parse", "Helper.run"), {(s, d) for s, d, _ in rx_sum["calls"]})

        # 4. ObjC full selectors & .h/.m method resolution create distinct edges without ambiguity
        objc_repo = self.root / "objc_repo"
        objc_repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(objc_repo), check=True)
        self._write(
            objc_repo,
            "Sources/TableHandler.h",
            '''
            @interface TableHandler : NSObject
            - (void)tableView:(id)tv didSelectRowAtIndexPath:(id)ip;
            - (id)tableView:(id)tv cellForRowAtIndexPath:(id)ip;
            @end
            ''',
        )
        self._write(
            objc_repo,
            "Sources/TableHandler.m",
            '''
            #import "TableHandler.h"
            @implementation TableHandler
            - (void)tableView:(id)tv didSelectRowAtIndexPath:(id)ip {
                [self tableView:tv cellForRowAtIndexPath:ip];
            }
            - (id)tableView:(id)tv cellForRowAtIndexPath:(id)ip { return nil; }
            @end
            ''',
        )
        self._write(
            objc_repo,
            "Sources/Caller.m",
            '''
            #import "TableHandler.h"
            @interface Caller : NSObject
            @property (nonatomic, strong) TableHandler *handler;
            @end
            @implementation Caller
            - (void)tap {
                [self.handler tableView:nil didSelectRowAtIndexPath:nil];
            }
            @end
            ''',
        )
        store = Store(self.root / "rd_state")
        try:
            store.register("objc-demo/ios", objc_repo, "ios")
            authorize(store, ["objc-demo/ios"], True)
            res = sync_repo(store, "objc-demo/ios")
            self.assertGreaterEqual(res["edges"], 2)
            edge_targets = {
                r[0] for r in store.db.execute(
                    "SELECT t.name FROM repo_graph_edges e "
                    "JOIN repo_graph_nodes t ON t.workspace=e.workspace AND t.id=e.target "
                    "WHERE e.workspace=? AND e.kind='calls'",
                    ("objc-demo/ios",),
                )
            }
            self.assertIn("TableHandler.tableView:didSelectRowAtIndexPath:", edge_targets)
            self.assertIn("TableHandler.tableView:cellForRowAtIndexPath:", edge_targets)

            # 5. Scoped legacy upgrade must NOT drop out-of-scope indexed files
            self._write(objc_repo, "Other/KeepMe.swift", "public struct KeepMe {}\n")
            sync_repo(store, "objc-demo/ios")
            with store.transaction():
                row = store.db.execute(
                    "SELECT body FROM repo_files WHERE workspace=? AND path=?",
                    ("objc-demo/ios", "Other/KeepMe.swift"),
                ).fetchone()
                old = json.loads(row["body"])
                old["parsed"] = "declarations"
                store.db.execute(
                    "UPDATE repo_files SET body=? WHERE workspace=? AND path=?",
                    (json.dumps(old), "objc-demo/ios", "Other/KeepMe.swift"),
                )
            sync_repo(store, "objc-demo/ios", scope="Sources")
            still_there = store.db.execute(
                "SELECT 1 FROM repo_graph_nodes WHERE workspace=? AND path=?",
                ("objc-demo/ios", "Other/KeepMe.swift"),
            ).fetchone()
            self.assertIsNotNone(still_there)

            # 6. Latest.swift / Contest.swift are production files (not tests), symlink Sources cannot escape,
            #    and typed `private let cache: NSCache<...> = .init()` triggers reset_method_completeness!
            outside = self.root / "outside_secret"
            outside.mkdir()
            (outside / "LeakedEligibility.swift").write_text(
                "extension AppConfig { var isSecretModeActive: Bool { flags.enableSecretMode } }\n",
                encoding="utf-8",
            )
            gate_repo = self.root / "gate_sec"
            gate_repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=str(gate_repo), check=True)
            (gate_repo / "Sources").symlink_to(outside)
            self._write(
                gate_repo,
                "App/Latest.swift",
                '''
                final class Latest {
                    private let cache: NSCache<NSString, AnyObject> = .init()
                    func resetAll() {}
                }
                ''',
            )
            store.register("sec-ios/ios", gate_repo, "ios")
            authorize(store, ["sec-ios/ios"], True)
            set_rulepack(store, {
                "schema": "llr.rulepack.v1",
                "id": "sec-ios-pack",
                "workspace": "sec-ios/ios",
                "rules": [
                    {
                        "id": "no_escape",
                        "kind": "wrapper_bypass",
                        "severity": "ERROR",
                        "wrapper_file_globs": ["*Eligibility*.swift"],
                        "wrapper_decl_regex": r"\bvar\s+is([A-Za-z0-9_]+)Active\s*:\s*Bool\b",
                        "raw_read_regex": r"\bflags\.enable([A-Za-z0-9_]+)\b",
                    },
                    {
                        "id": "reset_latest",
                        "kind": "reset_method_completeness",
                        "severity": "ERROR",
                        "reset_method_regex": r"\bfunc\s+(resetAll)\s*\(",
                    },
                ],
            }, approve=True)
            sec_diff = (
                "diff --git a/App/Latest.swift b/App/Latest.swift\n"
                "+++ b/App/Latest.swift\n@@ -1,0 +1,2 @@\n"
                "+    private let cache: NSCache<NSString, AnyObject> = .init()\n"
                "+    if flags.enableSecretMode {}\n"
            )
            sec_res = audit_diff(store, gate_repo, diff_text=sec_diff)
            rules_hit = [v["rule"] for v in sec_res["violations"]]
            self.assertNotIn("no_escape", rules_hit)  # symlinked Sources outside repo must NOT be read
            self.assertIn("reset_latest", rules_hit)  # Latest.swift is prod, NSCache .init() caught!
        finally:
            store.close()

    def test_ios_topology_extracts_swiftpm_tuist_and_cocoapods_dags(self):
        # 1. SwiftPM Package.swift
        spm_repo = self.root / "spm_repo"
        self._write(
            spm_repo,
            "Package.swift",
            '''
            // swift-tools-version: 5.9
            import PackageDescription
            let package = Package(
                name: "DemoKit",
                targets: [
                    .target(name: "CoreContracts"),
                    .target(name: "CoreRuntime", dependencies: ["CoreContracts"]),
                    .target(name: "FeatureChat", dependencies: [.target(name: "CoreContracts"), .byName(name: "CoreRuntime")]),
                    .testTarget(name: "FeatureChatTests", dependencies: ["FeatureChat"]),
                ]
            )
            ''',
        )
        self._write(spm_repo, "Sources/CoreContracts/Contract.swift", "public protocol Demo {}\n")
        self._write(spm_repo, "Sources/CoreRuntime/Runtime.swift", "public struct Impl: Demo {}\n")
        self._write(spm_repo, "Sources/FeatureChat/Chat.swift", "public struct Chat {}\n")
        self._write(spm_repo, "Tests/FeatureChatTests/ChatTests.swift", "final class ChatTests {}\n")
        spm_topo = extract_topology(spm_repo)
        self.assertEqual(spm_topo["kind"], "swiftpm")
        spm_mods = {m["name"]: m for m in spm_topo["modules"]}
        self.assertEqual(spm_mods["CoreRuntime"]["deps"], ["CoreContracts"])
        self.assertEqual(sorted(spm_mods["FeatureChat"]["deps"]), ["CoreContracts", "CoreRuntime"])
        self.assertEqual(spm_mods["FeatureChatTests"]["test_deps"], ["FeatureChat"])
        self.assertEqual(spm_mods["FeatureChatTests"]["layer"], "test")
        self.assertEqual(role(Path("Package.swift")), "config")
        self.assertEqual(role(Path("FeatureChatTests/Helper.swift")), "test")

        # 2. Tuist Project.swift (with external-only Tuist/Package.swift ignored)
        tuist_repo = self.root / "tuist_repo"
        self._write(tuist_repo, "Tuist/Package.swift", 'let package = Package(name: "Deps", dependencies: [])\n')
        self._write(
            tuist_repo,
            "CoreKit/Project.swift",
            '''
            let project = Project(name: "CoreKit", targets: [
                .target(name: "CoreKit", product: .framework, sources: ["Sources/**"], dependencies: []),
            ])
            ''',
        )
        self._write(tuist_repo, "CoreKit/Sources/Core.swift", "public protocol Core {}\n")
        self._write(
            tuist_repo,
            "ChatApp/Project.swift",
            '''
            let project = Project(name: "ChatApp", targets: [
                Target.target(
                    name: "ChatFeature",
                    product: .framework,
                    sources: ["ChatFeature/Sources/**"],
                    dependencies: [.project(target: "CoreKit", path: "../CoreKit")]
                ),
                Target.target(
                    name: "ChatFeatureTests",
                    product: .unitTests,
                    sources: ["ChatFeatureTests/**"],
                    dependencies: [.target(name: "ChatFeature")]
                ),
            ])
            ''',
        )
        self._write(tuist_repo, "ChatApp/ChatFeature/Sources/View.swift", "public struct V {}\n")
        self._write(tuist_repo, "ChatApp/ChatFeatureTests/ViewTests.swift", "final class VT {}\n")
        tuist_topo = extract_topology(tuist_repo)
        self.assertEqual(tuist_topo["kind"], "tuist")
        t_mods = {m["name"]: m for m in tuist_topo["modules"]}
        self.assertEqual(t_mods["ChatFeature"]["deps"], ["CoreKit"])
        self.assertEqual(t_mods["ChatFeatureTests"]["test_deps"], ["ChatFeature"])

        # 3. CocoaPods *.podspec inside PodspecTemplates/
        pod_repo = self.root / "pod_repo"
        self._write(
            pod_repo,
            "Kit/PodspecTemplates/AlphaCore.podspec",
            "Pod::Spec.new do |s|\n  s.name = 'AlphaCore'\n  s.source_files = 'AlphaCore/Sources/**/*.swift'\nend\n",
        )
        self._write(
            pod_repo,
            "Kit/PodspecTemplates/BetaFeature.podspec",
            "Pod::Spec.new do |s|\n  s.name = 'BetaFeature'\n  s.source_files = 'BetaFeature/Sources/**/*.swift'\n  s.dependency 'AlphaCore/Core'\nend\n",
        )
        self._write(pod_repo, "Kit/AlphaCore/Sources/A.swift", "public struct A {}\n")
        self._write(pod_repo, "Kit/BetaFeature/Sources/B.swift", "public struct B {}\n")
        pod_topo = extract_topology(pod_repo)
        self.assertEqual(pod_topo["kind"], "cocoapods")
        p_mods = {m["name"]: m for m in pod_topo["modules"]}
        self.assertEqual(p_mods["BetaFeature"]["deps"], ["AlphaCore"])

    def test_end_to_end_swift_graph_priors_one_hop_contracts_and_shared_surface(self):
        repo = self.root / "ios_sdk"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
        self._write(
            repo,
            "Package.swift",
            '''
            import PackageDescription
            let package = Package(
                name: "DemoSDK",
                targets: [
                    .target(name: "CoreContracts"),
                    .target(name: "CoreRuntime", dependencies: ["CoreContracts"]),
                    .target(name: "FeatureUI", dependencies: ["CoreContracts", "CoreRuntime"]),
                    .testTarget(name: "FeatureUITests", dependencies: ["FeatureUI", "CoreContracts"]),
                ]
            )
            ''',
        )
        self._write(
            repo,
            "Sources/CoreContracts/BillingService.swift",
            '''
            public protocol BillingService {
                func checkQuota() async -> Bool
            }
            ''',
        )
        self._write(
            repo,
            "Sources/CoreRuntime/DefaultBillingService.swift",
            '''
            public actor DefaultBillingService: BillingService {
                public func checkQuota() async -> Bool { return true }
            }
            ''',
        )
        self._write(
            repo,
            "Sources/CoreRuntime/FallbackBillingService.swift",
            '''
            public final class FallbackBillingService {}
            ''',
        )
        # Separate-file extension conformance must wire implements edge to FallbackBillingService
        self._write(
            repo,
            "Sources/CoreRuntime/FallbackBillingService+Billing.swift",
            '''
            extension FallbackBillingService: BillingService {
                public func checkQuota() async -> Bool { return false }
            }
            ''',
        )
        self._write(
            repo,
            "Sources/FeatureUI/SharedBannerRenderer.swift",
            '''
            public final class SharedBannerRenderer {
                public func renderBanner() {}
            }
            ''',
        )
        self._write(
            repo,
            "Sources/FeatureUI/BillingCoordinator.swift",
            '''
            @MainActor
            public final class BillingCoordinator {
                private let service: any BillingService
                private let renderer: SharedBannerRenderer
                public init(service: any BillingService, renderer: SharedBannerRenderer) {
                    self.service = service
                    self.renderer = renderer
                }
                public func evaluate() async {
                    _ = await service.checkQuota()
                    renderer.renderBanner()
                }
            }
            ''',
        )
        self._write(
            repo,
            "Sources/FeatureUI/SettingsViewModel.swift",
            '''
            @MainActor
            public final class SettingsViewModel {
                private let renderer: SharedBannerRenderer
                public init(renderer: SharedBannerRenderer) { self.renderer = renderer }
                public func showNotice() { renderer.renderBanner() }
            }
            ''',
        )
        self._write(
            repo,
            "Tests/FeatureUITests/MockBillingService.swift",
            '''
            final class MockBillingService: BillingService {
                func checkQuota() async -> Bool { return true }
            }
            ''',
        )

        store = Store(self.root / "state")
        try:
            store.register("demo-sdk/ios", repo, "ios")
            authorize(store, ["demo-sdk/ios"], True)
            sync_res = sync_repo(store, "demo-sdk/ios")
            self.assertEqual(sync_res["workspace"], "demo-sdk/ios")
            self.assertGreaterEqual(sync_res["implements_edges"], 2)
            self.assertGreaterEqual(sync_res["edges"], 4)

            # Stateful contracts recognize @MainActor and Swift actor
            stateful = detect_stateful_contracts(
                store,
                "demo-sdk/ios",
                ["Sources/FeatureUI/BillingCoordinator.swift", "Sources/CoreRuntime/DefaultBillingService.swift"],
            )
            by_name = {item["name"]: item["markers"] for item in stateful}
            self.assertIn("MainActor", by_name.get("BillingCoordinator", []))
            self.assertIn("Actor", by_name.get("DefaultBillingService", []))

            # 1-hop interface impls finds BOTH DefaultBillingService and extension FallbackBillingService (excluding test mock)
            one_hop = find_one_hop_callee_and_impl_contracts(
                store, "demo-sdk/ios", ["Sources/FeatureUI/BillingCoordinator.swift"]
            )
            impl_ifaces = {item["short_name"]: item for item in one_hop["referenced_interface_impls"]}
            self.assertIn("BillingService", impl_ifaces)
            self.assertEqual(impl_ifaces["BillingService"]["impl_count"], 2)

            # Shared surface callers detects SharedBannerRenderer.renderBanner called by 2 external files
            shared = find_shared_surface_callers(
                store, "demo-sdk/ios", ["Sources/FeatureUI/SharedBannerRenderer.swift"]
            )
            self.assertTrue(any(item["short_name"] == "renderBanner" and item["caller_files_count"] == 2 for item in shared))

            # Module Architectural Priors synthesize stateful_singletons & hubs for Swift modules (auto-synced by sync_repo)
            priors = synthesize_module_priors(store, "demo-sdk/ios")
            self.assertGreaterEqual(priors["total_priors"], 3)
            feature_prior = show_module_prior(store, "demo-sdk/ios", "FeatureUI")
            stateful_names = {s["name"] for s in feature_prior.get("stateful_and_concurrency_contracts", ())}
            self.assertIn("BillingCoordinator", stateful_names)
            brief = build_pre_coding_brief(
                store,
                "demo-sdk/ios",
                goal="Update BillingCoordinator quota flow",
                target_files=["Sources/FeatureUI/BillingCoordinator.swift"],
            )
            self.assertEqual(brief["schema"], "llr.pre_coding_brief.v1")
            self.assertTrue(any(m["module_key"] == "FeatureUI" for m in brief.get("module_priors", ())))

            # Legacy cached `.swift` with parsed="declarations" upgrades seamlessly on incremental sync
            with store.transaction():
                row = store.db.execute(
                    "SELECT body FROM repo_files WHERE workspace=? AND path=?",
                    ("demo-sdk/ios", "Sources/CoreContracts/BillingService.swift"),
                ).fetchone()
                old_body = json.loads(row["body"])
                old_body["parsed"] = "declarations"
                store.db.execute(
                    "UPDATE repo_files SET body=? WHERE workspace=? AND path=?",
                    (json.dumps(old_body), "demo-sdk/ios", "Sources/CoreContracts/BillingService.swift"),
                )
            inc = sync_repo(store, "demo-sdk/ios")
            self.assertEqual(inc["parsed_new"], 1)
            upgraded = store.db.execute(
                "SELECT json_extract(body,'$.parsed') FROM repo_files WHERE workspace=? AND path=?",
                ("demo-sdk/ios", "Sources/CoreContracts/BillingService.swift"),
            ).fetchone()[0]
            self.assertEqual(upgraded, "swift")
        finally:
            store.close()

    def test_structural_gates_work_natively_on_swift_without_src_main_layout(self):
        repo = self.root / "ios_gates"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)

        elig_file = self._write(
            repo,
            "Sources/Core/BillingEligibility.swift",
            "extension AppConfig { var isUsageChoiceActive: Bool { flags.enableUsageChoice } }\n",
        )
        self.assertTrue(elig_file.is_file())
        session_file = self._write(
            repo,
            "Sources/Core/ChatSessionStore.swift",
            '''
            final class ChatSessionStore {
                @Published private var cachedQuota: Int? = nil
                private var pendingRequests = Set<String>()
                // @IntentionalResetSurvivor
                private var retainedMetricId: String = ""

                func resetForAccountSwitch() {
                    cachedQuota = nil
                }
            }
            ''',
        )
        self.assertTrue(session_file.is_file())

        store = Store(self.root / "gate_state")
        try:
            store.register("demo-ios/ios", repo, "ios")
            authorize(store, ["demo-ios/ios"], True)
            pack = {
                "schema": "llr.rulepack.v1",
                "id": "ios-core-gates",
                "workspace": "demo-ios/ios",
                "layers": [
                    {"name": "core", "path_any_contains": ["Sources/Core/"]},
                    {"name": "transport", "path_any_contains": ["Sources/Transport/"]},
                ],
                "rules": [
                    {
                        "id": "single_gate_owner",
                        "kind": "single_symbol_owner",
                        "severity": "ERROR",
                        "symbol_regex": r"\bAppFlags\.([A-Za-z0-9_]+)\b",
                        "forbidden_layers": ["transport"],
                        "max_modules": 1,
                    },
                    {
                        "id": "wrapper_bypass",
                        "kind": "wrapper_bypass",
                        "severity": "ERROR",
                        "wrapper_file_globs": ["*Eligibility*.swift"],
                        "wrapper_decl_regex": r"\bvar\s+is([A-Za-z0-9_]+)Active\s*:\s*Bool\b",
                        "raw_read_regex": r"\bflags\.enable([A-Za-z0-9_]+)\b",
                        "target_file_suffixes": ["ViewModel.swift"],
                        "skip_name_substrings": ["Eligibility"],
                        "replacement_template": "appConfig.is{stem}Active",
                    },
                    {
                        "id": "reset_completeness",
                        "kind": "reset_method_completeness",
                        "severity": "ERROR",
                        "reset_method_regex": r"\bfunc\s+(resetForAccountSwitch)\s*\(",
                    },
                    {
                        "id": "guard_spread",
                        "kind": "max_call_spread",
                        "severity": "ERROR",
                        "target_file_suffixes": ["ViewModel.swift"],
                        "call_regex": r"\b(checkSendGate)\s*\(",
                        "max_files": 1,
                    },
                ],
            }
            set_rulepack(store, pack, approve=True)

            swift_diff = (
                "diff --git a/Sources/Transport/StreamClient.swift b/Sources/Transport/StreamClient.swift\n"
                "+++ b/Sources/Transport/StreamClient.swift\n@@ -1,0 +1,1 @@\n+if AppFlags.billingFix { }\n"
                "diff --git a/Sources/Core/ChatSessionStore.swift b/Sources/Core/ChatSessionStore.swift\n"
                "+++ b/Sources/Core/ChatSessionStore.swift\n@@ -2,0 +2,4 @@\n"
                "+    @Published private var cachedQuota: Int? = nil\n"
                "+    private var pendingRequests = Set<String>()\n"
                "+    // @IntentionalResetSurvivor\n"
                "+    private var retainedMetricId: String = \"\"\n"
                "diff --git a/Sources/Feature/ComposerViewModel.swift b/Sources/Feature/ComposerViewModel.swift\n"
                "+++ b/Sources/Feature/ComposerViewModel.swift\n@@ -1,0 +1,2 @@\n"
                "+if flags.enableUsageChoice { }\n"
                "+checkSendGate()\n"
                "diff --git a/Sources/Feature/DefViewModel.swift b/Sources/Feature/DefViewModel.swift\n"
                "+++ b/Sources/Feature/DefViewModel.swift\n@@ -1,0 +1,1 @@\n"
                "+func checkSendGate() {}\n"
                "diff --git a/Sources/Feature/RetryViewModel.swift b/Sources/Feature/RetryViewModel.swift\n"
                "+++ b/Sources/Feature/RetryViewModel.swift\n@@ -1,0 +1,1 @@\n"
                "+checkSendGate()\n"
                "diff --git a/Tests/FeatureTests/RetryViewModelTests.swift b/Tests/FeatureTests/RetryViewModelTests.swift\n"
                "+++ b/Tests/FeatureTests/RetryViewModelTests.swift\n@@ -1,0 +1,2 @@\n"
                "+if AppFlags.billingFix { }\n"
                "+if flags.enableUsageChoice { }\n"
            )
            res = audit_diff(store, repo, diff_text=swift_diff)
            self.assertEqual(res["verdict"], "FAIL")
            by_rule = {}
            for v in res["violations"]:
                by_rule.setdefault(v["rule"], []).append(v)

            # 1. single_symbol_owner caught Transport layer, ignored Tests/FeatureTests/
            self.assertEqual(len(by_rule["single_gate_owner"]), 1)
            self.assertEqual(by_rule["single_gate_owner"][0]["file"], "Sources/Transport/StreamClient.swift")

            # 2. wrapper_bypass discovered BillingEligibility.swift under Sources/ & flagged ComposerViewModel.swift
            self.assertEqual(len(by_rule["wrapper_bypass"]), 1)
            self.assertEqual(by_rule["wrapper_bypass"][0]["replacement"], "appConfig.isUsageChoiceActive")

            # 3. reset_completeness flagged ONLY pendingRequests (cachedQuota was reset, retainedMetricId is survivor)
            self.assertEqual(len(by_rule["reset_completeness"]), 1)
            self.assertEqual(by_rule["reset_completeness"][0]["symbol"], "pendingRequests")

            # 4. max_call_spread skipped `func checkSendGate()` line while flagging the 2 caller files
            self.assertEqual(len(by_rule["guard_spread"]), 1)
            self.assertEqual(
                by_rule["guard_spread"][0]["symbols"],
                ["Sources/Feature/ComposerViewModel.swift", "Sources/Feature/RetryViewModel.swift"],
            )
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
