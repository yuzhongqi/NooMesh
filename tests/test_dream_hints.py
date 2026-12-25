"""A busy Codex recall packet still carries complete, workspace-scoped Dream hints."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from local_learning_runtime import episodes, growth, host_dream, missions, repo_learning, study, tutor
from local_learning_runtime.clients import hook
from local_learning_runtime.core import Store, canonical
from local_learning_runtime.learning import authorize


class DreamHintTests(unittest.TestCase):
    ws = "demo/generic"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "state")
        self.addCleanup(self.store.close)
        self.setup_workspace(self.ws, Path(tmp.name) / "repo")

    def setup_workspace(self, workspace, repo):
        self.ws, self.repo = workspace, repo
        self.repo.mkdir()
        (self.repo / "core.py").write_text("class Core: pass", encoding="utf-8")
        self.store.register(self.ws, self.repo, "generic")
        authorize(self.store, [self.ws], True)

    def prompt(self, session):
        data = hook(self.store, "codex-hooks", "userPromptSubmitted", {
            "cwd": str(self.repo), "sessionId": session, "prompt": "feature settings"})
        raw = data["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(raw.encode()), 2000)
        return json.loads(raw)

    def test_busy_recall_keeps_job_and_reader_question_without_recording_omitted_items(self):
        spec = {"title": "Avoid coupling feature settings to callers", "signal": "review",
                "when": "Adding a feature", "decision": "将设置保存在功能模块内，避免每次增加选项都改动共享组件。",
                "why": "It may affect other features.", "trap": "Duplicating state",
                "transfer": "Add a new feature.", "path": "core.py", "symbols": ["class Core"]}
        for i in range(3):
            row = episodes.capture_episode(self.store, self.ws, dict(spec, task=str(i)))
            episodes.review_episode(self.store, self.ws, row["id"], 1, "publish", True)
        baseline = self.prompt("baseline")
        self.assertNotIn("learning", baseline)
        self.assertEqual(baseline["budget"]["utf8_bytes"], 2000)

        host_dream.configure(self.store, self.ws, "codex", "auto", True)
        report = {"headline": "Check how features use settings", "insights": [{
            "title": "Keep settings in the right place", "why": "An import may link unrelated features.",
            "principle": "Keep options local unless the caller owns the policy.",
            "try_next": "Add another feature.", "question": "Which modules change?", "sources": [1]}]}
        saved = study.save_from_memos(self.store, self.ws, report,
                                      [{"kind": "episode", "id": row["id"], "version": 1}], True)
        question = "How would changing defaults work?"
        tutor.ask(self.store, self.ws, saved["explanation_ids"][0], question, True)
        growth.stage(self.store, self.ws, dict(spec, task="new", title="Separate old and new settings"))

        result = self.prompt("busy")
        hints = result["learning"]
        self.assertEqual((hints["host"], hints["workspace"]), ("codex", self.ws))
        self.assertGreater(len(canonical(dict(baseline, learning=hints)).encode()), 2000)
        self.assertNotIn(question, canonical(result))
        self.assertIn("local_episode_capture", hints["capture"])
        for key, tools in (("pending", ("local_dream_claim", "local_dream_submit")),
                           ("question", ("local_study_pending", "local_study_reply"))):
            for tool in tools:
                self.assertIn(tool, hints[key])
        self.assertTrue(result["items"])
        self.assertLess(len(result["items"]), len(baseline["items"]))
        self.assertEqual(result["next_cursor"], len(result["items"]))
        reads = self.store.db.execute("SELECT node FROM context_reads WHERE session='busy'")
        self.assertEqual({r[0] for r in reads}, {item["id"] for item in result["items"]})
        self.assertEqual(host_dream.status(self.store, self.ws)["status"], "QUEUED")

    def test_other_provider_does_not_reserve_codex_space(self):
        host_dream.configure(self.store, self.ws, "copilot", "auto", True)
        result = self.prompt("other")
        self.assertNotIn("learning", result)
        self.assertEqual(result["budget"]["utf8_bytes"], 2000)
        hints = growth.prompt_hints(self.store, self.ws, "copilot")["learning"]
        self.assertEqual(set(hints), {"workspace", "host", "capture"})

    def test_long_agent_identifiers_reserve_minimum_recall_with_busy_dream(self):
        self.setup_workspace("ws-x/" * 40, self.repo.parent / "another")
        mission = "learn-x/" * 25
        missions.create_mission(self.store, repo_learning.mission_spec(self.ws, mission))
        missions.control(self.store, mission, "approve", True)
        missions.control(self.store, mission, "start")
        busy = {"host": "codex", "jobs": [{"status": "QUEUED"}]}
        with patch.object(tutor, "has_pending", return_value=True), patch.object(host_dream, "status", return_value=busy):
            packet = self.prompt("agent-ready")
        hints = packet["learning"]
        self.assertEqual((hints["workspace"], hints["mission"], hints["host"]), (self.ws, mission, "codex"))
        self.assertGreaterEqual(packet["budget"]["utf8_bytes"], 1000)
        self.assertNotIn("capture", hints)
        self.assertIn("local_repo_claim", hints["repository"])
        self.assertIn("local_repo_submit", hints["repository"])

    def test_only_the_available_authorized_agent_job_is_prompted(self):
        def pending(host="codex"):
            return growth.prompt_hints(self.store, self.ws, host).get("learning", {}).get("repository")

        mission = "learn-agent"
        missions.create_mission(self.store, repo_learning.mission_spec(self.ws, mission, max_items=2))
        missions.control(self.store, mission, "approve", True)
        self.assertIsNone(pending())
        missions.control(self.store, mission, "start")
        self.assertIsNone(pending("copilot"))
        self.assertEqual(self.prompt("agent-ready")["learning"]["mission"], mission)
        missions.control(self.store, mission, "pause")
        self.assertIsNone(pending())
        missions.control(self.store, mission, "resume", True)
        self.assertTrue(pending())
        (self.store.home / "automation.json").unlink()
        self.assertIsNone(pending())
        authorize(self.store, [self.ws], True)
        for state in ("RUNNING", "COMPLETED"):
            self.assertTrue(pending())
            claimed = missions.claim_repo(self.store, self.ws, "codex", mission)
            self.assertIsNone(pending())
            report = {"next": next(iter(claimed["packet"]["actions"])), "inference": "入口可能负责调度。",
                      "expected": "入口会调用服务。", "falsifier": "调用被绕过。"}
            result = missions.submit_repo(self.store, self.ws, "codex", mission, claimed["lease"], report)
            self.assertEqual(result["status"], state)
        self.assertIsNone(pending())
