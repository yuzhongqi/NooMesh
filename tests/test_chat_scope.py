import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from local_learning_runtime.chat_scope import chat_workspaces
from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.clients import hook
from local_learning_runtime.core import RuntimeErrorBase, Store
from local_learning_runtime.learning import authorize, forget_workspace, status
from local_learning_runtime.mcp import respond
from local_learning_runtime.menubar import menubar_add_workspaces, menubar_remove_workspace, menubar_snapshot


class ChatScopeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.store = Store(self.root / "private")
        self.addCleanup(self.store.close)
        self.a, self.b = "cedar/generic", "lighthouse/generic"
        for name in (self.a, self.b):
            path = self.root / name.split("/")[0]
            path.mkdir()
            self.store.register(name, path, "generic")
        authorize(self.store, [self.a, self.b], True)
        self.cwd = self.root / "outside"
        self.cwd.mkdir()
        self.chat = "chat-12"

    def notify(self, turn, text):
        return hook(self.store, "codex", "notify", {"thread-id": self.chat, "turn-id": turn,
                    "cwd": str(self.cwd), "input-messages": ["Earlier unrelated message", text]})

    def scopes(self):
        return chat_workspaces(self.store, self.chat)

    def tasks(self, ws):
        return status(self.store, workspace=ws)["tasks"]

    def test_chat_only_projects_switch_without_any_file_or_tool_event(self):
        self.notify("one", "讨论一下cedar/generic的设计思路")
        self.notify("two", "继续")
        self.notify("three", {"role": "user", "content": "Design a lighthouse/generic dashboard"})
        self.notify("one", "讨论一下cedar/generic的设计思路")
        self.assertEqual(self.scopes()["current"], self.b)
        self.assertEqual(self.scopes()["projects"], [{"workspace": self.b, "turns": 1},
                                                    {"workspace": self.a, "turns": 1}])
        self.assertEqual((len(self.tasks(self.a)), len(self.tasks(self.b))), (1, 1))
        self.assertIsNone(chat_workspaces(self.store, "another")["current"])
        self.assertTrue(all(t["state"] == "AWAITING_EVIDENCE" and not t["milestones"]
                            for t in self.tasks(self.a) + self.tasks(self.b)))
        self.assertFalse(self.store.db.execute("SELECT * FROM workspace_aliases").fetchone())
        original = self.store.db.execute("SELECT cwd,workspace FROM live_sessions WHERE session=?", (self.chat,))
        self.assertEqual(tuple(original.fetchone()), (str(self.cwd), None))
        with patch("local_learning_runtime.menubar._ide_session_titles", return_value={}):
            live, = menubar_snapshot(self.store)["live_sessions"]
        self.assertEqual(live["chat_workspace"], self.b)
        self.assertIn(self.b, live["title"])
        self.assertNotEqual(live["workspace"], self.b)
        self.assertIsNone(live["directory_workspace"])
        self.notify("four", "What time is dinner?")
        self.notify("five", "继续")
        self.assertIsNone(self.scopes()["current"])
        self.assertEqual(len(self.tasks(self.b)), 1)

    def badges(self):
        with patch("local_learning_runtime.menubar._ide_session_titles", return_value={}):
            snap = menubar_snapshot(self.store)
        return {item["id"]: item["open_sessions"] for item in snap["workspaces"]}

    def test_folder_list_drives_chat_topics_and_session_badges(self):
        # These are ordinary folders added through the same action as the desktop button.
        first = self.root / "NorthBeacon"
        second = self.root / "RiverNotes"
        for folder in (first, second):
            folder.mkdir()
        self.notify("one", "Discuss northbeacon/generic layouts")
        self.assertIsNone(self.scopes()["current"])
        added = menubar_add_workspaces(self.store, [first, second], approve=True)["added"]
        a, b = [item["workspace"] for item in added]
        self.notify("two", "Discuss northbeacon/generic layouts")
        self.notify("two", "Discuss northbeacon/generic layouts")
        self.assertEqual(self.scopes()["current"], a)
        self.assertEqual(self.badges(), {self.a: 0, self.b: 0, a: 1, b: 0})
        self.notify("three", "聊一下rivernotes/generic的下一版")
        self.assertEqual(self.badges(), {self.a: 0, self.b: 0, a: 0, b: 1})
        menubar_remove_workspace(self.store, b, approve=True)
        self.assertIsNone(self.scopes()["current"])
        self.notify("four", "继续")
        self.notify("five", "Discuss rivernotes/generic")
        self.assertEqual(self.badges(), {self.a: 0, self.b: 0, a: 0})
        menubar_add_workspaces(self.store, [second], approve=True)
        self.assertEqual(self.badges()[b], 0)
        self.notify("six", "Discuss rivernotes/generic")
        self.assertEqual(self.badges()[b], 1)
        self.assertFalse(self.store.db.execute("SELECT 1 FROM workspace_aliases").fetchone())
        self.assertEqual(tuple(self.store.db.execute("SELECT cwd,workspace FROM live_sessions").fetchone()),
                         (str(self.cwd), None))

    def test_badge_uses_only_one_owner_and_the_same_heartbeat_as_the_session_card(self):
        from datetime import datetime, timedelta, timezone
        self.cwd = self.root / "cedar"
        self.notify("one", "Discuss lighthouse/generic features")
        stamp = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        with self.store.transaction():
            self.store.db.execute("UPDATE live_sessions SET heartbeat_at=?", (stamp,))
        self.assertEqual(self.badges(), {self.a: 0, self.b: 1})
        self.notify("two", "Discuss cedar/generic design")
        self.assertEqual(self.badges(), {self.a: 1, self.b: 0})
        with self.store.transaction():
            self.store.db.execute("UPDATE live_sessions SET client='copilot',heartbeat_at=?", (stamp,))
        self.assertEqual(self.badges(), {self.a: 0, self.b: 0})

    def test_registered_launcher_and_chat_activity_are_separate(self):
        self.cwd = self.root / "cedar"
        base = {"session_id": self.chat, "cwd": str(self.cwd), "turn_id": "turn"}
        text = "How should lighthouse/generic handle a slow network?"
        result = hook(self.store, "codex-hooks", "userPromptSubmitted", dict(base, prompt=text))
        self.assertIn(self.b, result["hookSpecificOutput"]["additionalContext"])
        hook(self.store, "codex-hooks", "postToolUse", dict(base, tool_name="exec_command",
             tool_input={"workdir": str(self.root / "lighthouse")}, tool_use_id="t"))
        hook(self.store, "codex-hooks", "agentStop", base)
        self.notify("turn", text)
        self.assertFalse(self.tasks(self.a))
        task, = self.tasks(self.b)
        self.assertEqual((task["title"], task["tool_trace_count"]), (text, 1))
        self.assertEqual(self.store.db.execute("SELECT workspace FROM live_sessions").fetchone()[0], self.a)
        self.notify("two", "Compare Cedar and Lighthouse")
        self.assertIsNone(self.scopes()["current"])
        self.assertFalse(self.tasks(self.a))
        self.notify("three", "Review cedar/generic storage")
        self.assertEqual(self.scopes()["current"], self.a)
        self.assertEqual(len(self.tasks(self.a)), 1)

    def test_copilot_prompt_with_no_turn_id_scopes_and_minimizes(self):
        event = {"sessionId": self.chat, "cwd": str(self.cwd), "timestamp": 3,
                 "prompt": "lighthouse/generic settings token=private_value"}
        for _ in range(2):
            hook(self.store, "copilot", "userPromptSubmitted", event)
        entry, = self.tasks(self.b)
        self.assertNotIn("private_value", json.dumps(entry))
        self.assertEqual(self.scopes()["current"], self.b)
        self.assertFalse(self.store.db.execute("SELECT id FROM claims").fetchone())
        self.assertFalse(self.store.db.execute("SELECT id FROM memos").fetchone())
        with patch("local_learning_runtime.chat_scope.now", return_value="2090-01-01T00:00:00+00:00"):
            self.notify("later", "keep going")
            self.assertIsNone(self.scopes()["current"])
        self.assertEqual(len(self.tasks(self.b)), 1)

    def test_no_checkout_or_tools_needed_and_no_assistant_matching(self):
        event = {"thread-id": "plain-chat", "turn-id": "one", "input-messages": [{
            "role": "user", "content": [{"type": "input_text", "text": "Compare cedar/generic releases"}]}]}
        hook(self.store, "codex", "notify", event)
        hook(self.store, "codex", "notify", {**event, "turn-id": "two", "input-messages": [
            {"role": "assistant", "text": "Lighthouse"}]})
        self.assertEqual(chat_workspaces(self.store, "plain-chat")["current"], self.a)
        self.assertEqual(len(self.tasks(self.a)), 1)
        self.assertFalse(self.tasks(self.b))
        self.assertFalse(self.store.db.execute("SELECT * FROM discoveries").fetchall())

    def test_agent_needs_an_observed_work_target_to_confirm_a_topic(self):
        data = {"session": self.chat, "turn": "design", "workspace": self.b,
                "title": "Discuss the previously proposed dashboard layout"}
        def mcp(name, args):
            result = respond(self.store, {"method": "tools/call", "params": {"name": name, "arguments": args}})
            return json.loads(result["content"][0]["text"])
        item = mcp("local_chat_activity", data)
        self.assertEqual(item["status"], "UNCONFIRMED")
        self.assertFalse(self.scopes()["projects"])
        self.assertFalse(self.tasks(self.b))
        mcp("local_work_activity", {"session": self.chat, "turn": "design", "path": str(self.root / "lighthouse"),
                                    "title": data["title"]})
        item = mcp("local_chat_activity", data)
        self.assertEqual(item["basis"], "work_target")
        self.assertEqual(mcp("local_chat_workspaces", {"session": self.chat})["current"], self.b)
        report = dispatch(self.store, parser().parse_args(["chat-workspaces", "--session", self.chat]))
        self.assertEqual(report, self.scopes())
        with self.assertRaises(RuntimeErrorBase):
            mcp("local_chat_activity", dict(data, turn="conflict", title="Discuss Cedar"))
        with self.assertRaises(RuntimeErrorBase):
            mcp("local_chat_activity", dict(data, turn="missing", workspace="unknown/android"))
        self.assertEqual(len(self.tasks(self.b)), 1)
        forget_workspace(self.store, self.b, True, delete_workspace_row=True)
        self.assertFalse(self.scopes()["projects"])
        self.notify("next", "继续")
        self.assertIsNone(self.scopes()["current"])
