"""Reader-facing readiness must be safe to poll and must never dispatch work."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from local_learning_runtime import episodes, growth, host_dream, tutor
from local_learning_runtime.cli import dispatch, parser
from local_learning_runtime.core import Store, RuntimeErrorBase, canonical
from local_learning_runtime.learning import authorize, forget_workspace
from local_learning_runtime.readiness import dream_status, local_hint_enabled
from local_learning_runtime.review import review_action, review_cards
from local_learning_runtime.teaching import today_summary


class DreamReadinessTests(unittest.TestCase):
    ws = "one/generic"
    other = "two/generic"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = Store(root / "private")
        self.addCleanup(self.store.close)
        for ws in (self.ws, self.other):
            repo = root / ws
            repo.mkdir(parents=True)
            (repo / "core.py").write_text("class Core: pass", encoding="utf-8")
            self.store.register(ws, repo, "generic")
        authorize(self.store, [self.ws], True, auto_dream_source=True)
        self.example = {"task": "private-one", "signal": "review", "title": "Let features own preferences",
                        "when": "Adding settings", "why": "The preferences may change independently.",
                        "decision": "Keep settings local.", "transfer": "Try two features.",
                        "trap": "Moving all settings into core.", "path": "core.py", "symbols": ["class Core"]}
        self.idea = {"title": "Separate the options", "why": "Different options may change independently.",
                     "principle": "Let the owner decide.", "try_next": "Try a different feature.",
                     "question": "Which module owns this setting?", "sources": [1]}

    def cli(self, command, *args, ws=None):
        return dispatch(self.store, parser().parse_args([command, "--workspace", ws or self.ws, *args]))

    def test_local_capture_is_independent_scoped_and_reversible(self):
        default = self.cli("dream-status")
        self.assertTrue(default["offline"])
        self.assertFalse(default["local_hints"])
        self.assertEqual(default["host"], "none")
        self.assertFalse(growth.prompt_hints(self.store, self.ws, "codex-hooks"))
        with self.assertRaises(RuntimeErrorBase):
            self.cli("capture-hints", "enable")
        with self.assertRaises(RuntimeErrorBase):
            self.cli("capture-hints", "enable", "--approve", ws=self.other)
        rev = today_summary(self.store, self.ws)["revision"]
        self.cli("capture-hints", "enable", "--approve")
        self.assertNotEqual(rev, today_summary(self.store, self.ws)["revision"])
        self.assertTrue(self.cli("dream-status")["local_hints"])
        for client in ("codex-hooks", "copilot"):
            hint = growth.prompt_hints(self.store, self.ws, client)["learning"]
            self.assertIn("local_episode_capture", hint["capture"])
            self.assertNotIn("local_dream_claim", str(hint))
            self.assertEqual(growth.prompt_hints(self.store, self.other, client), {})
        self.assertEqual(growth.stage(self.store, self.ws, self.example)["dream"], "DISABLED")
        self.assertEqual(growth.wake(self.store, self.ws)["status"], "DISABLED")
        self.cli("capture-hints", "disable", "--approve")
        self.assertFalse(local_hint_enabled(self.store, self.ws))
        self.cli("capture-hints", "enable", "--approve")
        forget_workspace(self.store, self.ws, True)
        self.assertFalse(local_hint_enabled(self.store, self.ws))

    def test_pending_is_visible_without_inflating_published_count(self):
        receipt = growth.stage(self.store, self.ws, self.example)
        before = self.store.db.total_changes
        with patch.object(host_dream, "run_background") as background:
            header = today_summary(self.store, self.ws)
            report = self.cli("learning-home")
            self.assertEqual(self.store.db.total_changes, before)
            background.assert_not_called()
        self.assertEqual((header["count"], header["pending"]), (0, 1))
        self.assertIn("复核", header["headline"])
        self.assertEqual(report["headline"], header["headline"])
        self.assertEqual(report["dream_status"]["pending"], 1)
        self.assertEqual(today_summary(self.store, self.other)["pending"], 0)
        self.assertNotIn(self.example["task"], canonical(report["dream_status"]))
        episodes.review_episode(self.store, self.ws, receipt["id"], 1, "ignore", True)
        self.assertEqual(self.cli("dream-status")["pending"], 0)

    def test_pending_draft_reply_and_answer_before_reference(self):
        self.cli("dream-host", "--host", "codex", "--approve")
        with self.assertRaises(RuntimeErrorBase):
            self.cli("capture-hints", "enable", "--approve")
        eid = growth.stage(self.store, self.ws, self.example)["id"]
        status = self.cli("dream-status")
        self.assertEqual((status["host"], status["queued"], status["background"]), ("codex", 1, False))
        claim = host_dream.claim(self.store, self.ws, "codex")
        self.assertEqual(self.cli("dream-status")["in_progress"], 1)
        host_dream.submit(self.store, self.ws, "codex", claim["job_id"], claim["lease"],
                          {"headline": "A design decision", "insights": [self.idea]})
        self.assertEqual(self.cli("dream-status")["pending"], 2)
        episodes.review_episode(self.store, self.ws, eid, 1, "publish", True)
        item = growth.accept_job(self.store, self.ws, claim["job_id"], True)["explanation_ids"][0]
        self.assertEqual(self.cli("dream-status")["pending"], 0)

        def act(action, value=None):
            card = next(c for c in review_cards(self.store, self.ws) if c["kind"] == "study")
            return review_action(self.store, self.ws, "study", item, card["version"], action, value, True)["message"]

        with self.assertRaisesRegex(RuntimeErrorBase, "reveal"):
            act("why")
        self.assertEqual(act("quiz").count(self.idea["question"]), 1)
        self.assertNotIn(self.idea["principle"], act("counterexample"))
        act("answer", "The feature.")
        act("reveal")
        why = act("why")
        for text in (self.idea["why"], self.idea["principle"], self.example["title"]):
            self.assertIn(text, why)
        rid = tutor.ask(self.store, self.ws, item, "What changes this choice?", True)["request_id"]
        self.assertEqual(self.cli("dream-status")["questions"], 1)
        tutor.reply(self.store, self.ws, "codex", rid, "The caller may select the policy.")
        status = dream_status(self.store, self.ws)
        self.assertEqual((status["replies"], status["pending"], status["questions"]), (1, 1, 0))
        self.assertNotIn(rid, json.dumps(status))
        self.assertNotIn(self.idea["title"], json.dumps(status))
        from local_learning_runtime.feedback import record_feedback
        record_feedback(self.store, self.ws, eid, 1, "needs_correction", True)
        held, = review_cards(self.store, self.ws)
        self.assertEqual([a["action"] for a in held["actions"]], ["drop_reply"])
        self.assertNotIn("The caller may", held["body"])
        act("drop_reply")
        self.assertEqual(dream_status(self.store, self.ws)["pending"], 0)
