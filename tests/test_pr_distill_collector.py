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

    def test_git_show_disables_gvfs_and_distill_uses_remote_fallback_with_deadline(self):
        import time
        from unittest.mock import patch
        from local_learning_runtime.pr_distill_collector import _git_show_file, distill_fetched_prs

        seen_cmd = {}

        def fake_run(cmd, **kwargs):
            seen_cmd["argv"] = cmd
            seen_cmd["env"] = kwargs.get("env", {})
            return subprocess.CompletedProcess(cmd, 128, stdout=b"", stderr=b"missing")

        with patch("local_learning_runtime.pr_distill_collector.subprocess.run", side_effect=fake_run):
            text, ok = _git_show_file(self.mono, "deadbeef1234", "sdk/Sources/Core/BillingClient.swift")
        self.assertFalse(ok)
        self.assertEqual(text, "")
        self.assertIn("core.usegvfshelper=false", seen_cmd["argv"])
        self.assertIn("core.gvfs=0", seen_cmd["argv"])
        self.assertEqual(seen_cmd["env"].get("GIT_NO_LAZY_FETCH"), "1")
        self.assertEqual(seen_cmd["env"].get("GIT_TERMINAL_PROMPT"), "0")

        # Remote fallback hydrates uncached partial-clone SHAs with full before/after contrast.
        before_sha = "1111111111111111111111111111111111111111"
        after_sha = "2222222222222222222222222222222222222222"
        remote_blobs = {
            (before_sha, "sdk/Sources/Core/BillingClient.swift"): (
                "public final class BillingClient {\n    public func fetch() -> Int {\n        return DispatchQueue.main.sync { 1 }\n    }\n}\n",
                True,
            ),
            (after_sha, "sdk/Sources/Core/BillingClient.swift"): (
                "public final class BillingClient {\n    public func fetch() async -> Int {\n        return await MainActor.run { 1 }\n    }\n}\n",
                True,
            ),
        }

        def make_pr(pr_id: str, completed_at: str):
            return {
                "pr_id": pr_id,
                "completed_at": completed_at,
                "comment_before_shas": {"c1": before_sha},
                "after_sha": after_sha,
                "normalized": {
                    "review_id": f"ado-pr-{pr_id}",
                    "completed_at": completed_at,
                    "comments": [{
                        "id": "c1",
                        "author_kind": "human",
                        "status": "fixed",
                        "path": "Sources/Core/BillingClient.swift",
                        "line": 3,
                        "text": "Avoid DispatchQueue.main.sync inside BillingClient.fetch; use MainActor.run asynchronously.",
                        "caused_edit": True,
                    }],
                },
                "diff_hunks": {},
            }

        res_remote = distill_fetched_prs(
            self.store,
            "demo-sdk/ios",
            [make_pr("201", "2026-12-30T10:00:00Z")],
            git_root=self.mono,
            path_prefix="sdk",
            apply=True,
            remote_file_fetcher=lambda sha, rel, dl: remote_blobs.get((sha, rel), ("", False)),
            deadline=time.monotonic() + 30,
        )
        self.assertEqual(res_remote["processed_pr_ids"], ["201"])
        self.assertEqual(res_remote["incomplete_pr_ids"], [])
        self.assertEqual(res_remote["with_code_contrast"], 1)

        # Deadline hit after PR #1 preserves PR #1 progress and leaves PR #2 retryable in incomplete_pr_ids.
        calls = {"n": 0}
        base_t = time.monotonic()
        fake_now = {"t": base_t}

        def slowing_fetcher(sha, rel, dl):
            calls["n"] += 1
            if calls["n"] >= 3:
                fake_now["t"] = base_t + 999.0
            return remote_blobs.get((sha, rel), ("", False))

        with patch("local_learning_runtime.pr_distill_collector.time.monotonic", side_effect=lambda: fake_now["t"]):
            res_dl = distill_fetched_prs(
                self.store,
                "demo-sdk/ios",
                [make_pr("202", "2026-12-30T11:00:00Z"), make_pr("203", "2026-12-30T12:00:00Z")],
                git_root=self.mono,
                path_prefix="sdk",
                apply=False,
                remote_file_fetcher=slowing_fetcher,
                deadline=base_t + 10.0,
            )
        self.assertEqual(res_dl["processed_pr_ids"], ["202"])
        self.assertEqual(res_dl["incomplete_pr_ids"], ["203"])
        self.assertEqual(res_dl["distilled_pairs"], 1)

    def test_ado_path_scoped_discovery_uses_commits_pullrequestquery_and_marks_zero_comment_prs(self):
        from unittest.mock import patch
        from local_learning_runtime.pr_distill_collector import _fetch_ado_merged_prs

        meta = {
            "provider": "ado",
            "git_root": str(self.mono),
            "org_url": "https://dev.azure.com/contoso",
            "project": "CoreProj",
            "repo_name": "MonoRepo",
            "repo_slug": "contoso/CoreProj/MonoRepo",
            "path_prefix": "sdk",
        }
        seen_urls = []

        def fake_http(url, token, *, method="GET", body=None, timeout=20):
            seen_urls.append((method, url))
            if "/commits?" in url:
                self.assertIn("searchCriteria.itemPath=%2Fsdk", url)
                return {"value": [{"commitId": "aaaa1111"}, {"commitId": "bbbb2222"}]}, None, ""
            if "/pullrequestquery?" in url:
                self.assertEqual(method, "POST")
                return {
                    "results": [{
                        "aaaa1111": [{
                            "pullRequestId": 501,
                            "status": "completed",
                            "closedDate": "2026-12-30T12:00:00Z",
                            "lastMergeCommit": {"commitId": "aaaa1111"},
                        }],
                        "bbbb2222": [{
                            "pullRequestId": 502,
                            "status": "completed",
                            "closedDate": "2026-12-30T11:00:00Z",
                            "lastMergeCommit": {"commitId": "bbbb2222"},
                        }],
                    }]
                }, None, ""
            if "/pullRequests/501/threads?" in url:
                # Zero-comment PR on sdk -> marked processed without wasting /iterations call!
                return {"value": []}, None, ""
            if "/pullRequests/502/threads?" in url:
                return {
                    "value": [{
                        "id": 9,
                        "status": "fixed",
                        "threadContext": {"filePath": "/sdk/Sources/Core/BillingClient.swift", "rightFileStart": {"line": 3}},
                        "pullRequestThreadContext": {"iterationContext": {"secondComparingIteration": 1}},
                        "comments": [{
                            "id": 1,
                            "commentType": "text",
                            "author": {"displayName": "Reviewer"},
                            "content": "Avoid DispatchQueue.main.sync in BillingClient.",
                        }],
                    }]
                }, None, ""
            if "/pullRequests/502/iterations?" in url:
                return {"value": [
                    {"id": 1, "sourceRefCommit": {"commitId": "cccc3333"}},
                    {"id": 2, "sourceRefCommit": {"commitId": "dddd4444"}},
                ]}, None, ""
            raise AssertionError(f"Unexpected ADO URL: {method} {url}")

        with patch("local_learning_runtime.pr_distill_collector.shutil.which", return_value="/usr/local/bin/az"), \
             patch("local_learning_runtime.pr_distill_collector._ado_http_json", side_effect=fake_http):
            collected, err_code, err_msg = _fetch_ado_merged_prs(
                meta,
                path_prefix="sdk",
                processed_ids=set(),
                max_prs=5,
                ado_token="test-token-value-1234567890",
            )

        self.assertIsNone(err_code, err_msg)
        self.assertEqual([item["pr_id"] for item in collected], ["501", "502"])
        self.assertEqual(collected[0]["normalized"]["comments"], [])
        self.assertEqual(collected[1]["comment_before_shas"], {"9": "cccc3333"})
        # Verify zero-comment PR #501 did NOT trigger /iterations, and full-repo pagination was NOT called.
        self.assertFalse(any("/pullRequests/501/iterations" in u for _, u in seen_urls))
        self.assertFalse(any("searchCriteria.status=completed" in u for _, u in seen_urls))

        # Verify ADO HTTP helper rejects non-HTTPS and non-ADO host URLs before sending Bearer token.
        from local_learning_runtime.pr_distill_collector import _ado_http_json
        _, err_http, _ = _ado_http_json("http://dev.azure.com/contoso/proj", "secret-token")
        self.assertEqual(err_http, "FETCH_ERROR")
        _, err_host, _ = _ado_http_json("https://evil.example.com/dev.azure.com", "secret-token")
        self.assertEqual(err_host, "FETCH_ERROR")


if __name__ == "__main__":
    unittest.main()
