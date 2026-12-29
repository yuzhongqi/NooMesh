import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.clients import REINJECT_TOOL_SEQ_GAP, hook
from local_learning_runtime.core import RuntimeErrorBase, Store, file_digest
from local_learning_runtime.discovery import register_alias
from local_learning_runtime.learning import authorize
from local_learning_runtime.mcp import respond
from local_learning_runtime.memos import propose_memo
from local_learning_runtime.rulepacks import set_rulepack
from local_learning_runtime.structural_gates import audit_diff


def _demo_android_rulepack(workspace: str = "demo-sdk/android") -> dict:
    return {
        "schema": "llr.rulepack.v1",
        "id": "demo-android-gates",
        "workspace": workspace,
        "title": "Demo Android Architecture & Porting Gates",
        "extra_stopwords": ["demoapp"],
        "porting": {
            "target_source_extensions": [".kt", ".java", ".xml", ".gradle.kts"],
            "foreign_path_prefixes": {
                "ios": ["demo-sdk/ios/", "demo-app/ios/"],
                "web": ["web-client/"],
            },
            "foreign_leak_regexes": [r"demo-sdk/ios/", r"DemoChatViewModel\+", r"\bweb-client/"],
            "prerequisite_gate_term": "AcmeGate",
        },
        "diff_limits": {
            "max_prod_files": 35,
            "max_total_files": 65,
            "stacked_base_prefix": "user/",
        },
        "layers": [
            {"name": "transport_parser", "path_any_contains": ["services/transport/"]},
            {"name": "core_domain", "path_any_contains": ["demo-sdk/android/core/src/main/", "android/core/src/main/", "core/src/main/"]},
            {"name": "ui_or_host", "path_any_contains": ["ui/src/main/", "features/", "demo-app/"]},
        ],
        "rules": [
            {
                "id": "single_gate_owner",
                "rule_name": "single_gate_owner",
                "kind": "single_symbol_owner",
                "severity": "ERROR",
                "symbol_regex": r"\bAcmeGates\.([A-Z0-9_]+)\b",
                "symbol_prefix": "AcmeGates.",
                "ignore_file_suffixes": ["AcmeGateProvider.kt"],
                "forbidden_layers": ["transport_parser"],
                "max_modules": 1,
            },
            {
                "id": "composite_eligibility_bypass",
                "rule_name": "composite_eligibility_bypass",
                "kind": "wrapper_bypass",
                "severity": "ERROR",
                "wrapper_search_roots": ["android/core/src/main", "core/src/main", "src/main", "."],
                "wrapper_file_globs": ["*Eligibility*.kt", "*ConfigProvider*.kt"],
                "wrapper_decl_regex": r"\bval\s+AppConfigProvider\.is([A-Za-z0-9_]+)Active\s*:\s*Boolean\b",
                "raw_read_regex": r"\bfeatureFlags\.(?:enable([A-Za-z0-9_]+)|is([A-Za-z0-9_]+)Enabled)\b",
                "target_file_suffixes": ["UseCase.kt", "ViewModel.kt", "RepositoryImpl.kt", "Coordinator.kt", "Mode.kt"],
                "skip_name_substrings": ["Eligibility", "ConfigProvider", "FeatureFlags"],
                "replacement_template": "appConfigProvider.is{stem}Active",
            },
            {
                "id": "state_reset_completeness",
                "rule_name": "state_reset_completeness",
                "kind": "reset_method_completeness",
                "severity": "ERROR",
                "file_extensions": [".kt"],
                "reset_method_regex": r"\bfun\s+(resetSessionState|softReset)\s*\(",
                "survivor_annotation": "@IntentionalResetSurvivor",
                "default_survivors": ["refreshingItems"],
            },
            {
                "id": "core_vendor_literal",
                "rule_name": "layer_purity_and_choke_point",
                "subrule": "core_vendor_literal",
                "kind": "forbidden_pattern_in_layer",
                "severity": "ERROR",
                "file_extensions": [".kt"],
                "layer": "core_domain",
                "forbidden_regex": r'"((?:VendorA|VendorB)_[A-Za-z0-9_]+)"',
            },
            {
                "id": "stateless_pipeline_contributor",
                "rule_name": "layer_purity_and_choke_point",
                "subrule": "stateless_pipeline_contributor",
                "kind": "stateless_path_rule",
                "severity": "ERROR",
                "file_extensions": [".kt"],
                "path_all_contains": ["pipeline-service/", "/contributors/"],
                "forbidden_regex": r"\b(?:ConcurrentHashMap|mutableMapOf|mutableSetOf|mutableListOf|MutableStateFlow|LinkedHashMap|LinkedHashSet|HashMap|HashSet)\b|^\s*private\s+var\s+",
            },
            {
                "id": "scattered_caller_guard",
                "rule_name": "layer_purity_and_choke_point",
                "subrule": "scattered_caller_guard",
                "kind": "max_call_spread",
                "severity": "ERROR",
                "file_extensions": [".kt"],
                "target_file_suffixes": ["UseCase.kt", "ComposerMode.kt", "ViewModel.kt"],
                "call_regex": r"\b((?:block|hold|shouldBlock|shouldHold|reprompt)[A-Za-z0-9_]*)\s*\(",
                "def_prefix": "fun ",
                "max_files": 2,
            },
            {
                "id": "pr_scope_and_stack_split",
                "rule_name": "pr_scope_and_stack_split",
                "kind": "max_layers_touched",
                "severity": "WARN",
                "max_layers": 2,
                "skip_on_stacked_base": True,
            },
        ],
    }


class PortingAndStructuralGatesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mono = self.root / "monorepo"
        self.mono.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(self.mono), check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(self.mono), check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(self.mono), check=True)

        self.app_root = self.mono / "demo-app" / "android" / "app"
        self.sdk_root = self.mono / "demo-sdk"
        self.app_root.mkdir(parents=True)
        self.sdk_root.mkdir(parents=True)

        # Seed realistic Android precedent files.
        self.coord_file = (
            self.sdk_root / "android/core/src/main/java/com/example/core/"
            "features/chat/data/repositories/SubmissionCoordinator.kt"
        )
        self.coord_file.parent.mkdir(parents=True, exist_ok=True)
        self.coord_file.write_text(
            "package com.example.core.features.chat.data.repositories\n"
            "class SubmissionCoordinator {}\n",
            encoding="utf-8",
        )

        self.elig_file = (
            self.sdk_root / "android/core/src/main/java/com/example/core/"
            "config/BillingChoiceEligibility.kt"
        )
        self.elig_file.parent.mkdir(parents=True, exist_ok=True)
        self.elig_file.write_text(
            "package com.example.core.config\n"
            "val AppConfigProvider.isBillingChoiceActive: Boolean\n"
            "    get() = featureFlags.enableBillingChoice && isBillingEnabled\n",
            encoding="utf-8",
        )

        self.state_file = (
            self.sdk_root / "android/core/src/main/java/com/example/core/"
            "features/quota/domain/QuotaStateStore.kt"
        )
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            "package com.example.core.features.quota.domain\n"
            "class QuotaStateStore {\n"
            "    private val mutableLimitedItems = MutableStateFlow<Map<String, String>>(emptyMap())\n"
            "    internal fun resetSessionState() {\n"
            "        mutableLimitedItems.value = emptyMap()\n"
            "    }\n"
            "}\n",
            encoding="utf-8",
        )

        self.pipeline_doc = (
            self.sdk_root / "android/services/transport/pipeline-service/ARCHITECTURE.md"
        )
        self.pipeline_doc.parent.mkdir(parents=True, exist_ok=True)
        self.pipeline_doc.write_text("# Stateless Pipeline Contributors\n", encoding="utf-8")

        subprocess.run(["git", "add", "."], cwd=str(self.mono), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "Initial baseline"], cwd=str(self.mono), check=True)

        self.store = Store(self.root / "state")
        self.store.register("demo-app/android", self.app_root, "android")
        self.store.register("demo-sdk/android", self.sdk_root, "android")
        authorize(self.store, ["demo-app/android", "demo-sdk/android"], True)
        register_alias(self.store, "demo-app/android", self.mono, True, True)
        set_rulepack(self.store, _demo_android_rulepack("demo-sdk/android"), approve=True)

        propose_memo(
            self.store,
            {
                "schema": "llr.memo.v1",
                "id": "demo-porting-and-choke-point",
                "workspace": "demo-sdk/android",
                "kind": "rule",
                "title": "跨端对齐三步法：先读本土准入先例并拆前置栈",
                "when": "从 iOS 或 Web 对齐实现 Android 功能时",
                "rule": "用只读子代理抽黑盒表，先 view SubmissionCoordinator 与 BillingChoiceEligibility，再拆前置 PR。",
                "trap": "禁止直接读 iOS 代码或在多入口复制 UseCase 拦截。",
                "tags": ["porting", "choke-point", "eligibility"],
                "precedents": [
                    {
                        "role": "Single outbound submission choke point",
                        "path": "android/core/src/main/java/com/example/core/features/chat/data/repositories/SubmissionCoordinator.kt",
                        "sha256": file_digest(self.coord_file),
                        "symbols": ["class SubmissionCoordinator"],
                    },
                    {
                        "role": "Composite billing choice eligibility",
                        "path": "android/core/src/main/java/com/example/core/config/BillingChoiceEligibility.kt",
                        "sha256": file_digest(self.elig_file),
                        "symbols": ["isBillingChoiceActive"],
                    },
                ],
                "verification": {
                    "method": "source_symbol_contract",
                    "summary": "Verified coordinator and eligibility anchors",
                    "anchors": [
                        {
                            "path": "android/core/src/main/java/com/example/core/features/chat/data/repositories/SubmissionCoordinator.kt",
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

    def test_1_cross_platform_prompt_routing_and_sticky_session_never_drops_to_unknown_workspace(self):
        sid = "port-routing-session"
        # Dual-platform prompt from monorepo root resolves target android workspace + injects porting gate!
        out1 = hook(
            self.store,
            "copilot",
            "userPromptSubmitted",
            {
                "sessionId": sid,
                "cwd": str(self.mono),
                "prompt": "看iOS 额度升级的PR 实现逻辑 Pull Request 10042，和现在Android不同，代码架构要保持安卓风格",
                "timestamp": 1,
            },
        )
        self.assertIn("additionalContext", out1)
        gate_doc = json.loads(out1["additionalContext"])
        self.assertEqual(gate_doc["schema"], "llr.porting_gate.v1")
        self.assertEqual(gate_doc["porting_state"], "NEEDS_PLAN")
        self.assertEqual(gate_doc["reference_platforms"], ["ios"])
        self.assertTrue(any("SubmissionCoordinator.kt" in p["path"] for p in gate_doc["precedent_catalog"]))
        self.assertIn("AcmeGate", gate_doc["mandatory_workflow"][2])

        # Follow-up prompt mentioning ONLY iOS or short confirmation stays bound to demo-app/android!
        for ts, follow_up in enumerate(
            ["看iOS 额度升级的PR 实现逻辑 [Pull Request 10042]", "1，2都改"],
            start=2,
        ):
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
            self.assertEqual(receipt["workspace"], "demo-app/android")
            self.assertNotIn("gated", json.loads(receipt["body"]))

    def test_2_foreign_source_read_and_unplanned_edit_are_blocked_until_precedents_viewed_and_plan_approved(self):
        sid = "port-guard-session"
        hook(
            self.store,
            "copilot",
            "userPromptSubmitted",
            {
                "sessionId": sid,
                "cwd": str(self.mono),
                "prompt": "对齐 iOS PR 10042 业务逻辑，保持 Android 架构",
                "timestamp": 1,
            },
        )

        # (a) Main agent directly reading an iOS .swift file triggers DIRECT_FOREIGN_SOURCE_READ warning.
        swift_read = hook(
            self.store,
            "copilot",
            "postToolUse",
            {
                "sessionId": sid,
                "cwd": str(self.mono),
                "timestamp": 2,
                "toolName": "view",
                "toolArgs": {"path": str(self.mono / "demo-sdk/ios/Chat/BillingState.swift")},
                "toolResult": {"resultType": "success", "textResultForLlm": "struct BillingState"},
            },
        )
        self.assertIn("DIRECT_FOREIGN_SOURCE_READ", swift_read["additionalContext"])

        # (b) Editing Android production code before registering porting plan triggers UNPLANNED_PORTING_EDIT.
        unplanned_edit = hook(
            self.store,
            "copilot",
            "postToolUse",
            {
                "sessionId": sid,
                "cwd": str(self.mono),
                "timestamp": 3,
                "toolName": "edit",
                "toolArgs": {"path": str(self.state_file)},
                "toolResult": {"resultType": "success", "textResultForLlm": "updated"},
            },
        )
        self.assertIn("UNPLANNED_PORTING_EDIT", unplanned_edit["additionalContext"])

        # (c) Submitting a plan BEFORE viewing local precedent files is rejected with UNREAD_PRECEDENT_FILES.
        plan_args = {
            "cwd": str(self.mono),
            "session": sid,
            "black_box_behaviors": [
                {"trigger": "Quota exhausted with upgrade eligible", "expected_behavior": "0 HTTP calls, show choice card"}
            ],
            "local_precedents": [
                {"capability": "Outbound send hold", "path": str(self.coord_file)},
                {"capability": "Composite eligibility", "path": str(self.elig_file)},
            ],
            "stack_plan": [
                {
                    "concern": "Transport interim alert metadata",
                    "kind": "prerequisite",
                    "branch": "user/test/01-transport-alerts",
                    "gate": "TransportInterimAlertsGate",
                },
                {
                    "concern": "Upgrade choice card and send hold",
                    "kind": "feature",
                    "branch": "user/test/02-upgrade-choice",
                    "gate": "EnableUpgradeChoice",
                },
            ],
        }
        with self.assertRaisesRegex(RuntimeErrorBase, "UNREAD_PRECEDENT_FILES"):
            respond(
                self.store,
                {"method": "tools/call", "params": {"name": "local_learning_porting_plan", "arguments": plan_args}},
            )

        # (d) Viewing both Android precedent files, also verifying mixed single-branch stack is rejected,
        #     and verifying foreign-leak regex from rulepack blocks foreign class names!
        for idx, pfile in enumerate((self.coord_file, self.elig_file), start=4):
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

        leaking_plan = dict(
            plan_args,
            black_box_behaviors=[
                {"trigger": "Mirror DemoChatViewModel+Billing", "expected_behavior": "show banner"}
            ],
        )
        with self.assertRaisesRegex(RuntimeErrorBase, "leaks foreign source"):
            respond(
                self.store,
                {"method": "tools/call", "params": {"name": "local_learning_porting_plan", "arguments": leaking_plan}},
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
        approved_json = json.loads(approved["content"][0]["text"])
        self.assertEqual(approved_json["status"], "PORTING_PLAN_APPROVED")

        # Subsequent Android production edits no longer emit UNPLANNED_PORTING_EDIT.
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

    def test_3_audit_diff_catches_multi_layer_change_gate_scatter(self):
        diff_case = (
            "diff --git a/demo-sdk/android/services/transport/pipeline-service/src/main/java/TransportService.kt "
            "b/demo-sdk/android/services/transport/pipeline-service/src/main/java/TransportService.kt\n"
            "+++ b/demo-sdk/android/services/transport/pipeline-service/src/main/java/TransportService.kt\n"
            "@@ -10,0 +11,2 @@\n"
            "+val allow = gateProvider.isEnabled(AcmeGates.STREAMED_ALERTS)\n"
            "diff --git a/demo-sdk/android/core/src/main/java/ChatRepositoryImpl.kt "
            "b/demo-sdk/android/core/src/main/java/ChatRepositoryImpl.kt\n"
            "+++ b/demo-sdk/android/core/src/main/java/ChatRepositoryImpl.kt\n"
            "@@ -20,0 +21,2 @@\n"
            "+val enabled = gateProvider.isEnabled(AcmeGates.STREAMED_ALERTS)\n"
        )
        res = audit_diff(self.store, self.sdk_root, diff_text=diff_case)
        self.assertEqual(res["verdict"], "FAIL")
        rules = [v["rule"] for v in res["violations"]]
        self.assertIn("single_gate_owner", rules)

    def test_4_audit_diff_catches_raw_feature_flag_wrapper_bypass(self):
        diff_case = (
            "diff --git a/demo-sdk/android/core/src/main/java/com/example/core/features/"
            "chat/domain/usecases/SubmitQueryUseCase.kt "
            "b/demo-sdk/android/core/src/main/java/com/example/core/features/"
            "chat/domain/usecases/SubmitQueryUseCase.kt\n"
            "+++ b/demo-sdk/android/core/src/main/java/com/example/core/features/"
            "chat/domain/usecases/SubmitQueryUseCase.kt\n"
            "@@ -40,0 +41,2 @@\n"
            "+if (featureFlags.enableBillingChoice) {\n"
            "+    return submitForResult(query)\n"
        )
        res = audit_diff(self.store, self.sdk_root, diff_text=diff_case)
        self.assertEqual(res["verdict"], "FAIL")
        bypass = [v for v in res["violations"] if v["rule"] == "composite_eligibility_bypass"]
        self.assertEqual(len(bypass), 1)
        self.assertEqual(bypass[0]["replacement"], "appConfigProvider.isBillingChoiceActive")

    def test_5_audit_diff_catches_unreset_singleton_fields_layer_impurity_and_cross_layer_bundle(self):
        # Mutate QuotaStateStore.kt on disk adding mutableCatalogLeaves WITHOUT adding it to resetSessionState()!
        self.state_file.write_text(
            "package com.example.core.features.quota.domain\n"
            "class QuotaStateStore {\n"
            "    private val mutableLimitedItems = MutableStateFlow<Map<String, String>>(emptyMap())\n"
            "    private val mutableCatalogLeaves = MutableStateFlow<List<String>>(emptyList())\n"
            "    internal fun resetSessionState() {\n"
            "        mutableLimitedItems.value = emptyMap()\n"
            "    }\n"
            "}\n",
            encoding="utf-8",
        )
        diff_combined = (
            "diff --git a/demo-sdk/android/core/src/main/java/com/example/core/"
            "features/quota/domain/QuotaStateStore.kt "
            "b/demo-sdk/android/core/src/main/java/com/example/core/"
            "features/quota/domain/QuotaStateStore.kt\n"
            "+++ b/demo-sdk/android/core/src/main/java/com/example/core/"
            "features/quota/domain/QuotaStateStore.kt\n"
            "@@ -3,0 +4,2 @@\n"
            "+    private val mutableCatalogLeaves = MutableStateFlow<List<String>>(emptyList())\n"
            "+    private val alias = \"VendorA_Container\"\n"
            "diff --git a/demo-sdk/android/services/transport/pipeline-service/src/main/java/"
            "contributors/payload/PayloadHandler.kt "
            "b/demo-sdk/android/services/transport/pipeline-service/src/main/java/"
            "contributors/payload/PayloadHandler.kt\n"
            "+++ b/demo-sdk/android/services/transport/pipeline-service/src/main/java/"
            "contributors/payload/PayloadHandler.kt\n"
            "@@ -10,0 +11,1 @@\n"
            "+    private val seenKeys = ConcurrentHashMap<String, Boolean>()\n"
            "diff --git a/demo-sdk/android/ui/src/main/java/Banners.kt b/demo-sdk/android/ui/src/main/java/Banners.kt\n"
            "+++ b/demo-sdk/android/ui/src/main/java/Banners.kt\n"
            "@@ -1,0 +2,1 @@\n"
            "+fun ChoiceBanner() {}\n"
        )
        res = audit_diff(self.store, self.mono, diff_text=diff_combined, base_ref="origin/main", platform="android")
        self.assertEqual(res["verdict"], "FAIL")
        by_rule = {v["rule"] for v in res["violations"]}
        self.assertIn("state_reset_completeness", by_rule)
        self.assertIn("layer_purity_and_choke_point", by_rule)
        self.assertIn("pr_scope_and_stack_split", by_rule)

        # Also verify sliding-window re-injection and subagentStart dirty-worktree audit injection!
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
        self.assertIn("demo-porting-and-choke-point", first["additionalContext"])

        # Advance tool_seq past REINJECT_TOOL_SEQ_GAP -> touching anchored file re-injects guardrail!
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
        self.assertIn("demo-porting-and-choke-point", reinjected["additionalContext"])

        # Dirty worktree (self.state_file has unreset mutableCatalogLeaves) surfaces structural_audit on subagentStart!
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

    def test_6_porting_repo_boundary_and_precision_vs_recall(self):
        from local_learning_runtime.porting import infer_porting_intent, is_foreign_reference_source

        # Precision: meta-tooling prompts, casual web mentions, and pure conceptual questions do NOT trigger porting.
        for non_porting in (
            "解释一下 NooMesh rulepack 怎么处理 ios 和 android",
            "review 我们现在的 noomesh repo 里的 ios 和 android 适配",
            "查一下 web 文档里的配置项说明",
            "iOS 和 Android 在权限模型上有什么区别？",
        ):
            info = infer_porting_intent(non_porting, sticky_platform="android", registered_platforms=["android"])
            self.assertFalse(info["is_porting"], f"False positive porting trigger for: {non_porting}")

        # Recall: real Chinese and English porting prompts still trigger accurately.
        for real_porting, expected_ref in (
            ("对齐 iOS PR 10042 业务逻辑，保持 Android 架构", ["ios"]),
            ("Port the quota banner from iOS to Android", ["ios"]),
            ("参考 web 端对齐实现 Android 逻辑", ["web"]),
        ):
            info = infer_porting_intent(real_porting, sticky_platform="android", registered_platforms=["android"])
            self.assertTrue(info["is_porting"], f"Missed real porting prompt: {real_porting}")
            self.assertEqual(info["target_platform"], "android")
            self.assertEqual(info["reference_platforms"], expected_ref)

        # Repo boundary: reading a .swift file in a DIFFERENT repository must NOT trigger DIRECT_FOREIGN_SOURCE_READ!
        other_repo = self.root / "unrelated_tool"
        other_repo.mkdir()
        other_swift = other_repo / "MenuBar.swift"
        other_swift.write_text("struct MenuBar {}\n", encoding="utf-8")

        sid = "cross-repo-boundary-session"
        hook(
            self.store,
            "copilot",
            "userPromptSubmitted",
            {
                "sessionId": sid,
                "cwd": str(self.mono),
                "prompt": "对齐 iOS PR 10042 业务逻辑，保持 Android 架构",
                "timestamp": 1,
            },
        )
        other_read = hook(
            self.store,
            "copilot",
            "postToolUse",
            {
                "sessionId": sid,
                "cwd": str(self.mono),
                "timestamp": 2,
                "toolName": "view",
                "toolArgs": {"path": str(other_swift)},
                "toolResult": {"resultType": "success", "textResultForLlm": "struct MenuBar"},
            },
        )
        self.assertNotIn("DIRECT_FOREIGN_SOURCE_READ", json.dumps(other_read))

        # Meanwhile, an in-repo iOS .swift file STILL triggers DIRECT_FOREIGN_SOURCE_READ.
        in_repo_swift = self.mono / "demo-sdk" / "ios" / "Chat" / "BillingState.swift"
        in_repo_read = hook(
            self.store,
            "copilot",
            "postToolUse",
            {
                "sessionId": sid,
                "cwd": str(self.mono),
                "timestamp": 3,
                "toolName": "view",
                "toolArgs": {"path": str(in_repo_swift)},
                "toolResult": {"resultType": "success", "textResultForLlm": "struct BillingState"},
            },
        )
        self.assertIn("DIRECT_FOREIGN_SOURCE_READ", in_repo_read["additionalContext"])

        # Windows drive-letter repo boundary check (case-insensitive, cross-drive rejected)
        win_roots = [Path("C:/src/monorepo")]
        self.assertTrue(is_foreign_reference_source(
            r"c:\src\monorepo\ios\Chat\Foo.swift", "android", ["ios"], repo_roots=win_roots,
        ))
        self.assertFalse(is_foreign_reference_source(
            r"D:\other\Tool\MenuBar.swift", "android", ["ios"], repo_roots=win_roots,
        ))

    def test_7_forbidden_pattern_in_layer_ignore_file_suffixes(self):
        from local_learning_runtime.rulepacks import set_rulepack

        set_rulepack(
            self.store,
            {
                "schema": "llr.rulepack.v1",
                "id": "demo-factory-exempt",
                "workspace": "demo-sdk/android",
                "layers": [{"name": "transport", "path_any_contains": ["services/transport/"]}],
                "rules": [
                    {
                        "id": "transport_no_gates_except_factory",
                        "kind": "forbidden_pattern_in_layer",
                        "layer": "transport",
                        "file_extensions": [".kt"],
                        "ignore_file_suffixes": ["Factory.kt"],
                        "forbidden_regex": r"\bAcmeGates\b",
                        "severity": "ERROR",
                        "message": "Transport service `{file}` must stay gate-free.",
                    }
                ],
            },
            approve=True,
        )
        # Factory.kt is exempted; Service.kt in the same layer still triggers ERROR!
        factory_only_diff = (
            "diff --git a/demo-sdk/android/services/transport/src/main/java/RealtimeFactory.kt "
            "b/demo-sdk/android/services/transport/src/main/java/RealtimeFactory.kt\n"
            "+++ b/demo-sdk/android/services/transport/src/main/java/RealtimeFactory.kt\n"
            "@@ -1,0 +2,1 @@\n"
            "+val enabled = { provider.isEnabled(AcmeGates.LIVE_PROGRESS) }\n"
        )
        res_factory = audit_diff(self.store, self.sdk_root, diff_text=factory_only_diff)
        self.assertFalse(
            any(v["rule"] == "transport_no_gates_except_factory" for v in res_factory["violations"]),
            f"Factory.kt should be exempted, got: {res_factory['violations']}",
        )

        service_diff = (
            "diff --git a/demo-sdk/android/services/transport/src/main/java/RealtimeService.kt "
            "b/demo-sdk/android/services/transport/src/main/java/RealtimeService.kt\n"
            "+++ b/demo-sdk/android/services/transport/src/main/java/RealtimeService.kt\n"
            "@@ -1,0 +2,1 @@\n"
            "+val enabled = provider.isEnabled(AcmeGates.LIVE_PROGRESS)\n"
        )
        res_service = audit_diff(self.store, self.sdk_root, diff_text=service_diff)
        self.assertEqual(res_service["verdict"], "FAIL")
        self.assertTrue(any(v["rule"] == "transport_no_gates_except_factory" for v in res_service["violations"]))


if __name__ == "__main__":
    unittest.main()
