import json
from pathlib import Path
import tempfile
import unittest

from local_learning_runtime.chat_match import eligible_workspaces
from local_learning_runtime.context import define_theme
from local_learning_runtime.core import Store
from local_learning_runtime.learning import authorize
from local_learning_runtime.topic_signals import match_signals


class TopicSignalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "state")
        self.addCleanup(self.store.close)
        self.a, self.b = "copper/generic", "silver/generic"
        self.paths = {}
        for ws in (self.a, self.b):
            path = Path(tmp.name).resolve() / ws.split("/")[0]
            path.mkdir()
            self.store.register(ws, path, "generic")
            self.paths[ws] = path
        authorize(self.store, [self.a, self.b], True)

    def match(self, text):
        before = self.store.db.total_changes
        matches = match_signals(self.store, eligible_workspaces(self.store), text)
        self.assertEqual(before, self.store.db.total_changes)
        return matches

    def theme(self, ws, title, summary):
        define_theme(self.store, ws, {"id": "topic", "title": title, "summary": summary,
                     "aliases": [], "members": [], "related": [], "gaps": []}, True)

    def test_reordered_terms_and_shared_concepts(self):
        self.theme(self.a, "Dock reservations", "Allocate berths to incoming vessels")
        self.theme(self.b, "Rail tickets", "Manage train reservations")
        query = "Do arriving vessels require a reservation?"
        self.assertEqual(self.match(query), {self.a: "topic"})
        self.assertEqual(self.match("Are reservations available?"), {})
        self.theme(self.b, "Harbor billing", "Invoices for vessel reservations")
        self.assertEqual(self.match(query), {self.a: "topic", self.b: "topic"})

    def test_chinese_distinct_concepts_and_generic_requests(self):
        self.theme(self.a, "仓储管理", "盘点库存并核实货架编号。系统登录功能测试")
        self.theme(self.b, "软件开发", "Project setup and test configuration")
        self.assertEqual(self.match("如何从货架查到剩余库存？"), {self.a: "topic"})
        for text in ("系统登录功能测试", "货架怎么用", "How do I test the project setup?"):
            self.assertEqual(self.match(text), {})

    def test_only_active_memos_and_verified_solutions(self):
        with self.store.transaction():
            self.store.db.execute("INSERT INTO memos VALUES (?,?,?,?,?,?,?)",
                ("memo", self.a, 1, "active", json.dumps({"title": "Retain gearbox alignment",
                 "when": "After replacing a bearing"}), "fixture", ""))
            self.store.db.execute("INSERT INTO solutions VALUES (?,?,?,?,?,?,?)",
                ("solution", self.b, 1, "verified", json.dumps({"problem": {
                 "goal": "Audit turbine vibration readings"}}), "fixture", ""))
        self.assertEqual(self.match("Does a bearing affect gearbox position?"), {self.a: "topic"})
        self.assertEqual(self.match("Can vibration damage the turbine?"), {self.b: "topic"})
        with self.store.transaction():
            self.store.db.execute("UPDATE memos SET lifecycle='invalidated'")
            self.store.db.execute("UPDATE solutions SET lifecycle='stale'")
        self.assertFalse(self.match("bearing gearbox vibration turbine"))

    def test_cold_start_readme_is_bounded_and_rechecked(self):
        path = self.paths[self.a] / "README.md"
        path.write_text("Sensor calibration and rainfall estimates.\n\n" + " " * 4100 + "pipeline cache")
        self.assertEqual(self.match("Does rainfall affect sensor accuracy?"), {self.a: "topic"})
        self.assertFalse(self.match("pipeline cache"))
        path.write_text("Sensor protocol.\n\nRainfall estimates.")
        self.assertFalse(self.match("sensor rainfall"))
        path.unlink()
        self.paths[self.a].rmdir()
        self.assertFalse(self.match("sensor rainfall"))

    def test_readme_must_be_a_local_regular_file(self):
        private = self.store.home / "outside.md"
        private.write_text("forecast glacier movement")
        try:
            (self.paths[self.a] / "README.md").symlink_to(private)
        except (OSError, NotImplementedError):
            self.skipTest("Links unavailable")
        self.assertFalse(self.match("glacier forecast"))
