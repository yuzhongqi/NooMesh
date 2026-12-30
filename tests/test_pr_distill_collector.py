import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.core import RuntimeErrorBase, Store
from local_learning_runtime.learning import authorize
from local_learning_runtime.pr_distill_collector import (
    detect_pr_provider,
    disable_pr_collector,
    enable_pr_collector,
    pr_collector_status,
    run_pr_collector,
)
from local_learning_runtime.repo_full_graph import sync_repo
from local_learning_runtime.repo_post_training import query_preference_pairs


class PrDistillCollectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mono = self.root / "mono"
        self.mono.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(self.mono), check=True)
        subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=str(self.mono), check=True)
        subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(self.mono), check=True)
        subprocess.run(["git", "remote", "add", "origin", "https://github.com/acme/demo-kit.git"], cwd=str(self.mono), check=True)

        self.sub = self.mono / "sdk"
        self.sub.mkdir()
        self._write("sdk/Package.swift", 'let p = Package(name: "Demo", targets: [.target(name: "Core")])\n')
        self._write(
            "sdk/Sources/Core/BillingClient.swift",
            "public final class BillingClient {\n    public func fetch() -> Int {\n        return DispatchQueue.main.sync { 1 }\n    }\n}\n",
        )
        subprocess.run(["git", "add", "."], cwd=str(self.mono), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=str(self.mono), check=True)
        self.sha_before = subprocess.check_output(
            ["git", "-C", str(self.mono), "rev-parse", "HEAD"], text=True,
        ).strip()

        self._write(
            "sdk/Sources/Core/BillingClient.swift",
            "public final class BillingClient {\n    public func fetch() async -> Int {\n        return await MainActor.run { 1 }\n    }\n}\n",
        )
        subprocess.run(["git", "add", "."], cwd=str(self.mono), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "fix: avoid DispatchQueue.main.sync"], cwd=str(self.mono), check=True)
        self.sha_after = subprocess.check_output(
            ["git", "-C", str(self.mono), "rev-parse", "HEAD"], text=True,
        ).strip()

        self.store = Store(self.root / "state")
        self.store.register("demo-sdk/ios", self.sub, "ios")
        authorize(self.store, ["demo-sdk/ios"], True)
        sync_repo(self.store, "demo-sdk/ios")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _write(self, rel: str, content: str) -> Path:
        p = self.mono / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def test_remote_auto_detection_supports_github_and_ado_with_monorepo_prefix(self):
        gh_meta = detect_pr_provider(self.sub)
        self.assertEqual(gh_meta["provider"], "github")
        self.assertEqual(gh_meta["repo_slug"], "acme/demo-kit")
        self.assertEqual(gh_meta["path_prefix"], "sdk")

        subprocess.run(
            ["git", "-C", str(self.mono), "remote", "set-url", "origin", "https://dev.azure.com/contoso/CoreProj/_git/MonoRepo"],
            check=True,
        )
        ado_meta = detect_pr_provider(self.sub)
        self.assertEqual(ado_meta["provider"], "ado")
        self.assertEqual(ado_meta["org_url"], "https://dev.azure.com/contoso")
        self.assertEqual(ado_meta["project"], "CoreProj")
        self.assertEqual(ado_meta["repo_name"], "MonoRepo")
        self.assertEqual(ado_meta["path_prefix"], "sdk")

    def test_incremental_collection_extracts_real_git_hunks_is_idempotent_and_degrades_offline(self):
        pr_101 = {
            "pr_id": "101",
            "completed_at": "2026-12-01T10:00:00Z",
            "comment_before_shas": {"c1": self.sha_before},
            "after_sha": self.sha_after,
            "normalized": {
                "review_id": "gh-pr-101",
                "completed_at": "2026-12-01T10:00:00Z",
                "comments": [
                    {
                        "id": "c1",
                        "author_kind": "human",
                        "status": "fixed",
                        "path": "Sources/Core/BillingClient.swift",
                        "line": 3,
                        "text": "Do not call DispatchQueue.main.sync inside BillingClient.fetch; use MainActor.run asynchronously to prevent deadlocks.",
                        "caused_edit": True,
                        "author_reply": "Switched to async MainActor.run.",
                    },
                    {
                        "id": "c2",
                        "author_kind": "bot_noise",
                        "status": "fixed",
                        "path": "Sources/Core/BillingClient.swift",
                        "line": 1,
                        "text": "Build succeeded on CI.",
                        "caused_edit": True,
                    },
                ],
            },
            "diff_hunks": {},
        }
        # PR #102: squashed commit where reviewed SHA is unavailable -> diff_hunk gives REJECTED code ONLY,
        # while merged commit `after_sha` supplies the FIXED (`chosen`) code (never inverted!).
        pr_102 = {
            "pr_id": "102",
            "completed_at": "2026-12-02T10:00:00Z",
            "comment_before_shas": {},
            "after_sha": self.sha_after,
            "normalized": {
                "review_id": "gh-pr-102",
                "completed_at": "2026-12-02T10:00:00Z",
                "comments": [{
                    "id": "c9",
                    "author_kind": "human",
                    "status": "fixed",
                    "path": "Sources/Core/BillingClient.swift",
                    "line": 3,
                    "text": "Avoid force unwrapping optional billing payloads; return async MainActor result cleanly.",
                    "caused_edit": True,
                }],
            },
            "diff_hunks": {
                "c9": "@@ -1,3 +1,3 @@\n-let old = 0\n+return payload!\n",
            },
        }
        # PR #103: missing unhydrated blob must remain retryable (status=PARTIAL, NOT marked processed in cursor!)
        pr_103 = {
            "pr_id": "103",
            "completed_at": "2026-12-03T10:00:00Z",
            "comment_before_shas": {"c10": "deadbeef1234567890"},
            "after_sha": self.sha_after,
            "normalized": {
                "review_id": "gh-pr-103",
                "completed_at": "2026-12-03T10:00:00Z",
                "comments": [{
                    "id": "c10",
                    "author_kind": "human",
                    "status": "fixed",
                    "path": "Sources/Core/BillingClient.swift",
                    "line": 3,
                    "text": "Avoid blocking call on BillingClient during initialization.",
                    "caused_edit": True,
                }],
            },
            "diff_hunks": {},
        }

        feed = [pr_101]

        def fake_fetcher(meta, *, path_prefix, processed_ids, max_prs):
            return [p for p in feed if p["pr_id"] not in processed_ids][:max_prs], None, ""

        # Run 1: distills PR #101 with exact reviewed-commit vs post-fix commit contrast + auto-anchored symbol
        r1 = run_pr_collector(self.store, "demo-sdk/ios", fetcher=fake_fetcher)
        self.assertEqual(r1["status"], "OK")
        self.assertEqual(r1["scanned_prs"], 1)
        self.assertEqual(r1["distilled_pairs"], 1)
        self.assertEqual(r1["with_code_contrast"], 1)
        hits = query_preference_pairs(
            self.store, "demo-sdk/ios",
            goal="BillingClient fetch DispatchQueue deadlock",
            target_files=["Sources/Core/BillingClient.swift"],
        )
        self.assertEqual(len(hits), 1)
        self.assertIn("DispatchQueue.main.sync", hits[0]["rejected_snippet"])
        self.assertIn("MainActor.run", hits[0]["chosen_snippet"])
        self.assertEqual(hits[0]["symbol"], "fetch")

        # Run 2 (same feed): idempotent -> 0 new PRs scanned
        r2 = run_pr_collector(self.store, "demo-sdk/ios", fetcher=fake_fetcher)
        self.assertEqual(r2["scanned_prs"], 0)
        self.assertEqual(r2["distilled_pairs"], 0)

        # Run 3 (PR #102 with squashed diff_hunk fallback): diff_hunk `+` line is REJECTED, merged code is CHOSEN!
        feed.append(pr_102)
        r3 = run_pr_collector(self.store, "demo-sdk/ios", fetcher=fake_fetcher)
        self.assertEqual(r3["scanned_prs"], 1)
        self.assertEqual(r3["distilled_pairs"], 1)
        self.assertEqual(r3["with_code_contrast"], 1)
        p102_hits = query_preference_pairs(
            self.store, "demo-sdk/ios",
            goal="force unwrapping optional billing payloads",
            target_files=["Sources/Core/BillingClient.swift"],
        )
        p102 = next(h for h in p102_hits if h["source_review_id"] == "gh-pr-102")
        self.assertIn("payload!", p102["rejected_snippet"])
        self.assertIn("MainActor.run", p102["chosen_snippet"])

        # Run 4 (PR #103 with unhydrated/missing commit): marked incomplete & NOT saved in cursor processed_ids!
        feed.append(pr_103)
        r4 = run_pr_collector(self.store, "demo-sdk/ios", fetcher=fake_fetcher)
        self.assertEqual(r4["status"], "PARTIAL")
        self.assertEqual(r4["incomplete_pr_ids"], ["103"])
        st_mid = pr_collector_status(self.store, "demo-sdk/ios")
        self.assertEqual(st_mid["cursors"][0]["processed_count"], 2)

        # Offline graceful degradation preserves existing cursor without throwing
        def offline_fetcher(meta, *, path_prefix, processed_ids, max_prs):
            return [], "SKIPPED_OFFLINE", "network unreachable"

        r_off = run_pr_collector(self.store, "demo-sdk/ios", fetcher=offline_fetcher)
        self.assertEqual(r_off["status"], "SKIPPED_OFFLINE")
        st = pr_collector_status(self.store, "demo-sdk/ios")
        self.assertEqual(st["cursors"][0]["processed_count"], 2)

        # Verify `-m local_learning_runtime.pr_distill_collector` packaging-safe argv + slurp helper
        from local_learning_runtime.pr_distill_collector import _flatten_slurped_pages
        self.assertEqual(len(_flatten_slurped_pages([[{"id": 1}, {"id": 2}], [{"id": 3}]])), 3)

    def test_enable_disable_and_cli_require_explicit_approval(self):
        with self.assertRaisesRegex(RuntimeErrorBase, "approval"):
            enable_pr_collector(self.store, "demo-sdk/ios", approve=False)

        en_args = parser().parse_args([
            "--home", str(self.store.home),
            "pr-collector", "enable", "--workspace", "demo-sdk/ios", "--max-prs", "10", "--approve",
        ])
        en_res = dispatch(self.store, en_args)
        self.assertEqual(en_res["status"], "ENABLED")
        self.assertEqual(en_res["provider"], "github")
        self.assertEqual(en_res["path_prefix"], "sdk")
        self.assertIn("local_learning_runtime.pr_distill_collector", en_res["collector"]["argv"])

        st_args = parser().parse_args([
            "--home", str(self.store.home),
            "pr-collector", "status", "--workspace", "demo-sdk/ios",
        ])
        st_res = dispatch(self.store, st_args)
        self.assertEqual(len(st_res["enabled_collectors"]), 1)

        dis_res = disable_pr_collector(self.store, "demo-sdk/ios", approve=True)
        self.assertEqual(dis_res["status"], "DISABLED")
        self.assertEqual(len(pr_collector_status(self.store, "demo-sdk/ios")["enabled_collectors"]), 0)


if __name__ == "__main__":
    unittest.main()
