import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.chat_scope import link_pull_request
from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.clients import hook
from local_learning_runtime.core import Store
from local_learning_runtime.learning import authorize
from local_learning_runtime.progress import growth_report, weekly_lines
from local_learning_runtime.repo_full_graph import sync_repo
from local_learning_runtime.repo_post_training import (
    build_pre_coding_brief,
    extract_dpo_pair_from_hunks,
    ingest_preference_pairs,
)
from local_learning_runtime.self_pr_retrospect import (
    list_self_pr_watchlist,
    retrospect_self_pr,
    sweep_self_pr_watchlist,
    watch_self_pull_request,
)


class SelfPrRetrospectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "demo_ios"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(self.repo), check=True)
        subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=str(self.repo), check=True)
        subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(self.repo), check=True)
        subprocess.run(["git", "remote", "add", "origin", "https://github.com/acme/demo-kit.git"], cwd=str(self.repo), check=True)

        self._write("Package.swift", 'let p = Package(name: "Demo", targets: [.target(name: "Core")])\n')
        self._write(
            "Sources/Core/PrivacyObserver.swift",
            "public final class PrivacyObserver {\n    public func subscribe() {\n        NotificationCenter.default.addObserver(forName: UserDefaults.didChangeNotification, object: nil, queue: nil) { _ in }\n    }\n}\n",
        )
        subprocess.run(["git", "add", "."], cwd=str(self.repo), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "first draft PR #77"], cwd=str(self.repo), check=True)
        self.sha_draft = subprocess.check_output(["git", "-C", str(self.repo), "rev-parse", "HEAD"], text=True).strip()

        self.store = Store(self.root / "state")
        self.store.register("demo-ios/ios", self.repo, "ios")
        authorize(self.store, ["demo-ios/ios"], True)
        sync_repo(self.store, "demo-ios/ios")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _write(self, rel: str, content: str) -> Path:
        p = self.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def test_experiment2_auto_watch_self_retrospect_cross_session_injection_and_growth_report(self):
        # 1. Creating/linking a PR in session-1 automatically enrolls PR #77 in self_pr_watchlist with initial_head_sha!
        linked = link_pull_request(self.store, "sess-pr1", "https://github.com/acme/demo-kit/pull/77")
        self.assertEqual(linked["status"], "MATCHED")
        wl = list_self_pr_watchlist(self.store, "demo-ios/ios", status="OPEN_WATCHING")
        self.assertEqual(wl["count"], 1)
        self.assertEqual(wl["items"][0]["pr_number"], 77)
        self.assertEqual(wl["items"][0]["initial_head_sha"], self.sha_draft)

        # Also seed an older team_pr DPO on the same file to verify self_pr_rework outranks team_pr!
        older_team = extract_dpo_pair_from_hunks(
            "gh-pr-10",
            "Sources/Core/PrivacyObserver.swift",
            "Remove observer tokens cleanly in deinit of PrivacyObserver.",
            line=2,
            rejected_snippet="NotificationCenter.default.addObserver(...)",
            chosen_snippet="token = NotificationCenter.default.addObserver(...)",
            origin="team_pr",
            completed_at="2026-12-01T00:00:00Z",
        )
        ingest_preference_pairs(
            self.store, "demo-ios/ios",
            {"schema": "llr.preference_pair_batch.v1", "pairs": [older_team]},
            approve=True,
        )

        # 2. Human reviewer catches wrong notification name -> author pushes fix commit
        self._write(
            "Sources/Core/PrivacyObserver.swift",
            "public final class PrivacyObserver {\n    public func subscribe() {\n        NotificationCenter.default.addObserver(forName: .privacyPolicyRevoked, object: nil, queue: nil) { _ in }\n    }\n}\n",
        )
        subprocess.run(["git", "add", "."], cwd=str(self.repo), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "fix: subscribe to privacyPolicyRevoked"], cwd=str(self.repo), check=True)
        sha_fixed = subprocess.check_output(["git", "-C", str(self.repo), "rev-parse", "HEAD"], text=True).strip()

        pr_state = {"state": "OPEN"}

        def fake_fetcher(meta, *, path_prefix, processed_ids, max_prs, pr_numbers=None):
            return [{
                "pr_id": "77",
                "completed_at": "2026-12-28T12:00:00Z",
                "comment_before_shas": {},
                "after_sha": sha_fixed,
                "state": pr_state["state"],
                "normalized": {
                    "review_id": "gh-pr-77",
                    "completed_at": "2026-12-28T12:00:00Z",
                    "comments": [{
                        "id": "rc-77",
                        "author_kind": "human",
                        "status": "fixed",
                        "path": "Sources/Core/PrivacyObserver.swift",
                        "line": 3,
                        "text": "Subscribe to Notification.Name.privacyPolicyRevoked instead of UserDefaults.didChangeNotification so live revocations fire immediately.",
                        "caused_edit": True,
                        "author_reply": "Switched observer to .privacyPolicyRevoked.",
                    }],
                },
                "diff_hunks": {},
            }], None, ""

        # 3a. Real-time mid-PR retrospective while still OPEN -> distills self_pr_rework & keeps OPEN_WATCHING
        r_mid = retrospect_self_pr(self.store, "demo-ios/ios", 77, after_sha=sha_fixed, fetcher=fake_fetcher)
        self.assertEqual(r_mid["status"], "OK")
        self.assertEqual(r_mid["watchlist_status"], "OPEN_WATCHING")
        self.assertEqual(r_mid["distilled_pairs"], 1)
        self.assertEqual(r_mid["with_code_contrast"], 1)

        # 3b. PR merges -> sweep transitions OPEN_WATCHING -> MERGED_DISTILLED
        pr_state["state"] = "MERGED"
        sw = sweep_self_pr_watchlist(self.store, "demo-ios/ios", fetcher=fake_fetcher)
        self.assertEqual(sw["merged_distilled"], 1)
        wl_done = list_self_pr_watchlist(self.store, "demo-ios/ios", status="MERGED_DISTILLED")
        self.assertEqual(wl_done["count"], 1)

        # 4. EXPERIMENT 2: Brand-new blank session (`fresh-sess-pr2`) reads PrivacyObserver.swift ->
        #    L4 postToolUse hook automatically injects PR #77's `self_pr_rework` lesson FIRST!
        brief = build_pre_coding_brief(
            self.store, "demo-ios/ios",
            goal="Update PrivacyObserver notification handling",
            target_files=["Sources/Core/PrivacyObserver.swift"],
        )
        pairs = brief.get("in_context_dpo_pairs", [])
        self.assertGreaterEqual(len(pairs), 1)
        self.assertEqual(pairs[0]["origin"], "self_pr_rework")
        self.assertIn("UserDefaults.didChangeNotification", pairs[0]["rejected_snippet"])
        self.assertIn("privacyPolicyRevoked", pairs[0]["chosen_snippet"])

        hook_out = hook(
            self.store,
            "copilot",
            "postToolUse",
            {
                "sessionId": "fresh-sess-pr2",
                "cwd": str(self.repo),
                "toolName": "view",
                "toolArgs": {"path": str(self.repo / "Sources/Core/PrivacyObserver.swift")},
                "toolResult": {"resultType": "success"},
            },
        )
        injected_ctx = json.dumps(hook_out, ensure_ascii=False)
        self.assertIn("privacyPolicyRevoked", injected_ctx)

        # 5. Weekly growth_report surfaces convergence metrics & Chinese summary line
        rep = growth_report(self.store, "demo-ios/ios", days=7)
        rework = rep["self_pr_rework"]
        self.assertEqual(rework["retrospected_prs"], 1)
        self.assertEqual(rework["total_rework_comments"], 1)
        self.assertEqual(rework["avg_rework_per_pr"], 1.0)
        self.assertEqual(rework["open_watching"], 0)
        self.assertTrue(any("自 PR 返工复盘" in line for line in weekly_lines(rep)))

        # 6. Repository mismatch is rejected fail-closed
        bad_repo = retrospect_self_pr(
            self.store, "demo-ios/ios", 77, repository="github.com/other/unrelated", fetcher=fake_fetcher,
        )
        self.assertEqual(bad_repo["status"], "REPOSITORY_MISMATCH")

        # 7. Missing blob on merged PR keeps it OPEN_WATCHING (retryable) with status=PARTIAL
        def missing_blob_fetcher(meta, *, path_prefix, processed_ids, max_prs, pr_numbers=None):
            return [{
                "pr_id": "78",
                "completed_at": "2026-12-28T14:00:00Z",
                "comment_before_shas": {"c78": "deadbeef1234567890"},
                "after_sha": sha_fixed,
                "state": "MERGED",
                "normalized": {
                    "review_id": "gh-pr-78",
                    "completed_at": "2026-12-28T14:00:00Z",
                    "comments": [{
                        "id": "c78",
                        "author_kind": "human",
                        "status": "fixed",
                        "path": "Sources/Core/PrivacyObserver.swift",
                        "line": 3,
                        "text": "Ensure observer cleanup runs on main actor during deinit.",
                        "caused_edit": True,
                    }],
                },
                "diff_hunks": {},
            }], None, ""

        watch_self_pull_request(self.store, "demo-ios/ios", "github.com/acme/demo-kit", 78)
        r_part = retrospect_self_pr(self.store, "demo-ios/ios", 78, fetcher=missing_blob_fetcher)
        self.assertEqual(r_part["status"], "PARTIAL")
        self.assertEqual(r_part["watchlist_status"], "OPEN_WATCHING")

    def test_cli_watch_and_expiry_boundary(self):
        w_args = parser().parse_args([
            "--home", str(self.store.home),
            "pr-retrospect", "watch", "--workspace", "demo-ios/ios", "--pr", "88",
        ])
        w_res = dispatch(self.store, w_args)
        self.assertEqual(w_res["added"], 1)
        self.assertEqual(w_res["initial_head_sha"], self.sha_draft)

        # Backdate PR #88 > 30 days -> sweep expires it cleanly
        with self.store.transaction():
            self.store.db.execute(
                "UPDATE self_pr_watchlist SET updated_at='2025-01-01T00:00:00Z' WHERE workspace=? AND pr_number=88",
                ("demo-ios/ios",),
            )
        sw = sweep_self_pr_watchlist(self.store, "demo-ios/ios", fetcher=lambda *a, **k: ([], None, ""))
        self.assertEqual(sw["expired"], 1)
        l_args = parser().parse_args([
            "--home", str(self.store.home),
            "pr-retrospect", "list", "--workspace", "demo-ios/ios", "--status", "EXPIRED",
        ])
        l_res = dispatch(self.store, l_args)
        self.assertEqual(l_res["count"], 1)
        self.assertEqual(l_res["items"][0]["pr_number"], 88)

        # Re-watching an EXPIRED PR reactivates it while preserving its original initial_head_sha!
        re_w = watch_self_pull_request(self.store, "demo-ios/ios", "github.com/acme/demo-kit", 88, initial_head_sha="0" * 40)
        self.assertEqual(re_w["status"], "OPEN_WATCHING")
        self.assertEqual(re_w["reactivated"], 1)
        self.assertEqual(re_w["initial_head_sha"], self.sha_draft)


if __name__ == "__main__":
    unittest.main()
