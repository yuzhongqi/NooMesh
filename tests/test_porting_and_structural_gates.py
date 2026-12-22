import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.bundle import export_bundle, import_bundle, inspect_bundle
from local_learning_runtime.capabilities import (
    disable_capability,
    dismiss_capability_hint,
    enable_capability,
    is_capability_enabled,
    list_capabilities,
    pending_capability_hints,
)
from local_learning_runtime.clients import (
    REINJECT_TOOL_SEQ_GAP,
    hook,
    prompt_workspace_selections,
)
from local_learning_runtime.core import RuntimeErrorBase, Store, file_digest
from local_learning_runtime.discovery import discover_workspace_candidates, register_alias
from local_learning_runtime.learning import authorize, forget_workspace
from local_learning_runtime.mcp import respond
from local_learning_runtime.memos import propose_memo
from local_learning_runtime.menubar import menubar_snapshot
from local_learning_runtime.structural_gates import audit_diff

SAMPLE_STRUCTURAL_CONFIG = {
    "max_prod_files": 35,
    "max_total_files": 65,
    "stacked_base_markers": ["user/"],
    "min_layers_for_split": 3,
    "layer_rules": {
        "transport_parser": ["services/transport/"],
        "core_domain": ["core/src/main/"],
        "ui_or_host": ["ui/src/main/", "features/", "hostapp/"],
    },
    "reset_methods": ["resetForContextChange", "softReset"],
    "survivor_tag": "@IntentionalResetSurvivor",
    "default_survivors": ["refreshingItems"],
    "single_owner_rules": [
        {
            "symbol_regex": r"\bRollbackGates\.([A-Z0-9_]+)\b",
            "symbol_prefix": "RollbackGates.",
            "exempt_files": ["RollbackGateProvider.kt"],
            "forbidden_path_substrings": ["services/transport/"],
            "forbidden_message": (
                "Transport layer ({file}) reads {symbol}. Emit wire metadata and evaluate in one :core owner."
            ),
            "multi_module_message": (
                "{symbol} is read across {count} modules ({modules}). Consolidate into one :core owner."
            ),
        }
    ],
    "composite_eligibility_rules": [
        {
            "declaration_globs": ["*Eligibility*.kt", "*ConfigProvider*.kt"],
            "declaration_regex": r"\bval\s+AppConfigProvider\.is([A-Za-z0-9_]+)Active\s*:\s*Boolean\b",
            "raw_read_regex": r"\bfeatureFlags\.(?:enable([A-Za-z0-9_]+)|is([A-Za-z0-9_]+)Enabled)\b",
            "replacement_template": "configProvider.is{stem}Active",
            "target_file_suffixes": ["UseCase.kt", "ViewModel.kt", "RepositoryImpl.kt", "Coordinator.kt"],
            "exempt_name_contains": ["Eligibility", "ConfigProvider", "FeatureFlags"],
        }
    ],
    "forbidden_pattern_rules": [
        {
            "subrule": "stateless_transport_handler",
            "path_includes": ["services/transport/", "/handlers/"],
            "extensions": [".kt"],
            "regex": r"\b(?:ConcurrentHashMap|mutableMapOf|mutableSetOf|mutableListOf|MutableStateFlow)\b|^\s*private\s+var\s+",
            "severity": "ERROR",
            "message": "Stateful field added to transport handler `{file}`. Keep transport handlers stateless.",
        },
        {
            "subrule": "core_vendor_literal",
            "path_includes": ["core/src/main/"],
            "extensions": [".kt"],
            "regex": r'"((?:VendorA|VendorB)_[A-Za-z0-9_]+)"',
            "severity": "ERROR",
            "message": "Vendor literal `{match}` added to core (`{file}`). Keep core vendor-agnostic.",
        },
    ],
    "scattered_guard_rules": [
        {
            "subrule": "scattered_caller_guard",
            "caller_file_suffixes": ["UseCase.kt", "ViewModel.kt"],
            "guard_call_regex": r"\b((?:block|hold|shouldBlock|shouldHold)[A-Za-z0-9_]*)\s*\(",
            "min_files": 3,
            "severity": "ERROR",
            "message": "Guard `{guard}(...)` is scattered across {count} files ({files}). Consolidate into coordinator.",
        }
    ],
}


class CapabilitiesPortingAndGatesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mono = self.root / "monorepo"
        self.mono.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(self.mono), check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(self.mono), check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(self.mono), check=True)

        self.app_root = self.mono / "hostapp" / "android"
        self.sdk_root = self.mono / "sdk"
        self.ios_root = self.mono / "sdk" / "ios"
        self.app_root.mkdir(parents=True)
        self.sdk_root.mkdir(parents=True)
        self.ios_root.mkdir(parents=True)

        self.ios_ref_file = self.ios_root / "BillingState.swift"
        self.ios_ref_file.write_text("struct BillingState {}\n", encoding="utf-8")

        self.coord_file = (
            self.sdk_root / "android/core/src/main/java/com/example/core/SubmissionCoordinator.kt"
        )
        self.coord_file.parent.mkdir(parents=True, exist_ok=True)
        self.coord_file.write_text(
            "package com.example.core\n"
            "class SubmissionCoordinator {}\n",
            encoding="utf-8",
        )

        self.elig_file = (
            self.sdk_root / "android/core/src/main/java/com/example/core/BillingEligibility.kt"
        )
        self.elig_file.parent.mkdir(parents=True, exist_ok=True)
        self.elig_file.write_text(
            "package com.example.core\n"
            "val AppConfigProvider.isBillingChoiceActive: Boolean\n"
            "    get() = featureFlags.enableBillingChoice && isAccountEligible\n",
            encoding="utf-8",
        )

        self.state_file = (
            self.sdk_root / "android/core/src/main/java/com/example/core/UsageLimitState.kt"
        )
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            "package com.example.core\n"
            "class UsageLimitState {\n"
            "    private val mutableLimited = MutableStateFlow<Map<String, String>>(emptyMap())\n"
            "    internal fun resetForContextChange() {\n"
            "        mutableLimited.value = emptyMap()\n"
            "    }\n"
            "}\n",
            encoding="utf-8",
        )

        subprocess.run(["git", "add", "."], cwd=str(self.mono), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "Initial baseline"], cwd=str(self.mono), check=True)

        self.store = Store(self.root / "state")
        self.store.register("hostapp/android", self.app_root, "android")
        self.store.register("sdk/android", self.sdk_root, "android")
        authorize(self.store, ["hostapp/android", "sdk/android"], True)
        register_alias(self.store, "hostapp/android", self.mono, True, True)

        propose_memo(
            self.store,
            {
                "schema": "llr.memo.v1",
                "id": "sdk-porting-and-choke-point",
                "workspace": "sdk/android",
                "kind": "rule",
                "title": "跨端对齐三步法：先读本土准入先例并拆前置栈",
                "when": "从参考端对齐实现目标端功能时",
                "rule": "用只读子代理抽黑盒表，先 view SubmissionCoordinator 与 BillingEligibility，再拆前置 PR。",
                "trap": "禁止直接读参考端代码或在多入口复制拦截。",
                "tags": ["porting", "choke-point", "eligibility"],
                "precedents": [
                    {
                        "role": "Single outbound submission choke point",
                        "path": "android/core/src/main/java/com/example/core/SubmissionCoordinator.kt",
                        "sha256": file_digest(self.coord_file),
                        "symbols": ["class SubmissionCoordinator"],
                    },
                    {
                        "role": "Composite billing choice eligibility",
                        "path": "android/core/src/main/java/com/example/core/BillingEligibility.kt",
                        "sha256": file_digest(self.elig_file),
                        "symbols": ["isBillingChoiceActive"],
                    },
                ],
                "verification": {
                    "method": "source_symbol_contract",
                    "summary": "Verified coordinator and eligibility anchors",
                    "anchors": [
                        {
                            "path": "android/core/src/main/java/com/example/core/SubmissionCoordinator.kt",
                            "sha256": file_digest(self.coord_file),
                            "symbols": ["class SubmissionCoordinator"],
                        }
                    ],
                },
            },
            0,
            True,
        )

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_0_zero_footprint_when_capabilities_are_not_enabled(self):
        # MCP tools/list exposes ZERO optional capability tools by default.
        listed = respond(self.store, {"method": "tools/list"})
        tool_names = {t["name"] for t in listed["tools"]}
        self.assertNotIn("local_learning_porting_plan", tool_names)
        self.assertNotIn("local_learning_audit_diff", tool_names)

        # Porting prompt does NOT inject llr.porting_gate.v1 when capability is disabled.
        sid = "zero-footprint-session"
        out = hook(
            self.store,
            "copilot",
            "userPromptSubmitted",
            {
                "sessionId": sid,
                "cwd": str(self.mono),
                "prompt": "对齐 iOS PR 9981 业务逻辑，保持 Android 架构",
                "timestamp": 1,
            },
        )
        self.assertNotIn("llr.porting_gate.v1", json.dumps(out))

        # audit_diff skips cleanly when structural-diff-gates is disabled.
        audit_res = audit_diff(self.store, self.sdk_root, diff_text="diff --git a/x b/x\n")
        self.assertEqual(audit_res["status"], "CAPABILITY_DISABLED")
        self.assertEqual(audit_res["verdict"], "SKIPPED")

        # Calling local_learning_porting_plan fails closed with CAPABILITY_DISABLED.
        with self.assertRaisesRegex(RuntimeErrorBase, "CAPABILITY_DISABLED"):
            respond(
                self.store,
                {
                    "method": "tools/call",
                    "params": {
                        "name": "local_learning_porting_plan",
                        "arguments": {
                            "cwd": str(self.mono),
                            "session": sid,
                            "black_box_behaviors": [{"trigger": "t", "expected_behavior": "b"}],
                            "local_precedents": [{"capability": "c", "path": str(self.coord_file)}],
                            "stack_plan": [{"concern": "c", "kind": "feature", "branch": "b", "gate": "G"}],
                        },
                    },
                },
            )

    def test_1_porting_capability_enabled_routes_cleanly_and_ignores_meta_or_comparison_prompts(self):
        enable_capability(self.store, "hostapp/android", "cross-platform-porting", approve=True)

        # MCP tools/list now dynamically exposes local_learning_porting_plan (still NOT audit_diff).
        tool_names = {t["name"] for t in respond(self.store, {"method": "tools/list"})["tools"]}
        self.assertIn("local_learning_porting_plan", tool_names)
        self.assertNotIn("local_learning_audit_diff", tool_names)

        # Meta-discussion about NooMesh / plugin design must NOT trigger NEEDS_PLAN!
        for idx, non_porting_prompt in enumerate([
            "NOOMESH 我记得有个写android代码去看iOS repo有个黑盒隔离的能力，怎么抽出来做插件？",
            "Android 和 iOS 的目录结构有什么区别？",
        ], start=1):
            out = hook(
                self.store,
                "copilot",
                "userPromptSubmitted",
                {"sessionId": f"meta-{idx}", "cwd": str(self.mono), "prompt": non_porting_prompt, "timestamp": idx},
            )
            self.assertNotIn("llr.porting_gate.v1", json.dumps(out))

        # Actionable cross-platform porting prompt DOES resolve target android workspace + inject porting gate!
        sid = "real-porting-session"
        out1 = hook(
            self.store,
            "copilot",
            "userPromptSubmitted",
            {
                "sessionId": sid,
                "cwd": str(self.mono),
                "prompt": "看iOS计费PR 实现逻辑 Pull Request 9981，和现在Android不同，代码架构要保持安卓风格",
                "timestamp": 10,
            },
        )
        self.assertIn("additionalContext", out1)
        gate_doc = json.loads(out1["additionalContext"])
        self.assertEqual(gate_doc["schema"], "llr.porting_gate.v1")
        self.assertEqual(gate_doc["capability"], "cross-platform-porting")
        self.assertEqual(gate_doc["porting_state"], "NEEDS_PLAN")
        self.assertEqual(gate_doc["reference_platforms"], ["ios"])
        self.assertTrue(any("SubmissionCoordinator.kt" in p["path"] for p in gate_doc["precedent_catalog"]))

        # Follow-ups stay bound to hostapp/android instead of dropping to unknown_workspace.
        for ts, follow_up in enumerate(["看iOS PR 9981", "1，2都改"], start=11):
            hook(
                self.store,
                "copilot",
                "userPromptSubmitted",
                {"sessionId": sid, "cwd": str(self.mono), "prompt": follow_up, "timestamp": ts},
            )
            receipt = self.store.db.execute(
                "SELECT workspace, body FROM client_receipts WHERE session=? AND event='userPromptSubmitted' "
                "ORDER BY rowid DESC LIMIT 1",
                (sid,),
            ).fetchone()
            self.assertEqual(receipt["workspace"], "hostapp/android")
            self.assertNotIn("gated", json.loads(receipt["body"]))

    def test_2_repo_bounded_foreign_read_and_unplanned_edit_gate(self):
        enable_capability(self.store, "hostapp/android", "cross-platform-porting", approve=True)
        sid = "port-guard-session"
        hook(
            self.store,
            "copilot",
            "userPromptSubmitted",
            {
                "sessionId": sid,
                "cwd": str(self.mono),
                "prompt": "对齐 iOS PR 9981 业务逻辑，保持 Android 架构",
                "timestamp": 1,
            },
        )

        # (a) Reading a .swift file in an UNRELATED repository (e.g. a macOS menu bar tool) MUST NOT false-fire!
        unrelated_swift = self.root / "other-tool" / "MenuBar.swift"
        unrelated_swift.parent.mkdir(parents=True, exist_ok=True)
        unrelated_swift.write_text("struct MenuBar {}\n", encoding="utf-8")
        unrelated_read = hook(
            self.store,
            "copilot",
            "postToolUse",
            {
                "sessionId": sid,
                "cwd": str(self.mono),
                "timestamp": 2,
                "toolName": "view",
                "toolArgs": {"path": str(unrelated_swift)},
                "toolResult": {"resultType": "success", "textResultForLlm": "struct MenuBar"},
            },
        )
        self.assertNotIn("DIRECT_FOREIGN_SOURCE_READ", json.dumps(unrelated_read))

        # (b) Reading an IN-MONOREPO iOS .swift file DOES trigger DIRECT_FOREIGN_SOURCE_READ.
        swift_read = hook(
            self.store,
            "copilot",
            "postToolUse",
            {
                "sessionId": sid,
                "cwd": str(self.mono),
                "timestamp": 3,
                "toolName": "view",
                "toolArgs": {"path": str(self.ios_ref_file)},
                "toolResult": {"resultType": "success", "textResultForLlm": "struct BillingState"},
            },
        )
        self.assertIn("DIRECT_FOREIGN_SOURCE_READ", swift_read["additionalContext"])

        # (c) Editing target production code before registering porting plan triggers UNPLANNED_PORTING_EDIT.
        unplanned_edit = hook(
            self.store,
            "copilot",
            "postToolUse",
            {
                "sessionId": sid,
                "cwd": str(self.mono),
                "timestamp": 4,
                "toolName": "edit",
                "toolArgs": {"path": str(self.state_file)},
                "toolResult": {"resultType": "success", "textResultForLlm": "updated"},
            },
        )
        self.assertIn("UNPLANNED_PORTING_EDIT", unplanned_edit["additionalContext"])

        # (d) Submitting plan before viewing precedents fails with UNREAD_PRECEDENT_FILES.
        plan_args = {
            "cwd": str(self.mono),
            "session": sid,
            "black_box_behaviors": [
                {"trigger": "Quota exhausted with choice eligible", "expected_behavior": "0 HTTP calls, show banner"}
            ],
            "local_precedents": [
                {"capability": "Outbound send hold", "path": str(self.coord_file)},
                {"capability": "Composite eligibility", "path": str(self.elig_file)},
            ],
            "stack_plan": [
                {
                    "concern": "Transport interim alert wire metadata",
                    "kind": "prerequisite",
                    "branch": "user/test/01-transport-alerts",
                    "gate": "StreamedAlertsChangeGate",
                },
                {
                    "concern": "Choice card and send hold",
                    "kind": "feature",
                    "branch": "user/test/02-choice-ux",
                    "gate": "EnableChoiceUX",
                },
            ],
        }
        with self.assertRaisesRegex(RuntimeErrorBase, "UNREAD_PRECEDENT_FILES"):
            respond(
                self.store,
                {"method": "tools/call", "params": {"name": "local_learning_porting_plan", "arguments": plan_args}},
            )

        # (e) View precedents -> reject mixed single-branch -> approve split stack -> clean edit passes.
        for idx, pfile in enumerate((self.coord_file, self.elig_file), start=5):
            hook(
                self.store,
                "copilot",
                "postToolUse",
                {
                    "sessionId": sid,
                    "cwd": str(self.mono),
                    "timestamp": idx,
                    "toolName": "view",
                    "toolArgs": {"path": str(pfile)},
                    "toolResult": {"resultType": "success", "textResultForLlm": "content"},
                },
            )

        bad_same_branch = dict(
            plan_args,
            stack_plan=[
                dict(plan_args["stack_plan"][0], branch="user/test/monolith"),
                dict(plan_args["stack_plan"][1], branch="user/test/monolith"),
            ],
        )
        with self.assertRaisesRegex(RuntimeErrorBase, "STACK_SPLIT_REQUIRED"):
            respond(
                self.store,
                {
                    "method": "tools/call",
                    "params": {"name": "local_learning_porting_plan", "arguments": bad_same_branch},
                },
            )

        approved = respond(
            self.store,
            {"method": "tools/call", "params": {"name": "local_learning_porting_plan", "arguments": plan_args}},
        )
        self.assertEqual(json.loads(approved["content"][0]["text"])["status"], "PORTING_PLAN_APPROVED")

        clean_edit = hook(
            self.store,
            "copilot",
            "postToolUse",
            {
                "sessionId": sid,
                "cwd": str(self.mono),
                "timestamp": 10,
                "toolName": "edit",
                "toolArgs": {"path": str(self.state_file)},
                "toolResult": {"resultType": "success", "textResultForLlm": "updated"},
            },
        )
        self.assertNotIn("UNPLANNED_PORTING_EDIT", json.dumps(clean_edit))

    def test_3_config_driven_structural_gates_and_subagent_audit(self):
        enable_capability(
            self.store,
            "sdk/android",
            "structural-diff-gates",
            config=SAMPLE_STRUCTURAL_CONFIG,
            approve=True,
        )
        tool_names = {t["name"] for t in respond(self.store, {"method": "tools/list"})["tools"]}
        self.assertIn("local_learning_audit_diff", tool_names)

        # (a) single_gate_owner
        diff_gate = (
            "diff --git a/sdk/android/services/transport/src/main/java/TransportService.kt "
            "b/sdk/android/services/transport/src/main/java/TransportService.kt\n"
            "+++ b/sdk/android/services/transport/src/main/java/TransportService.kt\n"
            "@@ -10,0 +11,1 @@\n"
            "+val allow = gateProvider.isEnabled(RollbackGates.STREAMED_ALERTS)\n"
            "diff --git a/sdk/android/core/src/main/java/ChatRepositoryImpl.kt "
            "b/sdk/android/core/src/main/java/ChatRepositoryImpl.kt\n"
            "+++ b/sdk/android/core/src/main/java/ChatRepositoryImpl.kt\n"
            "@@ -20,0 +21,1 @@\n"
            "+val enabled = gateProvider.isEnabled(RollbackGates.STREAMED_ALERTS)\n"
        )
        res_gate = audit_diff(self.store, self.sdk_root, diff_text=diff_gate)
        self.assertEqual(res_gate["verdict"], "FAIL")
        self.assertIn("single_gate_owner", [v["rule"] for v in res_gate["violations"]])

        # (b) composite_eligibility_bypass
        diff_elig = (
            "diff --git a/sdk/android/core/src/main/java/com/example/core/SubmitQueryUseCase.kt "
            "b/sdk/android/core/src/main/java/com/example/core/SubmitQueryUseCase.kt\n"
            "+++ b/sdk/android/core/src/main/java/com/example/core/SubmitQueryUseCase.kt\n"
            "@@ -40,0 +41,2 @@\n"
            "+if (featureFlags.enableBillingChoice) {\n"
            "+    return submit()\n"
        )
        res_elig = audit_diff(self.store, self.sdk_root, diff_text=diff_elig)
        self.assertEqual(res_elig["verdict"], "FAIL")
        bypass = [v for v in res_elig["violations"] if v["rule"] == "composite_eligibility_bypass"]
        self.assertEqual(len(bypass), 1)
        self.assertEqual(bypass[0]["replacement"], "configProvider.isBillingChoiceActive")

        # (c) state_reset_completeness + layer_purity_and_choke_point + pr_scope_and_stack_split
        self.state_file.write_text(
            "package com.example.core\n"
            "class UsageLimitState {\n"
            "    private val mutableLimited = MutableStateFlow<Map<String, String>>(emptyMap())\n"
            "    private val mutableCatalog = MutableStateFlow<List<String>>(emptyList())\n"
            "    internal fun resetForContextChange() {\n"
            "        mutableLimited.value = emptyMap()\n"
            "    }\n"
            "}\n",
            encoding="utf-8",
        )
        diff_combined = (
            "diff --git a/sdk/android/core/src/main/java/com/example/core/UsageLimitState.kt "
            "b/sdk/android/core/src/main/java/com/example/core/UsageLimitState.kt\n"
            "+++ b/sdk/android/core/src/main/java/com/example/core/UsageLimitState.kt\n"
            "@@ -3,0 +4,2 @@\n"
            "+    private val mutableCatalog = MutableStateFlow<List<String>>(emptyList())\n"
            "+    private val alias = \"VendorA_Model\"\n"
            "diff --git a/sdk/android/services/transport/src/main/java/handlers/PayloadHandler.kt "
            "b/sdk/android/services/transport/src/main/java/handlers/PayloadHandler.kt\n"
            "+++ b/sdk/android/services/transport/src/main/java/handlers/PayloadHandler.kt\n"
            "@@ -10,0 +11,1 @@\n"
            "+    private val seenKeys = ConcurrentHashMap<String, Boolean>()\n"
            "diff --git a/sdk/android/ui/src/main/java/Banners.kt b/sdk/android/ui/src/main/java/Banners.kt\n"
            "+++ b/sdk/android/ui/src/main/java/Banners.kt\n"
            "@@ -1,0 +2,1 @@\n"
            "+fun ChoiceBanner() {}\n"
        )
        res = audit_diff(self.store, self.mono, diff_text=diff_combined, base_ref="origin/main", platform="android")
        self.assertEqual(res["verdict"], "FAIL")
        by_rule = {v["rule"] for v in res["violations"]}
        self.assertIn("state_reset_completeness", by_rule)
        self.assertIn("layer_purity_and_choke_point", by_rule)
        self.assertIn("pr_scope_and_stack_split", by_rule)

        # (d) Sliding-window memo re-injection + dirty-worktree structural_audit on subagentStart
        sid = "sliding-session"
        hook(
            self.store,
            "copilot",
            "userPromptSubmitted",
            {"sessionId": sid, "cwd": str(self.sdk_root), "prompt": "Check coordinator", "timestamp": 1},
        )
        first = hook(
            self.store,
            "copilot",
            "postToolUse",
            {
                "sessionId": sid,
                "cwd": str(self.sdk_root),
                "timestamp": 2,
                "toolName": "view",
                "toolArgs": {"path": str(self.coord_file)},
                "toolResult": {"resultType": "success", "textResultForLlm": "class SubmissionCoordinator"},
            },
        )
        self.assertIn("sdk-porting-and-choke-point", first["additionalContext"])

        with self.store.transaction():
            self.store.db.execute(
                "UPDATE session_epoch_state SET tool_seq=? WHERE session=?",
                (REINJECT_TOOL_SEQ_GAP + 5, sid),
            )
        reinjected = hook(
            self.store,
            "copilot",
            "postToolUse",
            {
                "sessionId": sid,
                "cwd": str(self.sdk_root),
                "timestamp": 99,
                "toolName": "edit",
                "toolArgs": {"path": str(self.coord_file)},
                "toolResult": {"resultType": "success", "textResultForLlm": "edited"},
            },
        )
        self.assertIn("sdk-porting-and-choke-point", reinjected["additionalContext"])

        sub_out = hook(
            self.store,
            "copilot",
            "subagentStart",
            {
                "sessionId": sid,
                "cwd": str(self.sdk_root),
                "timestamp": 100,
                "agentName": "rubber-duck",
                "agentDescription": "Review PR",
            },
        )
        sub_json = json.loads(sub_out["additionalContext"])
        self.assertIn("structural_audit", sub_json)
        self.assertEqual(sub_json["structural_audit"]["verdict"], "FAIL")

    def test_4_discovery_channel_1_bundle_recommends_without_auto_enabling(self):
        enable_capability(self.store, "sdk/android", "cross-platform-porting", approve=True)
        bundle_path = self.root / "team-sdk.noomesh"
        exp = export_bundle(self.store, workspace="sdk/android", output=bundle_path, approve=True)
        self.assertEqual(exp["manifest"]["recommended_capabilities"], ["cross-platform-porting"])

        inspected = inspect_bundle(bundle_path)
        self.assertEqual([c["id"] for c in inspected["recommended_capabilities"]], ["cross-platform-porting"])

        # Importing on a brand new Mac B must NOT auto-enable the capability, and must record a PENDING hint.
        store_b = Store(self.root / "state_b")
        try:
            store_b.register("sdk/android", self.sdk_root, "android")
            authorize(store_b, ["sdk/android"], True)
            imp = import_bundle(store_b, bundle_path, target_workspace="sdk/android", approve=True)
            self.assertFalse(is_capability_enabled(store_b, "sdk/android", "cross-platform-porting"))
            self.assertEqual(len(imp["recommended_capabilities"]), 1)
            self.assertFalse(imp["recommended_capabilities"][0]["already_enabled"])
            self.assertEqual(imp["recommended_capabilities"][0]["hint_status"], "PENDING")
            hints_b = pending_capability_hints(store_b, "sdk/android")
            self.assertEqual(len(hints_b), 1)
            self.assertEqual(hints_b[0]["source"], "bundle")
        finally:
            store_b.close()

    def test_5_discovery_channel_2_setup_prompts_only_for_multiplatform_repos(self):
        scan_dir = self.root / "projects"
        single_py = scan_dir / "backend-py"
        multi_app = scan_dir / "mobile-multi"
        (single_py / ".git").mkdir(parents=True)
        (multi_app / ".git").mkdir(parents=True)
        (multi_app / "android").mkdir()
        (multi_app / "ios").mkdir()

        store_clean = Store(self.root / "state_clean")
        try:
            disc = discover_workspace_candidates(store_clean, cwd=single_py, search_roots=[scan_dir])
            by_root = {c["root"]: c for c in disc["candidates"]}
            self.assertEqual(by_root[str(single_py.resolve())]["suggested_capabilities"], [])
            self.assertEqual(
                [s["capability"] for s in by_root[str(multi_app.resolve())]["suggested_capabilities"]],
                ["cross-platform-porting"],
            )

            # Single-platform selection asks ZERO capability prompts.
            prompts_seen_single = []
            answers_single = iter(["1", "", "", "y"])
            def fake_input_single(prompt):
                prompts_seen_single.append(prompt)
                return next(answers_single)
            sel_single = prompt_workspace_selections(disc, input_fn=fake_input_single, out=io.StringIO())
            self.assertEqual(sel_single["capabilities_by_workspace"], {})
            self.assertFalse(any("cross-platform-porting" in p for p in prompts_seen_single))

            # Multi-platform selection asks ONCE and respects user confirmation.
            prompts_seen_multi = []
            multi_idx = next(
                idx for idx, c in enumerate(disc["candidates"], start=1)
                if c["root"] == str(multi_app.resolve())
            )
            answers_multi = iter([str(multi_idx), "", "", "y", "y"])
            def fake_input_multi(prompt):
                prompts_seen_multi.append(prompt)
                return next(answers_multi)
            sel_multi = prompt_workspace_selections(disc, input_fn=fake_input_multi, out=io.StringIO())
            self.assertTrue(any("cross-platform-porting" in p for p in prompts_seen_multi))
            ws_id = sel_multi["workspaces"][0]["workspace"]
            self.assertEqual(sel_multi["capabilities_by_workspace"].get(ws_id), ["cross-platform-porting"])
        finally:
            store_clean.close()

    def test_6_discovery_channel_3_post_turn_behavioral_hint_and_permanent_dismiss(self):
        # Capability is disabled; reading in-repo .swift + editing target .kt emits ZERO mid-turn alerts,
        # records a single post-turn PENDING hint, surfaces in menubar_snapshot, and never reappears once dismissed.
        sid = "organic-port-session"
        hook(
            self.store,
            "copilot",
            "userPromptSubmitted",
            {"sessionId": sid, "cwd": str(self.sdk_root), "prompt": "Update billing flow", "timestamp": 1},
        )
        r1 = hook(
            self.store,
            "copilot",
            "postToolUse",
            {
                "sessionId": sid,
                "cwd": str(self.sdk_root),
                "timestamp": 2,
                "toolName": "view",
                "toolArgs": {"path": str(self.ios_ref_file)},
                "toolResult": {"resultType": "success", "textResultForLlm": "struct BillingState"},
            },
        )
        r2 = hook(
            self.store,
            "copilot",
            "postToolUse",
            {
                "sessionId": sid,
                "cwd": str(self.sdk_root),
                "timestamp": 3,
                "toolName": "edit",
                "toolArgs": {"path": str(self.state_file)},
                "toolResult": {"resultType": "success", "textResultForLlm": "edited"},
            },
        )
        self.assertNotIn("porting_violation", json.dumps(r1))
        self.assertNotIn("porting_violation", json.dumps(r2))
        self.assertEqual(pending_capability_hints(self.store, "sdk/android"), [])

        # At agentStop, the one-time passive behavioral hint is recorded cleanly.
        hook(
            self.store,
            "copilot",
            "agentStop",
            {"sessionId": sid, "cwd": str(self.sdk_root), "timestamp": 4},
        )
        hints = pending_capability_hints(self.store, "sdk/android")
        self.assertEqual(len(hints), 1)
        self.assertEqual(hints[0]["capability"], "cross-platform-porting")
        self.assertEqual(hints[0]["source"], "behavior")

        snap = menubar_snapshot(self.store)
        self.assertEqual(len(snap["capability_hints"]), 1)

        # Dismiss permanently -> never comes back in future sessions.
        dismiss_capability_hint(self.store, "sdk/android", "cross-platform-porting", approve=True)
        self.assertEqual(pending_capability_hints(self.store, "sdk/android"), [])

        sid2 = "organic-port-session-2"
        hook(
            self.store,
            "copilot",
            "userPromptSubmitted",
            {"sessionId": sid2, "cwd": str(self.sdk_root), "prompt": "Another edit", "timestamp": 10},
        )
        hook(
            self.store,
            "copilot",
            "postToolUse",
            {
                "sessionId": sid2,
                "cwd": str(self.sdk_root),
                "timestamp": 11,
                "toolName": "view",
                "toolArgs": {"path": str(self.ios_ref_file)},
                "toolResult": {"resultType": "success", "textResultForLlm": "struct BillingState"},
            },
        )
        hook(
            self.store,
            "copilot",
            "postToolUse",
            {
                "sessionId": sid2,
                "cwd": str(self.sdk_root),
                "timestamp": 12,
                "toolName": "edit",
                "toolArgs": {"path": str(self.state_file)},
                "toolResult": {"resultType": "success", "textResultForLlm": "edited"},
            },
        )
        hook(
            self.store,
            "copilot",
            "agentStop",
            {"sessionId": sid2, "cwd": str(self.sdk_root), "timestamp": 13},
        )
        self.assertEqual(pending_capability_hints(self.store, "sdk/android"), [])

    def test_7_federated_disable_override_and_forget_workspace_cleanup(self):
        enable_capability(self.store, "sdk/android", "cross-platform-porting", approve=True)
        # Federated sibling inherits enabled state...
        self.assertTrue(is_capability_enabled(self.store, "hostapp/android", "cross-platform-porting"))
        # ...until explicitly disabled on that sibling!
        disable_capability(self.store, "hostapp/android", "cross-platform-porting", approve=True)
        self.assertFalse(is_capability_enabled(self.store, "hostapp/android", "cross-platform-porting"))
        self.assertTrue(is_capability_enabled(self.store, "sdk/android", "cross-platform-porting"))

        forget_workspace(self.store, "sdk/android", approve=True)
        self.assertFalse(is_capability_enabled(self.store, "sdk/android", "cross-platform-porting"))
        caps_file = self.store.home / "capabilities.json"
        if caps_file.is_file():
            raw_caps = json.loads(caps_file.read_text(encoding="utf-8"))
            self.assertNotIn("sdk/android", raw_caps.get("workspaces", {}))

    def test_8_windows_drive_path_boundaries_are_isolated_and_case_insensitive(self):
        from local_learning_runtime.porting import _path_in_boundaries

        boundaries = ["C:/Users/Dev/Monorepo"]
        self.assertTrue(_path_in_boundaries("c:/users/dev/monorepo/sdk/ios/Billing.swift", boundaries))
        self.assertFalse(_path_in_boundaries("C:/Users/Dev/other-tool/MenuBar.swift", boundaries))

    def test_9_porting_intent_regressions_english_web_alias_and_dual_platform_registered(self):
        custom_cfg = {
            "reference_platforms": ["ios", "web"],
            "foreign_path_patterns": ["webapp/"],
            "gate_label": "TeamChangeGate",
            "require_explicit_porting_intent": True,
        }
        enable_capability(
            self.store, "hostapp/android", "cross-platform-porting", config=custom_cfg, approve=True
        )
        # (a) Natural English with object between "Port" and "from iOS to Android"
        out_en = hook(
            self.store,
            "copilot",
            "userPromptSubmitted",
            {
                "sessionId": "reg-en",
                "cwd": str(self.mono),
                "prompt": "Port the billing banner behavior from iOS to Android",
                "timestamp": 1,
            },
        )
        doc_en = json.loads(out_en["additionalContext"])
        self.assertEqual(doc_en["schema"], "llr.porting_gate.v1")
        self.assertEqual(doc_en["reference_platforms"], ["ios"])

        # (b) Single-platform reference without PR number ("参考 iOS 的计费弹窗逻辑")
        out_ref = hook(
            self.store,
            "copilot",
            "userPromptSubmitted",
            {
                "sessionId": "reg-ref-only",
                "cwd": str(self.mono),
                "prompt": "参考 iOS 的计费弹窗逻辑",
                "timestamp": 2,
            },
        )
        doc_ref = json.loads(out_ref["additionalContext"])
        self.assertEqual(doc_ref["schema"], "llr.porting_gate.v1")
        self.assertEqual(doc_ref["reference_platforms"], ["ios"])

        # (c) Configured custom web token on a requires_platform=1 alias cold start
        out_web = hook(
            self.store,
            "copilot",
            "userPromptSubmitted",
            {
                "sessionId": "reg-web-alias",
                "cwd": str(self.mono),
                "prompt": "参考 webapp 的计费弹窗逻辑",
                "timestamp": 3,
            },
        )
        doc_web = json.loads(out_web["additionalContext"])
        self.assertEqual(doc_web["schema"], "llr.porting_gate.v1")
        self.assertEqual(doc_web["reference_platforms"], ["web"])
        self.assertIn("TeamChangeGate", json.dumps(doc_web))

        # (d) Casual mention of iOS without porting/reference cue must NOT trigger
        out_casual = hook(
            self.store,
            "copilot",
            "userPromptSubmitted",
            {
                "sessionId": "reg-casual",
                "cwd": str(self.mono),
                "prompt": "之前 iOS 同学提过这个需求，我们先看下 Android 单测为什么挂了",
                "timestamp": 4,
            },
        )
        self.assertNotIn("llr.porting_gate.v1", json.dumps(out_casual))

        # (e) Dual-platform registered developer running inside Android checkout on Turn 1
        ios_dir = self.root / "ios-app"
        ios_dir.mkdir()
        self.store.register("iosapp/ios", ios_dir, "ios")
        authorize(self.store, ["iosapp/ios"], True)
        out_dual = hook(
            self.store,
            "copilot",
            "userPromptSubmitted",
            {
                "sessionId": "reg-dual-cwd",
                "cwd": str(self.app_root),
                "prompt": "参考 iOS PR 9981 的弹窗逻辑",
                "timestamp": 5,
            },
        )
        doc_dual = json.loads(out_dual["additionalContext"])
        self.assertEqual(doc_dual["schema"], "llr.porting_gate.v1")
        self.assertEqual(doc_dual["workspace"], "hostapp/android")
        self.assertEqual(doc_dual["reference_platforms"], ["ios"])


if __name__ == "__main__":
    unittest.main()
