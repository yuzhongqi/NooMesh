"""An agent can associate an unnamed topic before opening a project or using a file tool."""

import json
from pathlib import Path
import tempfile
import unittest

from local_learning_runtime.chat_catalog import chat_catalog
from local_learning_runtime.chat_scope import chat_workspaces
from local_learning_runtime.clients import hook
from local_learning_runtime.context import define_theme
from local_learning_runtime.core import RuntimeErrorBase, Store, canonical
from local_learning_runtime.learning import status
from local_learning_runtime.mcp import respond
from local_learning_runtime.menubar import menubar_add_workspaces, menubar_remove_workspace


class ChatCatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.store = Store(self.home / "state")
        self.addCleanup(self.store.close)
        self.a = self.add("Saffron")
        self.b = self.add("Orchid")
        self.theme(self.a, "Warehouse cycle counts", "Track inventory and shelf capacity")
        self.theme(self.b, "Sailing routes", "Forecast tidal currents near the harbor")

    def add(self, name):
        folder = self.home / name
        folder.mkdir()
        return menubar_add_workspaces(self.store, [folder], True)["added"][0]["workspace"]

    def theme(self, ws, title, summary):
        define_theme(self.store, ws, {"id": "topic", "title": title, "summary": summary,
                     "aliases": [], "members": [], "related": [], "gaps": []}, True)

    def mcp(self, name, **kwargs):
        msg = {"method": "tools/call", "params": {"name": name, "arguments": kwargs}}
        return json.loads(respond(self.store, msg)["content"][0]["text"])

    def test_new_chat_can_reason_about_unnamed_project_and_reuse_the_turn(self):
        self.assertIn("local_chat_catalog", respond(self.store, {"method": "initialize"})["instructions"])
        self.assertFalse(chat_workspaces(self.store, "fresh")["projects"])
        prompt = "大船满载的话，退潮之前要预留多少时间离港？"
        event = {"session_id": "fresh", "turn_id": "one", "prompt": prompt}
        reply = hook(self.store, "codex-hooks", "userPromptSubmitted", event)
        raw = reply["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("Sailing", raw)
        self.assertNotIn(self.b, raw)
        hint = json.loads(raw)["chat_scope"]
        self.assertIn("local_chat_catalog", hint["instruction"])
        self.assertEqual(hint["turn"], "one")
        options = self.mcp("local_chat_catalog")["projects"]
        # Stand in for the active agent choosing a project from its topic labels.
        selected, = [entry for entry in options if "Sailing routes" in entry["topics"]]
        result = self.mcp("local_chat_activity", session=hint["session"], turn=hint["turn"],
                          title="满载时选择出港时间", workspace=selected["workspace"])
        self.assertEqual(result["basis"], "agent")
        hook(self.store, "codex", "notify", {"thread-id": "fresh", "turn-id": "one", "input-messages": [prompt]})
        self.assertEqual(chat_workspaces(self.store, "fresh")["current"], self.b)
        self.assertEqual(len(status(self.store)["tasks"]), 1)
        self.assertFalse(self.store.db.execute("SELECT 1 FROM discoveries").fetchone())

    def test_notify_only_matches_project_topics_without_an_agent_or_explicit_name(self):
        for turn, text, expected in [("one", "Does this shelf have enough inventory?", self.a),
                                     ("two", "How strong are the currents in the harbor?", self.b),
                                     ("three", "Translate the word 'welcome'", None)]:
            hook(self.store, "codex", "notify", {"thread-id": "chat", "turn-id": turn, "input-messages": [text]})
            self.assertEqual(chat_workspaces(self.store, "chat")["current"], expected)
        self.assertEqual(len(status(self.store)["tasks"]), 2)
        self.assertFalse(self.store.db.execute("SELECT 1 FROM claims").fetchone())

    def test_registry_refresh_and_private_material_never_leaks_through_catalog(self):
        extra = self.add("Topaz")
        (self.home / "Topaz" / "README.md").write_text("private rainbow catalog")
        self.theme(self.b, "Settings /private/private-value", "do not surface summaries")
        before = self.store.db.total_changes
        report = self.mcp("local_chat_catalog")
        self.assertEqual(self.store.db.total_changes, before)
        self.assertEqual({p["workspace"] for p in report["projects"]}, {self.a, self.b, extra})
        for sensitive in ("private-value", "surface summaries", "inventory", "rainbow", str(self.home)):
            self.assertNotIn(sensitive, canonical(report))
        menubar_remove_workspace(self.store, extra, True)
        self.assertNotIn(extra, canonical(self.mcp("local_chat_catalog")))
        with self.assertRaises(RuntimeErrorBase):
            self.mcp("local_chat_activity", session="chat", turn="one", title="Generic idea", workspace=extra)

    def test_catalog_paging_and_other_checkout_hook_budget(self):
        for i in range(13):
            self.add(f"Team-{i}")
        page = chat_catalog(self.store)
        self.assertLessEqual(len(canonical(page).encode()), 4096)
        rest = chat_catalog(self.store, page["next_cursor"])
        self.assertEqual(len({p["workspace"] for p in page["projects"] + rest["projects"]}), 15)
        self.assertIsNone(rest["next_cursor"])
        event = {"session_id": "another", "cwd": str(self.home / "Saffron"), "prompt": "Review previous decision"}
        raw = hook(self.store, "codex-hooks", "userPromptSubmitted", event)["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(raw.encode()), 2000)
        self.assertIn("local_chat_catalog", raw)
        self.assertNotIn("Sailing routes", raw)
