"""L3 experiences stay private drafts until a reviewed, source-bound publication."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from local_learning_runtime import episodes
from local_learning_runtime.core import RuntimeErrorBase, Store, canonical, file_digest
from local_learning_runtime.feedback import record_feedback
from local_learning_runtime.learning import authorize, begin_task, forget_workspace, ingest, record_tool_trace, search
from local_learning_runtime.memos import get_memo, invalidate_memo, propose_memo


class EpisodeTests(unittest.TestCase):
    ws = "demo/generic"
    other = "other/generic"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / "state")
        self.addCleanup(self.store.close)
        for ws in (self.ws, self.other):
            repo = self.root / ws
            repo.mkdir(parents=True)
            (repo / "core.py").write_text("class Core: pass", encoding="utf-8")
            self.store.register(ws, repo, "generic")
        self.source = self.root / self.ws / "core.py"
        authorize(self.store, [self.ws, self.other], True)
        self.spec = {"task": "alpha", "title": "Keep option ownership in each feature", "signal": "review",
                     "when": "Adding a format", "decision": "Pass a common interface",
                     "why": "Variants evolve independently.", "trap": "Coupling unrelated options",
                     "transfer": "Add a second exporter", "path": "core.py", "symbols": ["class Core"],
                     "module": "core", "mechanism": "reverse-dependency", "task_type": "architecture",
                     "complexity": "medium", "rework": 1, "corrections": 1, "model": "demo"}

    def capture(self, **kwargs):
        return episodes.capture_episode(self.store, self.ws, dict(self.spec, **kwargs))

    def test_cross_client_dedup_and_hook_minimization(self):
        first = self.capture()
        for i in range(10):
            payload = {"noomesh_episode": self.spec} if i % 2 else {
                "last-assistant-message": "PRIVATE-CONTENT\n```noomesh-episode\n" + canonical(self.spec) + "\n```"}
            repeated = episodes.capture_turn(self.store, self.ws, f"client-{i}", payload)
            self.assertEqual(repeated["status"], "NOOP")
        drafts = episodes.episode_list(self.store, self.ws)
        item, = drafts["items"]
        self.assertEqual(item["version"], 1)
        self.assertEqual(item["verification"], "UNVERIFIED")
        self.assertEqual(item["basis"], "inferred")
        self.assertEqual(item["corrections"], 1)
        self.assertNotIn("PRIVATE-CONTENT", str(drafts))
        self.assertEqual(search(self.store, self.root / self.ws, "option ownership", "session")["matches"], [])
        self.assertEqual(episodes.patterns(self.store, self.ws), [])
        with self.assertRaisesRegex(RuntimeErrorBase, "conflict"):
            self.capture(why="Different explanation")
        self.assertEqual(episodes.get_episode(self.store, self.ws, first["id"])["why"], self.spec["why"])

    def test_no_unverified_tool_transport_promoted(self):
        run = begin_task(self.store, self.ws, "session", "compile", "Private title")
        for stamp, (tool, status) in enumerate((("bash", "failure"), ("bash", "success"),
                                                 ("test", "failure"), ("view", "success"))):
            record_tool_trace(self.store, self.ws, run, tool, status, stamp, "Private logs")
        self.assertIsNone(episodes.capture_turn(self.store, self.ws, "session", {}))
        record_tool_trace(self.store, self.ws, run, "test", "success", 9, "Private logs")
        receipt = episodes.capture_turn(self.store, self.ws, "session", {})
        row = episodes.get_episode(self.store, self.ws, receipt["id"])
        self.assertEqual(row["verification"], "UNVERIFIED")
        self.assertNotIn("Private", canonical(row))
        self.assertEqual(episodes.teaching_sources(self.store, self.ws), [])
        with self.assertRaises(RuntimeErrorBase):
            episodes.review_episode(self.store, self.ws, receipt["id"], 1, "publish", True)
        self.assertEqual(episodes.get_episode(self.store, self.ws, receipt["id"])["status"], "PENDING")

    def test_patterns_compare_distinct_tasks_and_allow_split_merge(self):
        self.capture()
        beta = self.capture(task="beta", title="Avoid imports of module-specific choices", signal="correction",
                            when="Adding a report type", mechanism="Reverse_Dependency",
                            counterexample="The caller must select a policy", unknown="Deployment impact")
        self.capture(task="same-symptom", mechanism="missing-config")
        self.capture(task="other-module", module="ui")
        other = episodes.capture_episode(self.store, self.other, self.spec)
        groups = episodes.patterns(self.store, self.ws)
        group, = groups
        self.assertEqual(group["task_count"], 2)
        self.assertEqual(group["status"], "FOR_REVIEW")
        self.assertEqual({r["task"] for r in group["examples"]}, {"alpha", "beta"})
        self.assertIn("The caller must select a policy", str(group))
        self.assertNotIn(other["id"], str(group))
        for version, mechanism, expected in ((1, "split", 0), (2, "reverse-dependency", 1)):
            episodes.review_episode(self.store, self.ws, beta["id"], version, "edit", True, {"mechanism": mechanism})
            self.assertEqual(len(episodes.patterns(self.store, self.ws)), expected)
        episodes.review_episode(self.store, self.ws, beta["id"], 3, "ignore", True)
        self.assertFalse(episodes.patterns(self.store, self.ws))
        self.assertEqual(self.capture(task="beta")["status"], "NOOP")
        self.assertNotIn("beta", canonical(episodes.episode_list(self.store, self.ws)))

    def test_exact_source_cas_and_atomic_publication(self):
        eid = self.capture()["id"]
        args = (self.store, self.ws, eid, 1, "publish")
        with self.assertRaisesRegex(RuntimeErrorBase, "approval"):
            episodes.review_episode(*args, False)
        self.source.write_text("class Core: pass # changed", encoding="utf-8")
        self.assertFalse(episodes.teaching_sources(self.store, self.ws))
        with self.assertRaisesRegex(RuntimeErrorBase, "anchor changed"):
            episodes.review_episode(*args, True)
        self.source.write_text("class Core: pass", encoding="utf-8")
        with patch("local_learning_runtime.lifecycle.record", side_effect=RuntimeErrorBase("rollback")):
            with self.assertRaisesRegex(RuntimeErrorBase, "rollback"):
                episodes.review_episode(*args, True)
        self.assertEqual(episodes.get_episode(self.store, self.ws, eid)["status"], "PENDING")
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM memos").fetchone()[0], 0)
        published = episodes.review_episode(*args, True)
        self.assertEqual(published["status"], "PUBLISHED")
        self.assertEqual(published["source_version"], 1)
        self.assertEqual(published["memo_version"], 1)
        self.assertEqual(get_memo(self.store, self.ws, eid)["spec"]["lesson"]["basis"], "inferred")
        self.assertFalse(episodes.teaching_sources(self.store, self.ws))
        self.assertTrue(search(self.store, self.root / self.ws, "option ownership", "session")["matches"])
        with self.assertRaisesRegex(RuntimeErrorBase, "conflict"):
            episodes.review_episode(*args, True)
        self.capture(task="next")
        self.assertTrue(episodes.patterns(self.store, self.ws))
        record_feedback(self.store, self.ws, eid, 1, "needs_correction", True)
        self.assertEqual(episodes.patterns(self.store, self.ws), [])

    def test_reanchoring_requires_an_explicit_edit_before_publication(self):
        key = self.capture()["id"]
        self.source.write_text("# change\nclass Core: pass", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeErrorBase, "anchor changed"):
            episodes.review_episode(self.store, self.ws, key, 1, "edit", True, {"why": "Changed rationale"})
        edits = {"path": self.source.name, "symbols": ["class Core"]}
        updated = episodes.review_episode(self.store, self.ws, key, 1, "edit", True, edits)
        self.assertEqual(updated["version"], 2)
        self.assertEqual(episodes.review_episode(self.store, self.ws, key, 2, "publish", True)["source_version"], 2)

    def test_publication_refuses_any_prior_memo_with_the_same_id(self):
        key = self.capture()["id"]
        spec = episodes._memo(episodes.get_episode(self.store, self.ws, key))
        propose_memo(self.store, dict(spec, title="Protect the old historical lesson"), 0, True)
        invalidate_memo(self.store, self.ws, key, 1, "stale", "History retained", True)
        with self.assertRaisesRegex(RuntimeErrorBase, "Memo version conflict"):
            episodes.review_episode(self.store, self.ws, key, 1, "publish", True)
        self.assertEqual(get_memo(self.store, self.ws, key)["lifecycle"], "stale")
        self.assertEqual(episodes.get_episode(self.store, self.ws, key)["status"], "PENDING")
        # A history-only collision also cannot be replaced by an unrelated draft.
        with self.store.transaction():
            self.store.db.execute("DELETE FROM memos WHERE workspace=? AND id=?", (self.ws, key))
        with self.assertRaisesRegex(RuntimeErrorBase, "historical ID"):
            episodes.review_episode(self.store, self.ws, key, 1, "publish", True)
        self.assertEqual(episodes.get_episode(self.store, self.ws, key)["status"], "PENDING")

    def test_publication_preserves_limits_and_exceptions(self):
        key = self.capture(counterexample="Explicit user choice", unknown="Existing clients")["id"]
        episodes.review_episode(self.store, self.ws, key, 1, "publish", True)
        spec = get_memo(self.store, self.ws, key)["spec"]
        self.assertIn("Explicit user choice", spec["trap"])
        self.assertIn("Existing clients", spec["verification"]["summary"])

    def test_no_publish_preemption_or_incorrect_approval(self):
        eid = self.capture()["id"]
        original = episodes.propose_memo

        def race(*args, **kwargs):
            episodes.review_episode(self.store, self.ws, eid, 1, "ignore", True)
            return original(*args, **kwargs)

        with patch.object(episodes, "propose_memo", side_effect=race):
            with self.assertRaisesRegex(RuntimeErrorBase, "conflict"):
                episodes.review_episode(self.store, self.ws, eid, 1, "publish", True)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM memos").fetchone()[0], 0)
        second = self.capture(task="second")["id"]
        result = episodes.review_episode(self.store, self.ws, second, 1, "publish", True,
                                         {"transfer": "Compare three callers"})
        self.assertNotEqual(result["source_version"], 1)
        self.assertEqual(get_memo(self.store, self.ws, second)["spec"]["lesson"]["transfer"], "Compare three callers")

    def test_isolation_private_fields_and_forget(self):
        for changes in [{"title": "Fix PR"}, {"symbols": ["NotDefined"]}, {"path": "../outside"},
                        {"why": "trace user@example.com"}, {"when": "https://example.org/"},
                        {"rework": True}, {"task_type": "/abc"}, {"outcome": "PASS"}]:
            with self.subTest(changes=changes), self.assertRaises(RuntimeErrorBase):
                self.capture(**changes)
        first = self.capture()["id"]
        other = episodes.capture_episode(self.store, self.other, self.spec)
        self.assertNotEqual(first, other["id"])
        for i in range(12):
            self.capture(task=f"task-{i}")
        before = self.store.db.total_changes
        sources = episodes.teaching_sources(self.store, self.ws)
        self.assertEqual(len(sources), 8)
        self.assertNotIn(self.source.name, canonical(sources))
        self.assertNotIn("class Core", canonical(sources))
        self.assertEqual(self.store.db.total_changes, before)
        cursor = 0
        ids = []
        while cursor is not None:
            result = episodes.episode_list(self.store, self.ws, 3, cursor)
            cursor = result["next_cursor"]
            ids.extend(r["id"] for r in result["items"])
        self.assertEqual(len(set(ids)), 13)
        forget_workspace(self.store, self.ws, True)
        self.assertFalse(episodes.episode_list(self.store, self.ws)["items"])
        self.assertEqual(episodes.episode_list(self.store, self.other)["items"][0]["id"], other["id"])

    def test_claim_requires_the_local_producer_and_live_evidence(self):
        event = {"schema": "llr.milestone.v1", "workspace": self.ws, "session": "example", "task": "alpha",
                 "milestone": "first", "title": "Open the option view", "kind": "runtime_observation",
                 "outcome": "PASS", "conditions": {"artifact_sha256": file_digest(self.source)},
                 "operations": [{"action": "check"}], "observation": {"visible": True},
                 "checks": [{"pointer": "/visible", "expected": True}], "anchors": [], "uncertainties": []}
        result = ingest(self.store, event, trusted=True)
        cid = "learned-" + result["event_id"]
        with self.assertRaisesRegex(RuntimeErrorBase, "different task"):
            self.capture(task="unrelated", claim_id=cid)
        self.capture(claim_id=cid)
        self.assertEqual(episodes.episode_list(self.store, self.ws)["items"][0]["verification"], "SCOPED_OBSERVATION")
        with self.assertRaises(RuntimeErrorBase):
            episodes.capture_episode(self.store, self.other, dict(self.spec, claim_id=cid))
        proof = self.store.snapshot()[cid]["spec"]["checks"][0]["evidence_id"]
        (self.store.blobs / self.store.evidence(proof)[0]["sha256"]).write_bytes(b"changed")
        self.assertFalse(episodes.teaching_sources(self.store, self.ws))
