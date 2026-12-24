"""Exercise the PR association interfaces with local Git repositories only."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from local_learning_runtime.chat_scope import chat_workspaces
from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.clients import hook
from local_learning_runtime.core import Store
from local_learning_runtime.learning import authorize, forget_workspace
from local_learning_runtime.mcp import respond


class PullRequestAssociationTests(unittest.TestCase):
    workspace = "saffron/generic"
    session = "other-checkout-chat"
    url = "https://github.com/team/Saffron/pull/27"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.store = Store(root / "state")
        self.addCleanup(self.store.close)
        self.launcher = root / "unrelated"
        self.launcher.mkdir()
        self.project = root / "checkout"
        self.checkout(self.project, self.workspace)

    def checkout(self, path, workspace):
        path.mkdir()
        for args in (("init", "-q"), ("remote", "add", "origin", "git@github.com:team/Saffron.git")):
            subprocess.run(["git", *args], cwd=path, capture_output=True, check=True)
        self.store.register(workspace, path, "generic")
        authorize(self.store, [workspace], True)

    def links(self):
        return chat_workspaces(self.store, self.session)["pull_requests"]

    def cli(self, url, *options):
        args = parser().parse_args(["chat-pr", "--session", self.session, "--url", url, *options])
        return dispatch(self.store, args)

    def mcp(self, **args):
        msg = {"method": "tools/call", "params": {"name": "local_chat_pull_request",
               "arguments": dict(session=self.session, url=self.url, **args)}}
        return json.loads(respond(self.store, msg)["content"][0]["text"])

    def test_successful_event_links_only_its_project_without_creating_a_task(self):
        event = {"cwd": str(self.launcher), "session_id": self.session, "turn_id": "work",
                 "tool_name": "mcp__github__create_pull_request",
                 "tool_response": {"isError": False, "structuredContent": {"html_url": self.url, "number": 27}}}
        for _ in range(2):
            hook(self.store, "codex-hooks", "postToolUse", event)
        self.assertEqual(self.links(), [{"workspace": self.workspace, "repository": "github.com/team/saffron",
                                         "number": 27}])
        self.assertFalse(chat_workspaces(self.store, "another")["pull_requests"])
        self.assertEqual(self.cli(self.url)["added"], 0)
        self.assertEqual(self.mcp()["added"], 0)
        self.assertEqual([tuple(r) for r in self.store.db.execute("SELECT id,root FROM workspaces")],
                         [(self.workspace, str(self.project))])
        for table in ("workspace_aliases", "task_runs", "milestones", "claims", "memos", "tool_traces"):
            self.assertFalse(self.store.db.execute("SELECT 1 FROM " + table).fetchone(), table)
        for table in ("live_sessions", "discoveries"):
            row = self.store.db.execute("SELECT cwd,workspace FROM " + table + " WHERE session=?", (self.session,)).fetchone()
            if row:
                self.assertEqual(tuple(row), (str(self.launcher), None))
        forget_workspace(self.store, self.workspace, True, delete_workspace_row=True)
        self.assertFalse(self.links())
        self.assertEqual(self.cli(self.url)["status"], "NO_MATCH")
        self.add_again()
        self.assertFalse(self.links())
        self.assertEqual(self.cli(self.url)["added"], 1)

    def add_again(self):
        self.store.register(self.workspace, self.project, "generic")
        authorize(self.store, [self.workspace], True)

    def test_cli_and_mcp_require_enough_evidence_to_pick_a_clone(self):
        second = self.project.parent / "clone"
        self.checkout(second, "second/generic")
        self.assertEqual(self.cli(self.url)["status"], "AMBIGUOUS")
        self.assertEqual(self.mcp(path=str(self.launcher))["status"], "NO_MATCH")
        self.assertFalse(self.links())
        target = second / "source.py"
        target.touch()
        actual = self.mcp(path=str(target))
        self.assertEqual((actual["status"], actual["workspace"], actual["added"]), ("MATCHED", "second/generic", 1))
        self.assertEqual(self.cli(self.url, "--path", str(target))["added"], 0)
        self.assertEqual(len(self.links()), 1)

    def test_pasted_url_failed_create_and_different_owner_never_link(self):
        base = {"sessionId": self.session, "cwd": str(self.launcher), "turn_id": "other"}
        hook(self.store, "copilot", "userPromptSubmitted", dict(base, prompt="Review " + self.url))
        self.assertIsNone(chat_workspaces(self.store, self.session)["current"])
        self.assertFalse(self.store.db.execute("SELECT 1 FROM task_runs").fetchone())
        for tool, result in (("create_pull_request", {"resultType": "failure", "html_url": self.url}),
                             ("get_pull_request", {"resultType": "success", "html_url": self.url}),
                             ("bash", {"resultType": "success", "textResultForLlm": self.url})):
            hook(self.store, "copilot", "postToolUse", dict(base, toolName=tool, toolResult=result))
        self.assertEqual(self.cli(self.url.replace("team/", "another/"))["status"], "NO_MATCH")
        self.assertFalse(self.links())
        self.assertFalse(self.store.db.execute("SELECT 1 FROM workspace_aliases").fetchone())
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM workspaces").fetchone()[0], 1)
