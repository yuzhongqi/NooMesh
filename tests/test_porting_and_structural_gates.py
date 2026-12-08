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
from local_learning_runtime.structural_gates import audit_diff


class PortingAndStructuralGatesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mono = self.root / "omr"
        self.mono.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(self.mono), check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(self.mono), check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(self.mono), check=True)

        self.app_root = self.mono / "officemobile" / "android" / "JavaKotlin"
        self.ocm_root = self.mono / "ocm"
        self.app_root.mkdir(parents=True)
        self.ocm_root.mkdir(parents=True)

        # Seed realistic Android precedent files.
        self.coord_file = (
            self.ocm_root / "android/core/src/main/java/com/microsoft/copilot/core/"
            "features/m365chat/data/repositories/ChatSubmissionCoordinator.kt"
        )
        self.coord_file.parent.mkdir(parents=True, exist_ok=True)
        self.coord_file.write_text(
            "package com.microsoft.copilot.core.features.m365chat.data.repositories\n"
            "class ChatSubmissionCoordinator {}\n",
            encoding="utf-8",
        )

        self.elig_file = (
            self.ocm_root / "android/core/src/main/java/com/microsoft/copilot/core/"
            "hostservices/UsageBasedBillingEligibility.kt"
        )
        self.elig_file.parent.mkdir(parents=True, exist_ok=True)
        self.elig_file.write_text(
            "package com.microsoft.copilot.core.hostservices\n"
            "val CopilotHostConfigProvider.isModelUsageBillingChoiceActive: Boolean\n"
            "    get() = featureGator.enableModelUsageBillingChoice && isUsageBasedBillingEnabled\n",
            encoding="utf-8",
        )

        self.state_file = (
            self.ocm_root / "android/core/src/main/java/com/microsoft/copilot/core/"
            "features/usagelimit/domain/ModelUsageLimitState.kt"
        )
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            "package com.microsoft.copilot.core.features.usagelimit.domain\n"
            "class ModelUsageLimitState {\n"
            "    private val mutableLimitedModels = MutableStateFlow<Map<String, String>>(emptyMap())\n"
            "    internal fun resetForContextChange() {\n"
            "        mutableLimitedModels.value = emptyMap()\n"
            "    }\n"
            "}\n",
            encoding="utf-8",
        )

        self.pipeline_doc = (
            self.ocm_root / "android/services/sydney/streamhub-chat-service/PIPELINE_ARCHITECTURE.md"
        )
        self.pipeline_doc.parent.mkdir(parents=True, exist_ok=True)
        self.pipeline_doc.write_text("# Stateless StreamHub Contributors\n", encoding="utf-8")

        subprocess.run(["git", "add", "."], cwd=str(self.mono), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "Initial baseline"], cwd=str(self.mono), check=True)

        self.store = Store(self.root / "state")
        self.store.register("officemobile/android", self.app_root, "android")
        self.store.register("ocm/android", self.ocm_root, "android")
        authorize(self.store, ["officemobile/android", "ocm/android"], True)
        register_alias(self.store, "officemobile/android", self.mono, True, True)

        propose_memo(
            self.store,
            {
                "schema": "llr.memo.v1",
                "id": "ocm-porting-and-choke-point",
                "workspace": "ocm/android",
                "kind": "rule",
                "title": "跨端对齐三步法：先读本土准入先例并拆前置栈",
                "when": "从 iOS 或 Web 对齐实现 OCM Android 功能时",
                "rule": "用只读子代理抽黑盒表，先 view ChatSubmissionCoordinator 与 UsageBasedBillingEligibility，再拆前置 PR。",
                "trap": "禁止直接读 iOS 代码或在多入口复制 UseCase 拦截。",
                "tags": ["porting", "choke-point", "eligibility"],
                "precedents": [
                    {
                        "role": "Single outbound submission choke point",
                        "path": "android/core/src/main/java/com/microsoft/copilot/core/features/m365chat/data/repositories/ChatSubmissionCoordinator.kt",
                        "sha256": file_digest(self.coord_file),
                        "symbols": ["class ChatSubmissionCoordinator"],
                    },
                    {
                        "role": "Composite billing choice eligibility",
                        "path": "android/core/src/main/java/com/microsoft/copilot/core/hostservices/UsageBasedBillingEligibility.kt",
                        "sha256": file_digest(self.elig_file),
                        "symbols": ["isModelUsageBillingChoiceActive"],
                    },
                ],
                "verification": {
                    "method": "source_symbol_contract",
                    "summary": "Verified coordinator and eligibility anchors",
                    "anchors": [
                        {
                            "path": "android/core/src/main/java/com/microsoft/copilot/core/features/m365chat/data/repositories/ChatSubmissionCoordinator.kt",
                            "sha256": file_digest(self.coord_file),
                            "symbols": ["class ChatSubmissionCoordinator"],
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
        sid = "usl-ubb-session"
        # Dual-platform prompt from monorepo root resolves target android workspace + injects porting gate!
        out1 = hook(
            self.store,
            "copilot",
            "userPromptSubmitted",
            {
                "sessionId": sid,
                "cwd": str(self.mono),
                "prompt": "看iOS USL-> UBB 的PR 实现逻辑 Pull Request 6113412，和现在Android不同，代码架构要保持安卓风格",
                "timestamp": 1,
            },
        )
        self.assertIn("additionalContext", out1)
        gate_doc = json.loads(out1["additionalContext"])
        self.assertEqual(gate_doc["schema"], "llr.porting_gate.v1")
        self.assertEqual(gate_doc["porting_state"], "NEEDS_PLAN")
        self.assertEqual(gate_doc["reference_platforms"], ["ios"])
        self.assertTrue(any("ChatSubmissionCoordinator.kt" in p["path"] for p in gate_doc["precedent_catalog"]))

        # Follow-up prompt mentioning ONLY iOS ("看iOS PR 6113412") or short confirmation ("1，2都改")
        # stays bound to officemobile/android instead of dropping to unknown_workspace / alias_irrelevant!
        for ts, follow_up in enumerate(
            ["看iOS USL-> UBB 的PR 实现逻辑 [Pull Request 6113412]", "1，2都改"],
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
            self.assertEqual(receipt["workspace"], "officemobile/android")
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
                "prompt": "对齐 iOS PR 6113412 业务逻辑，保持 Android 架构",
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
                "toolArgs": {"path": "/Volumes/Office/omr1/src/ocm/ios/Chat/UsageBasedBillingState.swift"},
                "toolResult": {"resultType": "success", "textResultForLlm": "struct UsageBasedBillingState"},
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
                {"trigger": "USL exhausted with UBB eligible", "expected_behavior": "0 HTTP calls, show choice card"}
            ],
            "local_precedents": [
                {"capability": "Outbound send hold", "path": str(self.coord_file)},
                {"capability": "Composite eligibility", "path": str(self.elig_file)},
            ],
            "stack_plan": [
                {
                    "concern": "StreamHub interim ModelUsage alert metadata",
                    "kind": "prerequisite",
                    "branch": "user/test/01-streamhub-alerts",
                    "gate": "StreamHubStreamedModelUsageAlertsCG",
                },
                {
                    "concern": "USL-to-UBB choice card and send hold",
                    "kind": "feature",
                    "branch": "user/test/02-usl-ubb-choice",
                    "gate": "EnableUSLToUBBChoice",
                },
            ],
        }
        with self.assertRaisesRegex(RuntimeErrorBase, "UNREAD_PRECEDENT_FILES"):
            respond(
                self.store,
                {"method": "tools/call", "params": {"name": "local_learning_porting_plan", "arguments": plan_args}},
            )

        # (d) Viewing both Android precedent files, also verifying mixed single-branch stack is rejected,
        #     then submitting split stack_plan approves the session!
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

    def test_3_audit_diff_catches_multi_layer_change_gate_scatter_81236196(self):
        diff_81236196 = (
            "diff --git a/ocm/android/services/sydney/streamhub-chat-service/src/main/java/StreamHubChatService.kt "
            "b/ocm/android/services/sydney/streamhub-chat-service/src/main/java/StreamHubChatService.kt\n"
            "+++ b/ocm/android/services/sydney/streamhub-chat-service/src/main/java/StreamHubChatService.kt\n"
            "@@ -10,0 +11,2 @@\n"
            "+val allow = gateProvider.isEnabled(OcmChangeGates.STREAMHUB_STREAMED_MODEL_USAGE_ALERTS)\n"
            "diff --git a/ocm/android/core/src/main/java/ChatRepositoryImpl.kt "
            "b/ocm/android/core/src/main/java/ChatRepositoryImpl.kt\n"
            "+++ b/ocm/android/core/src/main/java/ChatRepositoryImpl.kt\n"
            "@@ -20,0 +21,2 @@\n"
            "+val enabled = gateProvider.isEnabled(OcmChangeGates.STREAMHUB_STREAMED_MODEL_USAGE_ALERTS)\n"
        )
        res = audit_diff(self.store, self.ocm_root, diff_text=diff_81236196)
        self.assertEqual(res["verdict"], "FAIL")
        rules = [v["rule"] for v in res["violations"]]
        self.assertIn("single_gate_owner", rules)

    def test_4_audit_diff_catches_raw_feature_gator_bypass_81230999(self):
        diff_81230999 = (
            "diff --git a/ocm/android/core/src/main/java/com/microsoft/copilot/core/features/"
            "m365chat/domain/usecases/SubmitUserQueryUseCase.kt "
            "b/ocm/android/core/src/main/java/com/microsoft/copilot/core/features/"
            "m365chat/domain/usecases/SubmitUserQueryUseCase.kt\n"
            "+++ b/ocm/android/core/src/main/java/com/microsoft/copilot/core/features/"
            "m365chat/domain/usecases/SubmitUserQueryUseCase.kt\n"
            "@@ -40,0 +41,2 @@\n"
            "+if (featureGator.enableModelUsageBillingChoice) {\n"
            "+    return submitForResult(query)\n"
        )
        res = audit_diff(self.store, self.ocm_root, diff_text=diff_81230999)
        self.assertEqual(res["verdict"], "FAIL")
        bypass = [v for v in res["violations"] if v["rule"] == "composite_eligibility_bypass"]
        self.assertEqual(len(bypass), 1)
        self.assertEqual(bypass[0]["replacement"], "hostConfigProvider.isModelUsageBillingChoiceActive")

    def test_5_audit_diff_catches_unreset_singleton_fields_81231034_layer_impurity_and_cross_layer_bundle(self):
        # Mutate ModelUsageLimitState.kt on disk adding mutableCatalogLeaves WITHOUT adding it to resetForContextChange()!
        self.state_file.write_text(
            "package com.microsoft.copilot.core.features.usagelimit.domain\n"
            "class ModelUsageLimitState {\n"
            "    private val mutableLimitedModels = MutableStateFlow<Map<String, String>>(emptyMap())\n"
            "    private val mutableCatalogLeaves = MutableStateFlow<List<String>>(emptyList())\n"
            "    internal fun resetForContextChange() {\n"
            "        mutableLimitedModels.value = emptyMap()\n"
            "    }\n"
            "}\n",
            encoding="utf-8",
        )
        diff_combined = (
            "diff --git a/ocm/android/core/src/main/java/com/microsoft/copilot/core/"
            "features/usagelimit/domain/ModelUsageLimitState.kt "
            "b/ocm/android/core/src/main/java/com/microsoft/copilot/core/"
            "features/usagelimit/domain/ModelUsageLimitState.kt\n"
            "+++ b/ocm/android/core/src/main/java/com/microsoft/copilot/core/"
            "features/usagelimit/domain/ModelUsageLimitState.kt\n"
            "@@ -3,0 +4,2 @@\n"
            "+    private val mutableCatalogLeaves = MutableStateFlow<List<String>>(emptyList())\n"
            "+    private val alias = \"Claude_Container\"\n"
            "diff --git a/ocm/android/services/sydney/streamhub-chat-service/src/main/java/"
            "contributors/payload/ChatPayloadHandler.kt "
            "b/ocm/android/services/sydney/streamhub-chat-service/src/main/java/"
            "contributors/payload/ChatPayloadHandler.kt\n"
            "+++ b/ocm/android/services/sydney/streamhub-chat-service/src/main/java/"
            "contributors/payload/ChatPayloadHandler.kt\n"
            "@@ -10,0 +11,1 @@\n"
            "+    private val seenKeys = ConcurrentHashMap<String, Boolean>()\n"
            "diff --git a/ocm/android/ui/src/main/java/Banners.kt b/ocm/android/ui/src/main/java/Banners.kt\n"
            "+++ b/ocm/android/ui/src/main/java/Banners.kt\n"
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
            {"sessionId": sid, "cwd": str(self.ocm_root), "prompt": "Check coordinator", "timestamp": 1},
        )
        first = hook(
            self.store,
            "copilot",
            "postToolUse",
            {
                "sessionId": sid,
                "cwd": str(self.ocm_root),
                "timestamp": 2,
                "toolName": "view",
                "toolArgs": {"path": str(self.coord_file)},
                "toolResult": {"resultType": "success", "textResultForLlm": "class ChatSubmissionCoordinator"},
            },
        )
        self.assertIn("ocm-porting-and-choke-point", first["additionalContext"])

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
                "cwd": str(self.ocm_root),
                "timestamp": 99,
                "toolName": "edit",
                "toolArgs": {"path": str(self.coord_file)},
                "toolResult": {"resultType": "success", "textResultForLlm": "edited"},
            },
        )
        self.assertIn("ocm-porting-and-choke-point", reinjected["additionalContext"])

        # Dirty worktree (self.state_file has unreset mutableCatalogLeaves) surfaces structural_audit on subagentStart!
        sub_out = hook(
            self.store,
            "copilot",
            "subagentStart",
            {
                "sessionId": sid,
                "cwd": str(self.ocm_root),
                "timestamp": 100,
                "agentName": "rubber-duck",
                "agentDescription": "Review PR",
            },
        )
        sub_json = json.loads(sub_out["additionalContext"])
        self.assertIn("structural_audit", sub_json)
        self.assertEqual(sub_json["structural_audit"]["verdict"], "FAIL")


if __name__ == "__main__":
    unittest.main()
