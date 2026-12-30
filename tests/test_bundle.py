import io
import json
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.bundle import (export_bundle, import_bundle,
                                           inspect_bundle, list_conflicts,
                                           resolve_conflict)
from local_learning_runtime.context import define_theme
from local_learning_runtime.core import RuntimeErrorBase, Store, canonical, digest, file_digest
from local_learning_runtime.learning import authorize, register_runner, search
from local_learning_runtime.investigation import record_time, time_report, time_summary
from local_learning_runtime.menubar import menubar_snapshot
from local_learning_runtime.memos import propose_memo
from local_learning_runtime.rulepacks import set_rulepack
from local_learning_runtime.solutions import execute_solution, propose_solution, route
from local_learning_runtime.structural_gates import audit_diff


class PortableBundleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

        # Simulate Mac A checkout at /.../mac_a/repo
        self.repo_a = self.root / "mac_a" / "repo"
        self.repo_a.mkdir(parents=True)
        (self.repo_a / "NetworkService.kt").write_text(
            "class NetworkService {\n    fun connect() = true\n}\n", encoding="utf-8"
        )
        (self.repo_a / "FeatureOnlyOnBranchA.kt").write_text(
            "object FeatureOnlyOnBranchA {\n    const val ENABLED = true\n}\n", encoding="utf-8"
        )
        (self.repo_a / "buildconfig.json").write_text('{"strictMode": false}\n', encoding="utf-8")

        self.store_a = Store(self.root / "mac_a_state")
        self.store_a.register("demo/android", self.repo_a, "android")
        authorize(self.store_a, ["demo/android"], True)

        # Simulate Mac B checkout at a completely different path (/.../mac_b/checkout):
        # - NetworkService.kt has extra comments (different SHA-256, same symbols -> SOFT_DRIFT!)
        # - FeatureOnlyOnBranchA.kt does NOT exist on Mac B yet (-> BRANCH_MISMATCH!)
        # - buildconfig.json is identical (-> APPLICABLE zero-model P/R/Q execution!)
        self.repo_b = self.root / "mac_b" / "checkout"
        self.repo_b.mkdir(parents=True)
        (self.repo_b / "NetworkService.kt").write_text(
            "// Local edit on Mac B\nclass NetworkService {\n    fun connect() = true\n}\n",
            encoding="utf-8",
        )
        (self.repo_b / "buildconfig.json").write_text('{"strictMode": false}\n', encoding="utf-8")

        self.store_b = Store(self.root / "mac_b_state")
        self.store_b.register("demo/android", self.repo_b, "android")
        authorize(self.store_b, ["demo/android"], True)

    def tearDown(self):
        self.store_a.close()
        self.store_b.close()
        self.tmp.cleanup()

    def _seed_mac_a_doctrine(self):
        # 1) Memo anchored to NetworkService.kt (with 25,000 acquisition tokens)
        propose_memo(self.store_a, {
            "schema": "llr.memo.v1",
            "id": "emulator-dns-deadlock",
            "workspace": "demo/android",
            "kind": "trap",
            "title": "Android emulator no network: stale netsimd and private DNS deadlock",
            "when": "Switching host Wi-Fi networks leaves Android emulator offline",
            "rule": "Disable private_dns_mode, stop orphan netsimd, and pass active host DNS.",
            "trap": "Orphan netsimd keeps forwarding to stale gateway.",
            "tags": ["emulator", "dns", "netsimd"],
            "acquisition_tokens": 25_000,
            "verification": {
                "method": "incident_fix",
                "summary": "Verified across Wi-Fi transitions",
                "anchors": [{
                    "path": "NetworkService.kt",
                    "sha256": file_digest(self.repo_a / "NetworkService.kt"),
                    "symbols": ["class NetworkService", "fun connect"],
                }],
            },
        }, expected_version=0, approve=True)

        # 2) Memo anchored to FeatureOnlyOnBranchA.kt (missing on Mac B)
        propose_memo(self.store_a, {
            "schema": "llr.memo.v1",
            "id": "new-branch-only-rule",
            "workspace": "demo/android",
            "kind": "rule",
            "title": "Branch A feature flag: keep ENABLED gated",
            "when": "Touching FeatureOnlyOnBranchA",
            "rule": "Check ENABLED flag before wiring.",
            "trap": "Ungated activation on older branches.",
            "tags": ["branch_a"],
            "acquisition_tokens": 8_000,
            "verification": {
                "method": "source_symbol_contract",
                "summary": "Verified on Branch A",
                "anchors": [{
                    "path": "FeatureOnlyOnBranchA.kt",
                    "sha256": file_digest(self.repo_a / "FeatureOnlyOnBranchA.kt"),
                    "symbols": ["object FeatureOnlyOnBranchA"],
                }],
            },
        }, expected_version=0, approve=True)

        # 3) Source-anchored Claim + JSON evidence blob
        conds = {
            "platform": "android",
            "artifact_sha256": file_digest(self.repo_a / "NetworkService.kt"),
        }
        ev = self.store_a.observe(
            "ev-net-1", "demo/android", conds,
            b'{"verified": true, "component": "NetworkService"}',
            "application/json",
        )
        cand = self.store_a.propose({
            "id": "network-service-singleton-claim",
            "workspace": "demo/android",
            "task_type": "network-architecture",
            "statement": "NetworkService caches OkHttpClient instances by endpoint.",
            "conditions": conds,
            "anchors": [{
                "path": "NetworkService.kt",
                "sha256": file_digest(self.repo_a / "NetworkService.kt"),
                "symbols": ["class NetworkService"],
            }],
            "checks": [{
                "kind": "json_equals",
                "evidence_id": ev["evidence_id"],
                "pointer": "/verified",
                "expected": True,
            }],
            "dependencies": [],
            "provenance": {
                "title": "NetworkService client caching: reuse per endpoint to avoid receiver leaks",
                "kind": "source_audit",
                "acquisition_tokens": 14_000,
            },
        })
        self.store_a.accept(cand["candidate_id"], 0, None, True)

        # 4) Verified pure-file P/R/Q Solution contract on buildconfig.json
        cfg_sha = file_digest(self.repo_a / "buildconfig.json")
        propose_solution(self.store_a, {
            "schema": "llr.solution.v1",
            "id": "verify-buildconfig-strict",
            "workspace": "demo/android",
            "problem": {
                "intent": "buildconfig-check",
                "goal": "Verify buildconfig.json baseline digest with zero model calls",
                "patterns": ["verify {target_file} baseline"],
            },
            "parameters": {
                "target_file": {"type": "string", "enum": ["buildconfig.json"]},
            },
            "preconditions": [{
                "kind": "file_sha256",
                "path": {"input": "target_file"},
                "expected": cfg_sha,
            }],
            "steps": [{
                "id": "inspect",
                "op": "inspect_file",
                "path": {"input": "target_file"},
            }],
            "postconditions": [{
                "step": "inspect",
                "pointer": "/sha256",
                "expected": cfg_sha,
            }],
            "result": {"verified_sha": {"step": "inspect", "pointer": "/sha256"}},
            "boundaries": ["Only attests buildconfig.json file digest"],
        }, expected_version=0, approve=True)
        execute_solution(
            self.store_a, "demo/android", "verify-buildconfig-strict", "train-a",
            "case-cfg", {"target_file": "buildconfig.json"}, {},
            verify_candidate=True, approve=True,
        )

        # 5) Solution invoking a machine-local runner (must downgrade to candidate on Mac B!)
        runner_script = self.root / "mac_a_runner.py"
        runner_script.write_text('print(\'{"ok": true}\')\n', encoding="utf-8")
        register_runner(self.store_a, "demo/android", "local-check", {
            "argv": [sys.executable, str(runner_script)],
            "conditions": {"artifact_sha256": cfg_sha},
            "checks": [{"pointer": "/ok", "expected": True}],
            "title": "Local runner check",
            "anchors": [],
        }, approve=True)
        runners_map = json.loads((self.store_a.home / "runners.json").read_text(encoding="utf-8"))
        approval_sha = digest(canonical(runners_map["demo/android:local-check"]).encode())
        propose_solution(self.store_a, {
            "schema": "llr.solution.v1",
            "id": "runner-backed-sol",
            "workspace": "demo/android",
            "problem": {
                "intent": "runner-sol",
                "goal": "Run local-check script",
                "patterns": ["run local script check"],
            },
            "parameters": {},
            "preconditions": [{"kind": "file_sha256", "path": "buildconfig.json", "expected": cfg_sha}],
            "steps": [{
                "id": "run1",
                "op": "run_validator",
                "runner": "local-check",
                "approval_sha256": approval_sha,
            }],
            "postconditions": [{"step": "run1", "pointer": "/verdict", "expected": "PASS"}],
            "result": {"done": True},
            "boundaries": ["Requires local runner"],
        }, expected_version=0, approve=True)

        # 6) Sharded L1 Theme
        define_theme(self.store_a, "demo/android", {
            "id": "networking",
            "title": "Emulator DNS & OkHttp networking",
            "summary": "DNS deadlocks and NetworkService caching",
            "aliases": ["dns", "emulator", "network"],
            "members": ["memo:demo/android:emulator-dns-deadlock", "claim:network-service-singleton-claim"],
            "related": [],
            "gaps": [],
        }, approve=True, expected_version=0)

    def test_cross_mac_export_inspect_import_reattestation_and_zero_model_reuse(self):
        self._seed_mac_a_doctrine()
        bundle_file = self.root / "airdrop" / "mac-a-doctrine.noomesh"

        exp = export_bundle(
            self.store_a, workspace="demo/android", output=bundle_file,
            machine_name="MacStudio-A", approve=True,
        )
        self.assertEqual(exp["status"], "BUNDLE_EXPORTED")
        self.assertTrue(bundle_file.is_file())
        self.assertEqual(exp["manifest"]["counts"]["memos"], 2)
        self.assertEqual(exp["manifest"]["counts"]["claims"], 1)
        self.assertEqual(exp["manifest"]["counts"]["solutions"], 2)

        inspected = inspect_bundle(bundle_file)
        self.assertEqual(inspected["status"], "BUNDLE_VALID")
        self.assertEqual(inspected["manifest"]["origin_machine"], "MacStudio-A")

        # Import onto Mac B!
        imp = import_bundle(self.store_b, bundle_file, approve=True)
        self.assertEqual(imp["status"], "BUNDLE_IMPORTED")
        self.assertEqual(imp["counts"]["imported"], 5)
        self.assertEqual(imp["counts"]["conflicts"], 0)
        # NetworkService.kt memo + claim -> SOFT_DRIFT (2)
        # FeatureOnlyOnBranchA.kt memo -> BRANCH_MISMATCH (1)
        # buildconfig.json pure-file solution -> APPLICABLE (1)
        # runner-backed-sol -> RUNNER_REAPPROVAL_REQUIRED (1)
        self.assertEqual(imp["counts"]["soft_drift"], 2)
        self.assertEqual(imp["counts"]["branch_mismatch"], 1)
        self.assertEqual(imp["counts"]["applicable"], 1)
        self.assertEqual(imp["counts"]["runner_reapproval_needed"], 1)
        self.assertGreaterEqual(imp["counts"]["inherited_acquisition_tokens"], 47_000)

        # Importing the exact same bundle a second time on Mac B is 100% idempotent NOOP!
        imp_again = import_bundle(self.store_b, bundle_file, approve=True)
        self.assertEqual(imp_again["counts"]["imported"], 0)
        self.assertEqual(imp_again["counts"]["noop"], 5)

        # On Mac B, before any session hits knowledge, Gas Gauge saved tokens starts at 0.
        snap_before = menubar_snapshot(self.store_b)
        self.assertEqual(snap_before["gas_gauge"]["total_saved_tokens"], 0)

        # Now Mac B encounters the emulator DNS issue: search finds the SOFT_DRIFT memo,
        # while the missing-file Branch A memo stays safely BLOCKED/dormant!
        hit_b = search(
            self.store_b, self.repo_b,
            "Android emulator DNS no network",
            "mac-b-sess-1",
            actual={"platform": "android", "artifact_sha256": file_digest(self.repo_a / "NetworkService.kt")},
        )
        self.assertEqual(hit_b["status"], "FOUND")
        dns_match = next(m for m in hit_b["matches"] if m["id"] == "emulator-dns-deadlock")
        self.assertEqual(dns_match["reuse"], "SOFT_DRIFT")

        # Mac B's Gas Gauge immediately credits the ~25K inherited acquisition savings!
        snap_after = menubar_snapshot(self.store_b)
        self.assertGreaterEqual(snap_after["gas_gauge"]["total_saved_tokens"], 24_000)

        # Pure-file P/R/Q contract imported from Mac A executes on Mac B with 0 model calls!
        routed = route(
            self.store_b, self.repo_b,
            "verify buildconfig.json baseline",
            "mac-b-sess-2",
        )
        self.assertEqual(routed["status"], "LOCAL_READY")
        solved = execute_solution(
            self.store_b, "demo/android", "verify-buildconfig-strict",
            "mac-b-sess-2", "inv-1", {"target_file": "buildconfig.json"}, {},
        )
        self.assertEqual(solved["status"], "LOCAL_SOLVED")
        self.assertEqual(solved["model_calls"], 0)

        # Meanwhile, the external-runner solution was safely downgraded to 'candidate' on Mac B!
        runner_route = route(
            self.store_b, self.repo_b,
            "run local script check",
            "mac-b-sess-2",
        )
        self.assertNotEqual(runner_route["status"], "LOCAL_READY")

    def test_time_baselines_travel_but_local_reuse_and_episode_ids_do_not(self):
        self._seed_mac_a_doctrine()
        ws = "demo/android"
        entries = [("memo", "emulator-dns-deadlock", {}), ("claim", "network-service-singleton-claim", {}),
                   ("solution", "verify-buildconfig-strict", {"target_file": "buildconfig.json"})]
        for kind, subject, case in entries:
            for role, seconds in (("baseline", 600), ("reuse", 120)):
                record_time(self.store_a, ws, f"private-task-{role}-{kind}", role, kind, subject, 1,
                            "resolution", case, seconds, True)
        path = self.root / "shared.noomesh"
        export_bundle(self.store_a, ws, path, approve=True)
        with tarfile.open(path) as archive:
            for kind, subject, _ in entries:
                body = archive.extractfile(f"doctrine/{kind}s.json").read()
                self.assertNotIn(b"private-task", body)
                item = next(i for i in json.loads(body) if i["id"] == subject)
                baseline, = item["economics"]["investigation_baselines"]
                self.assertEqual(set(baseline), {"endpoint", "basis", "active_ms", "case_key"})
                self.assertEqual(baseline["active_ms"], 600000)
        for _ in range(2):
            import_bundle(self.store_b, path, approve=True)
        self.assertEqual(time_report(self.store_b)["records"], [])
        self.assertEqual(time_summary(self.store_b)["compared"], 0)
        for kind, subject, case in entries:
            row, = time_report(self.store_b, (ws, kind, subject, 1))["records"]
            self.assertEqual((row["active_ms"], row["proof"]), (600000, "bundle"))
            receipt = record_time(self.store_b, ws, f"local-issue-{kind}", "reuse", kind, subject, 1,
                                  "resolution", case, 150, True)
            self.assertEqual(receipt["net_ms"], 450000)

    def test_lineage_fast_forward_and_divergent_conflict_detection(self):
        self._seed_mac_a_doctrine()
        bundle_v1 = self.root / "v1.noomesh"
        export_bundle(self.store_a, workspace="demo/android", output=bundle_v1, approve=True)
        import_bundle(self.store_b, bundle_v1, approve=True)

        # Mac A evolves emulator-dns-deadlock to v2 -> Mac B should cleanly FAST_FORWARD!
        propose_memo(self.store_a, {
            "schema": "llr.memo.v1",
            "id": "emulator-dns-deadlock",
            "workspace": "demo/android",
            "kind": "trap",
            "title": "Android emulator no network: stale netsimd and private DNS deadlock",
            "when": "Switching host Wi-Fi networks leaves Android emulator offline",
            "rule": "v2 updated rule: turn private_dns_mode off, stop netsimd, and pass -dns-server.",
            "trap": "Orphan netsimd keeps forwarding to stale gateway.",
            "tags": ["emulator", "dns", "netsimd"],
            "acquisition_tokens": 25_000,
            "verification": {
                "method": "incident_fix",
                "summary": "Verified v2 across Wi-Fi transitions",
                "anchors": [{
                    "path": "NetworkService.kt",
                    "sha256": file_digest(self.repo_a / "NetworkService.kt"),
                    "symbols": ["class NetworkService", "fun connect"],
                }],
            },
        }, expected_version=1, approve=True)

        bundle_v2 = self.root / "v2.noomesh"
        export_bundle(self.store_a, workspace="demo/android", output=bundle_v2, approve=True)
        ff_res = import_bundle(self.store_b, bundle_v2, approve=True)
        self.assertEqual(ff_res["counts"]["fast_forwarded"], 1)
        self.assertEqual(ff_res["counts"]["conflicts"], 0)

        # Now Mac B edits emulator-dns-deadlock independently while Mac A also edits it to a different v3!
        propose_memo(self.store_b, {
            "schema": "llr.memo.v1",
            "id": "emulator-dns-deadlock",
            "workspace": "demo/android",
            "kind": "trap",
            "title": "Android emulator no network: Mac B divergent local variant",
            "when": "Switching host Wi-Fi on Mac B",
            "rule": "Mac B custom rule branch.",
            "trap": "Orphan netsimd.",
            "tags": ["emulator", "dns"],
            "verification": {
                "method": "incident_fix",
                "summary": "Mac B local edit",
                "anchors": [{
                    "path": "NetworkService.kt",
                    "sha256": file_digest(self.repo_b / "NetworkService.kt"),
                    "symbols": ["class NetworkService"],
                }],
            },
        }, expected_version=2, approve=True)

        propose_memo(self.store_a, {
            "schema": "llr.memo.v1",
            "id": "emulator-dns-deadlock",
            "workspace": "demo/android",
            "kind": "trap",
            "title": "Android emulator no network: Mac A divergent v3 variant",
            "when": "Switching host Wi-Fi on Mac A",
            "rule": "Mac A divergent v3 rule.",
            "trap": "Orphan netsimd.",
            "tags": ["emulator", "dns"],
            "verification": {
                "method": "incident_fix",
                "summary": "Mac A v3 edit",
                "anchors": [{
                    "path": "NetworkService.kt",
                    "sha256": file_digest(self.repo_a / "NetworkService.kt"),
                    "symbols": ["class NetworkService"],
                }],
            },
        }, expected_version=2, approve=True)

        bundle_v3_diverged = self.root / "v3-diverged.noomesh"
        export_bundle(self.store_a, workspace="demo/android", output=bundle_v3_diverged, approve=True)
        div_res = import_bundle(self.store_b, bundle_v3_diverged, approve=True)
        self.assertEqual(div_res["counts"]["conflicts"], 1)

        # Mac B's local edit is preserved (not silently overwritten) and conflict is recorded!
        local_memo_b = json.loads(
            self.store_b.db.execute(
                "SELECT body FROM memos WHERE workspace='demo/android' AND id='emulator-dns-deadlock'"
            ).fetchone()[0]
        )
        self.assertIn("Mac B custom rule branch", local_memo_b["rule"])
        conflicts = list_conflicts(self.store_b, workspace="demo/android")
        self.assertEqual(conflicts["pending_conflicts"], 1)
        self.assertEqual(conflicts["conflicts"][0]["subject"], "emulator-dns-deadlock")

    def test_tampered_or_path_traversing_bundle_is_rejected_before_import(self):
        self._seed_mac_a_doctrine()
        valid_bundle = self.root / "valid.noomesh"
        export_bundle(self.store_a, workspace="demo/android", output=valid_bundle, approve=True)

        # Tamper with doctrine/memos.json inside the archive without updating manifest SHA-256
        tampered = self.root / "tampered.noomesh"
        with tarfile.open(valid_bundle, "r:gz") as src_tf, tarfile.open(tampered, "w:gz") as dst_tf:
            for m in src_tf.getmembers():
                raw = src_tf.extractfile(m).read()
                if m.name == "doctrine/memos.json":
                    raw = b"[]"
                info = tarfile.TarInfo(name=m.name)
                info.size = len(raw)
                dst_tf.addfile(info, io.BytesIO(raw))

        with self.assertRaises(RuntimeErrorBase):
            inspect_bundle(tampered)
        with self.assertRaises(RuntimeErrorBase):
            import_bundle(self.store_b, tampered, approve=True)

        # Path traversal entry (../evil) is rejected immediately
        evil = self.root / "evil.noomesh"
        with tarfile.open(evil, "w:gz") as tf:
            raw = b"{}"
            info = tarfile.TarInfo(name="../evil.json")
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
        with self.assertRaises(RuntimeErrorBase):
            inspect_bundle(evil)

    def test_rulepack_bundle_sync_remapping_lineage_and_legacy_v1_compat(self):
        pack_v1 = {
            "schema": "llr.rulepack.v1",
            "id": "demo-arch-pack",
            "workspace": "demo/android",
            "title": "Demo Architecture Pack v1",
            "layers": [{"name": "core", "path_any_contains": ["core/src/main/"]}],
            "rules": [{
                "id": "no_vendor_in_core",
                "kind": "forbidden_pattern_in_layer",
                "severity": "ERROR",
                "layer": "core",
                "forbidden_regex": r'"(VendorX_[A-Za-z0-9_]+)"',
            }],
        }
        set_rulepack(self.store_a, pack_v1, approve=True)
        bundle_v1 = self.root / "rp-v1.noomesh"
        exp = export_bundle(self.store_a, workspace="demo/android", output=bundle_v1, approve=True)
        self.assertEqual(exp["manifest"]["counts"]["rulepacks"], 1)
        inspected = inspect_bundle(bundle_v1)
        self.assertEqual(inspected["titles"]["rulepacks"], [{"id": "demo-arch-pack", "title": "Demo Architecture Pack v1"}])

        # Import onto a differently-named workspace on Mac B and confirm rulepack immediately enforces!
        repo_b_remapped = self.root / "mac_b_remapped" / "checkout"
        repo_b_remapped.mkdir(parents=True)
        self.store_b.register("remapped/android", repo_b_remapped, "android")
        authorize(self.store_b, ["remapped/android"], True)
        imp = import_bundle(self.store_b, bundle_v1, target_workspace="remapped/android", approve=True)
        self.assertEqual(imp["counts"]["imported"], 1)
        sample_diff = (
            "diff --git a/core/src/main/java/Foo.kt b/core/src/main/java/Foo.kt\n"
            "+++ b/core/src/main/java/Foo.kt\n"
            "@@ -1,0 +1,1 @@\n"
            '+val x = "VendorX_Model"\n'
        )
        res = audit_diff(self.store_b, repo_b_remapped, diff_text=sample_diff)
        self.assertEqual(res["verdict"], "FAIL")
        self.assertEqual(res["violations"][0]["rule"], "no_vendor_in_core")

        # Fast-forward v1 -> v2 on Mac A and import on Mac B
        pack_v2 = dict(pack_v1, title="Demo Architecture Pack v2")
        set_rulepack(self.store_a, pack_v2, approve=True, expected_version=1)
        bundle_v2 = self.root / "rp-v2.noomesh"
        export_bundle(self.store_a, workspace="demo/android", output=bundle_v2, approve=True)
        ff = import_bundle(self.store_b, bundle_v2, target_workspace="remapped/android", approve=True)
        self.assertEqual(ff["counts"]["fast_forwarded"], 1)
        self.assertEqual(ff["counts"]["conflicts"], 0)

        # Divergent edit on Mac B vs Mac A -> conflict recorded cleanly instead of silent overwrite
        set_rulepack(self.store_b, dict(pack_v2, workspace="remapped/android", title="Mac B Fork"), approve=True)
        set_rulepack(self.store_a, dict(pack_v2, title="Mac A Fork"), approve=True)
        bundle_div = self.root / "rp-div.noomesh"
        export_bundle(self.store_a, workspace="demo/android", output=bundle_div, approve=True)
        div = import_bundle(self.store_b, bundle_div, target_workspace="remapped/android", approve=True)
        self.assertEqual(div["counts"]["conflicts"], 1)
        pending = list_conflicts(self.store_b, workspace="remapped/android")
        self.assertEqual(pending["pending_conflicts"], 1)
        cid = pending["conflicts"][0]["conflict_id"]

        # Resolve conflict via accept-remote -> clears PENDING conflict and promotes remote title!
        resolved = resolve_conflict(self.store_b, cid, "accept-remote", approve=True)
        self.assertEqual(resolved["status"], "CONFLICT_RESOLVED")
        self.assertEqual(resolved["resolution"], "accept-remote")
        self.assertEqual(list_conflicts(self.store_b, workspace="remapped/android")["pending_conflicts"], 0)
        rp_row = json.loads(
            self.store_b.db.execute(
                "SELECT body FROM rulepacks WHERE workspace='remapped/android' AND id='demo-arch-pack'"
            ).fetchone()[0]
        )
        self.assertEqual(rp_row["title"], "Mac A Fork")

        # Also test keep-local resolution via CLI dispatch
        set_rulepack(self.store_b, dict(pack_v2, workspace="remapped/android", title="Mac B Keep"), approve=True)
        set_rulepack(self.store_a, dict(pack_v2, title="Mac A Diverge Again"), approve=True)
        bundle_div2 = self.root / "rp-div2.noomesh"
        export_bundle(self.store_a, workspace="demo/android", output=bundle_div2, approve=True)
        import_bundle(self.store_b, bundle_div2, target_workspace="remapped/android", approve=True)
        cid2 = list_conflicts(self.store_b, workspace="remapped/android")["conflicts"][0]["conflict_id"]
        from local_learning_runtime.cli import dispatch, parser
        cli_args = parser().parse_args([
            "--home", str(self.store_b.home), "bundle-resolve", cid2, "--choose", "keep-local", "--approve",
        ])
        res_keep = dispatch(self.store_b, cli_args)
        self.assertEqual(res_keep["resolution"], "keep-local")
        self.assertEqual(list_conflicts(self.store_b, workspace="remapped/android")["pending_conflicts"], 0)
        rp_row2 = json.loads(
            self.store_b.db.execute(
                "SELECT body FROM rulepacks WHERE workspace='remapped/android' AND id='demo-arch-pack'"
            ).fetchone()[0]
        )
        self.assertEqual(rp_row2["title"], "Mac B Keep")

        # Legacy v1 bundle (NO doctrine/rulepacks.json and NO counts.rulepacks) imports cleanly!
        legacy_bundle = self.root / "legacy-v1.noomesh"
        legacy_files = {
            "doctrine/memos.json": b"[]",
            "doctrine/claims.json": b"[]",
            "doctrine/solutions.json": b"[]",
            "doctrine/themes.json": b"[]",
        }
        legacy_manifest = {
            "schema": "noomesh.bundle.v1",
            "format_version": 1,
            "workspace": "demo/android",
            "platform": "android",
            "origin_machine": "OldMac",
            "exported_at": "2026-01-01T00:00:00+00:00",
            "counts": {
                "memos": 0, "claims": 0, "solutions": 0, "themes": 0,
                "evidence_blobs": 0, "acquisition_tokens": 0,
            },
            "files": {k: digest(v) for k, v in legacy_files.items()},
        }
        legacy_files["manifest.json"] = canonical(legacy_manifest).encode("utf-8")
        with tarfile.open(legacy_bundle, "w:gz") as tf:
            for name, raw in sorted(legacy_files.items()):
                info = tarfile.TarInfo(name=name)
                info.size = len(raw)
                tf.addfile(info, io.BytesIO(raw))
        legacy_insp = inspect_bundle(legacy_bundle)
        self.assertEqual(legacy_insp["status"], "BUNDLE_VALID")
        self.assertEqual(legacy_insp["titles"]["rulepacks"], [])
        legacy_imp = import_bundle(self.store_b, legacy_bundle, approve=True)
        self.assertEqual(legacy_imp["status"], "BUNDLE_IMPORTED")

    def test_dpo_preference_pairs_export_inspect_import_reconcile_and_dedup(self):
        from local_learning_runtime.repo_post_training import (
            extract_dpo_pair_from_hunks,
            ingest_preference_pairs,
            query_preference_pairs,
        )

        # Pair 1 references NetworkService.kt (present on Mac B); Pair 2 references OnlyOnMacA.kt (absent on Mac B)
        # and also embeds a machine-local path in critique that must be scrubbed on export!
        (self.repo_a / "OnlyOnMacA.kt").write_text("class OnlyOnMacA {}\n", encoding="utf-8")
        p1 = extract_dpo_pair_from_hunks(
            "gh-pr-501",
            "NetworkService.kt",
            "Avoid blocking DNS lookups in NetworkService.connect; see /Users/alice/private/trace.log.",
            line=2,
            rejected_snippet='val apiKey = "super_secret_key_1234"; fun connect() = blockingDns()',
            chosen_snippet="suspend fun connect() = asyncDns()",
            origin="self_pr_rework",
            completed_at="2026-12-20T00:00:00Z",
        )
        p2 = extract_dpo_pair_from_hunks(
            "gh-pr-502",
            "OnlyOnMacA.kt",
            "Guard OnlyOnMacA initialization with lazy thread-safe delegate.",
            line=1,
            rejected_snippet="val x = OnlyOnMacA()",
            chosen_snippet="val x by lazy { OnlyOnMacA() }",
            completed_at="2026-12-21T00:00:00Z",
        )
        ingest_preference_pairs(
            self.store_a, "demo/android",
            {"schema": "llr.preference_pair_batch.v1", "pairs": [p1, p2]},
            approve=True,
        )

        out = self.root / "dpo-share.noomesh"
        exp = export_bundle(self.store_a, workspace="demo/android", output=out, approve=True)
        self.assertEqual(exp["manifest"]["counts"]["preference_pairs"], 2)

        insp = inspect_bundle(out)
        self.assertEqual(len(insp["titles"]["preference_pairs"]), 2)

        # Import onto Mac B (distinct checkout where OnlyOnMacA.kt does not exist)
        imp1 = import_bundle(self.store_b, out, approve=True)
        self.assertEqual(imp1["preference_pairs"]["imported"], 2)
        self.assertEqual(imp1["preference_pairs"]["stale_after_reconcile"], 1)

        # NetworkService.kt pair ranks #1 (active) & scrubbed of `/Users/alice/...`; OnlyOnMacA.kt is decayed to stale!
        hits_b = query_preference_pairs(
            self.store_b, "demo/android",
            goal="NetworkService connect blocking DNS",
            target_files=["NetworkService.kt"],
        )
        self.assertGreaterEqual(len(hits_b), 1)
        self.assertEqual(hits_b[0]["pair_id"], p1["pair_id"])
        self.assertNotIn("/Users/alice", hits_b[0]["critique"])
        self.assertNotIn("super_secret_key_1234", hits_b[0]["rejected_snippet"])
        self.assertEqual(hits_b[0]["lifecycle"], "active")

        # OnlyOnMacA.kt pair was automatically marked stale against Mac B's local checkout!
        row_b2 = self.store_b.db.execute(
            "SELECT lifecycle, stale_reason FROM repo_preference_pairs WHERE workspace='demo/android' AND pair_id=?",
            (p2["pair_id"],),
        ).fetchone()
        self.assertEqual(row_b2["lifecycle"], "stale")
        self.assertEqual(row_b2["stale_reason"], "path_deleted")

        # Re-importing the exact same bundle is idempotent (NOOP)
        imp2 = import_bundle(self.store_b, out, approve=True)
        self.assertEqual(imp2["preference_pairs"]["imported"], 0)
        self.assertEqual(imp2["preference_pairs"]["noop"], 2)

        # Locally evicted pair on Mac B is NEVER resurrected by re-importing the bundle!
        with self.store_b.transaction():
            self.store_b.db.execute(
                "UPDATE repo_preference_pairs SET lifecycle='evicted' WHERE workspace='demo/android' AND pair_id=?",
                (p1["pair_id"],),
            )
        imp3 = import_bundle(self.store_b, out, approve=True)
        self.assertEqual(imp3["preference_pairs"]["imported"], 0)
        life_after = self.store_b.db.execute(
            "SELECT lifecycle FROM repo_preference_pairs WHERE workspace='demo/android' AND pair_id=?",
            (p1["pair_id"],),
        ).fetchone()[0]
        self.assertEqual(life_after, "evicted")

    def test_resolve_conflict_remaps_claim_evidence_and_reattests_solutions(self):
        # Register a remapped workspace ID on Mac B to test cross-workspace evidence_id remapping
        self.store_b.register("remapped/android", self.repo_b, "android")
        authorize(self.store_b, ["remapped/android"], True)

        # 1) Claim conflict across different workspace IDs
        conds = {"platform": "android", "artifact_sha256": file_digest(self.repo_a / "NetworkService.kt")}
        ev_a = self.store_a.observe("ev-claim-a", "demo/android", conds, b'{"ready": true, "v": 2}', "application/json")
        cand_a = self.store_a.propose({
            "id": "net-ready-claim",
            "workspace": "demo/android",
            "task_type": "startup",
            "statement": "NetworkService is ready v2.",
            "conditions": conds,
            "anchors": [{"path": "NetworkService.kt",
                         "sha256": file_digest(self.repo_a / "NetworkService.kt"),
                         "symbols": ["class NetworkService"]}],
            "checks": [{"kind": "json_equals", "evidence_id": ev_a["evidence_id"], "pointer": "/v", "expected": 2}],
            "dependencies": [],
            "provenance": {"title": "NetworkService ready v2", "kind": "source_audit"},
        })
        self.store_a.accept(cand_a["candidate_id"], 0, None, True)

        conds_b = {"platform": "android", "artifact_sha256": file_digest(self.repo_b / "NetworkService.kt")}
        ev_b = self.store_b.observe("ev-claim-b", "remapped/android", conds_b, b'{"ready": true, "v": 1}', "application/json")
        cand_b = self.store_b.propose({
            "id": "net-ready-claim",
            "workspace": "remapped/android",
            "task_type": "startup",
            "statement": "NetworkService is ready v1.",
            "conditions": conds_b,
            "anchors": [{"path": "NetworkService.kt",
                         "sha256": file_digest(self.repo_b / "NetworkService.kt"),
                         "symbols": ["class NetworkService"]}],
            "checks": [{"kind": "json_equals", "evidence_id": ev_b["evidence_id"], "pointer": "/v", "expected": 1}],
            "dependencies": [],
            "provenance": {"title": "NetworkService ready v1", "kind": "source_audit"},
        })
        self.store_b.accept(cand_b["candidate_id"], 0, None, True)

        # 2) Verified solution conflict where Mac B has a MISMATCHED file sha256
        cfg_a_sha = file_digest(self.repo_a / "buildconfig.json")
        propose_solution(self.store_a, {
            "schema": "llr.solution.v1",
            "id": "check-cfg",
            "workspace": "demo/android",
            "problem": {"intent": "cfg", "goal": "Check buildconfig v2", "patterns": ["check {f}"]},
            "parameters": {"f": {"type": "string", "enum": ["buildconfig.json"]}},
            "preconditions": [{"kind": "file_sha256", "path": {"input": "f"}, "expected": cfg_a_sha}],
            "steps": [{"id": "s1", "op": "inspect_file", "path": {"input": "f"}}],
            "postconditions": [{"step": "s1", "pointer": "/sha256", "expected": cfg_a_sha}],
            "result": {"sha256": {"step": "s1", "pointer": "/sha256"}},
            "boundaries": ["buildconfig only"],
        }, expected_version=0, approve=True)
        execute_solution(self.store_a, "demo/android", "check-cfg", "train", "c1",
                         {"f": "buildconfig.json"}, {}, verify_candidate=True, approve=True)

        # Mutate Mac B's buildconfig.json so Mac A's precondition MUST FAIL on Mac B
        (self.repo_b / "buildconfig.json").write_text('{"strictMode": true}\n', encoding="utf-8")
        cfg_b_sha = file_digest(self.repo_b / "buildconfig.json")
        propose_solution(self.store_b, {
            "schema": "llr.solution.v1",
            "id": "check-cfg",
            "workspace": "remapped/android",
            "problem": {"intent": "cfg", "goal": "Check buildconfig local", "patterns": ["check {f}"]},
            "parameters": {"f": {"type": "string", "enum": ["buildconfig.json"]}},
            "preconditions": [{"kind": "file_sha256", "path": {"input": "f"}, "expected": cfg_b_sha}],
            "steps": [{"id": "s1", "op": "inspect_file", "path": {"input": "f"}}],
            "postconditions": [{"step": "s1", "pointer": "/sha256", "expected": cfg_b_sha}],
            "result": {"sha256": {"step": "s1", "pointer": "/sha256"}},
            "boundaries": ["buildconfig only"],
        }, expected_version=0, approve=True)

        bundle_path = self.root / "p1-conflicts.noomesh"
        export_bundle(self.store_a, workspace="demo/android", output=bundle_path, approve=True)
        imp = import_bundle(self.store_b, bundle_path, target_workspace="remapped/android", approve=True)
        self.assertEqual(imp["counts"]["conflicts"], 2)

        pending = list_conflicts(self.store_b, workspace="remapped/android")["conflicts"]
        claim_conf = next(c for c in pending if c["kind"] == "claim")
        sol_conf = next(c for c in pending if c["kind"] == "solution")

        # Accepting remote claim must validate remapped evidence_id and capture real SOFT_DRIFT anchor
        res_claim = resolve_conflict(self.store_b, claim_conf["conflict_id"], "accept-remote", approve=True)
        self.assertEqual(res_claim["status"], "CONFLICT_RESOLVED")
        accepted_claim = self.store_b.snapshot()["net-ready-claim"]
        remapped_eid = accepted_claim["spec"]["checks"][0]["evidence_id"]
        self.assertNotEqual(remapped_eid, ev_a["evidence_id"])
        self.store_b.evidence(remapped_eid)  # must exist in Mac B evidence table
        self.assertEqual(accepted_claim["verification"]["anchor_drift"], ["NetworkService.kt"])

        # Accepting remote verified solution on mismatched checkout must stay 'candidate' (never falsely 'verified')
        res_sol = resolve_conflict(self.store_b, sol_conf["conflict_id"], "accept-remote", approve=True)
        self.assertEqual(res_sol["status"], "CONFLICT_RESOLVED")
        self.assertEqual(res_sol["lifecycle"], "candidate")
        sol_row = self.store_b.db.execute(
            "SELECT lifecycle FROM solutions WHERE workspace='remapped/android' AND id='check-cfg'"
        ).fetchone()
        self.assertEqual(sol_row["lifecycle"], "candidate")


if __name__ == "__main__":
    unittest.main()
