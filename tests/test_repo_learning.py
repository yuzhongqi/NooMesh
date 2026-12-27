import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, contextmanager, redirect_stdout
from pathlib import Path, PureWindowsPath
from unittest.mock import Mock, patch

from local_learning_runtime import cli, host_dream, learning_capabilities, repo_learning
from local_learning_runtime.core import SCHEMA_VERSION, RuntimeErrorBase, Store, canonical, file_digest
from local_learning_runtime.discovery import discover
from local_learning_runtime.learning import authorize, forget_workspace, register_runner, run_registered
from local_learning_runtime.missions import (claim_repo, control, create_mission, expire_waiting, mission_status,
                                             submit_repo, tick)
from local_learning_runtime.repo_graph import RepoGraph, feedback, repo_tip, save_finding, shared_brief
from local_learning_runtime.repo_index import goal_terms, permitted, scan, summarize
from local_learning_runtime.repo_learning import mission_spec
from local_learning_runtime.repo_page import export_graph


class RepositoryTests(unittest.TestCase):
    workspace = "sample/generic"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.write("app.py", "from search import find_results\n\ndef main():\n    return find_results('docs')\n")
        self.write("search.py", "def find_results(term):\n    return normalize(term)\n\n"
                               "def normalize(text):\n    return text.lower()\n")
        self.write("sync.py", "def refresh_cache():\n    return True\n")
        self.write("tests/test_search.py", "from search import find_results\n\ndef test_find():\n"
                                          "    assert find_results('A') == 'a'\n")
        self.write("README.md", "# Search architecture\nSearch calls find_results.\n")
        self.write("pyproject.toml", "[tool.black]\nline-length = 90\n")
        self.store = Store(self.base / "state")
        self.addCleanup(self.store.close)
        self.store.register(self.workspace, self.repo, "generic")
        authorize(self.store, [self.workspace], True)

    def write(self, name, source):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        return path

    def start(self, goal="", name="learn-repo", **options):
        if not options.get("max_model_calls"):
            options.setdefault("mode", "static")
        contract = mission_spec(self.workspace, name, goal, **options)
        create_mission(self.store, contract)
        control(self.store, name, "approve", True)
        return control(self.store, name, "start")

    def learn(self, goal="", name="learn-repo", **options):
        state = self.start(goal, name, **options)
        for _ in range(options.get("max_items", 8) + 1):
            if state["state"] != "RUNNING":
                break
            state = tick(self.store, name)
        return state

    def view(self, **options):
        return RepoGraph(self.store, self.workspace).view(**options)

    def invoke(self, tool, **args):
        from local_learning_runtime.mcp import respond
        result = respond(self.store, {"method": "tools/call", "params": {
            "name": tool, "arguments": dict(args, workspace=self.workspace)}})
        return json.loads(result["content"][0]["text"])

    def claim(self, host="codex", name="learn-repo"):
        claimed = claim_repo(self.store, self.workspace, host, name)
        self.assertEqual(claimed["status"], "CLAIMED")
        return claimed

    @staticmethod
    def report(claimed, subject=None):
        action = next(k for k, a in claimed["packet"]["actions"].items() if not subject or a["name"] == subject)
        return {"next": action, "inference": "搜索入口可能共用归一化逻辑。",
                "expected": "同一输入从两个入口返回相同结果。", "falsifier": "入口绕过归一化。"}

    def submit(self, claimed, subject=None, **changes):
        return submit_repo(self.store, self.workspace, claimed["host"], claimed["mission"], claimed["lease"],
                           dict(self.report(claimed, subject), **changes))

    def test_registration_and_discovery_match_the_registered_root(self):
        checkout = self.base / "checkout"
        (checkout / ".git").mkdir(parents=True)
        for name, marker in (("module", None), ("source", "main.kt"), ("dotnet", "Example.csproj"),
                             ("mobile", "app/src/main/AndroidManifest.xml"), ("ios", "App.xcodeproj")):
            with self.subTest(name=name):
                root = (checkout if marker is None else self.base) / name
                root.mkdir()
                if marker:
                    path = root / marker
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.touch()
                with patch.object(Path, "iterdir", autospec=True, side_effect=Path.iterdir) as listing:
                    result = self.store.register(name + "/generic", root, "generic")
                    self.assertEqual(listing.call_count, 0 if marker is None else 1)
                self.assertEqual(result["learning_capabilities"], ["repository"])
                found = discover(self.store, root, "detect-" + name)
                self.assertEqual(found["learning_capabilities"], ["repository"])

    def test_documents_keep_general_missions_and_cannot_draft_or_query_repository_work(self):
        root = self.base / "docs"
        root.mkdir()
        (root / "notes.md").write_text("# Notes")
        self.workspace = "docs/generic"
        result = self.store.register(self.workspace, root, "generic")
        self.assertEqual(result["learning_capabilities"], [])
        authorize(self.store, [self.workspace], True)
        spec = mission_spec(self.workspace, "docs", "read notes", mode="static")
        with self.assertRaisesRegex(RuntimeErrorBase, "does not support repository"):
            create_mission(self.store, spec)
        with self.assertRaisesRegex(RuntimeErrorBase, "does not support repository"):
            self.invoke("local_repo_learn", mission="study", goal="learn this repo for a PR")
        with self.assertRaisesRegex(RuntimeErrorBase, "does not support repository"):
            self.invoke("local_repo_graph")
        spec["questions"] = [{"kind": "inspect_file", "goal": "read notes", "path": "notes.md"}]
        create_mission(self.store, spec)
        control(self.store, "docs", "approve", True)
        control(self.store, "docs", "start")
        item = tick(self.store, "docs")["items"][0]
        self.assertEqual(item["result"]["path"], "notes.md")
        self.assertEqual(tick(self.store, "docs")["state"], "COMPLETED")

    def test_registry_selects_planner_graph_and_feedback_for_cli_and_mcp(self):
        provider = Mock(wraps=repo_learning, NAME=repo_learning.NAME, QUESTIONS=repo_learning.QUESTIONS,
                        STEPS=repo_learning.STEPS, RUNTIME_STEPS=repo_learning.RUNTIME_STEPS,
                        INSPECTIONS=repo_learning.INSPECTIONS)
        parser = cli.parser()

        def run(*args):
            return cli.dispatch(self.store, parser.parse_args([*args, "--workspace", self.workspace]))

        with patch.object(learning_capabilities, "registered", return_value=(provider,)):
            goal = "Learn search for a PR"
            draft = run("repo-learn", "from-cli", "--goal", goal)
            self.assertEqual(draft["state"], "DRAFT")
            self.invoke("local_repo_learn", mission="from-mcp", goal=goal)
            self.assertEqual(provider.mission_spec.call_count, 2)
            self.assertEqual(provider.validate_question.call_count, 2)
            control(self.store, "from-mcp", "approve", True)
            control(self.store, "from-mcp", "start")
            self.claim(name="from-mcp")
            provider.step.assert_called_once()
            run("repo-graph", "--goal", goal)
            provider.graph_view.assert_called_once_with(self.store, self.workspace, goal, 8, None, html=None)
            self.assertEqual(self.invoke("local_repo_graph", goal=goal)["lessons"], [])
            provider.graph_brief.assert_called_once_with(self.store, workspace=self.workspace, goal=goal)
            provider.feedback.return_value = {"status": "reviewed"}
            result = run("repo-feedback", "lesson", "--kind", "helpful", "--note", "useful")
            self.assertEqual(result["status"], "reviewed")
            provider.feedback.assert_called_once_with(self.store, self.workspace, "lesson", "helpful",
                                                      "useful", None, None)

    def test_removing_provider_disables_repo_entry_points_and_pending_work(self):
        self.start(mode="agent")
        with patch.object(learning_capabilities, "registered", return_value=()):
            self.assertEqual(discover(self.store, self.repo, "removed")["learning_capabilities"], [])
            with self.assertRaisesRegex(RuntimeErrorBase, "Unknown learning task"):
                self.claim()
            with self.assertRaisesRegex(RuntimeErrorBase, "does not support repository"):
                self.invoke("local_repo_graph")
            self.assertEqual(mission_status(self.store, "learn-repo")["items"][0]["state"], "PENDING")

    def test_default_agent_chooses_topics_and_reasons_over_previous_evidence_without_gateway(self):
        state = self.start(mode=None, max_items=3)
        spec = state["contract"]
        self.assertEqual(spec["questions"][0]["host"], "codex")
        self.assertEqual(spec["questions"][0]["mode"], "agent")
        self.assertEqual(spec["budgets"]["max_model_calls"], 0)
        with patch("local_learning_runtime.missions.send_gateway") as gateway:
            index = self.claim()
            self.assertIn("架构", index["packet"]["goal"])
            self.assertGreater(index["packet"]["evidence"]["symbols"], 0)
            self.assertEqual(self.submit(index, "search.find_results")["status"], "RUNNING")
            study = self.claim()
            packet = study["packet"]
            self.assertEqual(packet["previous"]["expected"], self.report(index)["expected"])
            evidence = packet["evidence"]
            self.assertEqual((evidence["path"], evidence["line"]), ("search.py", 1))
            self.assertEqual(evidence["callers"][0]["name"], "app.main")
            self.assertEqual(evidence["dependencies"][0]["call_line"], 2)
            self.assertEqual(evidence["tests"][0]["assertions"], [4])
            self.submit(study, "search.normalize")
            last = self.claim()
            self.assertEqual(list(last["packet"]["actions"]), ["finish"])
            self.assertEqual(self.submit(last)["status"], "COMPLETED")
            gateway.assert_not_called()
        lesson = self.view(subject="search.find_results")["lessons"][0]
        self.assertEqual(lesson["status"], "STATIC")
        self.assertEqual(lesson["interpretation"]["mode"], "agent")
        self.assertEqual(lesson["interpretation"]["host"], "codex")
        self.assertTrue(lesson["interpretation"]["not_runtime_verified"])
        self.assertFalse(shared_brief(self.store, self.workspace)["lessons"])
        self.assertEqual(claim_repo(self.store, self.workspace, "codex", "learn-repo")["status"], "COMPLETED")

    def test_python_structure_is_local_to_each_scope_and_survives_sharing_and_export(self):
        self.write("loader.py", """class Loader(Base):
    async def load(self, source):
        def items():
            for item in source:
                yield item
        try:
            if source:
                return await source.fetch()
        except ValueError:
            raise
        finally:
            source.close()
""")
        subject = "loader.Loader.load"
        self.start(subject, mode="agent", share=True, max_items=2)
        self.submit(self.claim(), subject)
        claimed = self.claim()
        markers = [{"kind": kind, "line": line} for kind, line in (
            ("async", 2), ("try", 6), ("branch", 7), ("await", 8), ("catch", 9), ("throw", 10), ("cleanup", 12))]
        self.assertEqual(claimed["packet"]["evidence"]["structure"], markers)
        self.assertNotIn("source.fetch()", canonical(claimed["packet"]))
        self.submit(claimed)
        self.assertEqual(self.view(subject="loader.Loader")["lessons"][0]["structure"], [{"kind": "base", "line": 1}])
        self.assertEqual(self.view(subject=subject + ".items")["lessons"][0]["structure"],
                         [{"kind": "loop", "line": 4}, {"kind": "yield", "line": 5}])
        self.assertEqual(self.invoke("local_repo_graph", subject=subject)["lessons"][0]["structure"], markers)
        path = self.base / "loader.html"
        export_graph(self.view(subject=subject), path, root=self.repo)
        payload = path.read_text(encoding="utf-8").split('<script id="graph" type="application/json">')[1].split("</script>")[0]
        self.assertEqual(json.loads(payload)["lessons"][0]["structure"], markers)

    def test_jvm_inheritance_suspend_and_locks_are_scoped_to_the_right_declarations(self):
        self.write("Loader.kt", """class Loader(private val store: Store) : Base() {
    suspend fun load() {
        if (store.ready()) store.read()
    }
}
""")
        self.write("Store.java", """class Store extends Resource
        implements Reader {
    public synchronized
    boolean ready() { return true; }
    void read() {
        synchronized (this) { refresh(); }
    }
    void refresh() {}
}
""")
        self.learn("Loader", max_items=2)
        graph = RepoGraph(self.store, self.workspace)
        for subject, expected in {
            "Loader": [("base", 1)], "Loader.load": [("suspend", 2), ("branch", 3)],
            "Store": [("base", 1), ("implements", 2)], "Store.ready": [("lock", 3)],
            "Store.read": [("lock", 6)], "Store.refresh": [],
        }.items():
            with self.subTest(subject=subject):
                markers = graph.view(subject=subject)["lessons"][0]["structure"]
                self.assertEqual([(m["kind"], m["line"]) for m in markers], expected)

    def test_agent_can_choose_a_caller_a_dependency_or_an_unrelated_topic(self):
        self.start(mode="agent", max_items=3)
        self.submit(self.claim(), "search.find_results")
        claimed = self.claim()
        reasons = {item["name"]: item["reasons"] for item in claimed["packet"]["actions"].values()}
        self.assertIn("追溯调用方的输入和结果处理", reasons["app.main"])
        self.assertIn("沿直接依赖核对职责和异常路径", reasons["search.normalize"])
        self.assertIn("sync.refresh_cache", reasons)
        self.assertNotIn("search.find_results", reasons)
        self.submit(claimed, "sync.refresh_cache")
        self.assertEqual(self.claim()["packet"]["evidence"]["subject"], "sync.refresh_cache")

    def test_reading_page_shows_escaped_agent_predictions_and_static_fallback(self):
        from local_learning_runtime.repo_page import render_summary
        from local_learning_runtime.repo_graph import home_summary

        self.start(mode="agent", max_items=2)
        self.submit(self.claim(), "search.find_results")
        self.submit(self.claim(), inference="搜索 <入口>", expected="a & b", falsifier="<script>c</script>")
        repo = home_summary(self.store, self.workspace)
        html = render_summary(repo)
        self.assertIn("搜索 &lt;入口&gt;", html)
        self.assertIn("<dt>预测</dt><dd>a &amp; b</dd>", html)
        self.assertIn("<dt>可能的反例</dt><dd>&lt;script&gt;c&lt;/script&gt;</dd>", html)
        lesson = repo["lessons"][0]
        del lesson["interpretation"]
        html = render_summary(repo)
        self.assertIn(lesson["inference"], html)
        self.assertNotIn("<dt>预测</dt>", html)

    def test_agent_leases_require_started_mission_and_matching_workspace_host_and_access(self):
        create_mission(self.store, mission_spec(self.workspace, "learn-repo", host="copilot"))
        for action in (None, "approve"):
            if action:
                control(self.store, "learn-repo", action, True)
            with self.assertRaises(RuntimeErrorBase):
                self.claim("copilot")
        control(self.store, "learn-repo", "start")
        wrong = [("other/generic", "copilot"), (self.workspace, "codex")]
        for workspace, host in wrong:
            with self.assertRaises(RuntimeErrorBase):
                claim_repo(self.store, workspace, host, "learn-repo")
        self.assertFalse(self.store.db.execute("SELECT 1 FROM repo_indexes").fetchone())
        claimed = self.claim("copilot")
        for workspace, host in wrong:
            with self.assertRaises(RuntimeErrorBase):
                submit_repo(self.store, workspace, host, "learn-repo", claimed["lease"], self.report(claimed))
        (self.store.home / "automation.json").unlink()
        with self.assertRaises(RuntimeErrorBase):
            self.submit(claimed)

    def test_duplicate_and_expired_claims_and_invalid_reports_cannot_advance_the_queue(self):
        self.start(mode=None, max_items=2)
        first = self.claim()
        status = mission_status(self.store, "learn-repo")
        self.assertNotIn(first["lease"], canonical(status))
        self.assertEqual(status["state"], "WAITING_AGENT")
        self.assertEqual(claim_repo(self.store, self.workspace, "codex", "learn-repo"),
                         {"status": "BUSY", "mission": "learn-repo"})
        for bad in ({"next": "run"}, {"expected": " "}, {"inference": "a" * 601}, {"falsifier": False},
                    {"command": "unapproved"}, {"inference": "user@example.org"}):
            with self.assertRaises(RuntimeErrorBase):
                self.submit(first, **bad)
        with self.assertRaises(RuntimeErrorBase):
            submit_repo(self.store, self.workspace, "codex", "learn-repo", first["lease"],
                        {"next": self.report(first)["next"]})
        with patch("local_learning_runtime.missions.time.time", return_value=first["expires_at"] + 1):
            with self.assertRaisesRegex(RuntimeErrorBase, "expired"):
                self.submit(first)
            replacement = self.claim()
        self.assertNotEqual(replacement["lease"], first["lease"])
        self.assertEqual(replacement["packet"], first["packet"])
        with self.assertRaises(RuntimeErrorBase):
            self.submit(first)
        self.submit(replacement)
        final = self.claim()
        with self.assertRaises(RuntimeErrorBase):
            self.submit(replacement)
        self.submit(final)
        with self.assertRaises(RuntimeErrorBase):
            self.submit(final)
        self.assertEqual(len(self.view()["learned"]), 1)

    def test_paused_agent_reuses_evidence_but_cancel_and_source_changes_stop_submission(self):
        self.start("搜索", mode="agent", max_items=2)
        old = self.claim()
        control(self.store, "learn-repo", "pause")
        with self.assertRaises(RuntimeErrorBase):
            self.submit(old)
        resumed = control(self.store, "learn-repo", "resume", True)
        self.assertEqual(resumed["state"], "WAITING_AGENT")
        new = self.claim()
        self.assertEqual(old["packet"], new["packet"])
        with self.assertRaises(RuntimeErrorBase):
            self.submit(old)
        self.submit(new, "search.find_results")
        last = self.claim()
        self.write("app.py", "def main(): return 0\n")
        with self.assertRaisesRegex(RuntimeErrorBase, "changed"):
            self.submit(last)
        self.assertFalse(self.view()["learned"])
        control(self.store, "learn-repo", "cancel")
        with self.assertRaises(RuntimeErrorBase):
            self.submit(last)
        self.assertEqual(claim_repo(self.store, self.workspace, "codex", "learn-repo")["status"], "CANCELLED")

    def test_copilot_mcp_follows_pr_goal_and_only_reuses_explicitly_shared_interpretations(self):
        goal = "学习搜索架构和风格，为 find_results 写 PR"
        params = {"mission": "copilot-pr", "host": "copilot"}
        draft = self.invoke("local_repo_learn", goal=goal, **params)
        self.assertEqual(draft["state"], "DRAFT")
        self.assertEqual(draft["contract"]["questions"][0]["host"], "copilot")
        with self.assertRaises(RuntimeErrorBase):
            self.invoke("local_repo_claim", **params)
        control(self.store, params["mission"], "approve", True)
        control(self.store, params["mission"], "start")
        subject = "search.find_results"
        for index in range(draft["contract"]["budgets"]["max_items"]):
            claimed = self.invoke("local_repo_claim", **params)
            self.assertEqual(claimed["packet"]["goal"], goal)
            report = self.report(claimed, subject if not index else None)
            outcome = self.invoke("local_repo_submit", **params, lease=claimed["lease"], report=report)
            if outcome["status"] != "RUNNING":
                break
        self.assertEqual(outcome["status"], "COMPLETED")
        local = self.view(subject=subject)["lessons"][0]
        self.assertEqual(local["interpretation"]["host"], "copilot")
        self.assertTrue(local["pr_guidance"]["regression"])
        self.assertFalse(self.invoke("local_repo_graph", subject=subject)["lessons"])
        self.start(goal, mode="agent", host="copilot", max_items=2, share=True)
        self.submit(self.claim("copilot"), subject)
        self.submit(self.claim("copilot"))
        shared = self.invoke("local_repo_graph", subject=subject)["lessons"][0]
        self.assertEqual(shared["interpretation"], local["interpretation"])
        self.assertNotIn("lease", canonical(shared))

    def test_waiting_agent_deadline_ends_mission_without_rerunning_or_accepting_a_late_report(self):
        self.start(mode=None, max_items=2)
        claimed = self.claim()
        expire_waiting(self.store)
        current = mission_status(self.store, "learn-repo")
        self.assertEqual(current["state"], "WAITING_AGENT")
        current["contract"]["deadline"] = "2000-01-01T00:00:00+00:00"
        with self.store.transaction():
            self.store.db.execute("UPDATE missions SET body=? WHERE id=?",
                                  (canonical(current["contract"]), "learn-repo"))
        expire_waiting(self.store)
        after = mission_status(self.store, "learn-repo")
        self.assertEqual(after["state"], "BUDGET_EXHAUSTED")
        self.assertNotIn("lease_hash", after["items"][0]["result"])
        self.assertEqual(after["contract"]["active_seconds"], current["contract"]["active_seconds"])
        with self.assertRaises(RuntimeErrorBase):
            self.submit(claimed)
        self.assertEqual(claim_repo(self.store, self.workspace, "codex", "learn-repo")["status"],
                         "BUDGET_EXHAUSTED")

    def test_agent_small_utf8_packet_keeps_choices_and_marks_omissions(self):
        contract = mission_spec(self.workspace, "learn-repo", "中文" * 1000, max_items=2,
                                checks=[self.check()])
        contract["budgets"]["max_packet_bytes"] = 1000
        create_mission(self.store, contract)
        control(self.store, "learn-repo", "approve", True)
        control(self.store, "learn-repo", "start")
        index = self.claim()
        self.submit(index, inference="假设" * 300, expected="预测" * 300, falsifier="反例" * 300)
        study = self.claim()
        for claimed in (index, study):
            packet = claimed["packet"]
            self.assertTrue(packet["truncated"])
            self.assertTrue(packet["goal"].endswith("…"))
            self.assertLessEqual(len(canonical(packet).encode()), 1000)
            self.assertTrue(packet["actions"])
            for private in ("runner_hash", "check-results", "argv", str(self.repo), "return normalize(term)"):
                self.assertNotIn(private, canonical(packet))
        packet = study["packet"]
        self.assertTrue(packet["previous"]["expected"].startswith("预测"))
        for field in ("callers", "dependencies", "tests"):
            self.assertNotEqual(packet["evidence"].get(field), [])
        self.assertEqual(self.submit(study)["status"], "COMPLETED")

    def test_agent_marks_truncated_when_only_the_reference_limit_was_reached(self):
        for n in range(6):
            self.write(f"entry{n}.py", "from search import find_results\ndef query(): return find_results('x')\n")
        self.start(mode="agent", max_items=2)
        self.submit(self.claim(), "search.find_results")
        packet = self.claim()["packet"]
        self.assertEqual(len(packet["evidence"]["callers"]), 4)
        self.assertTrue(packet["truncated"])

    def test_refutation_precedes_agent_interpretation_and_resume_does_not_repeat_check(self):
        self.start(mode=None, checks=[self.check(False)], max_items=4, share=True)
        subject = "search.find_results"
        self.submit(self.claim(), subject)
        study = self.claim()
        packet = study["packet"]
        self.assertEqual(list(packet["actions"]), ["check:0"])
        self.assertEqual(packet["evidence"]["predictions"][0]["expected"], False)
        parent = self.submit(study)["finding"]
        self.assertTrue(self.invoke("local_repo_graph")["lessons"])
        with patch("local_learning_runtime.repo_learning.run_registered", wraps=run_registered) as run:
            check = self.claim()
            packet = check["packet"]
            observation = packet["evidence"]
            self.assertEqual(observation["verdict"], "REFUTED")
            self.assertEqual((observation["pointer"], observation["expected"], observation["observed"]),
                             ("/ready", False, True))
            for private in ("runner_hash", "check-results", "argv", str(self.repo)):
                self.assertNotIn(private, canonical(packet))
            self.assertEqual({a["name"] for a in packet["actions"].values()}, {"app.main", "search.normalize"})
            self.assertFalse(self.invoke("local_repo_graph")["lessons"])
            before = self.view(subject=subject)["checks"][0]
            self.assertEqual(before["parent"], parent)
            self.assertNotIn("interpretation", before)
            control(self.store, "learn-repo", "pause")
            control(self.store, "learn-repo", "resume", True)
            resumed = self.claim()
            self.assertEqual(resumed["packet"], packet)
            self.assertNotEqual(resumed["lease"], check["lease"])
            self.assertEqual(self.submit(resumed, "search.normalize")["finding"], before["id"])
            run.assert_called_once()
        after = self.view(subject=subject)["checks"]
        self.assertEqual([item["id"] for item in after], [before["id"]])
        self.assertEqual(after[0]["interpretation"]["inference"], self.report(resumed)["inference"])
        self.assertFalse(self.invoke("local_repo_graph")["lessons"])
        last = self.claim()
        self.assertEqual(last["packet"]["evidence"]["subject"], "search.normalize")
        self.assertEqual(self.submit(last)["status"], "COMPLETED")

    def test_v2_upgrade_keeps_workspace_and_forget_removes_repository_data(self):
        tables = ("repo_feedback", "repo_findings", "repo_indexes", "repo_files")
        for table in tables:
            self.store.db.execute("DROP TABLE " + table)
        self.store.db.execute("PRAGMA user_version=2")
        with closing(Store(self.store.home)) as upgraded:
            self.assertEqual(upgraded.db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(Path(upgraded.workspace(self.workspace)["root"]), self.repo.resolve())
        self.learn("find_results", max_items=2, share=True)
        item = self.view(subject="search.find_results")["lessons"][0]
        feedback(self.store, self.workspace, item["id"], "correct", "note")
        for table in tables:
            self.assertIsNotNone(self.store.db.execute("SELECT 1 FROM " + table).fetchone(), table)
        forget_workspace(self.store, self.workspace, True)
        for table in tables:
            self.assertIsNone(self.store.db.execute("SELECT 1 FROM " + table).fetchone(), table)

    def test_android_entry_alias_fields_parameters_and_tests_across_languages(self):
        self.write("src/main/java/search/Store.java", """package search;
public class Store {
    public boolean load() { return ready(); }
    private boolean ready() { return true; }
}
""")
        self.write("src/main/kotlin/ui/SearchActivity.kt", """package ui
import search.Store as Cache
class SearchActivity(private val cache: Cache) {
    fun onCreate(
        state: Any?
    ) {
        this.show(cache)
    }
    private fun show(source: Cache) =
        source.load()
}
""")
        self.write("src/androidTest/kotlin/StoreTest.kt", """package ui
import search.Store
class StoreTest {
    @Test fun testLoad() { assertTrue(Store().load()) }
}
""")
        self.write("src/main/java/ui/SearchClient.java", """package ui;
import search.Store;
class SearchClient {
    private Store db;
    boolean read() { return this.db.load(); }
    boolean other(Store source) { return source.load(); }
}
""")
        self.learn("SearchActivity", max_items=2)
        graph = RepoGraph(self.store, self.workspace)
        lesson = graph.view(subject="search.Store.load")["lessons"][0]
        self.assertEqual({(r["name"], r["line"]) for r in lesson["callers"]},
                         {("ui.SearchActivity.show", 10), ("ui.SearchClient.read", 5), ("ui.SearchClient.other", 6)})
        self.assertEqual([r["name"] for r in lesson["dependencies"]], ["search.Store.ready"])
        self.assertEqual([(r["name"], r["assertions"]) for r in lesson["tests"]], [("ui.StoreTest.testLoad", [4])])
        self.assertEqual(graph.distance[lesson["subject"]], 2)
        self.assertTrue(lesson["style"])

    def test_jvm_generic_receivers_and_generic_kotlin_function(self):
        self.write("Store.kt", "class Store<T> { fun load() = true }\n")
        self.write("Fetch.kt", """fun <T> fetch(input: Store<T>): Boolean {
    val other = Store<List<T>>()
    return input.load() && other.load() && Store<T>().load()
}
""")
        self.write("Read.java", """class Read {
    Store<String> db;
    boolean fetch(Store<List<Item>> input) {
        return db.load() && input.load() && new Store<String>().load();
    }
}
""")
        self.learn("Store", max_items=2)
        graph = RepoGraph(self.store, self.workspace)
        for file in ("Fetch.kt", "Read.java"):
            calls = graph.files[file]["calls"]
            self.assertEqual(len([name for _, name, _ in calls if name == "Store.load"]), 3, calls)
        lesson = graph.view(subject="Store.load")["lessons"][0]
        self.assertEqual({r["name"] for r in lesson["callers"]}, {"fetch", "Read.fetch"})
        self.assertEqual(graph.view(subject="fetch")["lessons"][0]["focus"]["end"], 4)

    def test_jvm_skips_ambiguous_comments_strings_and_unknown_receivers(self):
        self.write("Api.kt", '''class Api {
    fun get() = 1
    fun get(index: Int) = index
    fun clear() {}
}
fun demo() {
    Api().get()
    /* Api().clear() /* nested */ Api().clear() */
    val unused = """Api().clear()"""
    // Api().clear()
    unknown.clear()
}
''')
        self.write("Other.java", 'class Other { String value = "new Api().clear()"; }')
        self.learn("Api", max_items=2)
        graph = RepoGraph(self.store, self.workspace)
        self.assertEqual(len(graph.names["Api.get"]), 2)
        with self.assertRaisesRegex(RuntimeErrorBase, "ambiguous"):
            graph.view(subject="Api.get")
        self.assertEqual(graph.view(subject="Api.clear")["lessons"][0]["callers"], [])
        demo = graph.view(subject="demo")["lessons"][0]
        self.assertEqual([dep["name"] for dep in demo["dependencies"]], ["Api"])
        self.assertIn("无法唯一定位", str(demo["unknowns"]))

    def test_autonomous_then_targeted_reuses_index_without_repeating_edges(self):
        first = self.learn()
        self.assertEqual(first["state"], "COMPLETED")
        self.assertEqual(first["items"][0]["result"]["plan"]["mode"], "static")
        self.assertEqual(first["items"][-1]["result"]["stop"], "no_candidates")
        view = self.view(subject="search.find_results")
        lesson = view["lessons"][0]
        self.assertEqual(lesson["status"], "STATIC")
        self.assertEqual(lesson["callers"][0]["name"], "app.main")
        self.assertEqual(lesson["callers"][0]["line"], 4)
        self.assertEqual(lesson["callers"][0]["relation"], "calls")
        self.assertEqual(lesson["tests"][0]["assertions"], [4])
        dep = lesson["dependencies"][0]
        self.assertEqual((dep["name"], dep["relation"], dep["call_line"], dep["line"]),
                         ("search.normalize", "calls", 2, 4))
        for location in ("app.py:4", "search.py:2", "search.py:4", "tests/test_search.py:4"):
            self.assertIn(location, " ".join(lesson["facts"]))
        self.assertIn("可能", lesson["inference"])
        for symbol in ("app.main", "search.normalize", "tests.test_search.test_find"):
            self.assertIn(symbol, lesson["exercise"])
        for location in ("app.py:4", "search.py:2"):
            self.assertIn(location, lesson["pr_guidance"]["scope"])
        self.assertIn("同一作用域第 4 行", lesson["pr_guidance"]["regression"])
        self.assertIn("README.md", [r["path"] for r in lesson["materials"]])
        self.assertTrue(lesson["style"] and lesson["unknowns"])
        self.assertEqual(shared_brief(self.store, self.workspace)["lessons"], [])
        second = self.learn("为 refresh_cache 写 PR", "targeted", max_items=2, share=True)
        self.assertEqual(second["items"][1]["result"]["focus"]["name"], "sync.refresh_cache")
        self.assertEqual(second["items"][1]["result"]["stop"], "item_budget")
        changed = self.view(subject="search.find_results")
        self.assertEqual(view["edges"], changed["edges"])
        self.assertEqual(changed["coverage"]["reused"], 6)
        self.assertEqual(changed["coverage"]["bytes"], 0)
        self.assertEqual(len(shared_brief(self.store, self.workspace)["lessons"]), 1)

    def test_declaration_only_lessons_do_not_infer_calls_or_style(self):
        self.write("entry.ts", "export function openResults() { return loadResults() }\n"
                               "export function loadResults() { return true }\n")
        self.learn("openResults", max_items=2)
        lesson = self.view(subject="entry.openResults")["lessons"][0]
        self.assertIn("调用关系尚未解析", lesson["facts"][0])
        self.assertEqual(lesson["dependencies"], [])
        self.assertEqual(lesson["style"], [])
        self.assertIn("openResults", lesson["pr_guidance"]["scope"])

    def test_same_name_isolated_by_workspace_and_reusable_in_new_session(self):
        self.learn("find_results", max_items=2, share=True)
        other = self.base / "other"
        other.mkdir()
        (other / "search.py").write_text("def find_results():\n    pass\n")
        self.store.register("other/generic", other, "generic")
        authorize(self.store, [self.workspace, "other/generic"], True)
        with closing(Store(self.store.home)) as reader:
            self.assertEqual(shared_brief(reader, "other/generic")["lessons"], [])
            self.assertEqual(RepoGraph(reader, "other/generic").view()["nodes"], [])
            tip = repo_tip(reader, self.workspace, "review", "", ["search.py"], 1500)
            self.assertEqual(tip["focus"], "search.py:1")
            self.assertIn("tests/test_search.py", str(tip["tests"]))
            self.assertIsNone(repo_tip(reader, self.workspace, "edit", "find_results", ["unrelated.py"], 1500))
            self.assertIsNone(repo_tip(reader, self.workspace, "plan", "find_results", [], 120))
            self.assertIsNone(repo_tip(reader, "other/generic", "edit", "", ["search.py"], 1500))

    def test_changed_caller_invalidates_both_graph_and_assistant_until_relearned(self):
        self.learn("find_results", max_items=2, share=True)
        subject = "search.find_results"
        self.write("app.py", "def main():\n    return None\n")
        stale = self.view(subject=subject)
        self.assertEqual(stale["coverage"]["stale"], 1)
        self.assertEqual(stale["lessons"][0]["status"], "STALE")
        self.assertEqual(shared_brief(self.store, self.workspace)["lessons"], [])
        self.learn("find_results", "again", max_items=2, share=True)
        fresh = self.view(subject=subject)
        self.assertEqual(fresh["lessons"][0]["status"], "STATIC")
        self.assertEqual(fresh["lessons"][0]["callers"], [])
        self.assertEqual(fresh["history"][0]["status"], "STALE")
        self.assertEqual(fresh["coverage"]["reused"], 5)
        self.assertEqual(len(shared_brief(self.store, self.workspace)["lessons"]), 1)

    def test_feedback_keeps_review_private_and_holds_affected_recommendation(self):
        self.learn("find_results", max_items=2, share=True)
        item = self.view(subject="search.find_results")["lessons"][0]
        def record(kind):
            return feedback(self.store, self.workspace, item["id"], kind, "local review note", "app.py", 3)
        self.assertFalse(record("adopted")["review"])
        self.assertNotIn("local review note", canonical(shared_brief(self.store, self.workspace)))
        self.assertTrue(record("exception")["review"])
        self.assertEqual(self.view(subject="search.find_results")["lessons"][0]["status"], "REVIEW")
        self.assertIsNone(repo_tip(self.store, self.workspace, "plan", "find_results", [], 1200))
        self.assertEqual(shared_brief(self.store, self.workspace)["lessons"], [])
        with self.assertRaises(RuntimeErrorBase):
            feedback(self.store, self.workspace, item["id"], "correct", "invalid", "app.py", 9999)

    def test_scan_excludes_ignored_symlink_and_private_sources_and_handles_partial_coverage(self):
        for name in (".env.py", "build/hidden.py", "secrets/hidden.py", "credentials.py"):
            self.write(name, "def hidden(): pass\n")
        (self.repo / "link.py").symlink_to(self.base / "external.py")
        (self.base / "external.py").write_text("def external(): pass\n")
        self.write("Other.kt", "class Other {\n    fun runDemo() = true\n}\n")
        self.write("broken.py", "def broken(:")
        self.learn("Other", max_items=2)
        indexed = RepoGraph(self.store, self.workspace)
        self.assertIn("Other.kt", indexed.files)
        self.assertIn("broken.py", indexed.files)
        self.assertEqual(len(indexed.files), 8)
        self.assertNotIn("external", canonical(indexed.nodes))
        self.write("extra.py", "def extra(): pass\n")
        self.learn("extra", "limited", max_items=2, max_files=1, max_bytes=3)
        coverage = self.view()["coverage"]
        self.assertLessEqual(coverage["bytes"], 3)
        self.assertTrue(coverage["partial"])

    @patch("local_learning_runtime.repo_index.MAX_ENTRIES", 3)
    def test_small_passes_cover_wide_and_deep_directories_without_rereading_generated_files(self):
        generated = self.write("main.py", "# @generated\ndef generated(): pass\n")
        for i in range(9):
            self.write(f"package/code{i}.py", f"def example{i}(): pass\n")
        deep = "package/inner/deeper/leaf.py"
        self.write(deep, "def leaf(): pass\n")
        reads = 0
        for i in range(40):
            result = self.learn(name=f"pass-{i}", max_items=1, max_files=1)["items"][0]["result"]
            self.assertLessEqual(result["counts"]["entries"], 3)
            self.assertLessEqual(result["counts"]["files"], 1)
            reads += result["counts"]["files"]
            if not result["partial"]:
                break
        self.assertFalse(result["partial"])
        self.assertEqual(reads, 17)
        graph = RepoGraph(self.store, self.workspace)
        self.assertEqual(len(graph.files), 16)
        self.assertIn(deep, graph.files)
        self.assertNotIn(generated.name, graph.files)
        generated.write_text("def handmade(): pass\n")
        (self.repo / deep).unlink()
        self.learn(name="after-edit", max_items=1, max_files=1)
        fresh = RepoGraph(self.store, self.workspace)
        self.assertIn("main.handmade", fresh.names)
        self.assertNotIn(deep, fresh.files)

    @patch("local_learning_runtime.repo_index.MAX_ENTRIES", 2)
    def test_modified_directory_invalidates_offset_and_replaced_folder_is_never_followed(self):
        self.learn(name="start", max_items=1, max_files=1)
        cursor = RepoGraph(self.store, self.workspace).snapshot["cursor"]
        self.assertEqual(cursor["offset"], 2)
        self.write("added.py", "def added(): pass\n")
        self.write("more.py", "def more(): pass\n")  # Exactly four two-entry passes at the root.
        self.learn(name="restart", max_items=1, max_files=1)
        resumed = RepoGraph(self.store, self.workspace).snapshot["cursor"]
        self.assertNotEqual(cursor["stamp"], resumed["stamp"])
        self.assertEqual(resumed["offset"], 2)
        for i in range(6):
            if "tests" in resumed["folders"]:
                break
            self.learn(name=f"scan-{i}", max_items=1, max_files=1)
            resumed = RepoGraph(self.store, self.workspace).snapshot["cursor"]
        self.assertIn("tests", resumed["folders"])
        folder = self.repo / "tests"
        folder.rename(self.base / "outside")
        folder.symlink_to(self.base / "outside", target_is_directory=True)
        for i in range(8):
            self.learn(name=f"resume-{i}", max_items=1, max_files=1)
        graph = RepoGraph(self.store, self.workspace)
        self.assertIn("added.py", graph.files)
        self.assertNotIn("tests/test_search.py", graph.files)

    def test_expired_scan_preserves_cached_files_but_changed_sources_are_hidden(self):
        self.learn(max_items=1)
        self.write("search.py", "def other(): pass\n")
        result = scan(self.store, self.workspace, "", 1, 100, time.monotonic() - 1, b"key", lambda: None)
        self.assertTrue(result["partial"])
        self.assertEqual(result["counts"]["files"], 0)
        graph = RepoGraph(self.store, self.workspace)
        self.assertEqual(len(graph.files), 5)
        self.assertNotIn("search.py", graph.files)
        self.learn(name="recover", max_items=1, max_files=1)
        self.assertIn("search.other", RepoGraph(self.store, self.workspace).names)

    def test_pending_files_reprioritize_by_goal_and_fit_remaining_read_budget(self):
        self.learn(max_bytes=3, max_items=1)
        self.assertEqual(self.view()["coverage"]["pending"], 6)
        self.learn("sync", "prioritized", max_files=1, max_items=1)
        self.assertEqual(list(RepoGraph(self.store, self.workspace).files), ["sync.py"])
        self.assertEqual(self.view()["coverage"]["pending"], 5)

    def test_windows_source_paths_must_be_workspace_relative(self):
        self.assertTrue(permitted(PureWindowsPath(r"app\src\main\Search.kt")))
        for path in (r"C:\outside\Search.kt", r"D:Search.kt", r"\outside\Search.kt",
                     r"\\host\share\Search.kt", r"src\..\outside\Search.kt"):
            self.assertFalse(permitted(PureWindowsPath(path)), path)

    def test_requires_explicit_read_approval_and_rejects_injected_queue_items(self):
        draft = mission_spec(self.workspace, "request")
        draft["permissions"]["read_source"] = False
        with self.assertRaises(RuntimeErrorBase):
            create_mission(self.store, draft)
        draft["permissions"]["read_source"] = True
        draft["questions"][0]["kind"] = "repo_check"
        with self.assertRaises(RuntimeErrorBase):
            create_mission(self.store, draft)
        draft["questions"][0]["kind"] = "explore_repo"
        created = create_mission(self.store, draft)
        self.assertEqual(created["state"], "DRAFT")
        with self.assertRaises(RuntimeErrorBase):
            control(self.store, "request", "start")
        self.assertEqual(self.view()["lessons"], [])

    def test_paused_mission_resumes_without_replaying_index_and_rechecks_access(self):
        self.start("find_results")
        tick(self.store, "learn-repo")
        control(self.store, "learn-repo", "pause")
        control(self.store, "learn-repo", "resume", True)
        next_state = tick(self.store, "learn-repo")
        self.assertEqual([i["state"] for i in next_state["items"][:2]], ["DONE", "DONE"])
        (self.store.home / "automation.json").unlink()
        revoked = tick(self.store, "learn-repo")
        self.assertEqual(revoked["state"], "WAITING_USER")
        with self.assertRaises(RuntimeErrorBase):
            self.view()
        with self.assertRaises(RuntimeErrorBase):
            shared_brief(self.store, self.workspace)

    def test_interrupted_scan_cannot_publish_index_after_resume_or_cancel(self):
        with closing(Store(self.store.home)) as controller:
            for action, expected in (("pause", "RUNNING"), ("cancel", "CANCELLED")):
                self.start(name=action)

                def interrupt(*args):
                    control(controller, action, action)
                    if action == "pause":
                        control(controller, action, "resume", True)
                    return summarize(*args)

                with patch("local_learning_runtime.repo_index.summarize", side_effect=interrupt):
                    state = tick(self.store, action)
                self.assertEqual(state["state"], expected)
                self.assertEqual(len(state["items"]), 1)
                for table in ("repo_indexes", "repo_files"):
                    self.assertIsNone(self.store.db.execute("SELECT 1 FROM " + table).fetchone())
        self.assertEqual(tick(self.store, "pause")["items"][0]["state"], "DONE")

    def test_pausing_and_recovering_charge_only_the_interrupted_work(self):
        with closing(Store(self.store.home)) as controller:
            self.start(max_seconds=1)

            def pause(*args):
                with patch("local_learning_runtime.missions.time.time", return_value=time.time() + 3):
                    control(controller, "learn-repo", "pause")
                return summarize(*args)

            with patch("local_learning_runtime.repo_index.summarize", side_effect=pause):
                state = tick(self.store, "learn-repo")
            elapsed = state["contract"]["active_seconds"]
            self.assertGreaterEqual(elapsed, 3)
            control(controller, "learn-repo", "resume", True)
            state = tick(self.store, "learn-repo")
            self.assertEqual(state["state"], "BUDGET_EXHAUSTED")
            self.assertEqual(state["contract"]["active_seconds"], elapsed)

            self.start(name="restart")
            with patch("local_learning_runtime.repo_learning.scan", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    tick(self.store, "restart")
            with patch("local_learning_runtime.missions.time.time", return_value=time.time() + 5):
                state = tick(controller, "restart")
            elapsed = state["contract"]["active_seconds"]
            self.assertGreaterEqual(elapsed, 5)
            cancelled = control(controller, "restart", "cancel")
            self.assertEqual(cancelled["contract"]["active_seconds"], elapsed)

    def test_replaced_study_cannot_write_finding_or_schedule_successor(self):
        self.start()
        tick(self.store, "learn-repo")

        def interrupt(*args):
            control(self.store, "learn-repo", "pause")
            control(self.store, "learn-repo", "resume", True)
            return save_finding(*args)

        with patch("local_learning_runtime.repo_learning.save_finding", side_effect=interrupt):
            state = tick(self.store, "learn-repo")
        self.assertEqual([i["state"] for i in state["items"]], ["DONE", "PENDING"])
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM repo_findings").fetchone())
        self.assertEqual(tick(self.store, "learn-repo")["items"][1]["state"], "DONE")

    def gateway(self):
        config = {"endpoint": "http://localhost/v1", "model": "test", "token_env": "TEST_GATEWAY",
                  "currency": "USD", "input_micro_per_million": 100, "output_micro_per_million": 100,
                  "max_output_tokens": 200, "external_hard_cap_verified": True,
                  "allowed_workspaces": [self.workspace]}
        (self.store.home / "model-gateway.json").write_text(canonical(config))
        credentials = patch.dict("os.environ", {"TEST_GATEWAY": "fixture"})
        credentials.start()
        self.addCleanup(credentials.stop)
        return {"max_model_calls": 2, "max_spend_micro": 1000}

    @staticmethod
    def answer(action):
        plan = {"next": action, "inference": "暂定设计解释", "expected": "检查下一个实现",
                "falsifier": "发现不同的入口"}
        return {"cost_enforced": True, "usage": {"prompt_tokens": 360, "completion_tokens": 80},
                "choices": [{"message": {"content": canonical(plan)}}]}

    def test_planner_chooses_from_successive_evidence_then_stays_within_budget(self):
        packets = []
        def send(endpoint, headers, raw, remaining):
            packet = json.loads(json.loads(raw)["messages"][0]["content"])
            packets.append(packet)
            self.assertTrue(0 < remaining <= 30)
            self.assertNotIn("return normalize(term)", str(packet))
            self.assertNotIn(str(self.repo), str(packet))
            target = ("sync.refresh_cache", "app.main")[len(packets) - 1]
            return self.answer(next(k for k, v in packet["actions"].items() if v["name"] == target))

        with patch("local_learning_runtime.missions.send_gateway", side_effect=send):
            state = self.learn("find_results", **self.gateway())
        self.assertEqual(state["state"], "COMPLETED")
        self.assertEqual(len(packets), 2)
        self.assertEqual(packets[1]["evidence"]["subject"], "sync.refresh_cache")
        results = [i["result"] for i in state["items"]]
        self.assertEqual(results[2]["focus"]["name"], "app.main")
        self.assertEqual(results[2]["plan"]["mode"], "static")
        lesson = self.view(subject="sync.refresh_cache")["lessons"][0]
        self.assertEqual(lesson["status"], "STATIC")
        self.assertEqual(lesson["interpretation"]["inference"], "暂定设计解释")
        self.assertEqual(self.store.db.execute("SELECT sum(actual_micro) FROM mission_model_calls "
                                               "WHERE state='ACCOUNTED'").fetchone()[0], 2)

    def test_invalid_planner_action_falls_back_and_zero_spend_never_sends(self):
        budgets = self.gateway()
        with patch("local_learning_runtime.missions.send_gateway", return_value=self.answer("check:8")) as gateway:
            state = self.learn("find_results", max_items=2, **budgets)
            self.assertEqual(state["items"][0]["result"]["plan"]["reason"], "invalid_model_answer")
            self.assertEqual(state["items"][1]["body"]["kind"], "repo_study")
            self.learn("app.main", "unpaid", max_items=2, max_model_calls=1)
            self.assertEqual(gateway.call_count, 2)

    def test_unknown_billing_blocks_resume_instead_of_replaying_a_request(self):
        budgets = self.gateway()
        for n, answer in enumerate([[], {"cost_enforced": True, "usage": None}, {"cost_enforced": False}]):
            name = "unbilled-" + str(n)
            with self.subTest(answer=answer), patch("local_learning_runtime.missions.send_gateway",
                                                   return_value=answer) as gateway:
                state = self.learn("find_results", name, **budgets)
                self.assertEqual(state["state"], "WAITING_USER")
                self.assertIn("billing", state["items"][0]["result"]["reason"])
                with self.assertRaisesRegex(RuntimeErrorBase, "attempted"):
                    control(self.store, name, "resume", True)
                self.assertEqual(gateway.call_count, 1)
                self.assertEqual(mission_status(self.store, name)["state"], "WAITING_USER")

    def test_inflight_billing_is_recorded_but_planning_stops_on_pause_or_revocation(self):
        budgets = self.gateway()
        for name, expected in (("pause", "PAUSED"), ("revoke", "WAITING_USER")):
            def send(endpoint, headers, raw, remaining):
                if name == "pause":
                    control(self.store, name, "pause")
                else:
                    (self.store.home / "automation.json").unlink()
                packet = json.loads(json.loads(raw)["messages"][0]["content"])
                return self.answer(next(iter(packet["actions"])))

            with patch("local_learning_runtime.missions.send_gateway", side_effect=send) as gateway:
                state = self.learn(name=name, **budgets)
            self.assertEqual(gateway.call_count, 1)
            self.assertEqual(state["state"], expected)
            self.assertEqual(len(state["items"]), 1)
            row = self.store.db.execute("SELECT state,actual_micro FROM mission_model_calls WHERE mission=?",
                                        (name,)).fetchone()
            self.assertEqual(tuple(row), ("ACCOUNTED", 1))
            self.assertIsNone(self.store.db.execute("SELECT 1 FROM repo_findings").fetchone())

    def host_fixture(self, host="codex"):
        binary = self.base / (host + (".exe" if os.name == "nt" else ""))
        binary.touch()
        profile = self.base / (host + "-profile")
        profile.mkdir(exist_ok=True)
        (profile / ("auth.json" if host == "codex" else "config.json")).write_text("{}")
        return binary, profile

    @contextmanager
    def background(self, calls=1, answer=None):
        binary, profile = self.host_fixture()

        def run(store, cfg, payload, directory, env, authorize, *, stop):
            packet = json.loads(payload)
            if answer:
                return answer(packet)
            return canonical(self.report({"packet": packet})).encode()

        with patch.object(host_dream.shutil, "which", return_value=str(binary)), \
                patch.object(host_dream, "_preflight"), patch.object(host_dream, "_run_cli", side_effect=run) as call:
            yield {"mode": "background", "profile": profile, "max_model_calls": calls}, call

    def test_background_preflight_reports_only_missing_controls_before_login(self):
        cfg = {"host": "codex", "model": "auto", "client": {"binary": "codex"}}
        args = host_dream._arguments(cfg)
        features = [args[i + 1] for i, arg in enumerate(args) if arg == "--disable"]
        features.remove("apps")
        flags = " ".join(args).replace("--ephemeral", "--ephemeral-long")
        outputs = [subprocess.CompletedProcess([], 0, text.encode()) for text in ("\n".join(features), flags)]
        with patch.object(host_dream.subprocess, "run", side_effect=outputs) as run:
            with self.assertRaises(RuntimeErrorBase) as error:
                host_dream._preflight(cfg, self.base, {})
        self.assertEqual(str(error.exception), "Host CLI lacks bounded execution options (--disable apps, --ephemeral)")
        self.assertEqual(run.call_count, 2)

    def test_background_preflight_failure_can_resume_before_a_request_is_reserved(self):
        with self.background() as (options, call):
            with patch.object(host_dream, "_preflight", side_effect=RuntimeErrorBase("Missing controls")):
                state = self.learn("search.find_results", **options)
            self.assertEqual(state["state"], "WAITING_USER")
            self.assertFalse(self.store.db.execute("SELECT 1 FROM mission_model_calls").fetchone())
            call.assert_not_called()
            control(self.store, "learn-repo", "resume", True)
            self.assertEqual(tick(self.store, "learn-repo")["state"], "COMPLETED")
            call.assert_called_once()

    def test_background_sends_only_the_packet_on_stdin_and_records_the_selected_host(self):
        binary, profile = self.host_fixture("copilot")
        goal = "search.find_results"
        with patch.object(host_dream.shutil, "which", return_value=str(binary)):
            self.start(goal, mode="background", host="copilot", profile=profile, model="demo", max_model_calls=1)
            tick(self.store, "learn-repo")

        def run(argv, *, cwd, env, stdin, stdout, stderr):
            self.assertNotIn(goal, " ".join(argv))
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertEqual(env["COPILOT_HOME"], str(profile.resolve()))
            self.assertNotEqual(Path(cwd), self.repo)
            packet = json.load(stdin)
            self.assertEqual(packet["goal"], goal)
            self.assertEqual(packet["evidence"]["subject"], goal)
            self.assertNotIn("profile", canonical(packet))
            self.assertEqual(self.store.db.execute("SELECT state FROM mission_model_calls").fetchone()[0], "RESERVED")
            stdout.write(canonical(self.report({"packet": packet})).encode())
            stdout.flush()
            return launch.return_value

        with patch.dict(os.environ, {"OPENAI_API_KEY": "unused"}), patch.object(host_dream, "_preflight"), \
                patch.object(host_dream.subprocess, "Popen", side_effect=run) as launch:
            launch.return_value.poll.return_value = launch.return_value.returncode = 0
            state = tick(self.store, "learn-repo")
        launch.assert_called_once()
        self.assertEqual(state["state"], "COMPLETED")
        self.assertEqual(self.store.db.execute("SELECT state FROM mission_model_calls").fetchone()[0], "ACCOUNTED")
        plan = self.view(subject=goal)["lessons"][0]["interpretation"]
        self.assertEqual((plan["mode"], plan["host"], plan["model"]), ("background", "copilot", "demo"))
        self.assertTrue(plan["not_runtime_verified"])

    def test_background_failed_or_invalid_responses_never_replay_or_publish_output(self):
        def fail(packet):
            raise OSError("private response")

        for name, answer, status in (("failed", fail, "RESERVED"), ("bad-json", lambda _: b"private response", "ACCOUNTED"),
                                     ("bad-plan", lambda p: canonical(dict(self.report({"packet": p}),
                                                                        next="private response")).encode(), "ACCOUNTED")):
            with self.subTest(name=name), self.background(answer=answer) as (options, call):
                state = self.learn("search.find_results", name, **options)
                self.assertEqual((state["state"], state["items"][-1]["state"]), ("WAITING_USER", "BLOCKED"))
                self.assertNotIn("private response", canonical(state))
                row = self.store.db.execute("SELECT state FROM mission_model_calls WHERE mission=?", (name,)).fetchone()
                self.assertEqual(row[0], status)
                with self.assertRaisesRegex(RuntimeErrorBase, "attempted"):
                    control(self.store, name, "resume", True)
                call.assert_called_once()
        self.assertFalse(self.store.db.execute("SELECT 1 FROM repo_findings").fetchone())

    def test_background_rechecks_evidence_and_permission_after_inference(self):
        for name, message in (("changed", "changed"), ("revoked", "not authorized")):
            def answer(packet):
                if name == "changed":
                    self.write("search.py", "def find_results(term): return term\n")
                else:
                    (self.store.home / "automation.json").unlink()
                return canonical(self.report({"packet": packet})).encode()

            with self.subTest(name=name), self.background(answer=answer) as (options, call):
                state = self.learn("search.find_results", name, **options)
                call.assert_called_once()
                self.assertEqual(state["state"], "WAITING_USER")
                self.assertIn(message, state["items"][-1]["result"]["reason"])
                row = self.store.db.execute("SELECT state FROM mission_model_calls WHERE mission=?", (name,)).fetchone()
                self.assertEqual(row[0], "ACCOUNTED")
                self.assertFalse(self.store.db.execute("SELECT 1 FROM repo_findings").fetchone())

    def test_background_failure_after_saving_rolls_back_the_lesson_and_its_successor(self):
        submit = repo_learning.submit

        def interrupted(*args, **kwargs):
            result, successor = submit(*args, **kwargs)
            self.assertTrue(result["finding"] and successor)
            self.assertTrue(self.store.db.execute("SELECT 1 FROM repo_findings").fetchone())
            raise RuntimeErrorBase("Interrupted submission")

        with self.background(calls=2) as (options, call), patch.object(repo_learning, "submit", side_effect=interrupted):
            state = self.learn("search.find_results", **options)
        call.assert_called_once()
        self.assertEqual(state["state"], "WAITING_USER")
        self.assertEqual(len(state["items"]), 2)
        self.assertEqual(state["items"][-1]["result"]["reason"], "Interrupted submission")
        self.assertFalse(self.store.db.execute("SELECT 1 FROM repo_findings").fetchone())
        self.assertEqual(self.store.db.execute("SELECT state FROM mission_model_calls").fetchone()[0], "ACCOUNTED")

    def test_background_last_call_preserves_ready_checks_without_new_studies(self):
        checks = [self.check(False), self.check(runner="other"),
                  dict(self.check(runner="sync"), subject="sync.refresh_cache")]
        with self.background() as (options, call):
            state = self.learn(checks=checks, **options)
        self.assertEqual(state["state"], "COMPLETED")
        self.assertEqual([i["body"]["kind"] for i in state["items"]],
                         ["explore_repo", "repo_study", "repo_check", "repo_check"])
        self.assertEqual(call.call_count, 1)
        self.assertEqual(list(json.loads(call.call_args.args[2])["actions"]), ["check:0", "check:1"])
        results = [i["result"] for i in state["items"]]
        self.assertEqual([r["verdict"] for r in results[2:]], ["REFUTED", "SUPPORTED"])
        self.assertEqual(results[-1]["stop"], "model_budget")
        self.assertEqual(results[-1]["unchecked"], ["sync.refresh_cache"])
        self.assertEqual(len(self.view()["checks"]), 2)

    def test_background_item_limit_takes_precedence_over_ready_check(self):
        with self.background() as (options, call):
            state = self.learn(checks=[self.check()], max_items=2, **options)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(state["items"][-1]["result"]["stop"], "item_budget")
        self.assertEqual(state["items"][-1]["result"]["unchecked"], ["search.find_results"])
        self.assertFalse(self.view()["checks"])

    def check(self, expected=True, artifact="a", observed_artifact=None, title="Check results",
              runner="check-results"):
        conditions = {"artifact_sha256": artifact * 64}
        observation = {"ready": True}
        spec = {"conditions": conditions, "checks": [{"pointer": "/ready", "expected": True}],
                "title": title, "anchors": []}
        if observed_artifact:
            observation["build"] = {"artifact_sha256": observed_artifact * 64}
            spec["conditions_pointer"] = "/build"
        spec["argv"] = [sys.executable, "-c", f"print({canonical(observation)!r})"]
        register_runner(self.store, self.workspace, runner, spec, True)
        return {"subject": "search.find_results", "runner": runner, "pointer": "/ready",
                "expected": expected, "conditions": conditions}

    def test_planner_must_study_check_and_follow_a_counterexample_before_exploring(self):
        packets = []

        def send(endpoint, headers, raw, remaining):
            packet = json.loads(json.loads(raw)["messages"][0]["content"])
            packets.append(packet)
            actions = packet["actions"]
            if len(packets) == 1:
                self.assertEqual([a["name"] for a in actions.values()], ["search.find_results"])
            elif len(packets) == 2:
                self.assertEqual(list(actions), ["check:0"])
            elif len(packets) == 3:
                self.assertEqual(packet["evidence"]["verdict"], "REFUTED")
                self.assertEqual({a["name"] for a in actions.values()}, {"app.main", "search.normalize"})
                return self.answer(next(k for k, a in actions.items() if a["name"] == "search.normalize"))
            else:
                self.assertEqual(list(actions), ["finish"])
            return self.answer(next(iter(actions)))

        budgets = dict(self.gateway(), max_model_calls=4)
        with patch("local_learning_runtime.missions.send_gateway", side_effect=send):
            state = self.learn("refresh_cache", checks=[self.check(False)], max_items=4, **budgets)
        self.assertEqual(state["state"], "COMPLETED")
        self.assertEqual(len(packets), 4)
        self.assertEqual(state["items"][-1]["result"]["focus"]["name"], "search.normalize")
        lesson = self.view(subject="search.normalize")["lessons"][0]
        self.assertEqual(lesson["interpretation"]["inference"], "暂定设计解释")

    def test_registered_observation_only_supports_bound_predicate(self):
        state = self.learn(checks=[self.check()], max_items=3, share=True)
        self.assertEqual(state["state"], "COMPLETED")
        check = state["items"][2]["result"]
        self.assertEqual(check["verdict"], "SUPPORTED")
        self.assertTrue(check["observed"])
        view = self.view(subject="search.find_results")
        self.assertEqual(view["checks"][0]["parent"], view["lessons"][0]["id"])
        self.assertEqual(view["checks"][0]["event_id"], check["event_id"])
        self.assertEqual(view["lessons"][0]["status"], "STATIC")
        brief = shared_brief(self.store, self.workspace)
        self.assertEqual(brief["lessons"][0]["status"], "STATIC")
        self.assertNotIn("/ready", canonical(brief))

    def test_refutation_stops_reuse_and_changes_next_investigation(self):
        state = self.learn(checks=[self.check(False)], max_items=4, share=True)
        self.assertEqual(state["state"], "COMPLETED")
        self.assertEqual(state["items"][2]["result"]["verdict"], "REFUTED")
        followup = state["items"][3]
        self.assertEqual(followup["result"]["focus"]["name"], "app.main")
        self.assertIn("追查", followup["body"]["reasons"][0])
        subject = "search.find_results"
        self.assertEqual(self.view(subject=subject)["lessons"][0]["status"], "REVIEW")
        self.assertFalse(shared_brief(self.store, self.workspace, subject=subject)["lessons"])
        self.assertIsNone(repo_tip(self.store, self.workspace, "edit", "", ["search.py"], 1500))

    def test_approval_binds_workspace_predicate_and_runner(self):
        original = self.check()
        for index, bad in enumerate([{"runner": "missing"}, {"pointer": "/other"},
                                     {"conditions": {"artifact_sha256": "b" * 64}}]):
            name = f"bad-{index}"
            create_mission(self.store, mission_spec(self.workspace, name, checks=[dict(original, **bad)]))
            with self.assertRaises(RuntimeErrorBase):
                control(self.store, name, "approve", True)
        self.start(checks=[original], max_items=3)
        self.check(title="Changed after approval")
        tick(self.store, "learn-repo")
        tick(self.store, "learn-repo")
        with patch("local_learning_runtime.learning.subprocess.run") as run:
            state = tick(self.store, "learn-repo")
            run.assert_not_called()
        result = state["items"][2]["result"]
        self.assertEqual(result["verdict"], "INCONCLUSIVE")
        self.assertIn("authorization changed", result["reason"])

    def test_different_artifact_is_inconclusive(self):
        check = self.check(False, observed_artifact="b")
        state = self.learn(checks=[check], max_items=3)
        result = state["items"][2]["result"]
        self.assertEqual(result["verdict"], "INCONCLUSIVE")
        self.assertIn("conditions differ", result["reason"])
        self.assertEqual(self.view(subject=check["subject"])["lessons"][0]["status"], "STATIC")

    def pending_check(self):
        self.start(checks=[self.check()], max_items=3)
        tick(self.store, "learn-repo")
        state = tick(self.store, "learn-repo")
        self.assertEqual(state["items"][2]["body"]["kind"], "repo_check")

    def test_source_change_blocks_check_and_prevents_replay(self):
        self.pending_check()
        self.write("app.py", "def main(): return None\n")
        with patch("local_learning_runtime.repo_learning.run_registered") as run:
            state = tick(self.store, "learn-repo")
            run.assert_not_called()
        self.assertEqual(state["state"], "WAITING_USER")
        self.assertIn("evidence changed", state["items"][2]["result"]["reason"])
        with self.assertRaises(RuntimeErrorBase):
            control(self.store, "learn-repo", "resume", True)

    def test_runner_revoked_during_fingerprint_is_never_launched(self):
        self.pending_check()

        def revoke(path):
            (self.store.home / "runners.json").write_text("{}")
            return file_digest(path)

        with patch("local_learning_runtime.learning.file_digest", side_effect=revoke), \
                patch("local_learning_runtime.learning.subprocess.run") as run:
            state = tick(self.store, "learn-repo")
            run.assert_not_called()
        result = state["items"][2]["result"]
        self.assertEqual(result["verdict"], "INCONCLUSIVE")
        self.assertIn("authorization changed", result["reason"])
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM validator_invocations").fetchone())

    def test_pausing_during_fingerprint_prevents_validator_launch(self):
        self.pending_check()

        def suspend(path):
            control(self.store, "learn-repo", "pause")
            return file_digest(path)

        with patch("local_learning_runtime.learning.file_digest", side_effect=suspend), \
                patch("local_learning_runtime.learning.subprocess.run") as run:
            state = tick(self.store, "learn-repo")
            run.assert_not_called()
        self.assertEqual(state["state"], "PAUSED")
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM validator_invocations").fetchone())

    def test_timeout_consumes_check_and_interruption_never_replays(self):
        self.pending_check()
        with patch("local_learning_runtime.learning.subprocess.run",
                   side_effect=subprocess.TimeoutExpired("fixture", 1)) as run:
            state = tick(self.store, "learn-repo")
            self.assertEqual(state["items"][2]["result"]["verdict"], "INCONCLUSIVE")
            self.assertEqual(state["state"], "COMPLETED")
            self.assertEqual(run.call_count, 1)
            self.assertTrue(0 < run.call_args.kwargs["timeout"] <= 30)
        self.start(name="interrupted", checks=[self.check()], max_items=3)
        tick(self.store, "interrupted")
        tick(self.store, "interrupted")
        with patch("local_learning_runtime.repo_learning.run_registered", side_effect=KeyboardInterrupt) as run:
            with self.assertRaises(KeyboardInterrupt):
                tick(self.store, "interrupted")
            self.assertEqual(tick(self.store, "interrupted")["state"], "WAITING_USER")
            with self.assertRaises(RuntimeErrorBase):
                control(self.store, "interrupted", "resume", True)
            self.assertEqual(run.call_count, 1)

    def test_slow_fingerprinting_cannot_launch_a_validator_after_the_deadline(self):
        self.pending_check()
        clock = [time.monotonic()]

        def fingerprint(path):
            clock[0] += 200
            return file_digest(path)

        with patch("time.monotonic", side_effect=lambda: clock[0]), \
                patch("local_learning_runtime.learning.file_digest", side_effect=fingerprint), \
                patch("local_learning_runtime.learning.subprocess.run") as run:
            state = tick(self.store, "learn-repo")
            run.assert_not_called()
        result = state["items"][2]["result"]
        self.assertEqual(result["verdict"], "INCONCLUSIVE")
        self.assertIn("time budget", result["reason"])
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM validator_invocations").fetchone())

    def test_new_caller_invalidates_shared_lesson_after_scan_but_unrelated_edit_does_not(self):
        subject = "search.find_results"
        self.learn(subject, max_items=2, share=True)
        original = self.view(subject=subject)["lessons"][0]
        self.write("sync.py", "def refresh_cache(): return 42\n")
        self.learn("refresh_cache", "unrelated", max_items=2)
        self.assertEqual(self.view(subject=subject)["lessons"][0]["id"], original["id"])
        self.write("extra.py", "from search import find_results\ndef extra(): return find_results('A')\n")
        self.learn("refresh_cache", "new-caller", max_items=2)
        self.assertEqual(self.view(subject=subject)["lessons"][0]["status"], "STALE")
        self.assertFalse(shared_brief(self.store, self.workspace)["lessons"])
        self.assertIsNone(repo_tip(self.store, self.workspace, "review", "", ["search.py"], 1200))
        self.learn(subject, "refresh", max_items=2, share=True)
        fresh = self.view(subject=subject)
        self.assertEqual(len(fresh["lessons"][0]["callers"]), 2)
        self.assertEqual(fresh["history"][0]["id"], original["id"])

    def test_unshown_caller_change_blocks_sharing_and_pending_check(self):
        for n in range(9):
            self.write(f"user{n}.py", f"from search import find_results\ndef call{n}(): return find_results('A')\n")
        self.start(checks=[self.check()], max_items=3, share=True)
        tick(self.store, "learn-repo")
        tick(self.store, "learn-repo")
        lesson = self.view(subject="search.find_results")["lessons"][0]
        self.assertNotIn("user8.py", [ref["path"] for ref in lesson["evidence"]])
        self.write("user8.py", "from search import find_results\ndef call8(): return find_results('B')\n")
        self.assertFalse(shared_brief(self.store, self.workspace)["lessons"])
        with patch("local_learning_runtime.repo_learning.run_registered") as run:
            state = tick(self.store, "learn-repo")
            run.assert_not_called()
        self.assertEqual(state["state"], "WAITING_USER")

    def test_correction_holds_original_lesson_and_releases_fresh_evidence(self):
        subject = "search.find_results"
        self.learn(subject, max_items=2, share=True)
        original = self.view(subject=subject)["lessons"][0]
        feedback(self.store, self.workspace, original["id"], "correct", "check exception", "app.py", 4)
        self.learn(subject, "same", max_items=2, share=True)
        self.assertEqual(self.view(subject=subject)["lessons"][0]["status"], "REVIEW")
        self.write("app.py", "from search import find_results\ndef main(): return find_results('new')\n")
        self.learn(subject, "rechecked", max_items=2, share=True)
        graph = self.view(subject=subject)
        self.assertEqual(graph["lessons"][0]["status"], "STATIC")
        self.assertEqual(graph["history"][0]["feedback"][0]["kind"], "correct")
        self.assertEqual(shared_brief(self.store, self.workspace)["lessons"][0]["id"], graph["lessons"][0]["id"])

    def test_refutation_only_holds_the_corresponding_build_and_predicate(self):
        subject = "search.find_results"
        self.learn(checks=[self.check(False)], max_items=3, share=True)
        self.learn(name="other-build", checks=[self.check(True, artifact="b")], max_items=3, share=True)
        graph = self.view(subject=subject)
        self.assertEqual(graph["lessons"][0]["status"], "STATIC")
        self.assertEqual(graph["lessons"][0]["id"], graph["checks"][0]["parent"])
        self.assertNotEqual(graph["checks"][0]["parent"], graph["checks"][1]["parent"])
        self.assertEqual(graph["history"][0]["status"], "REVIEW")
        self.assertEqual(len(shared_brief(self.store, self.workspace, subject=subject)["lessons"]), 1)

    def test_valid_result_not_hidden_by_a_newer_stale_record(self):
        subject = "search.find_results"
        original = (self.repo / "app.py").read_text()
        self.learn(subject, max_items=2, share=True)
        initial = self.view(subject=subject)["lessons"][0]
        self.write("app.py", "def main(): return 1\n")
        self.learn(subject, "second", max_items=2, share=True)
        self.write("app.py", original)
        self.learn("refresh_cache", "reverted", max_items=2)
        view = self.view(subject=subject)
        self.assertEqual(view["lessons"][0]["status"], "STATIC")
        self.assertEqual(view["lessons"][0]["id"], initial["id"])
        self.assertEqual(view["history"][0]["status"], "STALE")

    def test_chinese_intent_and_feature_goals(self):
        goal = "学习这个 repo 的架构设计思路和风格，用于写 PR"
        self.assertFalse(goal_terms(goal))
        self.assertEqual(goal_terms("学习搜索的架构设计思路"), {"search"})
        self.assertEqual(goal_terms("了解缓存风格，用于写 PR"), {"cache"})
        for name, feature, expected in (("search", "搜索", "search.find_results"),
                                        ("cache", "缓存", "sync.refresh_cache")):
            state = self.learn(feature + goal, name, max_items=2)
            self.assertEqual(state["items"][1]["result"]["focus"]["name"], expected)

    def test_cross_module_selection_and_precedents_favor_shared_and_rare_dependencies(self):
        self.write("common.py", "def prepare(): return 1\n")
        self.write("special.py", "def finalize(): return 2\n")
        imports = "from common import prepare\nfrom special import finalize\n"
        self.write("orders.py", imports + "def execute_order(): return prepare() + finalize()\n")
        self.write("peer.py", imports + "def purchase(): return prepare() + finalize()\n")
        self.write("rare.py", imports + "def close(): return finalize()\n")
        self.write("similar.py", imports + "def order(): return prepare()\n")
        for name in ("alpha", "beta"):
            self.write(name + ".py", imports + "def other(): return prepare()\n")
        state = self.learn("prepare PR for execute_order", max_items=2)
        self.assertEqual(state["items"][1]["result"]["focus"]["name"], "orders.execute_order")
        lesson = self.view(subject="orders.execute_order")["lessons"][0]
        self.assertEqual([(p["name"], p["shared"], p["via"]) for p in lesson["precedents"]], [
            ("peer.purchase", 2, "special.finalize"), ("similar.order", 1, "common.prepare"),
            ("rare.close", 1, "special.finalize"), ("alpha.other", 1, "common.prepare"),
            ("beta.other", 1, "common.prepare")])
        for clue in ("peer.purchase", "peer.py:3", "orders.py:3", "2 个依赖", "special.finalize"):
            self.assertIn(clue, lesson["pr_guidance"]["precedent"])

    def test_correction_applies_to_same_evidence_across_model_and_sharing_modes(self):
        subject = "search.find_results"
        self.learn("搜索", "shared", max_items=2, share=True)
        original = self.view(subject=subject)["lessons"][0]

        def send(endpoint, headers, raw, remaining):
            packet = json.loads(json.loads(raw)["messages"][0]["content"])
            evidence = packet["evidence"]
            if "subject" in evidence:
                self.assertEqual(evidence["subject"], subject)
                self.assertEqual(evidence["callers"], [{"name": "app.main", "path": "app.py",
                                                        "line": 4, "relation": "calls"}])
                self.assertEqual(evidence["dependencies"], [
                    {"name": "search.normalize", "path": "search.py", "relation": "calls", "line": 4, "call_line": 2}])
                self.assertEqual(evidence["tests"][0]["assertions"], [4])
                self.assertTrue(any(m.get("hint") for m in evidence["materials"]))
                for field in ("callers", "dependencies", "tests", "materials", "precedents"):
                    for ref in evidence[field]:
                        self.assertTrue(set(ref) <= {"name", "path", "line", "relation", "call_line", "hint",
                                                    "via", "shared", "assertions"})
            action = next((k for k, v in packet["actions"].items() if v["name"] == subject), "finish")
            return self.answer(action)

        with patch("local_learning_runtime.missions.send_gateway", side_effect=send):
            self.learn("搜索", "model-private", max_items=2, **self.gateway())
        private = self.view(subject=subject)["lessons"][0]
        self.assertIn("interpretation", private)
        self.assertNotEqual(original["id"], private["id"])
        self.assertEqual(original["version"], private["version"])
        self.assertEqual(shared_brief(self.store, self.workspace)["lessons"][0]["id"], original["id"])
        feedback(self.store, self.workspace, private["id"], "correct", "审核意见", "app.py", 4)
        self.assertEqual(self.view(subject=subject)["lessons"][0]["status"], "REVIEW")
        self.assertFalse(shared_brief(self.store, self.workspace)["lessons"])
        self.write("app.py", "from search import find_results\ndef main(): return find_results('other')\n")
        self.learn(subject, "relearn", max_items=2, share=True)
        updated = self.view(subject=subject)["lessons"][0]
        self.assertNotEqual(updated["version"], original["version"])
        self.assertEqual(shared_brief(self.store, self.workspace)["lessons"][0]["id"], updated["id"])

    def test_mcp_can_only_draft_and_retrieve_current_shared_lessons(self):
        invoke = self.invoke
        for key in ("approve", "share", "run", "checks", "max_model_calls"):
            with self.assertRaises(RuntimeErrorBase):
                invoke("local_repo_learn", mission="unapproved", **{key: True})
        draft = invoke("local_repo_learn", mission="from-chat", goal="搜索")
        self.assertEqual(draft["state"], "DRAFT")
        self.assertFalse(self.store.db.execute("SELECT 1 FROM repo_indexes").fetchone())
        self.learn("搜索", max_items=2)
        self.assertFalse(invoke("local_repo_graph")["lessons"])
        self.learn("缓存", "share-cache", share=True, max_items=2)
        self.assertFalse(invoke("local_repo_graph", subject="search.find_results")["lessons"])
        shared = invoke("local_repo_graph", goal="缓存")["lessons"]
        self.assertEqual([l["focus"]["name"] for l in shared], ["sync.refresh_cache"])
        self.write("sync.py", "def refresh_cache(): return False\n")
        self.assertFalse(invoke("local_repo_graph")["lessons"])
        self.learn("search.find_results", "share-search", max_items=2, share=True)
        source = self.view(subject="search.find_results")["lessons"][0]
        feedback(self.store, self.workspace, source["id"], "helpful", "private review")
        response = invoke("local_repo_graph", subject="search.find_results")
        brief = response["lessons"][0]
        self.assertEqual(brief["pr_guidance"], source["pr_guidance"])
        self.assertEqual(brief["dependencies"][0]["call_line"], 2)
        self.assertEqual(brief["tests"][0]["assertions"], [4])
        self.assertTrue(brief["materials"])
        self.assertFalse(any("hint" in ref for ref in brief["materials"]))
        self.assertFalse({"feedback", "predictions", "evidence", "reasons"} & brief.keys())
        self.assertNotIn("private review", canonical(response))

    def test_shared_brief_respects_utf8_budget_without_truncating_individual_lessons(self):
        for index in range(12):
            self.write(f"client{index}.py", "from search import find_results\n"
                                           f"def lookup{index}(): return find_results('docs')\n")
        self.learn("lookup", max_items=16, share=True)
        brief = shared_brief(self.store, self.workspace, limit=12)
        self.assertTrue(brief["lessons"] and brief["omitted"])
        self.assertLessEqual(len(canonical(brief).encode()), 12000)
        for item in brief["lessons"]:
            self.assertIn("regression", item["pr_guidance"])

    def test_cli_feedback_and_safe_offline_export(self):
        from local_learning_runtime.cli import main

        def cli(*args):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["--home", str(self.store.home), *args, "--workspace", self.workspace]), 0)
            return json.loads(output.getvalue())

        self.learn("搜索", max_items=2)
        lesson = cli("repo-graph", "--subject", "search.find_results")["lessons"][0]
        self.assertTrue(cli("repo-feedback", lesson["id"], "--kind", "correct", "--note", "核对调用方")["review"])
        path = self.base / "study.html"
        goal = "</script><script>invalid()</script>&"
        result = cli("repo-graph", "--goal", goal, "--html", str(path))
        self.assertEqual(result["output"], str(path))
        html = path.read_text(encoding="utf-8")
        self.assertIn("Content-Security-Policy", html)
        self.assertIn("default-src 'none'", html)
        self.assertIn("script-src 'sha256-", html)
        self.assertNotIn("unsafe-inline", html)
        self.assertNotIn(goal, html)
        payload = html.split('<script id="graph" type="application/json">')[1].split("</script>")[0]
        snapshot = json.loads(payload)
        self.assertEqual(snapshot["goal"], goal)
        self.assertTrue(snapshot["editor"]["search.py"].startswith("vscode://file"))
        self.assertTrue(snapshot["editor"]["search.py"].endswith("/search.py"))
        self.assertEqual(snapshot["editor"].keys(), {ref["path"] for ref in snapshot["nodes"]})
        export_graph(self.view(), path, root=self.repo)
        path.write_text("<html>other file</html>", encoding="utf-8")
        with self.assertRaises(RuntimeErrorBase):
            export_graph(self.view(), path, root=self.repo)
        self.assertEqual(path.read_text(encoding="utf-8"), "<html>other file</html>")

    def test_windows_stamp_uses_birthtime_to_match_stat_and_fstat(self):
        from types import SimpleNamespace
        from local_learning_runtime.repo_index import stamp

        by_path = SimpleNamespace(st_dev=1, st_ino=2, st_size=30, st_mtime_ns=400,
                                  st_ctime_ns=100, st_birthtime_ns=100)
        by_fd = SimpleNamespace(st_dev=1, st_ino=2, st_size=30, st_mtime_ns=400,
                                st_ctime_ns=200, st_birthtime_ns=100)
        modified = SimpleNamespace(st_dev=1, st_ino=2, st_size=30, st_mtime_ns=500,
                                   st_ctime_ns=200, st_birthtime_ns=100)
        with patch("local_learning_runtime.repo_index.os.name", "nt"):
            self.assertEqual(stamp(by_path), stamp(by_fd))
            self.assertNotEqual(stamp(by_path), stamp(modified))
        with patch("local_learning_runtime.repo_index.os.name", "posix"):
            self.assertNotEqual(stamp(by_path), stamp(by_fd))

    def test_vscode_file_url_handles_posix_windows_and_spaces(self):
        from pathlib import PurePosixPath
        from local_learning_runtime.repo_page import _vscode_file_url

        self.assertEqual(_vscode_file_url(PurePosixPath("/Users/dev/my repo/app.py")),
                         "vscode://file/Users/dev/my%20repo/app.py")
        self.assertEqual(_vscode_file_url(PureWindowsPath(r"C:\Users\dev\my repo\app.py")),
                         "vscode://file/C:/Users/dev/my%20repo/app.py")

    def test_mission_schema_matches_all_repository_learning_modes(self):
        schema_path = Path(__file__).resolve().parents[1] / "schemas" / "mission.v1.schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        explore = next(item for item in schema["properties"]["questions"]["items"]["oneOf"]
                       if item["properties"]["kind"].get("const") == "explore_repo")
        self.assertEqual(set(explore["properties"]["mode"]["enum"]), {"agent", "background", "gateway", "static"})
        self.assertIn("profile", explore["properties"])
        self.assertIn("model", explore["properties"])
        self.assertEqual(set(explore["allOf"][0]["if"]["properties"]["mode"]["enum"]), {"agent", "background"})
        self.assertEqual(explore["allOf"][1]["then"]["required"], ["profile"])
        for options in (
            {"mode": "agent", "host": "codex"},
            {"mode": "background", "host": "copilot", "profile": str((self.base / "prof").resolve()),
             "model": "gpt-5", "max_model_calls": 2},
            {"mode": "static"},
            {"mode": "gateway", "max_model_calls": 1, "max_spend_micro": 1000},
        ):
            spec = mission_spec(self.workspace, "schema-" + options["mode"], **options)
            repo_learning.validate_question(spec, spec["questions"][0])

    def test_subdirectory_git_commit_and_deep_source_priority_over_submodule_configs(self):
        git_root = self.base / "monorepo"
        sub = git_root / "android"
        (sub / "chat" / "src" / "main" / "kotlin" / "com" / "acme" / "chat").mkdir(parents=True)
        (sub / "chat" / "src" / "main" / "kotlin" / "com" / "acme" / "chat" / "ChatSession.kt").write_text(
            "package com.acme.chat\nclass ChatSession { fun start() {} }\n", encoding="utf-8")
        (sub / "chat" / "src" / "main" / "res" / "values").mkdir(parents=True)
        for i in range(10):
            (sub / f"mod{i}").mkdir(parents=True)
            (sub / f"mod{i}" / "build.gradle.kts").write_text("plugins {}\n", encoding="utf-8")
            (sub / f"mod{i}" / "README.md").write_text("# Module\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=git_root, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=git_root, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=git_root, check=True)
        subprocess.run(["git", "add", "."], cwd=git_root, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=git_root, check=True)
        expected_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=git_root).decode().strip()

        ws = "mono/android"
        self.store.register(ws, sub, "android")
        authorize(self.store, [ws], True)
        contract = mission_spec(ws, "deep-kt", "学习 ChatSession 的架构", mode="static", max_items=2, max_files=3)
        create_mission(self.store, contract)
        control(self.store, "deep-kt", "approve", True)
        state = control(self.store, "deep-kt", "start")
        while state["state"] == "RUNNING":
            state = tick(self.store, "deep-kt")
        self.assertEqual(state["items"][0]["result"]["commit"], expected_head)
        graph = RepoGraph(self.store, ws)
        self.assertIn("chat/src/main/kotlin/com/acme/chat/ChatSession.kt", graph.files)
        self.assertEqual(state["items"][1]["result"]["focus"]["name"], "com.acme.chat.ChatSession")

    def test_background_cli_accepts_single_json_fence_but_rejects_prose(self):
        from local_learning_runtime.missions import _parse_planner_json

        fenced = b'```json\n{"next": "finish", "inference": "a", "expected": "b", "falsifier": "c"}\n```\n'
        self.assertEqual(_parse_planner_json(fenced)["next"], "finish")
        plain = b'{"next": "finish"}'
        self.assertEqual(_parse_planner_json(plain)["next"], "finish")
        with self.assertRaises(ValueError):
            _parse_planner_json(b'Here is my answer:\n```json\n{"next": "finish"}\n```')

    def test_graph_view_includes_layered_architecture_and_multihop_flows(self):
        self.learn("find_results", max_items=2)
        view = self.view(limit=6)
        arch = view["architecture"]
        self.assertTrue(arch["layers"])
        self.assertTrue(arch["overview"]["what"] and arch["overview"]["how"])
        mod_names = {m["name"] for m in arch["modules"]}
        self.assertTrue({"app", "search"}.issubset(mod_names))
        search_mod = next(m for m in arch["modules"] if m["name"] == "search")
        self.assertEqual(search_mod["status"], "STATIC")
        self.assertTrue(search_mod["summary"])
        self.assertTrue(any(e["source"] == "app.py" and e["target"] == "search.py" for e in arch["edges"]))
        chains = view["flows"]["chains"]
        self.assertTrue(chains)
        find_chain = next(c for c in chains if c["title"] == "find_results")
        self.assertIn("main", find_chain["subtitle"])
        self.assertIn("normalize", find_chain["subtitle"])
        self.assertGreaterEqual(find_chain["test_count"], 1)
        path = self.base / "visual.html"
        export_graph(view, path, root=self.repo)
        html = path.read_text(encoding="utf-8")
        for section_id in ('id="sec-cap"', 'id="sec-flow"', 'id="sec-arch"'):
            self.assertIn(section_id, html)
        self.assertNotIn("innerHTML", html)

    def test_agent_finish_narrative_is_validated_bound_rendered_and_invalidated_on_edit_or_feedback(self):
        self.start(mode="agent", max_items=2, share=True)
        index = self.claim()
        narrative = {
            "repo_summary": "轻量搜索示例库：提供入口调用、查询归一化与同步缓存刷新。",
            "capabilities": [
                {"title": "查询归一化与检索", "what": "将外部查询词标准化为小写并返回结果。",
                 "modules": ["app", "search"], "evidence": ["search.py:1"]},
            ],
            "flows": [
                {"title": "搜索查询主流程", "goal": "用户输入查询词后如何完成标准化检索",
                 "steps": [
                     {"title": "接收入口请求", "how": "app.main 发起搜索调用", "module": "app", "code": "app.py:3"},
                     {"title": "统一文本格式", "how": "find_results 委托 normalize 转为小写", "module": "search", "code": "search.py:1"},
                 ]},
            ],
            "architecture_notes": [
                {"module": "app", "layer": "entry", "role": "对外应用入口，发起检索请求", "path": "app.py"},
                {"module": "search", "layer": "domain", "role": "核心查询与文本归一化实现", "path": "search.py"},
            ],
        }
        with self.assertRaises(RuntimeErrorBase):
            self.submit(index, "search.find_results", narrative=narrative)
        self.submit(index, "search.find_results")
        last = self.claim()
        self.assertEqual(list(last["packet"]["actions"]), ["finish"])
        self.assertIn("synthesis", last["packet"]["evidence"])
        self.assertTrue(last["packet"]["evidence"]["synthesis"]["readme_hints"])
        self.assertTrue(last["packet"]["evidence"]["synthesis"]["modules"])

        bad_path = json.loads(json.dumps(narrative))
        bad_path["flows"][0]["steps"][0]["code"] = "ghost/missing.py:10"
        with self.assertRaises(RuntimeErrorBase):
            self.submit(last, narrative=bad_path)

        bad_secret = json.loads(json.dumps(narrative))
        bad_secret["repo_summary"] = "leak user@example.com"
        with self.assertRaises(RuntimeErrorBase):
            self.submit(last, narrative=bad_secret)

        done = self.submit(last, narrative=narrative)
        self.assertEqual(done["status"], "COMPLETED")
        self.assertTrue(done.get("narrative"))
        view = self.view()
        self.assertEqual(view["narrative"]["id"], done["narrative"])
        self.assertEqual(view["narrative"]["narrative"]["repo_summary"], narrative["repo_summary"])
        path = self.base / "narrative.html"
        export_graph(view, path, root=self.repo)
        html = path.read_text(encoding="utf-8")
        payload = json.loads(html.split('<script id="graph" type="application/json">')[1].split("</script>")[0])
        self.assertEqual(payload["narrative"]["narrative"]["capabilities"][0]["title"], "查询归一化与检索")
        self.assertEqual(payload["editor"].keys(), {ref["path"] for ref in payload["nodes"]})

        # Human correction holds the narrative in REVIEW
        feedback(self.store, self.workspace, done["narrative"], "correct", "补充异常分支说明", "search.py", 1)
        held = self.view()
        self.assertIsNone(held["narrative"])
        self.assertTrue(any(h["id"] == done["narrative"] and h["status"] == "REVIEW" for h in held["history"]))

        # Source edit marks an accepted narrative STALE
        self.start(mode="agent", name="learn-2", max_items=2)
        idx2 = self.claim(name="learn-2")
        self.submit(idx2, "search.find_results")
        fin2 = self.claim(name="learn-2")
        done2 = self.submit(fin2, narrative=narrative)
        self.assertEqual(self.view()["narrative"]["id"], done2["narrative"])
        self.write("search.py", "def find_results(term):\n    return term.strip().lower()\n")
        stale_view = self.view()
        self.assertIsNone(stale_view["narrative"])
        self.assertTrue(any(h["id"] == done2["narrative"] and h["status"] == "STALE" for h in stale_view["history"]))

    def test_shared_repo_knowledge_enters_unified_taxonomy_as_unverified_reference_below_verified_memos(self):
        from local_learning_runtime.context import packet
        from local_learning_runtime.learning import search
        from local_learning_runtime.memos import propose_memo

        # 1) Unshared repo findings never leak into unified search or experience context.
        self.learn("find_results", name="private-run", max_items=2, share=False)
        self.assertFalse([m for m in search(self.store, self.repo, "find_results", "s-priv")["matches"]
                          if m["kind"] == "reference"])
        ctx_priv = packet(self.store, self.repo, "find_results", "s-priv", level=2)
        self.assertFalse([i for i in ctx_priv["items"] if i["kind"] == "reference"])

        # 2) Shared lesson + narrative enter search & context L0/L1/L2/L3 as UNVERIFIED_REFERENCE.
        self.start(mode="agent", name="shared-run", max_items=2, share=True)
        idx = self.claim(name="shared-run")
        self.submit(idx, "search.find_results")
        fin = self.claim(name="shared-run")
        narrative = {
            "repo_summary": "示例检索仓库：负责 find_results 归一化搜索。",
            "capabilities": [
                {"title": "查询归一化", "what": "将 find_results 输入转小写。",
                 "modules": ["app", "search"], "evidence": ["search.py:1"]},
            ],
            "flows": [
                {"title": "检索主流程", "goal": "执行 find_results 查询",
                 "steps": [
                     {"title": "入口调用", "how": "app.main 发起检索", "module": "app", "code": "app.py:3"},
                     {"title": "规范化处理", "how": "search.find_results 转小写", "module": "search", "code": "search.py:1"},
                 ]},
            ],
            "architecture_notes": [
                {"module": "search", "layer": "domain", "role": "核心搜索与归一化", "path": "search.py"},
            ],
        }
        done = self.submit(fin, narrative=narrative)
        self.assertEqual(done["status"], "COMPLETED")

        # 3) Verified Memo strictly outranks UNVERIFIED_REFERENCE on the same query.
        memo_spec = {
            "schema": "llr.memo.v2", "id": "memo-search-rule", "workspace": self.workspace,
            "kind": "rule", "title": "find_results 必须先做输入归一化",
            "when": "修改 search.find_results 时", "rule": "所有入口统一经 normalize 处理",
            "trap": "绕过 normalize 会导致大小写不敏感失效",
            "lesson": {"basis": "observed", "why": "单测验证了大写输入转小写", "transfer": "新增入口沿用 normalize"},
            "verification": {"method": "test_case", "summary": "tests/test_search.py 通过",
                             "anchors": [{"path": "search.py", "sha256": file_digest(self.repo / "search.py"),
                                          "symbols": ["find_results"]}]},
        }
        propose_memo(self.store, memo_spec, 0, True)

        sr = search(self.store, self.repo, "find_results", "s-rank")["matches"]
        kinds = [m["kind"] for m in sr]
        self.assertIn("memo", kinds)
        self.assertIn("reference", kinds)
        self.assertLess(kinds.index("memo"), kinds.index("reference"))
        ref_cards = [m for m in sr if m["kind"] == "reference"]
        self.assertTrue(all(r["status"] == "UNVERIFIED_REFERENCE" and r["not_runtime_verified"] for r in ref_cards))
        self.assertIn("narrative", {r["ref_kind"] for r in ref_cards})
        self.assertIn("lesson", {r["ref_kind"] for r in ref_cards})

        l0 = packet(self.store, self.repo, "find_results", "s-l0", level=0)
        ref_theme = next(t for t in l0["items"] if t["id"] == "reference")
        self.assertEqual(ref_theme["title"], "参考待验证")
        self.assertGreaterEqual(ref_theme["count"], 2)

        l2 = packet(self.store, self.repo, "find_results", "s-l2", level=2)
        l2_kinds = [i["kind"] for i in l2["items"]]
        self.assertLess(l2_kinds.index("memo"), l2_kinds.index("reference"))
        ref_node = next(i for i in l2["items"] if i["kind"] == "reference")
        self.assertEqual(ref_node["reuse"], "UNVERIFIED_REFERENCE")
        self.assertTrue(ref_node["not_runtime_verified"])

        l3 = packet(self.store, self.repo, "find_results", "s-l3", level=3,
                    node=ref_node["id"], revision=l2["revision"])
        self.assertTrue(l3["items"])
        self.assertEqual(l3["items"][0]["reuse"], "UNVERIFIED_REFERENCE")

        # 4) Source edit live-blocks pinned L2/L3 reference and hides it from fresh search.
        self.write("search.py", "def find_results(term):\n    return term.strip().lower()\n")
        l3_stale = packet(self.store, self.repo, "find_results", "s-l3-stale", level=3,
                          node=ref_node["id"], revision=l2["revision"])
        self.assertEqual(l3_stale["items"][0]["reuse"], "BLOCKED")
        sr_stale = search(self.store, self.repo, "find_results", "s-stale")["matches"]
        self.assertFalse([m for m in sr_stale if m["kind"] == "reference"])

    def test_cross_language_implements_reverse_index_and_invalidation(self):
        # Python inheritance
        self.write("contracts.py", "class Reporter:\n    def send(self, event):\n        pass\n")
        self.write("metrics.py", "from contracts import Reporter\n\nclass MetricsReporter(Reporter):\n"
                                 "    def send(self, event):\n        return event\n")
        # Kotlin interface, sealed hierarchy, delegation, and wildcard import
        self.write("telemetry/Logger.kt",
                   "package acme.telemetry\n\ninterface EventLogger {\n    fun log(name: String)\n}\n"
                   "sealed interface TelemetryEvent {\n    data class Click(val id: String) : TelemetryEvent()\n}\n")
        self.write("telemetry/AppLogger.kt",
                   "package acme.app\nimport acme.telemetry.*\n\n"
                   "class AppEventLogger(private val d: EventLogger) : EventLogger by d {\n"
                   "    override fun log(name: String) {}\n}\n")
        # Java extends + implements
        self.write("telemetry/JavaLogger.java",
                   "package acme.javaapp;\nimport acme.telemetry.EventLogger;\n\n"
                   "public class JavaEventLogger implements EventLogger {\n"
                   "    public void log(String name) {}\n}\n")
        # TypeScript declaration implements
        self.write("web/logger.ts",
                   "export interface WebSink { emit(x: string): void }\n"
                   "export class ConsoleSink implements WebSink { emit(x: string) {} }\n")

        self.learn("EventLogger Reporter WebSink", name="impl-pass", max_items=6, share=True)
        graph = RepoGraph(self.store, self.workspace)

        py_lesson = graph.lesson(graph._unique("contracts.Reporter"))
        self.assertEqual([r["name"] for r in py_lesson["implementations"]], ["metrics.MetricsReporter"])
        py_sub = graph.lesson(graph._unique("metrics.MetricsReporter"))
        self.assertEqual([r["name"] for r in py_sub["supertypes"]], ["contracts.Reporter"])

        kt_lesson = graph.lesson(graph._unique("acme.telemetry.EventLogger"))
        self.assertEqual({r["name"] for r in kt_lesson["implementations"]},
                         {"acme.app.AppEventLogger", "acme.javaapp.JavaEventLogger"})
        # Method on interface also surfaces enclosing interface's concrete implementations.
        kt_method = graph.lesson(graph._unique("acme.telemetry.EventLogger.log"))
        self.assertEqual({r["name"] for r in kt_method["implementations"]},
                         {"acme.app.AppEventLogger", "acme.javaapp.JavaEventLogger"})
        # Nested sealed subclass links to sealed interface, and does not list siblings as its own implementations.
        sealed_lesson = graph.lesson(graph._unique("acme.telemetry.TelemetryEvent"))
        self.assertEqual([r["name"] for r in sealed_lesson["implementations"]],
                         ["acme.telemetry.TelemetryEvent.Click"])
        nested_sub = graph.lesson(graph._unique("acme.telemetry.TelemetryEvent.Click"))
        self.assertEqual(nested_sub["implementations"], [])
        self.assertEqual([r["name"] for r in nested_sub["supertypes"]], ["acme.telemetry.TelemetryEvent"])
        # TypeScript implements edge works too.
        ts_lesson = graph.lesson(graph._unique("web.logger.WebSink"))
        self.assertEqual([r["name"] for r in ts_lesson["implementations"]], ["web.logger.ConsoleSink"])

        # Adding a new implementation invalidates the interface's cached lesson signature.
        before_sig = graph._signature(graph._unique("acme.telemetry.EventLogger"))
        self.write("telemetry/ExtraLogger.kt",
                   "package acme.extra\nimport acme.telemetry.EventLogger\n\n"
                   "class ExtraEventLogger : EventLogger {\n    override fun log(name: String) {}\n}\n")
        self.learn("ExtraEventLogger", name="impl-refresh", max_items=2, share=True)
        graph2 = RepoGraph(self.store, self.workspace)
        after_sig = graph2._signature(graph2._unique("acme.telemetry.EventLogger"))
        self.assertNotEqual(before_sig, after_sig)
        self.assertEqual(len(graph2.implementations_of(graph2._unique("acme.telemetry.EventLogger"))), 3)

    def test_git_cochange_companion_graph_surfaces_non_code_companions_and_filters_secrets(self):
        git_env = dict(os.environ, GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.com",
                       GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.com")

        def git(*args):
            subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=self.repo, env=git_env, check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        git("init", "-b", "main")
        self.write("gates.py", "def enable_billing(): return False\n")
        self.write("generated-gates.json", '{"gates": []}\n')
        self.write("docs/gates.md", "# Gates\n")
        self.write("secret.env", "API_KEY=dummy\n")
        git("add", ".")
        git("commit", "-m", "initial")

        # 3 commits where gates.py co-changes with generated-gates.json and docs/gates.md (and secret.env).
        for idx in range(1, 4):
            self.write("gates.py", f"def enable_billing(): return {idx}\n")
            self.write("generated-gates.json", f'{{"gates": [{idx}]}}\n')
            self.write("docs/gates.md", f"# Gates v{idx}\n")
            self.write("secret.env", f"API_KEY=dummy{idx}\n")
            git("add", ".")
            git("commit", "-m", f"update gates {idx}")

        self.learn("enable_billing", name="cochange-run", max_items=3, share=True)
        graph = RepoGraph(self.store, self.workspace)
        companions = graph.co_changes_for("gates.py")
        comp_paths = [c["path"] for c in companions]
        self.assertIn("generated-gates.json", comp_paths)
        self.assertIn("docs/gates.md", comp_paths)
        # Privacy boundary: private/env files never enter co-change companions.
        self.assertNotIn("secret.env", comp_paths)

        # Shared brief exposes companions & PR guidance cleanly.
        brief = shared_brief(self.store, self.workspace, goal="enable_billing")
        self.assertTrue(brief["lessons"])
        first_companions = [c["path"] for c in brief["lessons"][0].get("companions", [])]
        self.assertIn("generated-gates.json", first_companions)
        self.assertIn("companions", brief["lessons"][0].get("pr_guidance", {}))

    def test_repo_topics_idf_denoises_ubiquitous_term_in_multi_term_goal(self):
        # Create 15 generic "*telemetry*.py" noise files plus 1 specific multi-term target.
        for i in range(15):
            self.write(f"telemetry_noise_{i}.py", f"def log_telemetry_{i}(): return {i}\n")
        self.write("billing_gas_gauge_telemetry.py", "def log_gas_gauge_telemetry(): return 1\n")

        self.learn("telemetry gas gauge billing", name="idf-topics", max_items=3)
        graph = RepoGraph(self.store, self.workspace)
        top = graph.topics("telemetry gas gauge billing", limit=3)
        self.assertEqual(top[0]["path"], "billing_gas_gauge_telemetry.py")

    def test_gradle_topology_manifest_seeding_and_balanced_quota_prevent_module_starvation(self):
        self.write("settings.gradle.kts",
                   'include(":core", ":features:giant-noise", ":features:model-switcher", ":services:catalog")\n')
        self.write("features/model-switcher/build.gradle.kts",
                   'dependencies { implementation(projects.core); implementation(project(":services:catalog")) }\n')
        self.write("core/src/main/kotlin/Core.kt", "package acme.core\ninterface TurnOptions\n")
        self.write("services/catalog/src/main/kotlin/Catalog.kt",
                   "package acme.catalog\nclass ThinkingLevelsMapper { fun map() = listOf(\"high\") }\n")
        self.write("features/model-switcher/src/main/kotlin/Switcher.kt",
                   "package acme.switcher\nclass ModelSwitcherViewModel { fun selectEffort() = true }\n")
        # Populate 55 noisy files in :features:giant-noise matching "picker" so greedy scan would starve switcher.
        for i in range(55):
            self.write(f"features/giant-noise/src/main/kotlin/GiantPicker{i}.kt",
                       f"package acme.noise\nclass GiantPicker{i} {{ fun pick() = {i} }}\n")

        self.learn("model switcher effort thinking levels picker catalog", name="topo-run",
                   max_items=3, max_files=35, share=True)
        graph = RepoGraph(self.store, self.workspace)
        self.assertIn("features/model-switcher/src/main/kotlin/Switcher.kt", graph.files)
        self.assertIn("services/catalog/src/main/kotlin/Catalog.kt", graph.files)
        topo = graph.view("model switcher catalog")["topology"]
        self.assertEqual(topo["kind"], "gradle")
        mod_map = {m["name"]: m for m in topo["modules"]}
        self.assertIn(":features:model-switcher", mod_map)
        self.assertEqual(set(mod_map[":features:model-switcher"]["deps"]), {":core", ":services:catalog"})

    def test_on_demand_scoped_drilldown_indexes_missed_subtree_and_enforces_share_consent(self):
        # First learn WITHOUT sharing: scoped drilldown via MCP must be refused.
        self.learn("find_results", name="unshared-run", max_items=2, max_files=4, share=False)
        self.write("deep/submod/Contract.kt",
                   "package acme.deep\ninterface EffortProvider { fun current(): String }\n")
        self.write("deep/submod/Impl.kt",
                   "package acme.deep\nclass DefaultEffortProvider : EffortProvider { override fun current() = \"high\" }\n")
        with self.assertRaises(RuntimeErrorBase):
            self.invoke("local_repo_graph", scope="deep/submod", goal="effort")

        # Share an existing small scan BEFORE deep/submod is indexed (using max_files=1 so deep/submod stays unindexed).
        self.learn("find_results", name="shared-small", max_items=2, max_files=1, share=True)
        g_before = RepoGraph(self.store, self.workspace)
        self.assertNotIn("deep/submod/Contract.kt", g_before.files)

        # On-demand scoped drilldown via local_repo_graph indexes deep/submod and returns interfaces + impls!
        res = self.invoke("local_repo_graph", scope="deep/submod", goal="EffortProvider")
        self.assertIn("drilldown", res)
        drill = res["drilldown"]
        self.assertEqual(drill["scope"], "deep/submod")
        self.assertGreaterEqual(drill["files_indexed"], 2)
        self.assertEqual(drill["scan"]["indexed_new"], 2)
        iface_names = {i["name"] for i in drill["interfaces"]}
        self.assertIn("acme.deep.EffortProvider", iface_names)
        effort_iface = next(i for i in drill["interfaces"] if i["name"] == "acme.deep.EffortProvider")
        self.assertEqual([impl["name"] for impl in effort_iface["implementations"]], ["acme.deep.DefaultEffortProvider"])

    def test_dual_source_cooccurrence_surfaces_activity_companions_without_git(self):
        from local_learning_runtime.activity import record_artifacts
        self.write("feature_gate.py", "def enable_effort(): return False\n")
        self.write("docs/feature_gates.md", "# Feature Gates\n")
        # No git repo initialized in self.repo — pure Core cross-session activity co-occurrence!
        for sess in ("s1", "s2", "s3"):
            record_artifacts(self.store, self.workspace, sess,
                             [self.repo / "feature_gate.py", self.repo / "docs/feature_gates.md"])
        self.learn("enable_effort", name="act-co-run", max_items=3, share=True)
        graph = RepoGraph(self.store, self.workspace)
        comps = graph.co_changes_for("feature_gate.py")
        self.assertEqual(comps[0]["path"], "docs/feature_gates.md")
        self.assertEqual(comps[0]["source"], "activity")
        brief = shared_brief(self.store, self.workspace, goal="enable_effort")
        self.assertTrue(any(
            c["path"] == "docs/feature_gates.md" and c["source"] == "activity"
            for l in brief["lessons"] for c in l.get("companions", [])
        ))

