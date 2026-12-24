"""End-to-end local handoff. Host identities are simulated and no provider is contacted."""

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from local_learning_runtime import episodes, growth, host_dream, strategies
from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.clients import hook
from local_learning_runtime.core import RuntimeErrorBase, Store, canonical
from local_learning_runtime.dream import dream_pass, run_idle_dreams
from local_learning_runtime.learning import authorize, forget_workspace, search
from local_learning_runtime.mcp import respond
from local_learning_runtime.review import review_action, review_cards


class GrowthTests(unittest.TestCase):
    ws = "demo/generic"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.src = self.repo / "core.py"
        self.src.write_text("class Core: pass", encoding="utf-8")
        self.store = Store(root / "state")
        self.addCleanup(self.store.close)
        self.store.register(self.ws, self.repo, "generic")
        authorize(self.store, [self.ws], True, auto_dream_source=True)
        self.summary = {"task": "architecture-1", "title": "Keep feature settings out of core modules",
                        "signal": "review", "when": "Adding another option", "decision": "Use an interface",
                        "why": "Shared code may change with each new option.", "trap": "Duplicating feature state",
                        "transfer": "Try a different feature.", "module": "core", "mechanism": "dependency",
                        "path": "core.py", "symbols": ["class Core"]}
        self.report = {"headline": "Check the direction of dependencies", "insights": [{
            "title": "Find the owner of the choice", "why": "A concrete import may couple unrelated layers.",
            "principle": "Keep settings in the feature unless the caller owns the decision.",
            "try_next": "Add a second feature.", "question": "Which layers should change?", "sources": [1, 2]}]}

    def cli(self, cmd, *args):
        return dispatch(self.store, parser().parse_args([cmd, "--workspace", self.ws, *args]))

    def mcp(self, name, **kwargs):
        message = {"method": "tools/call", "params": {"name": "local_" + name,
                   "arguments": dict(kwargs, workspace=self.ws)}}
        return json.loads(respond(self.store, message)["content"][0]["text"])

    def click(self, card, action, value=None):
        return review_action(self.store, self.ws, card["kind"], card["id"], card["version"], action, value, True)

    def test_upgrade_does_not_lose_version_one_store(self):
        path = self.store.home
        self.store.close()
        with sqlite3.connect(str(path / "runtime.sqlite")) as db:
            for table in ("strategy_events", "strategies", "study_events", "explanations"):
                db.execute("DROP TABLE " + table)
            db.execute("PRAGMA user_version=1")
        db.close()
        self.store = Store(path)
        self.addCleanup(self.store.close)
        self.assertEqual(self.store.workspace(self.ws)["platform"], "generic")
        self.assertEqual(strategies.report(self.store, self.ws)["events"], {})
        self.assertFalse(self.cli("study", "history")["items"])

    def test_two_clients_complete_draft_review_and_learning(self):
        self.cli("dream-host", "--host", "codex", "--approve")
        entry = self.mcp("episode_capture", summary=self.summary)
        self.assertEqual(entry["dream"], "QUEUED")
        base = {"cwd": str(self.repo), "sessionId": "abc", "timestamp": 12}
        context = hook(self.store, "codex-hooks", "userPromptSubmitted", dict(base, prompt="Add another feature"))
        self.assertIn("local_dream_claim", canonical(context))
        other = dict(self.summary, task="architecture-2", title="Avoid concrete options in shared code")
        hook(self.store, "copilot", "agentStop", dict(base, noomesh_episode=other))
        self.assertEqual(self.mcp("episode_capture", summary=other)["status"], "NOOP")
        self.assertEqual(dream_pass(self.store, self.ws)["episode_patterns"][0]["task_count"], 2)
        self.assertFalse(search(self.store, self.repo, "feature settings", "before")["matches"])
        with self.assertRaises(RuntimeErrorBase):
            self.mcp("dream_claim", host="copilot")
        grant = self.mcp("dream_claim", host="codex")
        receipt = self.mcp("dream_submit", host="codex", job_id=grant["job_id"], lease=grant["lease"], report=self.report)
        self.assertEqual(receipt["status"], "DRAFT")
        self.assertNotIn("references", receipt)
        cards = self.cli("learning-home")["review_cards"]
        draft, = [c for c in cards if c["kind"] == "dream"]
        self.assertNotIn("review", [a["action"] for a in draft["actions"]])
        with self.assertRaises(RuntimeErrorBase):
            self.click(draft, "review")
        for card in cards:
            if card["kind"] == "episode":
                self.click(card, "publish")
        self.assertTrue(search(self.store, self.repo, "feature settings", "other-client")["matches"])
        self.click(draft, "review")
        self.assertEqual(self.cli("dream-job", "status")["status"], "REVIEWED")
        self.assertEqual(self.cli("growth-report")["episode_states"]["PUBLISHED"], 2)
        self.assertEqual(len(self.cli("study", "history")["items"]), 1)
        def study():
            return next(c for c in review_cards(self.store, self.ws) if c["kind"] == "study")
        item = study()
        self.assertIn("question", str(self.mcp("study_ask", explanation=item["id"], intent="quiz")).lower())
        self.click(item, "answer", "Only feature code changes.")
        with self.assertRaises(RuntimeErrorBase):
            self.click(item, "correct")
        self.click(study(), "reveal")
        self.click(study(), "correct")
        before = study()
        self.cli("dream-host", "--host", "copilot", "--approve")
        with self.assertRaisesRegex(RuntimeErrorBase, "Study record changed"):
            self.click(before, "ask_host", "Should not cross a host change")
        self.cli("dream-host", "--host", "codex", "--approve")
        self.click(study(), "ask_host", "What is an exception to this rule?")
        question = self.mcp("study_pending", host="codex")
        self.assertEqual(question["status"], "PENDING")
        self.mcp("study_reply", host="codex", request_id=question["request_id"],
                 text="The caller may own the decision when it must choose between policies.")
        self.assertIn("回答草稿", study()["body"])
        self.click(study(), "keep_reply")
        self.assertIn("The caller may", study()["body"])
        progress = self.cli("growth-report")
        self.assertEqual(progress["study"]["self_scored"], 1)
        self.assertEqual(progress["study"]["self_correct"], 1)
        self.assertEqual(progress["coverage"]["matched_tasks"], 0)
        self.assertIn("自评正确", canonical(self.cli("learning-home", "--days", "7")["weekly_changes"]))
        forget_workspace(self.store, self.ws, True)
        self.assertFalse(self.cli("study", "history")["items"])
        self.assertFalse(self.cli("episode", "list")["items"])
        self.assertEqual(self.cli("dream-job", "status")["status"], "DISABLED")

    def test_handoff_never_starts_unapproved_host_or_loops(self):
        self.mcp("episode_capture", summary=self.summary)
        with patch("local_learning_runtime.growth.subprocess.Popen") as start:
            self.assertEqual(growth.idle_host(self.store, self.ws), "DISABLED")
            self.cli("dream-host", "--host", "copilot", "--approve")
            self.assertEqual(growth.idle_host(self.store, self.ws), "QUEUED")
            self.assertEqual(growth.wake(self.store, self.ws)["status"], "DISABLED")
            start.assert_not_called()
        self.assertEqual(run_idle_dreams(self.store)[0]["host_job"], "QUEUED")
        with patch.dict(os.environ, NOOMESH_DREAM_CHILD="1"):
            self.assertEqual(hook(self.store, "codex", "notify", {}), {})
        self.assertEqual(len(episodes.episode_list(self.store, self.ws)["items"]), 1)

    def test_edited_input_never_adopts_old_draft(self):
        self.cli("dream-host", "--host", "copilot", "--approve")
        self.mcp("episode_capture", summary=self.summary)
        grant = self.mcp("dream_claim", host="copilot")
        self.report["insights"][0]["sources"] = [1]
        self.mcp("dream_submit", host="copilot", job_id=grant["job_id"], lease=grant["lease"], report=self.report)
        memo = next(i for i in review_cards(self.store, self.ws) if i["kind"] == "episode")
        self.click(memo, "why", "A new explanation may change the conclusion.")
        new = next(i for i in review_cards(self.store, self.ws) if i["kind"] == "episode")
        self.click(new, "publish")
        with self.assertRaises(RuntimeErrorBase):
            growth.accept_job(self.store, self.ws, grant["job_id"], True)
        self.assertFalse(self.cli("study", "history")["items"])
