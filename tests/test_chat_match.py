import json
from pathlib import Path
import tempfile
import unittest

from local_learning_runtime.chat_match import eligible_workspaces, match_chat
from local_learning_runtime.context import define_theme
from local_learning_runtime.core import Store, file_digest
from local_learning_runtime.learning import authorize, forget_workspace
from local_learning_runtime.memos import propose_memo


class ChatMatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.store = Store(self.root / "runtime")
        self.addCleanup(self.store.close)

    def add(self, workspace, directory, approved=True):
        root = self.root / directory
        root.mkdir(parents=True)
        self.store.register(workspace, root, workspace.rsplit("/", 1)[1])
        if approved:
            authorize(self.store, [workspace], True)
        return root

    def test_name_id_url_and_chinese_boundaries(self):
        ws = "drift-map/generic"
        self.add(ws, "NorthBeacon")
        before = self.store.db.total_changes
        for text, basis in (("继续讨论NorthBeacon如何使用", "project_name"),
                            ("Review https://example.org/org/Drift-Map.git", "project_name"),
                            ("更新ＤＲＩＦＴ－ＭＡＰ/generic文档", "workspace_id")):
            self.assertEqual(match_chat(self.store, text),
                             {"status": "MATCHED", "workspace": ws, "basis": basis})
        self.assertEqual(before, self.store.db.total_changes)
        self.assertFalse((self.store.home / "privacy.key").exists())

    def test_namespaced_project_uses_the_leaf_without_matching_the_organization(self):
        ws = "sample-org/marigold/generic"
        self.add(ws, "repo")
        self.assertEqual(match_chat(self.store, "Marigold 的登录流程")["workspace"], ws)
        for text in ("sample-org overview", "repo", "Marigold.py", "see /tmp/Marigold/src/a.py"):
            self.assertEqual(match_chat(self.store, text)["status"], "NO_MATCH")

    def test_registry_and_authorization_are_checked_again_each_turn(self):
        ws = "beacon/generic"
        self.assertEqual(match_chat(self.store, "Beacon")["status"], "NO_MATCH")
        root = self.add(ws, "Beacon", approved=False)
        self.assertFalse(eligible_workspaces(self.store))
        authorize(self.store, [ws], True)
        self.assertEqual(match_chat(self.store, "Beacon")["workspace"], ws)
        policy = self.store.home / "automation.json"
        original = policy.read_text()
        for update in ({"ignored_workspace_roots": [str(root)]}, {"local_only": False}, {"workspaces": []}):
            policy.write_text(json.dumps(dict(json.loads(original), **update)))
            self.assertEqual(match_chat(self.store, "Beacon")["status"], "NO_MATCH")
        policy.write_text(original)
        forget_workspace(self.store, ws, True, delete_workspace_row=True)
        self.assertFalse(eligible_workspaces(self.store))

    def test_large_registry_does_not_disable_folder_matching(self):
        with self.store.transaction():
            self.store.db.executemany("INSERT INTO workspaces VALUES (?,?,?)",
                [(f"folder-{i}/generic", str(self.root / str(i)), "generic") for i in range(260)])
        ws = "ridgewatch/android"
        self.add(ws, "FieldDesk")
        for text in ("Ridge Watch on Android", "RidgeWatch", "Field Desk 的需求", "FieldDesk"):
            self.assertEqual(match_chat(self.store, text)["workspace"], ws)
        self.assertEqual(match_chat(self.store, "Android app")["status"], "NO_MATCH")

    def test_generic_substring_and_conflicting_projects_abstain(self):
        self.add("beacon/android", "app")
        self.add("quartz/ios", "src")
        for text in ("", "Android app debug", "iOS vs Android", "beacons", "x_beacon", "quartz-lite",
                     "user@quartz.com", "e" * 8001 + " beacon"):
            self.assertEqual(match_chat(self.store, text)["status"], "NO_MATCH")
        self.assertEqual(match_chat(self.store, "Compare Beacon and Quartz on iOS")["status"], "AMBIGUOUS")

    def test_family_platform_only_disambiguates_the_named_project(self):
        self.add("beacon/android", "one/Beacon")
        self.add("beacon/ios", "two/Beacon")
        self.assertEqual(match_chat(self.store, "Beacon")["status"], "AMBIGUOUS")
        self.assertEqual(match_chat(self.store, "Beacon安卓应用")["workspace"], "beacon/android")
        self.assertEqual(match_chat(self.store, "Beacon/iOS")["workspace"], "beacon/ios")
        self.assertEqual(match_chat(self.store, "Beacon/iOS and Beacon/Android")["status"], "AMBIGUOUS")

    def test_authorized_themes_and_active_symbols_are_distinctive_and_scoped(self):
        ws = "tundra/generic"
        root = self.add(ws, "Tundra")
        theme = {"id": "forest", "title": "Forest calibration", "summary": "Sampling",
                 "aliases": ["林地采样", "build"], "members": [], "related": [], "gaps": []}
        define_theme(self.store, ws, theme, True)
        self.assertEqual(match_chat(self.store, "继续林地采样任务")["basis"], "theme")
        self.assertEqual(match_chat(self.store, "Forest calibration")["workspace"], ws)
        self.assertEqual(match_chat(self.store, "build")["status"], "NO_MATCH")
        source = root / "processor.py"
        source.write_text("class FloraSampler: pass\n")
        propose_memo(self.store, {"schema": "llr.memo.v1", "workspace": ws, "id": "flora", "kind": "rule",
            "title": "Keep sampling separate", "when": "Collecting samples", "rule": "Check calibration",
            "trap": "Unknown units", "acquisition_tokens": 20, "verification": {"method": "source_symbol_contract",
            "summary": "Sample processor", "anchors": [{"path": source.name, "sha256": file_digest(source),
            "symbols": ["class FloraSampler"]}]}}, 0, True)
        before = self.store.db.total_changes
        self.assertEqual(match_chat(self.store, "解释FloraSampler原理")["basis"], "symbol")
        self.assertEqual(match_chat(self.store, "class FloraSamplerExtra")["status"], "NO_MATCH")
        self.assertEqual(self.store.db.total_changes, before)
        with self.store.transaction():
            self.store.db.execute("UPDATE memos SET lifecycle='invalidated'")
        self.assertEqual(match_chat(self.store, "FloraSampler")["status"], "NO_MATCH")
        self.add("prairie/generic", "Prairie")
        define_theme(self.store, "prairie/generic", theme, True)
        self.assertEqual(match_chat(self.store, "林地采样")["status"], "AMBIGUOUS")
