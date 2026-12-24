"""Strategies observe by default. Only comparable, real diffs support a repair claim."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from local_learning_runtime import strategies
from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.clients import hook
from local_learning_runtime.core import Store, RuntimeErrorBase, file_digest
from local_learning_runtime.feedback import record_feedback
from local_learning_runtime.learning import authorize, forget_workspace
from local_learning_runtime.memos import propose_memo, revise_memo
from local_learning_runtime.rulepacks import set_rulepack


class StrategyTests(unittest.TestCase):
    ws, memo = "demo/android", "feature-owner"
    text = "Move feature settings behind the shared contract"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.store = Store(root / "runtime")
        self.addCleanup(self.store.close)
        self.store.register(self.ws, self.repo, "android")
        authorize(self.store, [self.ws], True)
        self.file = self.repo / "Contract.kt"
        self.file.write_text("interface Contract", encoding="utf-8")
        self.spec = {"schema": "llr.memo.v2", "id": self.memo, "workspace": self.ws, "kind": "rule",
                     "title": self.text, "when": "Extending the shared contract", "rule": "Use the interface",
                     "trap": "A shared layer would depend on the feature",
                     "lesson": {"basis": "inferred", "why": "A concrete import may couple unrelated layers",
                                "transfer": "Try adding another implementation"},
                     "verification": {"method": "source_symbol_contract", "summary": "Checked the declaration",
                                      "anchors": [{"path": self.file.name, "sha256": file_digest(self.file),
                                                   "symbols": ["interface Contract"]}]}}
        propose_memo(self.store, self.spec, 0, True)

    def set_mode(self, mode, expected=0, restore=None):
        return strategies.configure(self.store, self.ws, self.memo, 1, mode, expected, True, restore=restore)

    def suggest(self, task):
        return strategies.consider(self.store, self.ws, task, "plan", self.text)

    def test_shadow_approval_revision_and_rollback(self):
        self.assertIsNone(self.suggest("unknown"))
        with self.assertRaises(RuntimeErrorBase):
            strategies.configure(self.store, self.ws, self.memo, 1, "suggest", 0, False)
        self.set_mode("shadow")
        self.assertIsNone(self.suggest("one"))
        self.assertIsNone(self.suggest("one"))
        self.assertEqual(strategies.report(self.store, self.ws)["events"], {"shadow": 1})
        with self.assertRaisesRegex(RuntimeErrorBase, "conflict"):
            self.set_mode("suggest")
        self.set_mode("suggest", 1)
        self.assertIsNone(strategies.consider(self.store, self.ws, "copy", "plan", "Fix punctuation"))
        self.assertIsNone(strategies.consider(self.store, self.ws, "else", "edit", paths=["unrelated.kt"]))
        self.assertTrue(strategies.consider(self.store, self.ws, "direct", "edit", paths=[self.file.name]))
        tip = self.suggest("two")
        self.assertEqual(tip["memo"], self.memo)
        self.assertIsNone(self.suggest("two"))
        self.set_mode("paused", 2)
        self.assertIsNone(self.suggest("three"))
        with self.assertRaisesRegex(RuntimeErrorBase, "Stale"):
            strategies.respond(self.store, self.ws, tip["id"], "adopted", True)
        self.assertEqual(self.set_mode("rollback", 3, 1)["mode"], "shadow")
        self.assertIsNone(self.suggest("four"))
        revise_memo(self.store, self.ws, self.memo, 1, {"rule": "Review the interface"}, True)
        self.assertEqual(strategies.report(self.store, self.ws)["policies"][0]["effective"], "held")
        forget_workspace(self.store, self.ws, True)
        self.assertEqual(strategies.report(self.store, self.ws)["policies"], [])

    def test_actual_hook_and_repeated_mismatch_mute(self):
        self.set_mode("suggest")
        for i in range(3):
            data = hook(self.store, "copilot", "userPromptSubmitted", {
                "sessionId": "s", "cwd": str(self.repo), "timestamp": i, "prompt": self.text})
            import json
            tip = json.loads(data["additionalContext"])["strategy_tip"]
            for _ in range(2):
                strategies.respond(self.store, self.ws, tip["id"], "not_applicable", True)
        self.assertIsNone(self.suggest("muted"))
        data = dispatch(self.store, parser().parse_args(["strategy", "report", "--workspace", self.ws]))
        self.assertEqual(data["events"]["not_applicable"], 3)
        self.assertEqual(data["policies"][0]["effective"], "muted")
        self.assertEqual(data["cohorts"], [])
        self.set_mode("suggest", 1)
        self.assertTrue(self.suggest("resumed"))
        record_feedback(self.store, self.ws, self.memo, 1, "needs_correction", True)
        self.assertIsNone(self.suggest("review"))

    def test_duplicate_task_feedback_and_unrelated_reads_do_not_suppress_later_eligible_tips(self):
        self.set_mode("suggest")
        payload = {"sessionId": "quiet", "cwd": str(self.repo), "timestamp": 1}
        hook(self.store, "copilot", "userPromptSubmitted", dict(payload, prompt="Fix a typo"))
        result = hook(self.store, "copilot", "postToolUse", dict(payload, timestamp=2,
                      toolName="read_file", toolArgs={"filePath": str(self.file)}, toolResult={"resultType": "success"}))
        self.assertNotIn("strategy_tip", str(result))
        self.assertIsNone(strategies.consider(self.store, self.ws, "tiny", "plan", self.text, budget=1))
        self.assertFalse(strategies.report(self.store, self.ws)["events"])
        for i in range(3):
            task = "case" + str(i)
            tip = self.suggest(task)
            strategies.respond(self.store, self.ws, tip["id"], "not_applicable", True)
            self.assertIsNone(strategies.consider(self.store, self.ws, task, "edit", paths=[self.file.name]))
        propose_memo(self.store, dict(self.spec, id="alternative"), 0, True)
        strategies.configure(self.store, self.ws, "alternative", 1, "suggest", 0, True)
        self.assertEqual(self.suggest("next")["memo"], "alternative")

    def test_actual_layer_check_matches_task_base_and_rule(self):
        path = self.repo / "core/src/main/java/Feature.kt"
        path.parent.mkdir(parents=True)
        path.write_text("class Feature\n", encoding="utf-8")
        for args in (("init", "-q"), ("add", "."), ("-c", "user.name=Demo", "-c", "user.email=demo@example.org",
                                                  "-c", "commit.gpgsign=false", "commit", "-qm", "base")):
            subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)
        set_rulepack(self.store, {"schema": "llr.rulepack.v1", "workspace": self.ws, "id": "demo",
                    "layers": [{"name": "core", "path_any_contains": ["core/src/main/"]}],
                    "rules": [{"id": "reverse", "kind": "forbidden_pattern_in_layer", "layer": "core",
                               "forbidden_regex": "import demo[.]feature", "memo_id": self.memo}]}, approve=True)
        self.set_mode("shadow")

        def check(task="a", model="model1"):
            return strategies.measure(self.store, self.ws, self.memo, 1, task, "reverse", True,
                                      model=model, task_type="feature", complexity="small")

        with self.assertRaisesRegex(RuntimeErrorBase, "No applicable"):
            check()
        path.write_text("import demo.feature.Model\nclass Feature\n", encoding="utf-8")
        self.assertEqual(check()["result"], "FAIL")
        self.assertEqual(check()["result"], "FAIL")
        path.write_text("import demo.api.Contract\nclass Feature\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeErrorBase, "scope changed"):
            check(model="other")
        self.assertEqual(check()["result"], "PASS")
        check("b")
        report = strategies.report(self.store, self.ws)
        self.assertEqual(report["events"], {"check": 3})
        cohort, = report["cohorts"]
        self.assertEqual((cohort["checked_tasks"], cohort["first_pass"], cohort["resolved"]), (2, 1, 1))
        self.assertNotIn("demo.api", str(report))
        progress = dispatch(self.store, parser().parse_args(["growth-report", "--workspace", self.ws]))
        self.assertEqual(progress["checks"]["resolved_in_window"], 1)
        self.assertEqual(progress["checks"]["first_observed_pass"], 1)
        self.assertNotIn("adopted", report["events"])
        odd = path.parent / "Other Feature.kt"
        odd.write_text("import demo.feature.Model", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeErrorBase, "Untracked"):
            check("partial")
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True, capture_output=True)
        with self.assertRaisesRegex(RuntimeErrorBase, "Incomplete"):
            check("partial")
        self.assertEqual(report["events"], strategies.report(self.store, self.ws)["events"])
