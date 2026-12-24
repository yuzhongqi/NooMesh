"""Local Git fixtures only. No Git hosting service is contacted."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from local_learning_runtime.core import Store
from local_learning_runtime.learning import authorize
from local_learning_runtime.pr_scope import parse_pull_request, resolve_pull_request


class PullRequestScopeTests(unittest.TestCase):
    url = "https://github.com/Example/Project/pull/21"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = Store(self.root / "private")
        self.addCleanup(self.store.close)
        self.repo = self.checkout("unrelated-name", "git@github.com:Example/Project.git")

    def git(self, repo, *args):
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                        "-c", "commit.gpgsign=false", "-c", "core.hooksPath=disabled", *args],
                       cwd=repo, check=True, capture_output=True)

    def checkout(self, name, remote):
        path = self.root / name
        path.mkdir()
        self.git(path, "init", "-q")
        self.git(path, "remote", "add", "origin", remote)
        return path

    def add(self, workspace, root):
        self.store.register(workspace, root, "generic")
        authorize(self.store, [workspace], True)

    def test_identity_uses_origin_and_rechecks_policy_without_writes(self):
        self.store.register("alpha/generic", self.repo, "generic")
        self.assertIsNone(resolve_pull_request(self.store, self.url)["workspace"])
        self.add("alpha/generic", self.repo)
        before = self.store.db.total_changes
        for remote in ("ssh://git@github.com/example/project.git", "https://github.com/example/project.git",
                       "https://example:placeholder@github.com/example/project.git"):
            self.git(self.repo, "remote", "set-url", "origin", remote)
            with patch.dict(os.environ, GIT_DIR=str(self.root)):
                self.assertEqual(resolve_pull_request(self.store, self.url + "/files?tab=code#details"), {
                    "status": "MATCHED", "workspace": "alpha/generic", "repository": "github.com/example/project",
                    "basis": "pull_request", "number": 21})
        policy = self.store.home / "automation.json"
        policy.write_text(json.dumps(dict(json.loads(policy.read_text()), ignored_workspace_roots=[str(self.repo)])))
        self.assertIsNone(resolve_pull_request(self.store, self.url)["workspace"])
        self.assertEqual(before, self.store.db.total_changes)

    def test_rejects_wrong_origin_and_malformed_requests(self):
        self.add("project/generic", self.repo)
        for url in ("#21", "https://github.com/example/project/issues/21", self.url.replace("Example", "Another"),
                    self.url.replace("github.com", "github.com.invalid"), self.url.replace("21", "21x"),
                    self.url.replace("Example", "Example%2Fhidden"), self.url.replace("github", "name@github"),
                    self.url.replace("github.com", "github.com:8443"), self.url.replace("Project", "ProjectDocs")):
            with self.subTest(url=url):
                self.assertEqual(resolve_pull_request(self.store, url)["status"], "NO_MATCH")
        self.git(self.repo, "remote", "set-url", "origin", "https://elsewhere.invalid/Example/Project.git")
        self.assertIsNone(resolve_pull_request(self.store, self.url)["workspace"])
        self.git(self.repo, "remote", "set-url", "--add", "origin", "https://github.com/Example/Project.git")
        self.assertIsNone(resolve_pull_request(self.store, self.url)["workspace"])

    def test_multiple_clones_require_a_matching_local_target(self):
        self.add("first/generic", self.repo)
        other = self.checkout("another", "https://github.com/example/project.git")
        self.add("second/generic", other)
        self.assertEqual(resolve_pull_request(self.store, self.url)["status"], "AMBIGUOUS")
        self.assertEqual(resolve_pull_request(self.store, self.url, str(other))["workspace"], "second/generic")
        nested = other / "nested"
        nested.mkdir()
        self.git(nested, "init", "-q")
        for target in (nested, self.root, other / "absent", other / ".git" / "config"):
            self.assertIsNone(resolve_pull_request(self.store, self.url, str(target))["workspace"])

    def test_monorepo_subfolder_requires_file_evidence(self):
        sub = self.repo / "module"
        sub.mkdir()
        source = sub / "sample.py"
        source.touch()
        self.add("module/generic", sub)
        for target in (None, str(self.repo), str(sub), "sample.py"):
            self.assertIsNone(resolve_pull_request(self.store, self.url, target)["workspace"])
        self.assertEqual(resolve_pull_request(self.store, self.url, str(source))["workspace"], "module/generic")

    def test_linked_worktree_checks_existing_membership(self):
        self.add("first/generic", self.repo)
        self.git(self.repo, "commit", "--allow-empty", "-m", "initial")
        tree = self.root / "branch"
        self.git(self.repo, "worktree", "add", "--detach", str(tree), "HEAD")
        with patch("local_learning_runtime.discovery._is_temp_or_ephemeral_dir", return_value=False):
            self.assertEqual(resolve_pull_request(self.store, self.url, str(tree))["workspace"], "first/generic")

    def test_azure_https_and_ssh_urls(self):
        self.add("atlas/generic", self.repo)
        url = "https://studio.visualstudio.com/Shared%20App/_git/Atlas/pullrequest/890?_a=files"
        self.assertEqual(parse_pull_request(url), ("dev.azure.com/studio/shared app/_git/atlas", 890))
        for origin in ("https://studio@dev.azure.com/studio/Shared%20App/_git/Atlas",
                       "https://studio.visualstudio.com/DefaultCollection/Shared%20App/_git/Atlas",
                       "git@ssh.dev.azure.com:v3/studio/Shared%20App/Atlas"):
            self.git(self.repo, "remote", "set-url", "origin", origin)
            self.assertEqual(resolve_pull_request(self.store, url)["workspace"], "atlas/generic")
            self.assertIsNone(resolve_pull_request(self.store, url.replace("studio.", "other."))["workspace"])
