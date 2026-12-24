"""Follow real work across a conversation without moving its launcher or accepting a claim."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from local_learning_runtime import episodes
from local_learning_runtime.chat_scope import chat_workspaces, link_pull_request
from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.context import define_theme
from local_learning_runtime.clients import hook
from local_learning_runtime.core import RuntimeErrorBase, Store, canonical, file_digest
from local_learning_runtime.dream import dream_pass
from local_learning_runtime.learning import authorize, status
from local_learning_runtime.mcp import respond
from local_learning_runtime.memos import propose_memo


class ChatFlowTests(unittest.TestCase):
    a, b = "blue/generic", "green/generic"
    session = "mixed"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = Store(self.root / "state")
        self.addCleanup(self.store.close)
        self.paths = {}
        for ws in (self.a, self.b):
            slug = ws.split("/")[0]
            folder = self.root / slug
            folder.mkdir()
            self.paths[ws] = folder
            self.git(ws, "init", "-q")
            self.git(ws, "remote", "add", "origin", "git@github.com:example/" + slug + ".git")
            self.store.register(ws, folder, "generic")
            src = folder / "cache_drain.py"
            src.write_text("class CacheDrain: pass")
            spec = {"schema": "llr.memo.v2", "workspace": ws, "id": slug + "-flush", "kind": "rule",
                    "title": "Flush pending writes before closing the buffer", "when": "Closing the buffer",
                    "rule": "Drain pending writes for " + slug, "trap": "Earlier writes can be lost",
                    "lesson": {"basis": "inferred", "why": "Buffered writes wait for a flush.",
                               "transfer": "Check the next writer."},
                    "verification": {"method": "source_symbol_contract", "summary": "Checked source declaration",
                                     "anchors": [{"path": src.name, "sha256": file_digest(src),
                                                  "symbols": ["class CacheDrain"]}]}, "acquisition_tokens": 20}
            propose_memo(self.store, spec, 0, True)
        authorize(self.store, [self.a, self.b], True)
        self.base = {"session_id": self.session, "turn_id": "one", "cwd": str(self.paths[self.a])}
        self.url = "https://github.com/example/green/pull/72"
        self.summary = {"title": "Flush pending writes before closing a buffer", "signal": "decision",
                        "when": "Closing the writer", "decision": "Drain pending writes first"}

    def git(self, ws, *args):
        subprocess.run(["git", *args], cwd=self.paths[ws], check=True, capture_output=True)

    def mcp(self, name, **args):
        reply = respond(self.store, {"method": "tools/call", "params": {"name": "local_chat_" + name,
                        "arguments": dict(session=self.session, **args)}})
        return json.loads(reply["content"][0]["text"])

    def event(self, event, **kwargs):
        return hook(self.store, "codex-hooks", event, {**self.base, **kwargs})

    def check(self, result, index, **kwargs):
        return self.event("postToolUse", tool_name="run_tests", tool_input={"workdir": str(self.paths[self.b])},
                          tool_response={"result_type": result, "text_result_for_llm": "private tool output"},
                          tool_use_id=str(index), **kwargs)

    def test_linked_review_recall_checks_dream_and_no_launcher_leak(self):
        link_pull_request(self.store, self.session, self.url)
        self.assertFalse(status(self.store)["tasks"])
        text = "PR #72 里的 closing buffer 应该怎么处理？"
        reply = self.event("userPromptSubmitted", prompt=text)
        raw = reply["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(raw.encode()), 2000)
        card = json.loads(raw)
        self.assertEqual(card["workspace"], self.b)
        self.assertEqual(card["basis"], "pull_request")
        self.assertEqual([m["id"] for m in card["memos"]], ["green-flush"])
        self.assertNotIn("blue-flush", raw)
        self.check("failure", 1)
        self.check("success", 2)
        self.event("agentStop")
        hook(self.store, "codex", "notify", dict(self.base, prompt=text))
        row, = status(self.store)["tasks"]
        self.assertEqual((row["workspace"], row["id"], row["tool_trace_count"]), (self.b, card["task_run"], 2))
        self.assertTrue(row["task_end_detected"])
        self.assertEqual(row["lesson"]["status"], "PENDING")
        entry, = episodes.episode_list(self.store, self.b)["items"]
        self.assertEqual((entry["status"], entry["verification"]), ("PENDING", "UNVERIFIED"))
        self.assertFalse(episodes.episode_list(self.store, self.a)["items"])
        self.assertNotIn("private tool output", canonical(entry))
        self.assertEqual(dream_pass(self.store, self.b)["model_calls"], 0)
        self.assertEqual(self.store.db.execute("SELECT workspace FROM live_sessions").fetchone()[0], self.a)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM memos").fetchone()[0], 2)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM claims").fetchone()[0], 0)
        self.assertEqual(chat_workspaces(self.store, self.session)["projects"], [{"workspace": self.b, "turns": 1}])

    def test_confirmed_work_resumes_on_topic_cues_but_unrelated_messages_break_continuity(self):
        define_theme(self.store, self.b, {"id": "eviction", "title": "Cache eviction", "aliases": [],
                     "summary": "When to retry writes", "members": [], "related": [], "gaps": []}, True)
        self.mcp("pull_request", url=self.url)
        item = self.mcp("activity", turn="one", title="Cache eviction when closing the buffer")
        self.assertEqual(item["workspace"], self.b)
        self.assertEqual(len(item["memos"]), 1)
        self.event("userPromptSubmitted", turn_id="two", cwd=str(self.root), prompt="When is lunch?")
        self.assertIsNone(self.mcp("workspaces")["current"])
        self.assertFalse(self.mcp("activity", turn="three", title="Cache eviction when closing the buffer").get("memos"))
        self.assertEqual(len(self.mcp("workspaces")["pull_requests"]), 1)

    def test_identical_pr_numbers_and_changed_origins_never_guess(self):
        self.mcp("pull_request", url=self.url)
        self.mcp("pull_request", url=self.url.replace("green", "blue"))
        for query in ("PR #72 closing buffer", "#73 closing buffer", "Review https://github.com/other/green/pull/72"):
            self.assertFalse(self.mcp("activity", turn="one", title=query).get("memos"))
        self.assertFalse(status(self.store)["tasks"])
        item = self.mcp("activity", turn="two", title=self.url + " closing buffer")
        self.assertEqual(item["workspace"], self.b)
        self.git(self.b, "remote", "set-url", "origin", "https://github.com/other/green")
        for turn in ("two", "three"):
            self.assertFalse(self.mcp("activity", turn=turn, title=self.url + " closing buffer").get("memos"))

    def test_short_follow_up_recalls_without_making_a_task_and_late_close_is_isolated(self):
        self.event("userPromptSubmitted", prompt="green/generic closing buffer")
        reply = self.event("userPromptSubmitted", turn_id="two", prompt="继续")
        packet = json.loads(reply["hookSpecificOutput"]["additionalContext"])
        self.assertEqual([item["id"] for item in packet["memos"]], ["green-flush"])
        self.assertEqual(len(status(self.store)["tasks"]), 1)
        self.event("userPromptSubmitted", turn_id="newer", prompt="blue/generic calendar")
        self.event("agentStop", turn_id="one")
        live, = status(self.store, workspace=self.a)["tasks"]
        self.assertEqual(live["state"], "in_progress")

    def test_tool_recall_and_explicit_finish_are_scoped_and_idempotent(self):
        target = self.paths[self.b] / "cache_drain.py"
        reply = self.event("postToolUse", tool_name="view", tool_input={"path": str(target)})
        packet = reply["hookSpecificOutput"]
        self.assertEqual(packet["hookEventName"], "PostToolUse")
        run = json.loads(packet["additionalContext"])["task_run"]
        item = dispatch(self.store, parser().parse_args(["work-activity", "--session", self.session,
                        "--turn", "one", "--path", str(target), "--title", "closing buffer"]))
        self.assertEqual(item["task_run"], run)
        self.assertEqual([card["id"] for card in item["memos"]], ["green-flush"])
        with self.assertRaises(RuntimeErrorBase):
            self.mcp("finish", turn="wrong", task_run=run, summary=self.summary)
        receipt = self.mcp("finish", turn="one", task_run=run, summary=self.summary)
        self.assertEqual(receipt["status"], "CAPTURED")
        cli = ["chat-finish", "--session", self.session, "--turn", "one", "--task-run", run]
        self.assertEqual(dispatch(self.store, parser().parse_args(cli))["status"], "NOOP")
        self.assertEqual(len(episodes.episode_list(self.store, self.b)["items"]), 1)

    def test_one_mixed_turn_requires_exact_summary_target_and_preserves_review(self):
        runs = {}
        for ws in (self.a, self.b):
            response = self.event("postToolUse", cwd=str(self.root), tool_name="view",
                                  tool_input={"path": str(self.paths[ws] / "cache_drain.py")})
            runs[ws] = json.loads(response["hookSpecificOutput"]["additionalContext"])["task_run"]
        self.assertNotEqual(runs[self.a], runs[self.b])
        self.event("agentStop", cwd=str(self.root), noomesh_episode=self.summary)
        for ws in (self.a, self.b):
            self.assertFalse(episodes.episode_list(self.store, ws)["items"])
        self.event("agentStop", cwd=str(self.root), noomesh_episode=self.summary,
                   noomesh_task_run=runs[self.b])
        self.assertFalse(episodes.episode_list(self.store, self.a)["items"])
        entry, = episodes.episode_list(self.store, self.b)["items"]
        episodes.review_episode(self.store, self.b, entry["id"], entry["version"], "ignore", True)
        self.event("agentStop", cwd=str(self.root), noomesh_episode=self.summary,
                   noomesh_task_run=runs[self.b])
        self.assertFalse(episodes.episode_list(self.store, self.b)["items"])
        state, = status(self.store, runs[self.b])["tasks"]
        self.assertEqual(state["lesson"]["status"], "IGNORED")

    def test_end_notification_never_counts_as_recall_and_new_topic_needs_evidence(self):
        self.mcp("pull_request", url=self.url)
        hook(self.store, "codex", "notify", {"cwd": str(self.root), "thread-id": self.session,
             "turn-id": "one", "input-messages": ["PR #72 closing buffer"]})
        self.assertFalse(self.store.db.execute("SELECT 1 FROM memory_events WHERE event='retrieved'").fetchone())
        self.assertFalse(episodes.episode_list(self.store, self.b)["items"])
        self.assertTrue(status(self.store)["tasks"][0]["task_end_detected"])
        unknown = self.mcp("activity", turn="new", title="Review #73 and closing buffer")
        self.assertFalse(unknown.get("memos"))
        conflict = self.mcp("activity", turn="conflict", title="Compare blue/generic with PR #72")
        self.assertEqual(conflict["status"], "AMBIGUOUS")
        self.assertFalse(conflict.get("memos"))
        self.assertEqual(len(status(self.store)["tasks"]), 1)

    def test_idless_prompt_and_delayed_stop_do_not_settle_a_different_turn(self):
        self.event("userPromptSubmitted", turn_id=None, prompt="green/generic closing buffer", timestamp=5)
        self.check("failure", 1, turn_id=None)
        self.check("success", 2, turn_id=None)
        self.event("agentStop", turn_id=None)
        self.assertEqual(len(status(self.store)["tasks"]), 1)
        self.assertEqual(len(episodes.episode_list(self.store, self.b)["items"]), 1)
        self.check("failure", 3, turn_id="later")
        self.check("success", 4, turn_id="later")
        self.event("agentStop", turn_id="other")
        self.assertEqual(len(episodes.episode_list(self.store, self.b)["items"]), 1)
        self.event("agentStop", turn_id="later")
        self.assertEqual(len(episodes.episode_list(self.store, self.b)["items"]), 2)
