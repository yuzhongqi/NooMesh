import json
import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.core import RuntimeErrorBase, Store, file_digest
from local_learning_runtime.dream import dream_pass
from local_learning_runtime.learning import authorize, forget_workspace
from local_learning_runtime.mcp import respond
from local_learning_runtime.repo_atlas import (
    build_design_blueprint,
    detect_repo_archetype,
    record_slot_exploration,
    show_repo_atlas,
    show_repo_slot,
    sync_repo_atlas,
)
from local_learning_runtime.repo_full_graph import sync_repo
from local_learning_runtime.repo_post_training import (
    build_pre_coding_brief,
    extract_dpo_pair_from_hunks,
    ingest_preference_pairs,
)


class RepoAtlasPeriodicTableTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "sample-mobile"
        self.repo.mkdir()
        (self.repo / "gradlew").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        (self.repo / "settings.gradle.kts").write_text(
            'include(":core", ":ui", ":net")\n', encoding="utf-8",
        )
        self._write(
            "net/src/main/kotlin/com/demo/net/TransportClient.kt",
            "package com.demo.net\n"
            "interface TransportClient { fun send(url: String): String }\n"
            "class UnifiedTransportClient : TransportClient {\n"
            "    override fun send(url: String): String = url\n"
            "}\n"
            "class LegacyHttpClient {\n"
            "    fun sendRaw(url: String): String = url\n"
            "}\n",
        )
        self._write(
            "core/src/main/kotlin/com/demo/core/FeatureGateRegistry.kt",
            "package com.demo.core\n"
            "class FeatureGateRegistry {\n"
            "    fun isBannerEnabled(): Boolean = false\n"
            "}\n",
        )
        self._write(
            "ui/src/main/kotlin/com/demo/ui/BannerHost.kt",
            "package com.demo.ui\n"
            "import com.demo.core.FeatureGateRegistry\n"
            "import com.demo.net.UnifiedTransportClient\n"
            "class BannerHost(private val gates: FeatureGateRegistry, private val net: UnifiedTransportClient) {\n"
            "    fun render(): String = if (gates.isBannerEnabled()) net.send(\"/banner\") else \"\"\n"
            "}\n",
        )
        self._write(
            "AGENTS.md",
            "# Networking Guidelines\n"
            "Always route HTTP requests through UnifiedTransportClient instead of LegacyHttpClient.\n"
            "# Feature Flags\n"
            "Read feature flags from FeatureGateRegistry.\n",
        )

        self.store = Store(self.root / "state")
        self.store.register("sample-mobile/android", self.repo, "android")
        authorize(self.store, ["sample-mobile/android"], True)
        sync_repo(self.store, "sample-mobile/android")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _write(self, rel: str, content: str) -> Path:
        p = self.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def test_archetype_detection_across_mobile_web_backend_and_runtime_repos(self):
        self.assertEqual(detect_repo_archetype(self.store, "sample-mobile/android"), "mobile_app_sdk")

        web_dir = self.root / "web-app"
        web_dir.mkdir()
        (web_dir / "package.json").write_text('{"dependencies":{"react":"19.0.0"}}', encoding="utf-8")
        self.store.register("demo-web/generic", web_dir, "generic")
        self.assertEqual(detect_repo_archetype(self.store, "demo-web/generic"), "web_frontend")

        be_dir = self.root / "go-svc"
        (be_dir / "cmd").mkdir(parents=True)
        (be_dir / "go.mod").write_text("module example.com/svc\n", encoding="utf-8")
        self.store.register("demo-be/generic", be_dir, "generic")
        self.assertEqual(detect_repo_archetype(self.store, "demo-be/generic"), "backend_service")

        rt_dir = self.root / "py-cli"
        rt_dir.mkdir()
        (rt_dir / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
        self.store.register("demo-rt/generic", rt_dir, "generic")
        self.assertEqual(detect_repo_archetype(self.store, "demo-rt/generic"), "runtime_cli_library")

    def test_sync_falsifies_criticized_legacy_api_preserves_exploration_and_detects_drift(self):
        # Ingest 2 distinct PRs criticizing LegacyHttpClient in networking layer.
        pairs = [
            extract_dpo_pair_from_hunks(
                f"gh-pr-{i}",
                "net/src/main/kotlin/com/demo/net/TransportClient.kt",
                f"Do not use LegacyHttpClient for network transport (PR {i}); use UnifiedTransportClient instead.",
                line=6,
                rejected_snippet=f"val resp = LegacyHttpClient().sendRaw(url{i})",
                chosen_snippet=f"val resp = UnifiedTransportClient().send(url{i})",
                completed_at=f"2026-12-2{i}T00:00:00Z",
            )
            for i in (1, 2)
        ]
        ingest_preference_pairs(
            self.store,
            "sample-mobile/android",
            {"schema": "llr.preference_pair_batch.v1", "pairs": pairs},
            approve=True,
        )

        atlas = sync_repo_atlas(self.store, "sample-mobile/android")
        self.assertEqual(atlas["archetype"], "mobile_app_sdk")
        self.assertEqual(atlas["total_slots"], 12)
        self.assertGreater(atlas["completeness_pct"], 0.0)

        net_slot = show_repo_slot(self.store, "sample-mobile/android", "networking_realtime")
        # Before explicit Repo Delta exploration, slot stays honestly STATIC_MAPPED (with PR clues & falsified legacy)!
        self.assertEqual(net_slot["maturity"], "STATIC_MAPPED")
        self.assertEqual(net_slot["confidence"], 0.45)
        legacy_syms = [w["symbol"] for w in net_slot["detail"]["legacy_do_not_copy"]]
        self.assertIn("LegacyHttpClient", legacy_syms)
        seam_syms = [s["symbol"] for s in net_slot["detail"]["candidate_seams"]]
        self.assertNotIn("LegacyHttpClient", seam_syms)

        # Once Repo Delta is explored & anchored, existing PR contrasts elevate networking_realtime -> PR_CORROBORATED!
        net_path = self.repo / "net/src/main/kotlin/com/demo/net/TransportClient.kt"
        net_explored = record_slot_exploration(
            self.store,
            "sample-mobile/android",
            "networking_realtime",
            repo_delta="All HTTP calls must use UnifiedTransportClient instead of LegacyHttpClient.",
            anchors=[{"path": "net/src/main/kotlin/com/demo/net/TransportClient.kt", "sha256": file_digest(net_path), "symbols": ["class UnifiedTransportClient"]}],
        )
        self.assertEqual(net_explored["maturity"], "PR_CORROBORATED")

        build_slot = show_repo_slot(self.store, "sample-mobile/android", "build_test_verify")
        self.assertTrue(any("gradlew" in h["command"] for h in build_slot["detail"]["build_test_hints"]))

        # Save anchored Repo Delta exploration into feature_flags + one custom slot.
        fg_path = self.repo / "core/src/main/kotlin/com/demo/core/FeatureGateRegistry.kt"
        saved = record_slot_exploration(
            self.store,
            "sample-mobile/android",
            "feature_flags",
            repo_delta="All feature flags must be read through FeatureGateRegistry instead of raw SharedPreferences.",
            why_special="Ensures atomic rollout sync and deterministic flag-off rollback.",
            authoritative_seams=[{"symbol": "FeatureGateRegistry", "path": "core/src/main/kotlin/com/demo/core/FeatureGateRegistry.kt", "role": "Single flag entrypoint"}],
            canonical_exemplars=["ui/src/main/kotlin/com/demo/ui/BannerHost.kt"],
            legacy_do_not_copy=[{"symbol": "LegacyPrefsFlags", "reason": "Bypasses rollout exposure tracking"}],
            anchors=[{
                "path": "core/src/main/kotlin/com/demo/core/FeatureGateRegistry.kt",
                "sha256": file_digest(fg_path),
                "symbols": ["class FeatureGateRegistry"],
            }],
        )
        self.assertEqual(saved["maturity"], "EXPLORED")
        self.assertTrue(saved["detail"]["has_explored_delta"])

        # Re-syncing must preserve explored delta and add custom slot support.
        custom_saved = record_slot_exploration(
            self.store,
            "sample-mobile/android",
            "custom:host-sdk-contract",
            title="宿主与共享 SDK 契约",
            repo_delta="Host wrapper only adapts auth/icons; reusable UI lives inside shared core/ui modules.",
            anchors=[{
                "path": "ui/src/main/kotlin/com/demo/ui/BannerHost.kt",
                "sha256": file_digest(self.repo / "ui/src/main/kotlin/com/demo/ui/BannerHost.kt"),
                "symbols": ["class BannerHost"],
            }],
            custom=True,
        )
        self.assertEqual(custom_saved["slot_id"], "custom:host-sdk-contract")
        atlas2 = sync_repo_atlas(self.store, "sample-mobile/android")
        self.assertEqual(atlas2["total_slots"], 13)
        fg_after_resync = show_repo_slot(self.store, "sample-mobile/android", "feature_flags")
        self.assertEqual(fg_after_resync["maturity"], "EXPLORED")
        self.assertIn("FeatureGateRegistry", fg_after_resync["detail"]["explored"]["repo_delta"])

        # Removing the anchored symbol triggers DRIFTED on the next sync!
        fg_path.write_text("package com.demo.core\nclass RenamedFlags {}\n", encoding="utf-8")
        sync_repo_atlas(self.store, "sample-mobile/android", slot_ids=["feature_flags"])
        drifted = show_repo_slot(self.store, "sample-mobile/android", "feature_flags")
        self.assertEqual(drifted["maturity"], "DRIFTED")
        self.assertTrue(drifted["detail"]["drift_reasons"])

        # Fail closed when saving an invalid/missing anchor.
        with self.assertRaises(RuntimeErrorBase):
            record_slot_exploration(
                self.store,
                "sample-mobile/android",
                "di_wiring",
                repo_delta="Use central DI module for all singletons.",
                anchors=[{"path": "does/not/exist.kt"}],
            )

    def test_blueprint_pre_coding_fusion_cli_mcp_dream_and_forget(self):
        # Insert a semantic repo_finding + active runtime claim to verify fusion into build_pre_coding_brief.
        with self.store.transaction():
            self.store.db.execute(
                "INSERT INTO repo_findings (id, workspace, kind, subject, body, created_at) VALUES (?,?,?,?,?,?)",
                ("f-net-flow", "sample-mobile/android", "lesson", "BannerHost network flow",
                 json.dumps({"summary": "BannerHost delegates HTTP requests to UnifiedTransportClient under FeatureGateRegistry"}),
                 "2026-12-30T00:00:00+00:00"),
            )
            self.store.db.execute(
                "INSERT INTO claims (id, version, body, updated_at) VALUES (?,?,?,?)",
                ("c-runtime-net", 1, json.dumps({
                    "version": 1, "lifecycle": "active",
                    "spec": {
                        "id": "c-runtime-net",
                        "workspace": "sample-mobile/android",
                        "task_type": "networking",
                        "statement": "UnifiedTransportClient verified on local emulator for banner endpoint",
                        "provenance": {"kind": "runtime_observation", "title": "Emulator banner network check"},
                    },
                }), "2026-12-30T00:00:00+00:00"),
            )

        # Explore networking_realtime so high-confidence runtime claim elevates it -> RUNTIME_VERIFIED!
        net_path = self.repo / "net/src/main/kotlin/com/demo/net/TransportClient.kt"
        record_slot_exploration(
            self.store,
            "sample-mobile/android",
            "networking_realtime",
            repo_delta="Route all HTTP/realtime requests through UnifiedTransportClient with unified auth headers.",
            anchors=[{"path": "net/src/main/kotlin/com/demo/net/TransportClient.kt", "sha256": file_digest(net_path), "symbols": ["class UnifiedTransportClient"]}],
        )
        net_slot = show_repo_slot(self.store, "sample-mobile/android", "networking_realtime")
        self.assertEqual(net_slot["maturity"], "RUNTIME_VERIFIED")

        # Blueprint maps task goal -> relevant slots + missing JIT exploration slots + verification commands.
        bp = build_design_blueprint(
            self.store,
            "sample-mobile/android",
            goal="Add a new banner with feature flag and unified network client",
            target_files=["ui/src/main/kotlin/com/demo/ui/BannerHost.kt"],
            max_slots=4,
        )
        matched_ids = [s["slot_id"] for s in bp["matched_slots"]]
        self.assertTrue(any(sid in matched_ids for sid in ("networking_realtime", "feature_flags", "ui_design_system")))
        self.assertTrue(bp["missing_slots"])
        self.assertTrue(bp["verification_commands"])

        # build_pre_coding_brief now fuses semantic_findings, runtime_claims, and atlas_slots!
        brief = build_pre_coding_brief(
            self.store,
            "sample-mobile/android",
            goal="BannerHost network transport check",
            target_files=["ui/src/main/kotlin/com/demo/ui/BannerHost.kt"],
        )
        self.assertTrue(brief["semantic_findings"])
        self.assertTrue(brief["runtime_claims"])
        self.assertTrue(brief["atlas_slots"])

        # CLI & MCP roundtrip + dream-pass integration.
        cli_show = dispatch(
            self.store,
            parser().parse_args(["--home", str(self.store.home), "repo-atlas", "show", "--workspace", "sample-mobile/android"]),
        )
        self.assertEqual(cli_show["total_slots"], 12)

        mcp_bp = respond(self.store, {
            "method": "tools/call",
            "params": {
                "name": "local_repo_atlas",
                "arguments": {
                    "workspace": "sample-mobile/android",
                    "action": "blueprint",
                    "goal": "feature flag banner",
                },
            },
        })
        self.assertFalse(mcp_bp.get("isError", False))
        mcp_bp_data = json.loads(mcp_bp["content"][0]["text"])
        self.assertEqual(mcp_bp_data["schema"], "llr.design_blueprint.v1")

        dream_res = dream_pass(self.store, "sample-mobile/android", apply=True, approve=True)
        self.assertEqual(dream_res["repo_atlas"]["status"], "SYNCED")
        self.assertEqual(dream_res["repo_atlas"]["total_slots"], 12)

        # forget_workspace cleans up repo_knowledge_slots.
        forget_workspace(self.store, "sample-mobile/android", True)
        cnt = self.store.db.execute(
            "SELECT count(*) FROM repo_knowledge_slots WHERE workspace='sample-mobile/android'"
        ).fetchone()[0]
        self.assertEqual(cnt, 0)

    def test_stage_b_curriculum_selection_hook_slot_injection_and_audit_diff_legacy_gate(self):
        from local_learning_runtime.clients import hook
        from local_learning_runtime.repo_atlas import pick_next_curriculum_slot
        from local_learning_runtime.structural_gates import audit_diff

        sync_repo_atlas(self.store, "sample-mobile/android")

        # 1) Curriculum picker returns next high-priority unexplored slot & mission_goal via CLI/MCP.
        nxt = pick_next_curriculum_slot(self.store, "sample-mobile/android")
        self.assertEqual(nxt["status"], "READY")
        self.assertTrue(nxt["slot_id"])
        self.assertIn("[Atlas Slot:", nxt["mission_goal"])

        mcp_next = respond(self.store, {
            "method": "tools/call",
            "params": {
                "name": "local_repo_atlas",
                "arguments": {"workspace": "sample-mobile/android", "action": "next", "slot_id": "networking_realtime"},
            },
        })
        self.assertFalse(mcp_next.get("isError", False))
        self.assertEqual(json.loads(mcp_next["content"][0]["text"])["slot_id"], "networking_realtime")

        # 2) Save anchored exploration marking LegacyHttpClient as legacy_do_not_copy.
        net_path = self.repo / "net/src/main/kotlin/com/demo/net/TransportClient.kt"
        record_slot_exploration(
            self.store,
            "sample-mobile/android",
            "networking_realtime",
            repo_delta="All HTTP calls must use UnifiedTransportClient with shared retry policy.",
            legacy_do_not_copy=[{"symbol": "LegacyHttpClient", "reason": "Bypasses unified auth headers & telemetry"}],
            anchors=[{"path": "net/src/main/kotlin/com/demo/net/TransportClient.kt", "sha256": file_digest(net_path), "symbols": ["class UnifiedTransportClient"]}],
        )

        # 3) postToolUse hook auto-injects atlas_slots & missing_slots_jit on first module touch.
        h_out = hook(
            self.store,
            "copilot",
            "postToolUse",
            {
                "sessionId": "stage-b-hook-sess",
                "cwd": str(self.repo),
                "timestamp": 100,
                "toolName": "view",
                "toolArgs": {"path": str(net_path)},
                "toolResult": {"resultType": "success", "textResultForLlm": "TransportClient"},
            },
        )
        self.assertIn("additionalContext", h_out)
        injected = json.loads(h_out["additionalContext"])
        pre = injected.get("pre_coding_brief") or {}
        self.assertTrue(pre.get("atlas_slots"))
        self.assertTrue(any(s["slot_id"] == "networking_realtime" for s in pre["atlas_slots"]))

        # 4) audit_diff warns when new production code calls a legacy_do_not_copy symbol and includes build hints!
        bad_diff = (
            "diff --git a/ui/src/main/kotlin/com/demo/ui/BannerHost.kt b/ui/src/main/kotlin/com/demo/ui/BannerHost.kt\n"
            "--- a/ui/src/main/kotlin/com/demo/ui/BannerHost.kt\n"
            "+++ b/ui/src/main/kotlin/com/demo/ui/BannerHost.kt\n"
            "@@ -5,1 +5,2 @@\n"
            "+    fun badFetch() = LegacyHttpClient().sendRaw(\"/x\")\n"
        )
        audit = audit_diff(self.store, self.repo, diff_text=bad_diff)
        leg_viols = [v for v in audit["violations"] if v.get("rule") == "atlas_legacy_do_not_copy"]
        self.assertEqual(len(leg_viols), 1)
        self.assertEqual(leg_viols[0]["symbol"], "LegacyHttpClient")
        self.assertEqual(leg_viols[0]["slot_id"], "networking_realtime")
        self.assertEqual(leg_viols[0]["severity"], "WARN")
        self.assertTrue(audit["recommended_verification"])

        # Test files are excluded from atlas_legacy_do_not_copy warnings.
        test_diff = (
            "diff --git a/ui/src/test/kotlin/com/demo/ui/BannerHostTest.kt b/ui/src/test/kotlin/com/demo/ui/BannerHostTest.kt\n"
            "--- a/ui/src/test/kotlin/com/demo/ui/BannerHostTest.kt\n"
            "+++ b/ui/src/test/kotlin/com/demo/ui/BannerHostTest.kt\n"
            "@@ -1,0 +1,1 @@\n"
            "+    fun testLegacy() = LegacyHttpClient().sendRaw(\"/x\")\n"
        )
        audit_test = audit_diff(self.store, self.repo, diff_text=test_diff)
        self.assertFalse(any(v.get("rule") == "atlas_legacy_do_not_copy" for v in audit_test["violations"]))

    def test_stage_c_module_verification_discovery_passive_absorption_and_formal_runtime_promotion(self):
        from local_learning_runtime.clients import hook
        from local_learning_runtime.repo_atlas import absorb_verified_command_observation, verify_atlas_slot_runtime

        sync_repo_atlas(self.store, "sample-mobile/android")
        build_slot = show_repo_slot(self.store, "sample-mobile/android", "build_test_verify")
        cmds = [h["command"] for h in build_slot["detail"]["build_test_hints"]]
        self.assertTrue(any(":net:testDebugUnitTest" in c for c in cmds))

        # 1) Unsafe chained or secret-bearing commands are strictly rejected by passive absorption.
        self.assertIsNone(absorb_verified_command_observation(
            self.store, "sample-mobile/android", "./gradlew test && rm -rf /tmp/x", "BUILD SUCCESSFUL",
        ))
        self.assertIsNone(absorb_verified_command_observation(
            self.store, "sample-mobile/android", "API_KEY=abc123456 ./gradlew test", "BUILD SUCCESSFUL",
        ))
        self.assertIsNone(absorb_verified_command_observation(
            self.store, "sample-mobile/android", "./gradlew :net:testDebugUnitTest", "nothing ran",
        ))

        # 2) Clean passing command via postToolUse bash hook is absorbed into observed_commands
        #    without falsely promoting build_test_verify to RUNTIME_VERIFIED!
        hook(self.store, "copilot", "userPromptSubmitted", {
            "sessionId": "stage-c-sess", "cwd": str(self.repo), "prompt": "Run net module tests", "timestamp": 1,
        })
        for ts in (2, 3):
            hook(self.store, "copilot", "postToolUse", {
                "sessionId": "stage-c-sess",
                "cwd": str(self.repo),
                "timestamp": ts,
                "toolName": "bash",
                "toolArgs": {"command": "./gradlew :net:testDebugUnitTest"},
                "toolResult": {"resultType": "success", "textResultForLlm": "BUILD SUCCESSFUL in 4s"},
            })
        b_after = show_repo_slot(self.store, "sample-mobile/android", "build_test_verify")
        self.assertEqual(b_after["maturity"], "STATIC_MAPPED")
        obs = b_after["detail"]["observed_commands"]
        self.assertEqual(len(obs), 1)
        self.assertEqual(obs[0]["command"], "./gradlew :net:testDebugUnitTest")
        self.assertEqual(obs[0]["module_key"], ":net")
        self.assertEqual(obs[0]["pass_count"], 2)
        self.assertEqual(obs[0]["trust_level"], "observed_in_session")

        # 3) Running a preauthorized runner via verify_atlas_slot_runtime fails closed without approve=True.
        with self.assertRaisesRegex(RuntimeErrorBase, "approve"):
            verify_atlas_slot_runtime(
                self.store, "sample-mobile/android", "networking_realtime",
                runner_name="some-runner", approve=False,
            )

        # 4) Formal runtime verification binding an active verified Claim promotes slot -> RUNTIME_VERIFIED!
        net_path = self.repo / "net/src/main/kotlin/com/demo/net/TransportClient.kt"
        record_slot_exploration(
            self.store,
            "sample-mobile/android",
            "networking_realtime",
            repo_delta="All HTTP calls use UnifiedTransportClient.",
            anchors=[{"path": "net/src/main/kotlin/com/demo/net/TransportClient.kt", "sha256": file_digest(net_path), "symbols": ["class UnifiedTransportClient"]}],
        )
        conds = {"artifact_sha256": file_digest(net_path)}
        ev = self.store.observe(
            "ev-net-pass-1", "sample-mobile/android", conds,
            json.dumps({"verdict": "PASS"}).encode("utf-8"), "application/json",
        )
        cand = self.store.propose({
            "id": "claim-net-verified",
            "workspace": "sample-mobile/android",
            "task_type": "networking",
            "statement": "UnifiedTransportClient verified with local check",
            "conditions": conds,
            "anchors": [{"path": "net/src/main/kotlin/com/demo/net/TransportClient.kt", "sha256": file_digest(net_path)}],
            "checks": [{"kind": "json_equals", "evidence_id": ev["evidence_id"], "pointer": "/verdict", "expected": "PASS"}],
            "dependencies": [],
            "provenance": {"kind": "runtime_observation", "title": "Local transport runtime check"},
        })
        self.store.accept(cand["candidate_id"], 0, None, True)

        promoted = verify_atlas_slot_runtime(
            self.store, "sample-mobile/android", "networking_realtime", claim_id="claim-net-verified",
        )
        self.assertEqual(promoted["maturity"], "RUNTIME_VERIFIED")
        self.assertEqual(promoted["detail"]["verified_runtime_refs"][0]["claim_id"], "claim-net-verified")

        # Subsequent sync preserves RUNTIME_VERIFIED while anchor holds, and drops to DRIFTED if symbol breaks!
        sync_repo_atlas(self.store, "sample-mobile/android", slot_ids=["networking_realtime"])
        self.assertEqual(show_repo_slot(self.store, "sample-mobile/android", "networking_realtime")["maturity"], "RUNTIME_VERIFIED")
        net_path.write_text("package com.demo.net\nclass CompletelyRenamed {}\n", encoding="utf-8")
        sync_repo_atlas(self.store, "sample-mobile/android", slot_ids=["networking_realtime"])
        self.assertEqual(show_repo_slot(self.store, "sample-mobile/android", "networking_realtime")["maturity"], "DRIFTED")

    def test_automatic_slot_learning_config_background_verification_and_session_directive(self):
        from local_learning_runtime.clients import hook
        from local_learning_runtime.repo_atlas_learner import (
            atlas_auto_learn_status,
            auto_study_next_slot,
            configure_atlas_auto_learn,
            idle_atlas_learn,
        )

        # 1) Enabling auto-learn requires explicit approval and initializes atlas cleanly.
        with self.assertRaisesRegex(RuntimeErrorBase, "approve"):
            configure_atlas_auto_learn(self.store, "sample-mobile/android", enabled=True, approve=False)

        cfg = configure_atlas_auto_learn(
            self.store, "sample-mobile/android", enabled=True, mode="hybrid", slots_per_dream=1, approve=True,
        )
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["backend"], "active_session_only")
        self.assertEqual(cfg["total_slots"], 12)
        self.assertTrue(show_repo_atlas(self.store, "sample-mobile/android")["auto_learn"]["enabled"])

        # 2) Without Ollama or background host_dream, manual learn cleanly defers to active sessions (0 model calls).
        deferred = auto_study_next_slot(self.store, "sample-mobile/android", slot_id="feature_flags", approve=True)
        self.assertEqual(deferred["status"], "DEFERRED_TO_ACTIVE_SESSION")
        self.assertEqual(deferred["model_calls"], 0)
        self.assertTrue(deferred["candidate_files"])
        self.assertEqual(idle_atlas_learn(self.store, "sample-mobile/android")["status"], "ACTIVE_SESSION_MODE")

        # 3) With a model runner, hallucinated anchors are stripped/verified against real disk files before saving!
        def fake_model_runner(packet):
            return json.dumps({
                "repo_delta": "Feature flags must go through FeatureGateRegistry instead of direct preferences.",
                "why_special": "Centralizes rollout sync and guarantees deterministic flag-off rollback.",
                "authoritative_seams": [
                    {"symbol": "FeatureGateRegistry", "path": "core/src/main/kotlin/com/demo/core/FeatureGateRegistry.kt", "role": "Central flag lookup"},
                    {"symbol": "HallucinatedApi", "path": "does/not/exist.kt", "role": "Fake path"},
                ],
                "canonical_exemplars": ["ui/src/main/kotlin/com/demo/ui/BannerHost.kt", "fake/exemplar.kt"],
                "legacy_do_not_copy": [{"symbol": "OldPrefsFlags", "reason": "Bypasses rollout"}],
                "anchors": [
                    {"path": "hallucinated/File.kt", "symbols": ["class Fake"]},
                    {
                        "path": "core/src/main/kotlin/com/demo/core/FeatureGateRegistry.kt",
                        "symbols": ["class FeatureGateRegistry", "class NonExistentSymbol"],
                    },
                ],
            })

        learned = auto_study_next_slot(
            self.store, "sample-mobile/android", slot_id="feature_flags", approve=True, runner=fake_model_runner,
        )
        self.assertEqual(learned["status"], "LEARNED")
        self.assertEqual(learned["maturity"], "EXPLORED")
        self.assertEqual(learned["anchors_verified"], 1)
        slot_after = show_repo_slot(self.store, "sample-mobile/android", "feature_flags")
        # Hallucinated path & hallucinated symbol were both mechanically rejected!
        self.assertEqual(len(slot_after["anchors"]), 1)
        self.assertEqual(slot_after["anchors"][0]["symbols"], ["class FeatureGateRegistry"])
        self.assertEqual(slot_after["detail"]["explored"]["canonical_exemplars"],
                         ["ui/src/main/kotlin/com/demo/ui/BannerHost.kt"])

        # 4) Active-session hook emits at most ONE atlas_auto_study directive per session epoch!
        net_path = self.repo / "net/src/main/kotlin/com/demo/net/TransportClient.kt"
        h1 = hook(self.store, "copilot", "postToolUse", {
            "sessionId": "auto-learn-sess",
            "cwd": str(self.repo),
            "timestamp": 10,
            "toolName": "view",
            "toolArgs": {"path": str(net_path)},
            "toolResult": {"resultType": "success", "textResultForLlm": "TransportClient"},
        })
        pre1 = json.loads(h1["additionalContext"])["pre_coding_brief"]
        self.assertIn("atlas_auto_study", pre1)
        self.assertEqual(pre1["atlas_auto_study"]["slot_id"], "networking_realtime")

        # Touching a second module in the same session epoch must NOT emit a second auto-study directive (zero spam!).
        ui_path = self.repo / "ui/src/main/kotlin/com/demo/ui/BannerHost.kt"
        h2 = hook(self.store, "copilot", "postToolUse", {
            "sessionId": "auto-learn-sess",
            "cwd": str(self.repo),
            "timestamp": 11,
            "toolName": "view",
            "toolArgs": {"path": str(ui_path)},
            "toolResult": {"resultType": "success", "textResultForLlm": "BannerHost"},
        })
        pre2 = json.loads(h2["additionalContext"])["pre_coding_brief"]
        self.assertNotIn("atlas_auto_study", pre2)

        # CLI auto-learn disable & --all master toggle + menubar snapshot projection.
        from local_learning_runtime.menubar import menubar_snapshot
        dis = dispatch(
            self.store,
            parser().parse_args([
                "--home", str(self.store.home), "repo-atlas", "auto-learn", "disable",
                "--workspace", "sample-mobile/android", "--approve",
            ]),
        )
        self.assertFalse(dis["enabled"])
        self.assertFalse(atlas_auto_learn_status(self.store, "sample-mobile/android")["enabled"])
        self.assertFalse(menubar_snapshot(self.store)["autonomous_learning"]["auto_learn_enabled"])

        en_all = dispatch(
            self.store,
            parser().parse_args([
                "--home", str(self.store.home), "repo-atlas", "auto-learn", "enable", "--all", "--approve",
            ]),
        )
        self.assertTrue(en_all["enabled"])
        self.assertEqual(en_all["enabled_count"], 1)
        snap_on = menubar_snapshot(self.store)
        self.assertTrue(snap_on["autonomous_learning"]["auto_learn_enabled"])
        self.assertEqual(snap_on["autonomous_learning"]["auto_learn_enabled_count"], 1)
        ws_item = next(w for w in snap_on["workspaces"] if w["id"] == "sample-mobile/android")
        self.assertTrue(ws_item["atlas_auto_learn_enabled"])

        dis_all = dispatch(
            self.store,
            parser().parse_args([
                "--home", str(self.store.home), "repo-atlas", "auto-learn", "disable", "--all", "--approve",
            ]),
        )
        self.assertFalse(dis_all["enabled"])
        self.assertEqual(dis_all["enabled_count"], 0)
        self.assertFalse(menubar_snapshot(self.store)["autonomous_learning"]["auto_learn_enabled"])

    def test_repo_atlas_html_page_exports_offline_csp_slots_module_dag_and_audit_trail(self):
        out_html = self.root / "sample-atlas.html"
        sync_repo_atlas(self.store, "sample-mobile/android")
        res = dispatch(
            self.store,
            parser().parse_args([
                "--home", str(self.store.home), "repo-atlas", "open",
                "--workspace", "sample-mobile/android",
                "--output", str(out_html), "--no-open",
            ]),
        )
        self.assertEqual(res["output"], str(out_html))
        self.assertFalse(res["opened"])
        self.assertEqual(res["total_slots"], 12)
        self.assertTrue(out_html.is_file())
        html = out_html.read_text(encoding="utf-8")
        self.assertIn('data-view="noomesh-atlas-v1"', html)
        self.assertIn("Content-Security-Policy", html)
        self.assertIn("default-src 'none'", html)
        self.assertIn("工程知识周期表", html)
        self.assertIn("分层模块架构依赖图谱", html)
        self.assertIn("sample-mobile/android", html)
        start = html.index('<script id="atlas-data" type="application/json">') + len('<script id="atlas-data" type="application/json">')
        end = html.index("</script>", start)
        payload = json.loads(html[start:end])
        self.assertEqual(len(payload["slots"]), 12)
        self.assertGreaterEqual(len(payload["modules"]), 3)
        self.assertTrue(payload["editor"])

        # Shorthand CG/FG/gated phrasing in PR titles must recall the feature_flags slot cleanly.
        bp_cg = build_design_blueprint(
            self.store,
            "sample-mobile/android",
            goal="Add CG-gated telemetry behind EnableEmptyDiscoverRecheckCG",
            max_slots=3,
        )
        self.assertIn("feature_flags", [s["slot_id"] for s in bp_cg["matched_slots"]])

    def test_honest_runtime_promotion_tier_probes_and_3axis_pr_backtest_convergence(self):
        from local_learning_runtime.repo_atlas import (
            record_slot_runtime_probe,
            run_pr_backtest_convergence,
        )

        # 1) Static manual audit claims (non-execution provenance) must NEVER inflate a slot to RUNTIME_VERIFIED!
        with self.store.transaction():
            self.store.db.execute(
                "INSERT INTO claims (id, version, body, updated_at) VALUES (?,?,?,?)",
                (
                    "static-audit-di-rule",
                    1,
                    json.dumps({
                        "lifecycle": "active",
                        "spec": {
                            "workspace": "sample-mobile/android",
                            "task_type": "architecture-audit",
                            "statement": "Dependency injection wiring hilt dagger module boundary factory guideline",
                            "provenance": {"kind": "manual_audit", "title": "Static DI wiring audit"},
                        },
                    }),
                    "2026-12-01T00:00:00+00:00",
                ),
            )
        record_slot_exploration(
            self.store,
            "sample-mobile/android",
            "di_wiring",
            repo_delta="Modules are wired via custom BannerHost factory rather than app-wide Hilt.",
            authoritative_seams=[{"symbol": "BannerHost", "path": "ui/src/main/kotlin/com/demo/ui/BannerHost.kt", "role": "Host"}],
            anchors=[{"path": "ui/src/main/kotlin/com/demo/ui/BannerHost.kt", "symbols": ["class BannerHost"]}],
        )
        di_slot = show_repo_slot(self.store, "sample-mobile/android", "di_wiring")
        self.assertNotEqual(di_slot["maturity"], "RUNTIME_VERIFIED")
        self.assertEqual(di_slot["detail"]["runtime_claims"], [])

        # 2) Attesting a real Tier R1 Gradle test & Tier R2 Android App Runtime probe requires approve + exit_code==0.
        with self.assertRaises(RuntimeErrorBase):
            record_slot_runtime_probe(
                self.store, "sample-mobile/android", "di_wiring",
                kind="gradle_unit_test", command="./gradlew :feature-banner:testDebugUnitTest",
                summary="Banner DI test failed", exit_code=1, approve=True,
            )
        with self.assertRaises(RuntimeErrorBase):
            record_slot_runtime_probe(
                self.store, "sample-mobile/android", "di_wiring",
                kind="gradle_unit_test", command="./gradlew :feature-banner:testDebugUnitTest",
                summary="Banner DI test passed", exit_code=0, approve=False,
            )
        r1 = record_slot_runtime_probe(
            self.store, "sample-mobile/android", "di_wiring",
            kind="gradle_unit_test",
            command="./gradlew :feature-banner:testDebugUnitTest",
            summary="Verified BannerController DI factory wiring via Robolectric unit test.",
            exit_code=0, passed_count=12, duration_s=8.4, git_head="abc12345",
            environment="JDK17-Robolectric", approve=True,
        )
        self.assertEqual(r1["maturity"], "RUNTIME_VERIFIED")
        r2 = dispatch(
            self.store,
            parser().parse_args([
                "--home", str(self.store.home), "repo-atlas", "attest-runtime",
                "--workspace", "sample-mobile/android",
                "--slot", "di_wiring",
                "--kind", "android_app_runtime",
                "--command", "adb shell am start -W com.sample/.MainActivity",
                "--summary", "Verified cold-boot activity launch and module wiring live on API 35 emulator.",
                "--passed", "1", "--duration-s", "2.1", "--env", "API35-Emulator", "--approve",
            ]),
        )
        self.assertEqual(r2["maturity"], "RUNTIME_VERIFIED")
        self.assertEqual(len(r2["detail"]["verified_runtime_refs"]), 2)

        # 3) Custom vertical subsystem slot + PR backtest convergence engine.
        record_slot_exploration(
            self.store,
            "sample-mobile/android",
            "custom:sub_banner_subsystem",
            title="Banner 垂直子系统",
            question="Banner 子系统的核心入口与约束是什么？",
            keywords=["banner", "host", "ui"],
            repo_delta="Banner subsystem routes through BannerHost instead of legacy GlobalBannerSingleton.",
            authoritative_seams=[{"symbol": "BannerHost", "path": "ui/src/main/kotlin/com/demo/ui/BannerHost.kt", "role": "Entry"}],
            anchors=[{"path": "ui/src/main/kotlin/com/demo/ui/BannerHost.kt", "symbols": ["class BannerHost"]}],
            custom=True,
        )
        bt = dispatch(
            self.store,
            parser().parse_args([
                "--home", str(self.store.home), "repo-atlas", "backtest",
                "--workspace", "sample-mobile/android",
            ]),
        )
        self.assertEqual(bt["schema"], "llr.repo_atlas_convergence.v1")
        self.assertEqual(bt["axis_1_architecture"]["subsystem_explored"], 1)
        self.assertGreaterEqual(bt["axis_3_app_runtime"]["tier1_test_probes"], 1)
        self.assertGreaterEqual(bt["axis_3_app_runtime"]["tier2_app_runtime_probes"], 1)
        self.assertEqual(bt["verdict"], "EXPLORING")
        self.assertTrue(bt["blocking_reasons"])
        self.assertEqual(bt["axis_2_pr_verification"]["contradiction_count"], 0)

        # Explicitly negating a declared authoritative seam in a PR review must be flagged as a contradiction,
        # while praising it via "instead of <GoodClass>" must NOT false-positive!
        with self.store.transaction():
            self.store.db.execute(
                "INSERT INTO repo_preference_pairs "
                "(workspace, pair_id, source_review_id, module_key, path, category, evidence_strength, completed_at, body, created_at, lifecycle, origin) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "sample-mobile/android", "pair-praise-1", "ado-pr-99998", ":ui",
                    "ui/src/main/kotlin/com/demo/ui/BannerHost.kt", "architecture", "high",
                    "2026-12-29T00:00:00+00:00",
                    json.dumps({"critique": "This test exercises the fallback instead of BannerHost.render()."}),
                    "2026-12-29T00:00:00+00:00", "active", "team_pr",
                ),
            )
        bt_praise = run_pr_backtest_convergence(self.store, "sample-mobile/android")
        self.assertEqual(bt_praise["axis_2_pr_verification"]["contradiction_count"], 0)

        with self.store.transaction():
            self.store.db.execute(
                "INSERT INTO repo_preference_pairs "
                "(workspace, pair_id, source_review_id, module_key, path, category, evidence_strength, completed_at, body, created_at, lifecycle, origin) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "sample-mobile/android", "pair-contradict-1", "ado-pr-99999", ":ui",
                    "ui/src/main/kotlin/com/demo/ui/BannerHost.kt", "architecture", "high",
                    "2026-12-30T00:00:00+00:00",
                    json.dumps({"critique": "Please avoid BannerHost here; use NewBannerGateway."}),
                    "2026-12-30T00:00:00+00:00", "active", "team_pr",
                ),
            )
        bt_contra = run_pr_backtest_convergence(self.store, "sample-mobile/android")
        self.assertEqual(bt_contra["axis_2_pr_verification"]["contradiction_count"], 2)
        self.assertEqual({c["slot_id"] for c in bt_contra["axis_2_pr_verification"]["contradictions"]},
                         {"di_wiring", "custom:sub_banner_subsystem"})

        # Exported HTML atlas embeds the 3-axis convergence payload cleanly.
        out_html = self.root / "sample-conv-atlas.html"
        dispatch(
            self.store,
            parser().parse_args([
                "--home", str(self.store.home), "repo-atlas", "open",
                "--workspace", "sample-mobile/android",
                "--output", str(out_html), "--no-open",
            ]),
        )
        html = out_html.read_text(encoding="utf-8")
        self.assertIn("诚实三轴收敛验收", html)
        self.assertIn("Tier R2 · App Runtime", html)


if __name__ == "__main__":
    unittest.main()
