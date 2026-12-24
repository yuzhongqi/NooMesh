import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from local_learning_runtime.clients import hook
from local_learning_runtime.core import RuntimeErrorBase, Store
from local_learning_runtime.mcp import respond
from local_learning_runtime.solutions import route
from local_learning_runtime.discovery import discover, observe_active_repo
from local_learning_runtime.learning import authorize, status


class WorktreeDiscoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.main = self.home / "Developer" / "Sample"
        self.link = self.home / ".codex" / "worktrees" / "task" / "Sample"
        self.main.mkdir(parents=True)
        self.link.parent.mkdir(parents=True)
        self.store = Store(self.home / "state")
        self.addCleanup(self.store.close)
        self.store.register("sample/generic", self.main, "generic")
        authorize(self.store, ["sample/generic"], True)
        for args in (("init", "-q"), ("commit", "--allow-empty", "-m", "initial"),
                     ("worktree", "add", "--detach", str(self.link), "HEAD")):
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=disabled", *args],
                           cwd=self.main, capture_output=True, check=True)
        for mock in (patch.object(Path, "home", return_value=self.home),
                     patch("local_learning_runtime.discovery._is_temp_or_ephemeral_dir", return_value=False)):
            mock.start()
            self.addCleanup(mock.stop)

    def test_codex_hook_records_one_task_on_registered_checkout(self):
        subdir = self.link / "lib"
        subdir.mkdir()
        base = {"session_id": "worktree-session", "cwd": str(subdir)}
        found = discover(self.store, subdir, "probe")
        self.assertTrue(found["via_worktree"])
        self.assertEqual(found["registered_root"], str(self.main))
        self.assertEqual(found["cwd"], str(subdir))
        hook(self.store, "codex-hooks", "userPromptSubmitted", dict(base, prompt="Check a change"))
        hook(self.store, "codex-hooks", "postToolUse", dict(base, tool_name="bash"))
        hook(self.store, "codex-hooks", "agentStop", base)
        rows = self.store.db.execute("SELECT workspace,state FROM task_runs").fetchall()
        self.assertEqual([tuple(row) for row in rows], [("sample/generic", "AWAITING_EVIDENCE")])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM tool_traces").fetchone()[0], 1)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM workspaces").fetchone()[0], 1)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM workspace_aliases").fetchone()[0], 0)

    def test_linked_checkout_does_not_run_primary_checkout_actions(self):
        result = route(self.store, self.link, "Run my task", "probe")
        self.assertEqual(result["status"], "NEEDS_EXPLORATION")
        request = {"method": "tools/call", "params": {"name": "local_learning_validate",
                   "arguments": {"cwd": str(self.link), "session": "probe", "task": "demo",
                                 "runner": "check", "milestone": "test"}}}
        with self.assertRaisesRegex(RuntimeErrorBase, "registered checkout"):
            respond(self.store, request)

    def test_tool_workdir_inside_a_linked_tree_does_not_rebind_the_launcher(self):
        hook(self.store, "codex-hooks", "postToolUse", {
            "session_id": "unrelated", "turn_id": "one", "cwd": str(self.home),
            "tool_name": "exec_command", "tool_input": {"workdir": str(self.link)}})
        entry, = status(self.store, workspace="sample/generic")["tasks"]
        self.assertEqual(entry["source"], "workspace_activity")
        self.assertEqual(entry["tool_trace_count"], 1)
        self.assertIsNone(self.store.db.execute("SELECT workspace FROM discoveries WHERE session='unrelated'")
                          .fetchone()[0])

    def test_direct_registration_takes_priority_and_platform_is_preserved(self):
        self.store.register("sample/android", self.main, "android")
        self.assertEqual(discover(self.store, self.link, "probe")["status"], "AMBIGUOUS")
        self.assertEqual(discover(self.store, self.link, "probe", "android")["workspace"], "sample/android")
        self.store.register("separate/generic", self.link, "generic")
        self.assertEqual(discover(self.store, self.link, "probe")["workspace"], "separate/generic")
        self.assertEqual(discover(self.store, self.link, "probe", "android")["status"], "UNKNOWN_WORKSPACE")

    def test_copied_or_stale_pointer_and_unrelated_checkout_never_match(self):
        other = self.home / "elsewhere" / "Sample"
        other.mkdir(parents=True)
        (other / ".git").mkdir()
        self.assertEqual(discover(self.store, other, "probe")["status"], "UNKNOWN_WORKSPACE")
        fake = self.home / "fake"
        fake.mkdir()
        (fake / ".git").write_bytes((self.link / ".git").read_bytes())
        self.assertEqual(discover(self.store, fake, "probe")["status"], "UNKNOWN_WORKSPACE")
        admin = next((self.main / ".git" / "worktrees").iterdir())
        (admin / "commondir").write_text("../../objects\n", encoding="utf-8")
        self.assertEqual(discover(self.store, self.link, "probe")["status"], "UNKNOWN_WORKSPACE")

    def test_ignored_roots_and_other_private_directories_are_excluded(self):
        path = self.store.home / "automation.json"
        policy = json.loads(path.read_text())
        for ignored in (self.main, self.link):
            path.write_text(json.dumps(dict(policy, ignored_workspace_roots=[str(ignored)])))
            self.assertEqual(discover(self.store, self.link, "probe")["status"], "UNKNOWN_WORKSPACE")
        path.write_text(json.dumps(policy))
        private = self.home / ".copilot" / "task"
        private.parent.mkdir()
        subprocess.run(["git", "worktree", "move", str(self.link), str(private)],
                       cwd=self.main, capture_output=True, check=True)
        self.assertEqual(discover(self.store, private, "probe")["status"], "UNKNOWN_WORKSPACE")

    def test_separate_git_directory_still_supports_auto_discovery(self):
        policy = self.store.home / "automation.json"
        policy.write_text(json.dumps(dict(json.loads(policy.read_text()), auto_discover_workspaces=True)))
        separate = self.home / "separate"
        subprocess.run(["git", "init", "--separate-git-dir", str(self.home / "storage"), str(separate)],
                       capture_output=True, check=True)
        observed = observe_active_repo(self.store, separate, signal="edit")
        self.assertEqual(observed["workspace"], "separate/generic")

    def test_external_worktree_edit_does_not_register_second_workspace(self):
        external = self.home / "external"
        subprocess.run(["git", "worktree", "move", str(self.link), str(external)],
                       cwd=self.main, capture_output=True, check=True)
        self.assertEqual(discover(self.store, external, "probe")["workspace"], "sample/generic")
        self.assertIsNone(observe_active_repo(self.store, external, signal="edit"))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM workspaces").fetchone()[0], 1)
