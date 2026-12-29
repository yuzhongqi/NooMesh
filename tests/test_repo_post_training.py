import json
import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.core import MAX_PACKET_BYTES, Store, canonical
from local_learning_runtime.learning import authorize, forget_workspace
from local_learning_runtime.mcp import respond
from local_learning_runtime.repo_full_graph import sync_repo
from local_learning_runtime.repo_post_training import (
    MODULE_PRIOR_SCHEMA,
    PRE_CODING_BRIEF_SCHEMA,
    PREFERENCE_PAIR_BATCH_SCHEMA,
    backfill_preference_pairs_from_reviews,
    build_pre_coding_brief,
    extract_dpo_pair_from_hunks,
    ingest_preference_pairs,
    query_preference_pairs,
    show_module_prior,
    synthesize_module_priors,
)
from local_learning_runtime.repo_reviews import normalize_ado_pr
from local_learning_runtime.review_distill import (
    REVIEW_BATCH_SCHEMA,
    build_review_checklist,
    ingest_review_batch,
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class RepoPostTrainingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.store = Store(self.root / "home")
        self.ws = "demo/android"

        _write(
            self.repo / "settings.gradle.kts",
            'include(":core")\ninclude(":features:feed")\ninclude(":features:banner")\n',
        )
        _write(self.repo / "core/build.gradle.kts", "plugins {}\n")
        _write(
            self.repo / "features/feed/build.gradle.kts",
            'dependencies { implementation(project(":core")) }\n',
        )
        _write(
            self.repo / "features/banner/build.gradle.kts",
            'dependencies { implementation(project(":core")) }\n',
        )
        _write(
            self.repo / "core/src/main/java/demo/core/SessionContract.kt",
            "package demo.core\n"
            "interface SessionContract {\n"
            "    fun messagesSnapshotFlow(): Any\n"
            "    fun commitLock(): Any\n"
            "}\n",
        )
        _write(
            self.repo / "features/banner/src/main/java/demo/banner/BannerController.kt",
            "package demo.banner\n"
            "import demo.core.SessionContract\n"
            "@Singleton\n"
            "class BannerController(private val session: SessionContract) {\n"
            "    private val lock = Any()\n"
            "    fun observe() = synchronized(lock) { session.messagesSnapshotFlow() }\n"
            "}\n",
        )
        _write(
            self.repo / "features/feed/src/main/java/demo/feed/FeedAssembler.kt",
            "package demo.feed\n"
            "import demo.core.SessionContract\n"
            "class FeedAssembler(private val session: SessionContract) {\n"
            "    fun render() = session.messagesSnapshotFlow()\n"
            "}\n",
        )
        _write(
            self.repo / "features/banner/DESIGN.md",
            "# Banner Design\n\n"
            "- Must read `messagesSnapshotFlow` atomically instead of combining separate streams.\n"
            "- Must clear active state when session changes.\n",
        )

        self.store.register(self.ws, self.repo, "android")
        authorize(self.store, [self.ws], True)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_module_prior_synthesis_incremental_freshness_and_forget_cleanup(self):
        sync_res = sync_repo(self.store, self.ws)
        self.assertGreaterEqual(sync_res["priors_synthesized"], 3)
        self.assertEqual(sync_res["total_priors"], 3)

        # Warm re-sync skips unchanged modules completely
        second = synthesize_module_priors(self.store, self.ws)
        self.assertEqual(second["synthesized"], 0)
        self.assertEqual(second["unchanged_skipped"], 3)

        card = show_module_prior(self.store, self.ws, ":features:banner")
        self.assertEqual(card["schema"], MODULE_PRIOR_SCHEMA)
        self.assertEqual(card["module_key"], ":features:banner")
        self.assertIn(":core", card["impl_deps"])
        api_names = {a["short_name"] for a in card["authoritative_internal_apis"]}
        self.assertIn("messagesSnapshotFlow", api_names)
        self.assertTrue(any(n["path"].endswith("features/banner/DESIGN.md") for n in card["governing_norms"]))
        self.assertTrue(any("BannerController" in s["name"] for s in card["stateful_and_concurrency_contracts"]))

        # Modifying one file in :features:feed invalidates ONLY :features:feed
        _write(
            self.repo / "features/feed/src/main/java/demo/feed/FeedAssembler.kt",
            "package demo.feed\n"
            "import demo.core.SessionContract\n"
            "class FeedAssembler(private val session: SessionContract) {\n"
            "    fun render() = session.commitLock()\n"
            "}\n",
        )
        resync = sync_repo(self.store, self.ws)
        self.assertEqual(resync["priors_synthesized"], 1)

        # forget_workspace cleans both new post-training tables
        forget_workspace(self.store, self.ws, approve=True)
        for tbl in ("repo_module_priors", "repo_preference_pairs"):
            cnt = self.store.db.execute(f"SELECT count(*) FROM {tbl} WHERE workspace=?", (self.ws,)).fetchone()[0]
            self.assertEqual(cnt, 0, f"{tbl} not cleaned on forget_workspace")

    def test_dpo_preference_pair_extraction_sanitization_backfill_and_ranking(self):
        sync_repo(self.store, self.ws)

        # 1. Extract code-contrast DPO pair with a secret embedded in snippet -> must be redacted!
        before_code = (
            "fun watch() {\n"
            "    val token = \"Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig\"\n"
            "    combine(session.messagesFlow, session.isPrivateMode) { m, p -> handle(m, p) }\n"
            "}\n"
        )
        after_code = (
            "fun watch() {\n"
            "    session.messagesSnapshotFlow().collect { snap -> handle(snap.messages, snap.isPrivate) }\n"
            "}\n"
        )
        pair = extract_dpo_pair_from_hunks(
            "ado-pr-9001",
            "features/banner/src/main/java/demo/banner/BannerController.kt",
            "Do not combine messagesFlow and isPrivateMode independently; consume atomic messagesSnapshotFlow.",
            line=3,
            before_text=before_code,
            after_text=after_code,
            author_reply="Switched BannerController to collect messagesSnapshotFlow atomically.",
            symbol="BannerController.observe",
            completed_at="2026-12-28T10:00:00Z",
        )
        ing = ingest_preference_pairs(
            self.store,
            self.ws,
            {"schema": PREFERENCE_PAIR_BATCH_SCHEMA, "pairs": [pair]},
        )
        self.assertEqual(ing["ingested"], 1)
        self.assertEqual(ing["with_code_contrast"], 1)
        self.assertEqual(ing["modules_touched"], [":features:banner"])

        # Verify secret redaction in stored SQLite row
        stored_body = self.store.db.execute(
            "SELECT body FROM repo_preference_pairs WHERE workspace=? AND pair_id=?",
            (self.ws, pair["pair_id"]),
        ).fetchone()["body"]
        self.assertNotIn("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", stored_body)
        self.assertIn("messagesSnapshotFlow", stored_body)

        # 2. Ingest an ADO PR with an author reply and backfill into preference pairs
        ado_pr = normalize_ado_pr(
            {
                "pullRequestId": 9002,
                "title": "Keep FeedAssembler focused on assembly",
                "closedDate": "2026-12-28T12:00:00Z",
                "changedFilesSummary": {
                    "secondComparingIteration": 2,
                    "changeEntries": [
                        {"item": {"path": "/features/feed/src/main/java/demo/feed/FeedAssembler.kt"}},
                    ],
                },
            },
            [
                {
                    "id": 55,
                    "status": 2,
                    "threadContext": {
                        "filePath": "/features/feed/src/main/java/demo/feed/FeedAssembler.kt",
                        "rightFileStart": {"line": 4},
                    },
                    "pullRequestThreadContext": {"iterationContext": {"secondComparingIteration": 1}},
                    "comments": [
                        {"author": {"displayName": "Reviewer"}, "commentType": 1,
                         "content": "Move pager state coordination out of FeedAssembler into a dedicated helper file."},
                        {"author": {"displayName": "Author"}, "commentType": 1,
                         "content": "Extracted FeedPagerCoordinator.kt so FeedAssembler only assembles layout."},
                    ],
                }
            ],
        )
        self.assertIn("author_reply", ado_pr["comments"][0])
        ingest_review_batch(self.store, self.ws, {"schema": REVIEW_BATCH_SCHEMA, "reviews": [ado_pr]})
        bf = backfill_preference_pairs_from_reviews(self.store, self.ws)
        self.assertEqual(bf["ingested"], 1)
        self.assertEqual(bf["modules_touched"], [":features:feed"])

        # 3. Querying for banner ranks the banner code-contrast pair #1
        hits = query_preference_pairs(
            self.store,
            self.ws,
            goal="observe private chat messages in banner controller",
            module=":features:banner",
            limit=4,
        )
        self.assertTrue(hits)
        self.assertEqual(hits[0]["pair_id"], pair["pair_id"])
        self.assertIn("messagesSnapshotFlow", hits[0]["chosen_snippet"])

        # 4. Pre-submission review_checklist surfaces the DPO preference pair automatically!
        chk = build_review_checklist(
            self.store,
            self.ws,
            ["features/banner/src/main/java/demo/banner/BannerController.kt"],
            diff_text="+combine(session.messagesFlow, session.isPrivateMode) { m, p -> m }\n",
            cwd=self.repo,
            max_items=16,
        )
        self.assertTrue(
            any(it["source"] == "DPO_PREFERENCE_PAIR" and it["ref_id"] == pair["pair_id"] for it in chk["items"]),
            f"Expected DPO_PREFERENCE_PAIR in checklist, got: {[it['source'] for it in chk['items']]}",
        )

    def test_pre_coding_brief_cli_mcp_and_non_code_workspace(self):
        sync_repo(self.store, self.ws)
        pair_file = self.root / "pairs.json"
        pair = extract_dpo_pair_from_hunks(
            "gh-pr-42",
            "features/banner/src/main/java/demo/banner/BannerController.kt",
            "Prefer atomic snapshot observation over combining two independent StateFlows.",
            rejected_snippet="combine(messagesFlow, isPrivateMode)",
            chosen_snippet="messagesSnapshotFlow.collect { ... }",
        )
        pair["approved"] = True  # Untrusted input field MUST NOT spoof human_approved without explicit approve=True!
        pair_file.write_text(
            json.dumps({"schema": PREFERENCE_PAIR_BATCH_SCHEMA, "pairs": [pair]}),
            encoding="utf-8",
        )

        p = parser()
        ing = dispatch(self.store, p.parse_args(["repo-prior", "ingest-pairs", "--workspace", self.ws, "--file", str(pair_file)]))
        self.assertEqual(ing["ingested"], 1)

        brief = dispatch(self.store, p.parse_args([
            "repo-prior", "brief", "--workspace", self.ws,
            "--module", ":features:banner",
            "--goal", "Add upsell banner observing private chat messages",
        ]))
        self.assertEqual(brief["schema"], PRE_CODING_BRIEF_SCHEMA)
        self.assertIn("untrusted repository data", brief["trust_notice"])
        self.assertLessEqual(len(canonical(brief).encode("utf-8")), MAX_PACKET_BYTES)
        self.assertEqual(brief["module_priors"][0]["module_key"], ":features:banner")
        self.assertEqual(brief["in_context_dpo_pairs"][0]["pair_id"], pair["pair_id"])
        self.assertEqual(brief["in_context_dpo_pairs"][0]["trust_status"], "observed_review")
        self.assertTrue(brief["design_directives"])

        # MCP local_repo_brief returns the same structured pre-coding brief
        mcp_out = respond(self.store, {
            "method": "tools/call",
            "params": {
                "name": "local_repo_brief",
                "arguments": {
                    "workspace": self.ws,
                    "module": ":features:banner",
                    "goal": "Add upsell banner observing private chat messages",
                },
            },
        })
        mcp_brief = json.loads(mcp_out["content"][0]["text"])
        self.assertEqual(mcp_brief["schema"], PRE_CODING_BRIEF_SCHEMA)
        self.assertEqual(mcp_brief["in_context_dpo_pairs"][0]["pair_id"], pair["pair_id"])

        # Non-code workspace (documents/specs only, no Gradle/code manifests) works seamlessly!
        doc_repo = self.root / "specs"
        _write(doc_repo / "rfcs/auth-rfc.md", "# Auth RFC\n\nAll specs require Threat Model and Rollback sections.\n")
        doc_ws = "team/specs"
        self.store.register(doc_ws, doc_repo, "generic")
        authorize(self.store, [doc_ws], True)
        doc_pair = extract_dpo_pair_from_hunks(
            "doc-rev-7",
            "rfcs/auth-rfc.md",
            "Always include an explicit Rollback Strategy table before publishing an RFC.",
            rejected_snippet="## Rollout\nShip to 100%.",
            chosen_snippet="## Rollout & Rollback\n| Ring | Kill Switch |\n|---|---|\n| Dogfood | FlagOff |",
        )
        ingest_preference_pairs(self.store, doc_ws, {"schema": PREFERENCE_PAIR_BATCH_SCHEMA, "pairs": [doc_pair]})
        doc_brief = build_pre_coding_brief(
            self.store, doc_ws, goal="Draft a new RFC for token refresh", target_files=["rfcs/token-rfc.md"],
        )
        self.assertEqual(doc_brief["schema"], PRE_CODING_BRIEF_SCHEMA)
        self.assertEqual(doc_brief["in_context_dpo_pairs"][0]["pair_id"], doc_pair["pair_id"])

    def test_brief_budget_preserves_dpo_pairs_over_secondary_module_bloat(self):
        sync_repo(self.store, self.ws)
        # Inflate stored module priors to simulate large real-world modules (>5KB each)
        for mod_key in (":features:banner", ":features:feed"):
            row = self.store.db.execute(
                "SELECT body FROM repo_module_priors WHERE workspace=? AND module_key=?",
                (self.ws, mod_key),
            ).fetchone()
            card = json.loads(row["body"])
            card["governing_norms"] = [
                {"path": f"docs/norm_{i}.md", "title": f"Norm {i}", "clauses": [{"line": i, "text": "x" * 700}]}
                for i in range(6)
            ]
            card["verified_memos"] = [
                {"id": f"m-{i}", "workspace": self.ws, "title": f"Memo {i}", "rule": "r" * 400}
                for i in range(6)
            ]
            with self.store.transaction():
                self.store.db.execute(
                    "UPDATE repo_module_priors SET body=? WHERE workspace=? AND module_key=?",
                    (canonical(card), self.ws, mod_key),
                )

        # Ingest 4 real code-contrast DPO pairs in :features:banner
        pairs = [
            extract_dpo_pair_from_hunks(
                f"ado-pr-910{i}",
                "features/banner/src/main/java/demo/banner/BannerController.kt",
                f"BannerController rule {i}: consume atomic messagesSnapshotFlow instead of independent streams.",
                rejected_snippet=f"// rejected variant {i}\ncombine(messagesFlow, isPrivateMode) {{ a, b -> handle{i}(a, b) }}",
                chosen_snippet=f"// chosen variant {i}\nsession.messagesSnapshotFlow().collect {{ snap -> handle{i}(snap) }}",
                completed_at=f"2026-12-28T1{i}:00:00Z",
            )
            for i in range(4)
        ]
        ingest_preference_pairs(self.store, self.ws, {"schema": PREFERENCE_PAIR_BATCH_SCHEMA, "pairs": pairs})

        brief = build_pre_coding_brief(
            self.store,
            self.ws,
            module=":features:banner",
            goal="BannerController messagesSnapshotFlow private chat handling",
            max_pairs=4,
            max_modules=2,
        )
        self.assertLessEqual(len(canonical(brief).encode("utf-8")), MAX_PACKET_BYTES)
        # Secondary module prior is dropped before DPO pairs so all 4 target-module DPO pairs survive!
        self.assertEqual(len(brief["module_priors"]), 1)
        self.assertEqual(brief["module_priors"][0]["module_key"], ":features:banner")
        self.assertGreaterEqual(len(brief["in_context_dpo_pairs"]), 3)
        self.assertTrue(any(f"Inspect {len(brief['in_context_dpo_pairs'])} historical contrast" in d
                            for d in brief["design_directives"]))

    def test_pr50_subdomain_ranking_one_hop_contracts_auto_hooks_and_dream_sync(self):
        import subprocess
        from local_learning_runtime.clients import hook
        from local_learning_runtime.dream import dream_pass
        from local_learning_runtime.repo_full_graph import find_one_hop_callee_and_impl_contracts

        # Add 2 distinct sub-domains inside :core + a same-module UseCase callee + an interface with 2 concrete impls
        _write(
            self.repo / "core/src/main/java/demo/core/features/menu/MenuUseCase.kt",
            "package demo.core.features.menu\n"
            "class MenuUseCase { fun loadHistory(): Any = Unit }\n",
        )
        _write(
            self.repo / "core/src/main/java/demo/core/features/menu/MenuViewModel.kt",
            "package demo.core.features.menu\n"
            "import demo.core.SessionContract\n"
            "class MenuViewModel(private val uc: MenuUseCase, private val s: SessionContract) {\n"
            "    fun refresh() { uc.loadHistory(); s.messagesSnapshotFlow() }\n"
            "}\n",
        )
        _write(
            self.repo / "core/src/main/java/demo/core/features/handoff/HandoffCoordinator.kt",
            "package demo.core.features.handoff\n"
            "class HandoffCoordinator { fun handoff() = Unit }\n",
        )
        _write(
            self.repo / "core/src/main/java/demo/core/ImplA.kt",
            "package demo.core\nclass ImplA : SessionContract { override fun messagesSnapshotFlow() = Unit; override fun commitLock() = Unit }\n",
        )
        _write(
            self.repo / "core/src/main/java/demo/core/ImplB.kt",
            "package demo.core\nclass ImplB : SessionContract { override fun messagesSnapshotFlow() = Unit; override fun commitLock() = Unit }\n",
        )
        # Initialize git repo so subagentStart / git commit hooks detect dirty worktree
        subprocess.run(["git", "init", "-q"], cwd=str(self.repo), check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(self.repo), check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(self.repo), check=True)
        subprocess.run(["git", "add", "-A"], cwd=str(self.repo), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(self.repo), check=True)

        sync_repo(self.store, self.ws)

        # 1. Sub-domain precision inside megamodule :core (menu pair MUST beat handoff pair!)
        menu_pair = extract_dpo_pair_from_hunks(
            "ado-pr-9201",
            "core/src/main/java/demo/core/features/menu/MenuViewModel.kt",
            "Clear refreshNotice when account switches in menu.",
            rejected_snippet="fun reset() { paginationState = Loaded }",
            chosen_snippet="fun reset() { refreshNotice = null; paginationState = Loaded }",
            completed_at="2026-12-20T00:00:00Z",
        )
        handoff_pair = extract_dpo_pair_from_hunks(
            "ado-pr-9202",
            "core/src/main/java/demo/core/features/handoff/HandoffCoordinator.kt",
            "Preserve handoff token on handoff retry.",
            rejected_snippet="fun handoff() { token = null }",
            chosen_snippet="fun handoff() { keepToken() }",
            completed_at="2026-12-28T00:00:00Z",
        )
        ingest_preference_pairs(
            self.store, self.ws,
            {"schema": PREFERENCE_PAIR_BATCH_SCHEMA, "pairs": [menu_pair, handoff_pair]},
        )
        ranked = query_preference_pairs(
            self.store, self.ws,
            goal="Update menu history refresh handling",
            module=":core",
            target_files=["core/src/main/java/demo/core/features/menu/MenuViewModel.kt"],
            limit=4,
        )
        self.assertEqual(ranked[0]["pair_id"], menu_pair["pair_id"])
        self.assertTrue(
            "exact_subdomain" in ranked[0]["match_reasons"] or "subdomain" in ranked[0]["match_reasons"],
            f"Expected subdomain match reason, got: {ranked[0]['match_reasons']}",
        )

        # 2. 1-hop same-module callees (MenuUseCase) & multi-impl referenced interface (SessionContract -> ImplA, ImplB)
        one_hop = find_one_hop_callee_and_impl_contracts(
            self.store, self.ws,
            ["core/src/main/java/demo/core/features/menu/MenuViewModel.kt"],
        )
        self.assertTrue(
            any("MenuUseCase" in c["target_symbol"] for c in one_hop["same_module_callees"]),
            f"Expected MenuUseCase same-module callee, got: {one_hop}",
        )
        self.assertTrue(
            any(i["short_name"] == "SessionContract" and i["impl_count"] >= 2
                for i in one_hop["referenced_interface_impls"]),
            f"Expected SessionContract with >=2 impls, got: {one_hop}",
        )
        chk = build_review_checklist(
            self.store, self.ws,
            ["core/src/main/java/demo/core/features/menu/MenuViewModel.kt"],
            diff_text="+fun refresh() { uc.loadHistory() }\n",
            cwd=self.repo,
            max_items=16,
        )
        self.assertTrue(any(it["source"] == "ONE_HOP_CONTRACT" for it in chk["items"]))

        # 3. L4 Automatic Hook Injection: first view on :core injects pre_coding_brief; second view does NOT re-spam!
        sid = "pr50-hook-session"
        menu_file = str(self.repo / "core/src/main/java/demo/core/features/menu/MenuViewModel.kt")
        hook(self.store, "copilot", "userPromptSubmitted", {
            "sessionId": sid, "cwd": str(self.repo), "prompt": "Fix menu history refresh notice", "timestamp": 1,
        })
        first_view = hook(self.store, "copilot", "postToolUse", {
            "sessionId": sid, "cwd": str(self.repo), "timestamp": 2,
            "toolName": "view", "toolArgs": {"path": menu_file},
            "toolResult": {"resultType": "success", "textResultForLlm": "class MenuViewModel"},
        })
        first_ctx = json.loads(first_view["additionalContext"])
        self.assertIn("pre_coding_brief", first_ctx)
        self.assertEqual(first_ctx["pre_coding_brief"]["module"], ":core")
        self.assertTrue(first_ctx["pre_coding_brief"]["in_context_dpo_pairs"])

        second_view = hook(self.store, "copilot", "postToolUse", {
            "sessionId": sid, "cwd": str(self.repo), "timestamp": 3,
            "toolName": "view", "toolArgs": {"path": menu_file},
            "toolResult": {"resultType": "success", "textResultForLlm": "class MenuViewModel"},
        })
        self.assertNotIn("pre_coding_brief", json.dumps(second_view))

        # Dirty the file -> subagentStart (rubber-duck) and git commit postToolUse auto-inject review_checklist!
        _write(
            self.repo / "core/src/main/java/demo/core/features/menu/MenuViewModel.kt",
            "package demo.core.features.menu\n"
            "import demo.core.SessionContract\n"
            "class MenuViewModel(private val uc: MenuUseCase, private val s: SessionContract) {\n"
            "    fun refresh() { uc.loadHistory(); s.messagesSnapshotFlow(); s.commitLock() }\n"
            "}\n",
        )
        sub_out = hook(self.store, "copilot", "subagentStart", {
            "sessionId": sid, "cwd": str(self.repo), "timestamp": 4,
            "agentName": "rubber-duck", "agentDescription": "Review menu diff",
        })
        sub_ctx = json.loads(sub_out["additionalContext"])
        self.assertIn("review_checklist", sub_ctx)
        self.assertTrue(sub_ctx["review_checklist"]["items"])

        git_out = hook(self.store, "copilot", "postToolUse", {
            "sessionId": sid, "cwd": str(self.repo), "timestamp": 5,
            "toolName": "bash", "toolArgs": {"command": "git commit -m 'test'"},
            "toolResult": {"resultType": "success", "textResultForLlm": "ok"},
        })
        git_ctx = json.loads(git_out["additionalContext"])
        self.assertIn("review_checklist", git_ctx)

        # 4. L5 dream_pass dry-run vs apply incremental repo graph + prior sync
        dry = dream_pass(self.store, self.ws, apply=False)
        self.assertEqual(dry["repo_graph_refresh"]["status"], "DRY_RUN_READY")
        applied = dream_pass(self.store, self.ws, apply=True, approve=True)
        self.assertEqual(applied["repo_graph_refresh"]["status"], "SYNCED")
        self.assertGreaterEqual(applied["repo_graph_refresh"]["parsed_new"], 1)
        self.assertGreaterEqual(applied["repo_graph_refresh"]["priors_synthesized"], 1)


if __name__ == "__main__":
    unittest.main()
