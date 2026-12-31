import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.clients import hook
from local_learning_runtime.context import define_theme, packet, session_index
from local_learning_runtime.core import RuntimeErrorBase, Store, canonical, file_digest
from local_learning_runtime.dream import dream_pass
from local_learning_runtime.knowledge import catalog, export_portal
from local_learning_runtime.learning import authorize, forget_workspace, search
from local_learning_runtime.lifecycle import assess
from local_learning_runtime.mcp import respond
from local_learning_runtime.memos import invalidate_memo, propose_memo


class DreamAndMemoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.source = self.repo / "HostConfigProvider.kt"
        self.source.write_text(
            "package sample.host\n\n"
            "class HostConfigProvider {\n"
            "    fun observeInvalidation(): Boolean = true\n"
            "}\n",
            encoding="utf-8",
        )
        self.store = Store(self.root / "state")
        self.store.register("sample/android", self.repo, "android")
        authorize(self.store, ["sample/android"], True)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def memo_spec(self, memo_id="host-boundary", symbols=None):
        return {
            "schema": "llr.memo.v1",
            "id": memo_id,
            "workspace": "sample/android",
            "kind": "trap",
            "title": "HostConfigProvider live invalidation boundary",
            "when": "Modifying host config or feature gate adapters",
            "rule": "Read live feature gate state via observeInvalidation rather than caching at init.",
            "trap": "Snapshotting async config in constructor leaves stale flags after account switch.",
            "tags": ["config", "featuregate"],
            "verification": {
                "method": "source_symbol_contract",
                "summary": "Verified HostConfigProvider and observeInvalidation in source",
                "anchors": [{
                    "path": "HostConfigProvider.kt",
                    "sha256": file_digest(self.source),
                    "symbols": symbols or ["class HostConfigProvider", "fun observeInvalidation"],
                }],
            },
        }

    def test_oversized_lessons_do_not_hide_smaller_complete_guardrails(self):
        from local_learning_runtime.clients import _select_hook_guardrails

        lesson = {"basis": "inferred", "why": "The host may retain an older flag.",
                  "transfer": "Compare the flag before and after account switching."}
        for i in range(5):
            large = dict(self.memo_spec(f"a-{i}"), schema="llr.memo.v2", lesson=lesson,
                         title="切换账号后应重新读取当前配置", when="景" * 500,
                         rule="查" * 1300, trap="误" * 250)
            propose_memo(self.store, large, 0, True)
        for i in range(6):
            small = self.memo_spec(f"b-{i}")
            if i == 0:
                small.update(schema="llr.memo.v2", lesson=lesson, title="切换账号后应重新读取当前配置")
            propose_memo(self.store, small, 0, True)

        result = _select_hook_guardrails(self.store, "mixed", 1, "sample/android", "",
                                         [self.source.name], "postToolUse")
        self.assertLessEqual(len(canonical(result).encode()), 6000)
        cards = result["memos"]
        self.assertEqual([c["id"] for c in cards], [f"b-{i}" for i in range(5)])
        self.assertEqual(cards[0]["when"], self.memo_spec()["when"])
        self.assertEqual(cards[0]["basis"], "inferred")
        self.assertNotIn("basis", cards[1])
        self.assertTrue(all(c["rule"] == small["rule"] and c["trap"] == small["trap"] for c in cards))
        recorded = self.store.db.execute(
            "SELECT subject FROM memory_events WHERE session='mixed' AND event='retrieved' ORDER BY subject")
        self.assertEqual([row[0] for row in recorded], [c["id"] for c in cards])

    def test_symbol_anchor_survives_unrelated_edit_as_soft_drift_and_blocks_on_symbol_removal(self):
        # Bogus symbol rejected upfront even if file SHA matches.
        bad = self.memo_spec(symbols=["fun nonExistentSymbol"])
        with self.assertRaisesRegex(RuntimeErrorBase, "Anchor symbol missing"):
            propose_memo(self.store, bad, 0, True)

        published = propose_memo(self.store, self.memo_spec(), 0, True)
        self.assertEqual(published["status"], "PUBLISHED")
        self.assertEqual(assess(self.store, "sample/android", "memo", "host-boundary")["policy"]["knowledge_type"],
                         "source")

        # Also publish a source_audit claim with symbol anchors vs a strict SHA-only claim.
        proof = self.store.observe("ev-1", "sample/android", {"artifact_sha256": "a" * 64},
                                   b'{"verified":true}', "application/json")
        sym_claim = {
            "id": "claim-with-symbols",
            "workspace": "sample/android",
            "task_type": "host-audit",
            "statement": "HostConfigProvider exposes observeInvalidation",
            "conditions": {"artifact_sha256": "a" * 64},
            "anchors": [{"path": "HostConfigProvider.kt", "sha256": file_digest(self.source),
                         "symbols": ["class HostConfigProvider", "fun observeInvalidation"]}],
            "checks": [{"kind": "json_equals", "evidence_id": proof["evidence_id"],
                        "pointer": "/verified", "expected": True}],
            "dependencies": [],
            "provenance": {"kind": "source_audit", "title": "Host audit symbol claim"},
        }
        strict_claim = dict(sym_claim, id="claim-strict-sha",
                            anchors=[{"path": "HostConfigProvider.kt", "sha256": file_digest(self.source)}])
        c1 = self.store.propose(sym_claim)
        self.store.accept(c1["candidate_id"], 0, None, True)
        c2 = self.store.propose(strict_claim)
        self.store.accept(c2["candidate_id"], 0, self.store.revision(), True)
        self.assertEqual(assess(self.store, "sample/android", "claim", "claim-with-symbols")["policy"]["knowledge_type"],
                         "source")

        # Add an unrelated import line to HostConfigProvider.kt -> SHA changes, symbols remain intact.
        self.source.write_text(
            "package sample.host\nimport sample.other.UnrelatedFlag\n\n"
            "class HostConfigProvider {\n"
            "    fun observeInvalidation(): Boolean = true\n"
            "}\n",
            encoding="utf-8",
        )
        found = search(self.store, self.repo, "HostConfigProvider observeInvalidation", "s-drift")
        by_id = {item["id"]: item for item in found["matches"]}
        self.assertEqual(by_id["host-boundary"]["reuse"], "SOFT_DRIFT")
        self.assertEqual(by_id["claim-with-symbols"]["reuse"], "SOFT_DRIFT")
        self.assertEqual(by_id["claim-strict-sha"]["reuse"], "BLOCKED")

        # L2 context ranks SOFT_DRIFT ahead of BLOCKED.
        l2 = packet(self.store, self.repo, "HostConfigProvider observeInvalidation", "s-l2", 2)
        ids = [item["id"] for item in l2["items"]]
        self.assertLess(ids.index("memo:sample/android:host-boundary"),
                        ids.index("claim:claim-strict-sha"))

        # Dry-run dream_pass detects both reanchorable items without mutating versions.
        dry = dream_pass(self.store, "sample/android", apply=False)
        self.assertEqual(len(dry["reanchorable"]), 2)
        self.assertEqual(len(dry["reanchored"]), 0)
        with self.assertRaises(RuntimeErrorBase):
            dream_pass(self.store, "sample/android", apply=True, approve=False)

        # Apply dream_pass -> re-anchors SHA256s to current file and restores APPLICABLE / exact integrity.
        applied = dream_pass(self.store, "sample/android", apply=True, approve=True)
        self.assertEqual(len(applied["reanchored"]), 2)
        refreshed = search(self.store, self.repo, "HostConfigProvider observeInvalidation", "s-fresh")
        by_id_after = {item["id"]: item for item in refreshed["matches"]}
        self.assertEqual(by_id_after["host-boundary"]["reuse"], "APPLICABLE")
        self.assertEqual(by_id_after["claim-with-symbols"]["reuse"], "CONDITIONS_UNKNOWN")

        # Removing the symbol immediately blocks both memo and symbol-anchored claim.
        self.source.write_text("package sample.host\nclass HostConfigProvider {}\n", encoding="utf-8")
        broken = search(self.store, self.repo, "HostConfigProvider observeInvalidation", "s-broken")
        for item in broken["matches"]:
            self.assertEqual(item["reuse"], "BLOCKED")

    def test_memo_privacy_portal_invalidation_and_forget(self):
        leaked = self.memo_spec()
        leaked["trap"] = "Contact fixture@example.com for config"
        with self.assertRaisesRegex(RuntimeErrorBase, "sensitive"):
            propose_memo(self.store, leaked, 0, True)

        propose_memo(self.store, self.memo_spec(), 0, True)
        with self.assertRaisesRegex(RuntimeErrorBase, "version conflict"):
            propose_memo(self.store, self.memo_spec(), 0, True)

        idx = session_index(self.store, self.repo, "HostConfigProvider", "s-idx")
        self.assertEqual(idx["counts"]["memos"], 1)
        self.assertEqual(idx["top_hits"][0]["kind"], "memo")

        out = self.root / "portal-out"
        export_portal(self.store, "sample/android", out)
        html = (out / "index.html").read_text(encoding="utf-8")
        self.assertIn("工程规则与避坑闭环", html)
        self.assertIn("踩坑警告（Trap）", html)

        invalidate_memo(self.store, "sample/android", "host-boundary", 1, "stale", "Replaced", True)
        self.assertEqual(catalog(self.store, "sample/android")["memos"][0]["local_integrity"]["status"],
                         "BLOCKED")

        forget_workspace(self.store, "sample/android", True)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM memos").fetchone()[0], 0)

    def test_theme_cas_bloat_deadlink_remap_and_turnaround_digest(self):
        # Tiny source file so oversized theme triggers Borges bloat warning.
        propose_memo(self.store, self.memo_spec(), 0, True)
        with self.assertRaisesRegex(RuntimeErrorBase, "missing workspace nodes"):
            define_theme(self.store, "sample/android", {
                "id": "host-shard", "title": "Host shard", "summary": "Summary",
                "aliases": ["host"], "members": ["memo:sample/android:missing"],
                "related": [], "gaps": []}, True, strict_links=True)

        # Register theme with legacy claim:<id> link that matches memo:<ws>:<id>, plus bloat summary.
        r1 = define_theme(self.store, "sample/android", {
            "id": "host-shard", "title": "Host shard", "summary": "x" * 400,
            "aliases": ["host"], "members": ["claim:host-boundary", "claim:dead-node"],
            "related": [], "gaps": []}, True, expected_version=0)
        self.assertEqual(r1["version"], 1)
        with self.assertRaisesRegex(RuntimeErrorBase, "version conflict"):
            define_theme(self.store, "sample/android", {
                "id": "host-shard", "title": "Concurrent", "summary": "s",
                "aliases": [], "members": [], "related": [], "gaps": []}, True, expected_version=0)

        # Simulate fail -> pass turnaround in hooks with sensitive token in error line.
        base = {"sessionId": "turn-s1", "cwd": str(self.repo), "timestamp": 10}
        hook(self.store, "copilot", "userPromptSubmitted",
             dict(base, prompt="Fix HostConfigProvider compile error"))
        hook(self.store, "copilot", "postToolUse", dict(base, timestamp=11, toolName="bash",
             toolResult={"resultType": "failure",
                         "textResultForLlm": "e: HostConfigProvider.kt:4: error: unresolved reference; token=secret999"}))
        hook(self.store, "copilot", "postToolUse", dict(base, timestamp=12, toolName="edit",
             toolResult={"resultType": "success", "textResultForLlm": "updated"}))
        hook(self.store, "copilot", "postToolUse", dict(base, timestamp=13, toolName="bash",
             toolResult={"resultType": "success", "textResultForLlm": "BUILD SUCCESSFUL"}))

        mcp_res = respond(self.store, {"method": "tools/call", "params": {
            "name": "local_learning_dream", "arguments": {"workspace": "sample/android"}}})
        report = json.loads(mcp_res["content"][0]["text"])
        self.assertEqual(report["mode"], "DRY_RUN")
        self.assertEqual(len(report["turnaround_episodes"]), 1)
        self.assertNotIn("secret999", json.dumps(report))
        self.assertIn("unresolved reference", report["turnaround_episodes"][0]["error_signature"])
        self.assertEqual(report["theme_repairs"][0]["remapped"],
                         [{"from": "claim:host-boundary", "to": "memo:sample/android:host-boundary"}])
        self.assertEqual(report["theme_repairs"][0]["dangling"], ["claim:dead-node"])

        applied = dream_pass(self.store, "sample/android", apply=True, approve=True)
        self.assertTrue(applied["bloat_warnings"])
        l1 = packet(self.store, self.repo, "host", "reader", 1)
        self.assertEqual(l1["items"][0]["members"], ["memo:sample/android:host-boundary"])
        self.assertEqual(l1["items"][0]["unavailable_members"], [])

    def test_cli_anchor_with_symbols_and_memo_roundtrip(self):
        launcher = Path(__file__).resolve().parents[1] / "tools" / "llr.py"
        cmd = [sys.executable, str(launcher), "--home", str(self.store.home)]
        try:
            anc = subprocess.run(cmd + ["anchor", "sample/android", "HostConfigProvider.kt",
                                        "--symbol", "class HostConfigProvider"],
                                 capture_output=True, text=True, timeout=20)
            self.assertEqual(anc.returncode, 0, anc.stderr)
            anchor_obj = json.loads(anc.stdout)
            self.assertEqual(anchor_obj["symbols"], ["class HostConfigProvider"])
        finally:
            subprocess.run(cmd + ["host-stop"], capture_output=True, timeout=10)

    def test_host_idle_auto_dream_runs_before_shutdown_with_cooldown_and_receipt(self):
        import threading
        from local_learning_runtime.clients import doctor
        from local_learning_runtime.host import AgentServer

        propose_memo(self.store, self.memo_spec(), 0, True)
        authorize(self.store, ["sample/android"], True,
                  auto_dream_source=True, dream_interval_seconds=3600)
        # Introduce unrelated edit so memo enters SOFT_DRIFT.
        self.source.write_text(
            "package sample.host\n// idle consolidation check\n"
            "class HostConfigProvider {\n"
            "    fun observeInvalidation(): Boolean = true\n"
            "}\n",
            encoding="utf-8",
        )
        self.assertEqual(
            search(self.store, self.repo, "HostConfigProvider", "pre-idle")["matches"][0]["reuse"],
            "SOFT_DRIFT")

        server = AgentServer(self.store.home, idle_seconds=0.15)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        server.server_close()

        after = search(self.store, self.repo, "HostConfigProvider", "post-idle")["matches"][0]
        self.assertEqual(after["reuse"], "APPLICABLE")
        self.assertEqual(after["version"], 2)
        diag = doctor(self.store)
        self.assertTrue(diag["auto_dream_source"])
        idle_receipt = next(r for r in diag["recent_handoffs"] if r["event"] == "autoDreamPass")
        self.assertEqual(idle_receipt["client"], "host-idle")
        self.assertEqual(idle_receipt["reanchored"], 1)

        # Immediate second idle shutdown respects cooldown and does not bump version again.
        self.source.write_text(
            "package sample.host\n// second edit within cooldown\n"
            "class HostConfigProvider {\n"
            "    fun observeInvalidation(): Boolean = true\n"
            "}\n",
            encoding="utf-8",
        )
        server2 = AgentServer(self.store.home, idle_seconds=0.15)
        thread2 = threading.Thread(target=server2.serve_forever, daemon=True)
        thread2.start()
        thread2.join(timeout=5)
        self.assertFalse(thread2.is_alive())
        server2.server_close()

        throttled = search(self.store, self.repo, "HostConfigProvider", "post-cooldown")["matches"][0]
        self.assertEqual(throttled["version"], 2)
        self.assertEqual(throttled["reuse"], "SOFT_DRIFT")

    def test_workspace_scoped_dream_collector_runs_only_for_bound_workspace(self):
        from local_learning_runtime.dream import (list_dream_collectors,
                                                  register_dream_collector,
                                                  remove_dream_collector)

        other_repo = self.root / "other"
        other_repo.mkdir(parents=True)
        self.store.register("other/generic", other_repo, "generic")
        authorize(self.store, ["other/generic"], True)

        collector_script = self.root / "custom_collector.py"
        marker_file = self.root / "collector_invocations.txt"
        collector_script.write_text(
            "import json, os, sys\n"
            f"open({str(marker_file)!r}, 'a', encoding='utf-8').write(os.environ['LLR_WORKSPACE'] + '\\n')\n"
            "print(json.dumps({'scanned_prs': 4, 'new_findings_count': 2, 'hotspots_count': 1}))\n",
            encoding="utf-8",
        )

        reg = register_dream_collector(
            self.store, "sample/android", "pr-harvest",
            [sys.executable, str(collector_script)], timeout_seconds=30, approve=True,
        )
        self.assertEqual(reg["status"], "COLLECTOR_REGISTERED")
        self.assertEqual(len(list_dream_collectors(self.store, "sample/android")["collectors"]), 1)
        self.assertEqual(list_dream_collectors(self.store, "other/generic")["collectors"], [])

        # 1. Dry-run never executes external collector.
        dry = dream_pass(self.store, "sample/android", apply=False)
        self.assertEqual(dry["collector_runs"], [{"name": "pr-harvest", "status": "DRY_RUN_SKIPPED"}])
        self.assertFalse(marker_file.exists())

        # 2. Unrelated workspace never runs sample/android's collector even on apply=True.
        other_applied = dream_pass(self.store, "other/generic", apply=True, approve=True)
        self.assertEqual(other_applied["collector_runs"], [])
        self.assertFalse(marker_file.exists())

        # 3. Bound workspace executes collector on apply=True and records bounded metrics.
        bound_applied = dream_pass(self.store, "sample/android", apply=True, approve=True)
        self.assertEqual(bound_applied["collector_runs"], [{
            "name": "pr-harvest",
            "status": "OK",
            "model_calls": 0,
            "scanned_prs": 4,
            "new_findings_count": 2,
            "hotspots_count": 1,
        }])
        self.assertEqual(marker_file.read_text(encoding="utf-8").splitlines(), ["sample/android"])

        # 4. Non-fatal if collector fails, and forget_workspace purges workspace collectors.
        collector_script.write_text("import sys; sys.stderr.write('offline'); sys.exit(2)\n", encoding="utf-8")
        failed = dream_pass(self.store, "sample/android", apply=True, approve=True)
        self.assertEqual(failed["collector_runs"][0]["status"], "FAILED")
        self.assertEqual(failed["collector_runs"][0]["exit_code"], 2)

        forget_workspace(self.store, "sample/android", True)
        self.assertEqual(list_dream_collectors(self.store, "sample/android")["collectors"], [])
        self.assertEqual(remove_dream_collector(self.store, "other/generic", "none", True)["status"],
                         "NOT_FOUND")

    def test_zero_miss_recall_across_soft_drift_themes_federation_subagents_and_compaction(self):
        from local_learning_runtime.clients import hook
        from local_learning_runtime.context import define_theme, is_workspace_relevant
        from local_learning_runtime.core import file_digest

        # Set up a shared git monorepo root (outside self.store.home) containing app/android and sdk/android.
        mono_root = self.root / "monorepo"
        (mono_root / ".git").mkdir(parents=True)
        app_root = mono_root / "app"
        app_src = app_root / "HostConfigProvider.kt"
        app_root.mkdir(parents=True)
        app_src.write_text(self.source.read_text(encoding="utf-8"), encoding="utf-8")
        sdk_root = mono_root / "sdk"
        sdk_root.mkdir(parents=True)
        self.store.register("app/android", app_root, "android")
        self.store.register("sdk/android", sdk_root, "android")
        authorize(self.store, ["app/android", "sdk/android"], True)

        other_file = app_root / "src/UnrelatedAuth.kt"
        other_file.parent.mkdir(parents=True, exist_ok=True)
        other_file.write_text("package sample.auth\nclass UnrelatedAuth {}\n", encoding="utf-8")

        # Publish an ABI guardrail memo anchored to HostConfigProvider.kt and a cold unrelated memo.
        abi_spec = dict(
            self.memo_spec(),
            id="sdk-abi-hygiene",
            workspace="app/android",
            title="接口兼容门禁：按真实外部消费方决定是否加兼容桥接",
            when="修改共享 SDK 公开类或构造参数时",
            rule="先核验真实下游消费方与同声明历史，无外部调用方时直接加默认参数。",
            trap="盲目添加 @Deprecated(HIDDEN) 次级构造会导致代码膨胀。",
            tags=["sdk", "abi", "deprecated"],
            verification={
                "method": "source_symbol_contract",
                "summary": "Verified HostConfigProvider",
                "anchors": [{
                    "path": "HostConfigProvider.kt",
                    "sha256": file_digest(app_src),
                    "symbols": ["class HostConfigProvider", "fun observeInvalidation"],
                }],
            },
        )
        propose_memo(self.store, abi_spec, 0, True)
        cold_spec = {
            "schema": "llr.memo.v1",
            "id": "cold-auth-memo",
            "workspace": "app/android",
            "kind": "rule",
            "title": "认证令牌链路：使用统一请求器",
            "when": "处理 host sdk 认证令牌请求时",
            "rule": "通过统一 host sdk 服务获取令牌。",
            "trap": "禁止直连底层认证库。",
            "tags": ["auth", "host", "sdk"],
            "verification": {
                "method": "source_symbol_contract",
                "summary": "Verified UnrelatedAuth",
                "anchors": [{
                    "path": "src/UnrelatedAuth.kt",
                    "sha256": file_digest(other_file),
                    "symbols": ["class UnrelatedAuth"],
                }],
            },
        }
        propose_memo(self.store, cold_spec, 0, True)
        define_theme(
            self.store, "app/android",
            {
                "id": "sdk-review-gates",
                "title": "共享 SDK 审查与兼容门禁",
                "summary": "SDK PR 审查必读防线",
                "aliases": ["shared sdk", "pr review"],
                "members": ["memo:app/android:sdk-abi-hygiene"],
                "related": [],
                "gaps": [],
            },
            True,
        )

        # Edit HostConfigProvider.kt so sdk-abi-hygiene enters SOFT_DRIFT while symbols still match.
        app_src.write_text(
            "package sample.host\n// edited in active PR\n"
            "class HostConfigProvider {\n"
            "    fun observeInvalidation(): Boolean = true\n"
            "}\n",
            encoding="utf-8",
        )

        # 1) Search from sibling sdk/android federates with app/android, expands theme "pr review",
        #    and ranks SOFT_DRIFT sdk-abi-hygiene ahead of untouched cold-auth-memo.
        res = search(self.store, sdk_root, "PR review shared SDK host integration", "s-fed")
        ids = [m["id"] for m in res["matches"]]
        self.assertIn("sdk-abi-hygiene", ids)
        self.assertLess(ids.index("sdk-abi-hygiene"), ids.index("cold-auth-memo"))

        # 2) CJK-adjacent mixed-platform comparison prompt is recognized as relevant for android.
        self.assertTrue(
            is_workspace_relevant(
                self.store, "app/android", "android",
                "看iOS分页实现逻辑，和现在Android不同",
            )
        )

        # 3) Zero-keyword prompt ("1，2都改") + postToolUse viewing anchored file injects guardrail once,
        #    then deduplicates on subsequent tool calls in the same epoch.
        sid = "live-chat-session"
        hook(self.store, "copilot", "userPromptSubmitted",
             {"sessionId": sid, "cwd": str(app_root), "prompt": "1，2都改", "timestamp": 1})
        first_tool = hook(
            self.store, "copilot", "postToolUse",
            {
                "sessionId": sid, "cwd": str(app_root), "timestamp": 2,
                "toolName": "view",
                "toolArgs": {"path": str(app_src)},
                "toolResult": {"resultType": "success", "textResultForLlm": "class HostConfigProvider"},
            },
        )
        self.assertIn("additionalContext", first_tool)
        injected_payload = json.loads(first_tool["additionalContext"])
        self.assertEqual(injected_payload["schema"], "llr.guardrails.v1")
        self.assertIn("sdk-abi-hygiene", [m["id"] for m in injected_payload["memos"]])

        second_tool = hook(
            self.store, "copilot", "postToolUse",
            {
                "sessionId": sid, "cwd": str(app_root), "timestamp": 3,
                "toolName": "view",
                "toolArgs": {"path": str(app_src)},
                "toolResult": {"resultType": "success", "textResultForLlm": "class HostConfigProvider"},
            },
        )
        self.assertEqual(second_tool, {})

        # 4) preCompact bumps the epoch so post-compaction tool calls re-inject the guardrail cleanly.
        hook(self.store, "copilot", "preCompact",
             {"sessionId": sid, "cwd": str(app_root), "timestamp": 4, "trigger": "auto"})
        post_compact = hook(
            self.store, "copilot", "postToolUse",
            {
                "sessionId": sid, "cwd": str(app_root), "timestamp": 5,
                "toolName": "view",
                "toolArgs": {"path": str(app_src)},
                "toolResult": {"resultType": "success", "textResultForLlm": "class HostConfigProvider"},
            },
        )
        self.assertIn("additionalContext", post_compact)
        self.assertEqual(json.loads(post_compact["additionalContext"])["epoch"], 1)

        # 5) Multiple subagentStart invocations under the same parent sessionId each receive guardrails.
        for idx in (10, 11):
            sub_out = hook(
                self.store, "copilot", "subagentStart",
                {
                    "sessionId": sid, "cwd": str(sdk_root), "timestamp": idx,
                    "agentName": "rubber-duck",
                    "agentDescription": "shared SDK PR review",
                },
            )
            self.assertIn("additionalContext", sub_out)
            self.assertIn("sdk-abi-hygiene", sub_out["additionalContext"])

    def test_passive_heartbeats_do_not_starve_idle_auto_dream(self):
        import threading
        import time
        from local_learning_runtime.host import AgentServer, raw_call

        propose_memo(self.store, self.memo_spec(), 0, True)
        authorize(self.store, ["sample/android"], True,
                  auto_dream_source=True, dream_interval_seconds=3600)
        self.source.write_text(
            "package sample.host\n// edited while IDE keeps sending heartbeats\n"
            "class HostConfigProvider {\n"
            "    fun observeInvalidation(): Boolean = true\n"
            "}\n",
            encoding="utf-8",
        )
        self.assertEqual(
            search(self.store, self.repo, "HostConfigProvider", "pre-hb")["matches"][0]["reuse"],
            "SOFT_DRIFT",
        )

        server = AgentServer(self.store.home, idle_seconds=1.0)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            # Continuously send passive inbox-heartbeat & health probes faster than idle_seconds.
            deadline = time.monotonic() + 10.0
            dreamed = False
            while time.monotonic() < deadline:
                raw_call(self.store.home, {"method": "health"}, timeout=10)
                raw_call(self.store.home, {
                    "method": "command",
                    "payload": {
                        "argv": [
                            "--home", str(self.store.home),
                            "inbox-heartbeat",
                            "--session", "vscode-bg-session",
                            "--client", "copilot",
                            "--cwd", str(self.repo),
                            "--state", "active",
                            "--heartbeat-only",
                        ],
                    },
                }, timeout=10)
                row = self.store.db.execute(
                    "SELECT value FROM state WHERE key='last_dream:sample/android'"
                ).fetchone()
                if row is not None:
                    dreamed = True
                    break
                time.sleep(0.15)

            self.assertTrue(dreamed, "Passive heartbeats starved run_idle_dreams")
            # Host must stay warm while heartbeats keep arriving (not prematurely shut down).
            self.assertTrue(thread.is_alive())
            after = search(self.store, self.repo, "HostConfigProvider", "post-hb")["matches"][0]
            self.assertEqual(after["reuse"], "APPLICABLE")
            self.assertEqual(after["version"], 2)
        finally:
            server.stopping.set()
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()

    def test_run_idle_dreams_isolates_failing_workspace(self):
        from unittest.mock import patch
        from local_learning_runtime.dream import dream_pass as real_dream_pass, run_idle_dreams

        repo_b = self.root / "repo-b"
        repo_b.mkdir()
        (repo_b / "App.kt").write_text("class App\n", encoding="utf-8")
        self.store.register("second/android", repo_b, "android")
        authorize(self.store, ["sample/android", "second/android"], True,
                  auto_dream_source=True, dream_interval_seconds=3600)

        def flaky_dream(store, workspace, apply=False, approve=False):
            if workspace == "sample/android":
                raise RuntimeErrorBase("simulated transient failure in workspace 1")
            return real_dream_pass(store, workspace, apply=apply, approve=approve)

        with patch("local_learning_runtime.dream.dream_pass", side_effect=flaky_dream):
            completed = run_idle_dreams(self.store)

        self.assertEqual([c["workspace"] for c in completed], ["second/android"])
        self.assertIsNotNone(
            self.store.db.execute("SELECT value FROM state WHERE key='last_dream:second/android'").fetchone()
        )
        self.assertIsNone(
            self.store.db.execute("SELECT value FROM state WHERE key='last_dream:sample/android'").fetchone()
        )


if __name__ == "__main__":
    unittest.main()
