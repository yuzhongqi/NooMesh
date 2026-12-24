"""Confirmed chat scope is narrower than same-repository search."""

import json
from pathlib import Path
import tempfile
import unittest

from local_learning_runtime.chat_recall import recall_memos
from local_learning_runtime.context import define_theme
from local_learning_runtime.core import Store, canonical, file_digest
from local_learning_runtime.feedback import record_feedback
from local_learning_runtime.learning import authorize
from local_learning_runtime.lifecycle import record
from local_learning_runtime.memos import invalidate_memo, propose_memo


class ChatRecallTests(unittest.TestCase):
    project = "primary/generic"
    sibling = "sibling/generic"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.store = Store(root / "state")
        self.addCleanup(self.store.close)
        repo = root / "repo"
        (repo / ".git").mkdir(parents=True)
        self.files = {}
        for ws in (self.project, self.sibling):
            folder = repo / ws.split("/")[0]
            folder.mkdir()
            source = folder / "private-anchor.py"
            source.write_text("def reset_buffer(): pass", encoding="utf-8")
            self.files[ws] = source
            self.store.register(ws, folder, "generic")
        authorize(self.store, [self.project, self.sibling], True)

    def publish(self, key, workspace=None, **changes):
        workspace = workspace or self.project
        src = self.files[workspace]
        spec = {"schema": "llr.memo.v2", "workspace": workspace, "id": key, "kind": "rule",
                "title": "Flush pending writes before closing the buffer", "when": "Closing the buffer",
                "rule": "先写入缓冲数据，再关闭连接。", "trap": "Closing too early loses pending writes.",
                "lesson": {"basis": "inferred", "why": "Some writes are deferred.", "transfer": "Check a new writer."},
                "verification": {"method": "source_symbol_contract", "summary": "Internal verification text",
                                 "anchors": [{"path": src.name, "sha256": file_digest(src), "symbols": ["reset_buffer"]}]},
                "acquisition_tokens": 20}
        propose_memo(self.store, dict(spec, **changes), 0, True)

    def recall(self, query="closing buffer", turn="one", budget=1000):
        return recall_memos(self.store, self.project, "chat", turn, query, budget)

    def events(self):
        return [dict(row) for row in self.store.db.execute("SELECT * FROM memory_events WHERE session='chat'")]

    def test_exact_workspace_and_replay_do_not_change_live_session_or_record_success(self):
        self.publish("save")
        self.publish("other", self.sibling)
        before = self.store.db.total_changes
        self.assertEqual(self.recall("schedule a meeting"), [])
        self.assertEqual(self.recall("fix tests"), [])
        self.assertEqual(self.store.db.total_changes, before)
        cards = self.recall("reset_buffer", turn="private-turn")
        card, = cards
        self.assertEqual((card["id"], card["basis"], card["version"]), ("save", "inferred", 1))
        self.assertEqual(cards, self.recall("reset_buffer", turn="private-turn"))
        event, = self.events()
        self.assertEqual((event["workspace"], event["event"], event["subject"]), (self.project, "retrieved", "save"))
        for text in ("private-turn", "reset_buffer", "private-anchor", "Internal verification text"):
            self.assertNotIn(text, canonical([cards, event]))
        self.recall(turn="next")
        self.assertEqual(len(self.events()), 2)
        for table in ("discoveries", "sessions", "live_sessions", "task_runs", "context_reads", "session_injected_memos"):
            self.assertFalse(self.store.db.execute("SELECT 1 FROM " + table).fetchone())

    def test_byte_budget_keeps_complete_cards_and_logs_only_what_fits(self):
        self.publish("a-large", rule="很长的说明" * 100)
        self.publish("b-small")
        cards = self.recall()
        self.assertEqual([c["id"] for c in cards], ["b-small"])
        size = len(canonical(cards).encode("utf-8"))
        self.assertEqual(self.recall(budget=size - 1, turn="tiny"), [])
        self.assertEqual(self.recall(budget=size, turn="exact"), cards)
        self.assertEqual([e["subject"] for e in self.events()], ["b-small", "b-small"])

    def test_corrections_expiry_failure_drift_and_invalidated_memos_are_held(self):
        for key in ("feedback", "expired", "failed", "stale", "drift"):
            self.publish(key)
        record_feedback(self.store, self.project, "feedback", 1, "needs_correction", True)
        self.store.db.execute("UPDATE memos SET updated_at='2000-01-01T00:00:00+00:00' WHERE id='expired'")
        self.store.db.commit()
        record(self.store, self.project, "memo", "failed", 1, "failure", "test-run", "fixture")
        invalidate_memo(self.store, self.project, "stale", 1, "stale", "Superseded", True)
        self.assertEqual([item["id"] for item in self.recall()], ["drift"])
        self.files[self.project].write_text("# changed\ndef reset_buffer(): pass", encoding="utf-8")
        self.assertEqual(self.recall(turn="two"), [])
        self.assertEqual(len(self.events()), 1)

    def test_private_cards_and_disallowed_workspaces_are_skipped(self):
        self.publish("private", rule="See /private/reports/data.json")
        self.publish("private-url", when="Follow https://example.org/guide")
        self.assertFalse(self.recall())
        self.publish("allowed")
        path = self.store.home / "automation.json"
        policy = json.loads(path.read_text())
        for update in ({"workspaces": [self.sibling]}, {"local_only": False},
                       {"ignored_workspace_roots": [str(self.files[self.project].parent)]}):
            path.write_text(json.dumps(dict(policy, **update)))
            self.assertFalse(self.recall())
        self.assertFalse(self.events())

    def test_theme_and_tamper_check(self):
        self.publish("saved")
        define_theme(self.store, self.project, {"id": "routing", "title": "Resource cleanup",
                     "summary": "Review cleanup", "aliases": ["queue termination"],
                     "members": ["memo:" + self.project + ":saved"], "related": [], "gaps": []}, True)
        self.assertEqual(self.recall("queue termination")[0]["id"], "saved")
        self.store.db.execute("UPDATE memos SET fingerprint='invalid'")
        self.store.db.commit()
        self.assertFalse(self.recall("queue termination", turn="retry"))
        self.assertEqual(len(self.events()), 1)
