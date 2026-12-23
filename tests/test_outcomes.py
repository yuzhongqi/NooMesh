import tempfile
import unittest
from pathlib import Path

from local_learning_runtime.core import Store, RuntimeErrorBase, canonical, file_digest, now
from local_learning_runtime.learning import authorize
from local_learning_runtime.lifecycle import record
from local_learning_runtime.outcomes import verified_reuse
from local_learning_runtime.solutions import execute_solution, propose_solution


class OutcomeTests(unittest.TestCase):
    workspace = "demo/generic"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.store = Store(root / "state")
        self.addCleanup(self.store.close)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.file = self.repo / "fixture.txt"
        self.file.write_text("saved")
        self.store.register(self.workspace, self.repo, "generic")
        authorize(self.store, [self.workspace], True)
        self.start = now()
        self.spec = {"schema": "llr.solution.v1", "id": "identity", "workspace": self.workspace,
                     "problem": {"intent": "file", "goal": "Verify fixture identity", "patterns": ["check file"]},
                     "parameters": {}, "preconditions": [{"kind": "condition_equals", "name": "test", "expected": True}],
                     "steps": [{"id": "read", "op": "inspect_file", "path": self.file.name}],
                     "postconditions": [{"step": "read", "pointer": "/sha256", "expected": file_digest(self.file)}],
                     "result": {"sha256": {"step": "read", "pointer": "/sha256"}}, "boundaries": ["File only"]}
        propose_solution(self.store, self.spec, 0, True)
        self.trial = self.invoke("initial", trial=True)
        self.assertEqual(self.trial["status"], "LOCAL_SOLVED")

    def invoke(self, invocation, trial=False, session="reader"):
        return execute_solution(self.store, self.workspace, "identity", session, invocation,
                                {}, {"test": True}, verify_candidate=trial, approve=trial)

    def counts(self):
        before = self.store.db.total_changes
        result = verified_reuse(self.store, self.workspace, self.start, now())
        self.assertEqual(self.store.db.total_changes, before)
        return result

    def test_local_invocations_only_and_no_double_counts(self):
        self.invoke("import", trial=True, session="bundle-import")
        for event in ("retrieved", "expanded", "selected", "rejected", "verified_success"):
            record(self.store, self.workspace, "solution", "identity", 1, event, "reader", "unmatched")
        first = self.invoke("check")
        self.assertEqual(first, self.invoke("check"))
        self.assertEqual(self.counts(), {"verified": 1, "trials": 1, "failed": 0, "unverified": 0})
        self.file.write_text("changed")
        self.assertEqual(self.invoke("different")["status"], "FAILED")
        self.assertEqual(self.counts(), {"verified": 1, "trials": 1, "failed": 1, "unverified": 0})
        propose_solution(self.store, self.spec, 1, True)
        self.assertEqual(self.counts()["verified"], 1)

    def test_window_and_workspace_isolation(self):
        result = self.invoke("current")
        stamp = self.store.db.execute("SELECT updated_at FROM solution_runs WHERE id=?", (result["run_id"],)).fetchone()[0]
        self.assertEqual(verified_reuse(self.store, self.workspace, stamp, stamp)["verified"], 1)
        self.assertEqual(verified_reuse(self.store, self.workspace, self.start, self.start)["verified"], 0)
        other = self.repo.parent / "other"
        other.mkdir()
        self.store.register("other/generic", other, "generic")
        self.assertFalse(any(verified_reuse(self.store, "other/generic", self.start, now()).values()))
        with self.assertRaises(RuntimeErrorBase):
            verified_reuse(self.store, self.workspace, stamp, "invalid")

    def test_invalid_proof_receipts_and_assertions_are_not_success(self):
        runs = [self.invoke(str(i)) for i in range(5)]
        (self.store.blobs / runs[0]["evidence"]["sha256"]).write_bytes(b"corrupt")
        runs[1]["evidence"] = self.trial["evidence"]
        runs[2]["assertions"] = []
        with self.store.transaction():
            for report in runs[1:3]:
                self.store.db.execute("UPDATE solution_runs SET body=? WHERE id=?",
                                      (canonical(report), report["run_id"]))
            self.store.db.execute("UPDATE memory_events SET case_key='wrong' WHERE source=?", (runs[3]["run_id"],))
            self.store.db.execute("DELETE FROM memory_events WHERE event='executed' AND source=?", (runs[4]["run_id"],))
        self.assertEqual(self.counts(), {"verified": 0, "trials": 1, "failed": 0, "unverified": 5})
