"""Read-only, evidence-backed counts of completed local solution executions."""

import json
from typing import Dict

from .core import RuntimeErrorBase, Store, canonical, digest, require
from .lifecycle import parsed


def _outcome(store: Store, row) -> str:
    report = json.loads(row["body"])
    if (report["run_id"] != row["id"] or report["status"] != row["state"]
            or report["version"] != row["version"] or report["solution"] != row["solution"]):
        return "unverified"
    if report["verification_trial"] is True:
        return "trials"
    case = digest(canonical(report["parameters"]).encode())
    expected = "failure" if row["state"] == "FAILED" else "verified_success"
    if (report["verification_trial"] is not False or row["training_id"] in (None, row["id"])
            or row["first_case"] != case or row["last_case"] != case
            or sorted((row["events"] or "").split(",")) != ["executed", expected]):
        return "unverified"
    if expected == "failure":
        return "failed"

    # Read the original proof and contract version. Never rerun validators or inspect today's files.
    evidence, raw = store.evidence(report["evidence"]["evidence_id"])
    proof = json.loads(raw)
    scope = json.loads(evidence["conditions"])
    if (evidence["workspace"] != row["workspace"] or evidence["event_id"] != row["id"]
            or evidence["sha256"] != report["evidence"]["sha256"]
            or scope["proof_kind"] != "local_solution" or scope["solution_version"] != row["version"]
            or scope["artifact_sha256"] != digest(row["contract"].encode())
            or proof["source"] != "solution-execution" or proof["run_id"] != row["id"]):
        return "unverified"
    for field in ("parameters", "checks", "assertions"):
        if canonical(proof[field]) != canonical(report[field]):
            return "unverified"
    assertions = proof["assertions"]
    postconditions = json.loads(row["contract"])["postconditions"]
    if (not proof["checks"] or any(check["verdict"] != "PASS" for check in proof["checks"])
            or not assertions or len(assertions) != len(postconditions)):
        return "unverified"
    for check, goal in zip(assertions, postconditions):
        if (check["step"] != goal["step"] or check["pointer"] != goal["pointer"]
                or check["passed"] is not True or canonical(check["observed"]) != canonical(check["expected"])):
            return "unverified"
    return "verified"


def verified_reuse(store: Store, workspace: str, since: str, until: str) -> Dict[str, int]:
    """Count each terminal invocation once in the inclusive UTC completion window."""
    store.workspace(workspace)
    start, end = parsed(since), parsed(until)
    require(start is not None and end is not None and start <= end, "Invalid outcome window")
    counts = {"verified": 0, "failed": 0, "unverified": 0, "trials": 0}
    # Aggregate before joining. Duplicate or contradictory receipts cannot multiply a run.
    rows = store.db.execute("""
        WITH receipts AS (
            SELECT e.source, min(e.case_key) first_case, max(e.case_key) last_case,
                   group_concat(e.event) events
            FROM memory_events e JOIN solution_runs s ON s.id=e.source
            WHERE e.workspace=:ws AND e.kind='solution' AND s.workspace=e.workspace
              AND e.subject=s.solution AND e.version=s.version AND e.session=s.session
              AND s.updated_at BETWEEN :start AND :end
              AND e.event IN ('executed','verified_success','failure')
            GROUP BY e.source
        )
        SELECT r.*, v.body AS contract, c.run_id AS training_id, a.first_case, a.last_case, a.events
        FROM solution_runs r LEFT JOIN receipts a ON a.source=r.id
        LEFT JOIN solution_versions v ON v.workspace=r.workspace AND v.id=r.solution AND v.version=r.version
        LEFT JOIN solution_cases c ON c.workspace=r.workspace AND c.solution=r.solution
            AND c.version=r.version AND c.parameters_sha=a.first_case
        WHERE r.workspace=:ws AND r.updated_at BETWEEN :start AND :end
          AND r.state IN ('LOCAL_SOLVED','FAILED') AND r.session!='bundle-import'
    """, {"ws": workspace, "start": start.isoformat(), "end": end.isoformat()})
    for row in rows:
        try:
            outcome = _outcome(store, row)
        except (RuntimeErrorBase, OSError, ValueError, KeyError, TypeError, AttributeError):
            outcome = "unverified"
        counts[outcome] += 1
    return counts
