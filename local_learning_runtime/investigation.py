"""Local, outcome-matched investigation time. Retrieval receipts are not time savings."""

import json
import time
from typing import Any, Dict, Optional, Tuple

from .core import SHA256, Store, canonical, digest, identifier, now, object_fields, require
from .lifecycle import reference


ENDPOINTS = ("diagnosis", "resolution")
MAX_MS = 365 * 86400 * 1000
MATCH = "workspace=? AND kind=? AND subject=? AND version=? AND endpoint=? AND case_key=?"


def _clock_ms() -> int:
    return time.time_ns() // 1_000_000


def _episode_id(episode: str) -> None:
    identifier(episode, "Investigation episode")
    require(not episode.startswith("import:"), "Reserved episode prefix")


def mark_time(store: Store, workspace: str, episode: str, lane: str, start: bool) -> dict:
    store.workspace(workspace)
    _episode_id(episode)
    identifier(lane, "Activity lane")
    with store.transaction():
        require(not store.db.execute("SELECT 1 FROM investigation_records WHERE workspace=? AND episode=?",
                                     (workspace, episode)).fetchone(), "Episode is already settled")
        key = (workspace, episode, lane)
        stamp = _clock_ms()
        row = store.db.execute("SELECT started_ms FROM investigation_spans WHERE workspace=? AND episode=? "
                               "AND lane=? AND ended_ms IS NULL", key).fetchone()
        if start:
            if not row:
                store.db.execute("INSERT INTO investigation_spans VALUES (?,?,?,?,NULL)", (*key, stamp))
        else:
            require(row is not None, "No active timer for this lane")
            require(stamp >= row[0], "Clock moved backwards during investigation")
            store.db.execute("UPDATE investigation_spans SET ended_ms=? WHERE workspace=? AND episode=? "
                             "AND lane=? AND ended_ms IS NULL", (stamp, *key))
    return {"status": "TIMING" if start else "PAUSED", "episode": episode, "lane": lane}


def _duration(store: Store, workspace: str, episode: str, estimate: Optional[int],
              end_ms: int, run_start_ms: Optional[int]) -> Tuple[Optional[int], str]:
    rows = store.db.execute("SELECT started_ms,ended_ms FROM investigation_spans WHERE workspace=? AND episode=? "
                            "ORDER BY started_ms", (workspace, episode)).fetchall()
    if estimate is not None:
        require(type(estimate) is int and 0 <= estimate <= MAX_MS // 1000, "Invalid estimated seconds")
        # An explicit estimate can correct an unpaused timer, but is never reported as measured.
        return estimate * 1000, "estimated"
    if not rows:
        return None, "unknown"
    intervals = [(start, stop if stop is not None else end_ms) for start, stop in rows]
    if run_start_ms is not None:
        require(intervals[0][0] <= run_start_ms <= end_ms, "Timer started after this run, or clock moved backwards")
        # Include the observed mandatory check even if the operator paused before running it.
        intervals.append((run_start_ms, end_ms))
    total, previous_end = 0, 0
    for start, stop in sorted(intervals):
        if run_start_ms is not None:
            stop = min(stop, end_ms)
        require(start <= stop <= end_ms, "Timing spans fall outside the confirmed endpoint")
        total += max(0, stop - max(start, previous_end))
        previous_end = max(previous_end, stop)
    require(total <= MAX_MS, "Duration out of bounds; review the timers or supply an explicit estimate")
    return total, "timed"


def _case_key(store: Store, workspace: str, kind: str, subject: str, case: Dict[str, Any]) -> str:
    require(isinstance(case, dict) and len(canonical(case).encode()) <= 8000, "Invalid investigation case")
    if kind == "solution":
        from .solutions import get_solution, parameters_match
        spec = get_solution(store, workspace, subject)["spec"]
        require(not parameters_match(spec, case), "Use the full solution parameter case")
    return digest(canonical(case).encode())


def record_time(store: Store, workspace: str, episode: str, role: str, kind: str, subject: str,
                version: int, endpoint: str, case: Dict[str, Any], estimate_seconds: Optional[int],
                approve: bool, run_id: Optional[str] = None) -> dict:
    """Settle one issue against one primary item; freeze the baseline used for this comparison."""
    require(approve, "Confirm that this item and endpoint describe the actual investigation outcome")
    _episode_id(episode)
    require(role in ("baseline", "reuse") and endpoint in ENDPOINTS, "Unknown time record role or endpoint")
    require(type(version) is int and version > 0, "A positive item version is required")
    case_key = _case_key(store, workspace, kind, subject, case)
    match = (workspace, kind, subject, version, endpoint, case_key)
    proof = "user" if run_id is None else "run:" + run_id
    with store.transaction():
        existing = store.db.execute("SELECT * FROM investigation_records WHERE workspace=? AND episode=?",
                                    (workspace, episode)).fetchone()
        if existing:
            same_estimate = (existing["active_ms"] == estimate_seconds * 1000
                             if existing["basis"] == "estimated" and type(estimate_seconds) is int
                             else existing["basis"] != "estimated" and estimate_seconds is None)
            require(tuple(existing[k] for k in ("kind", "subject", "version", "endpoint", "case_key", "role", "proof"))
                    == (kind, subject, version, endpoint, case_key, role, proof) and same_estimate,
                    "Episode already attributed; refusing to count it twice")
            return {"status": "NOOP", "episode": episode}
        ref = reference(store, workspace, kind, subject)
        require(ref["version"] == version and ref["lifecycle"] in ("active", "verified"),
                "Time attribution requires the matching published item version")
        end_ms = _clock_ms()
        run_start_ms = None
        if run_id is not None:
            from .lifecycle import parsed
            require(role == "reuse" and kind == "solution" and endpoint == "resolution",
                    "A contract run only verifies the resolution endpoint of that solution")
            verified = store.db.execute(
                "SELECT e.occurred_at,r.body,x.occurred_at AS started FROM memory_events e "
                "JOIN solution_runs r ON r.id=e.source JOIN memory_events x ON x.source=e.source "
                "AND x.workspace=e.workspace AND x.kind=e.kind AND x.subject=e.subject AND x.event='executed' "
                "WHERE e.workspace=? AND e.kind=? AND e.subject=? AND e.version=? AND e.case_key=? "
                "AND e.event='verified_success' AND e.source=? AND e.session!='bundle-import' "
                "AND r.state='LOCAL_SOLVED'",
                (workspace, kind, subject, version, case_key, run_id)).fetchone()
            require(verified is not None and json.loads(verified["body"]).get("verification_trial") is False,
                    "Not a matching local, non-training, successful contract run")
            verified_at = parsed(verified[0])
            started_at = parsed(verified["started"])
            require(verified_at is not None and started_at is not None, "Missing local run timestamps")
            end_ms = int(verified_at.timestamp() * 1000)
            run_start_ms = int(started_at.timestamp() * 1000)
        active_ms, basis = _duration(store, workspace, episode, estimate_seconds, end_ms, run_start_ms)
        baseline = store.db.execute("SELECT active_ms,basis FROM investigation_records WHERE role='baseline' AND "
                                    + MATCH, match).fetchone()
        if role == "baseline":
            require(active_ms is not None, "No acquisition clock or estimate; baseline remains unknown")
            require(baseline is None, "A first-discovery baseline already exists for this endpoint and case")
        if run_id is not None:
            require(not store.db.execute("SELECT 1 FROM investigation_records WHERE proof=?", (proof,)).fetchone(),
                    "This verified run has already been attributed")
        baseline_ms, baseline_basis = baseline if baseline is not None else (None, None)
        store.db.execute("INSERT INTO investigation_records VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (workspace, episode, role, kind, subject, version, endpoint, case_key, ref["title"],
                          active_ms, basis, baseline_ms, baseline_basis, proof, now()))
        # Close only after all checks pass. Never extend a run-linked measurement to receipt-writing time.
        store.db.execute("UPDATE investigation_spans SET ended_ms=? WHERE workspace=? AND episode=? "
                         "AND ended_ms IS NULL AND started_ms<=?", (end_ms, workspace, episode, end_ms))
    return {"status": "RECORDED", "episode": episode, "basis": basis, "active_ms": active_ms,
            "baseline_ms": baseline_ms,
            "net_ms": baseline_ms - active_ms if baseline_ms is not None and active_ms is not None else None}


def time_summary(store: Store) -> dict:
    row = store.db.execute("""
        SELECT COUNT(net) AS compared, COUNT(*) - COUNT(net) AS unknown,
               SUM(CASE WHEN timed THEN net END) AS timed_net_ms,
               SUM(CASE WHEN NOT timed THEN net END) AS estimated_net_ms
        FROM (SELECT baseline_ms-active_ms AS net, basis='timed' AND baseline_basis='timed' AS timed
              FROM investigation_records WHERE role='reuse')
    """).fetchone()
    return dict(row)


def time_report(store: Store, item: Optional[tuple] = None) -> dict:
    scope = " WHERE workspace=? AND kind=? AND subject=? AND version=?" if item is not None else " WHERE role='reuse'"
    rows = store.db.execute("SELECT *,baseline_ms-active_ms AS net_ms FROM investigation_records" + scope
                            + " ORDER BY recorded_at DESC,workspace,episode", item or ())
    return {"records": [dict(row) for row in rows]}


def export_baselines(store: Store, workspace: str, kind: str, subject: str, version: int) -> list:
    return [dict(row) for row in store.db.execute(
        "SELECT endpoint,case_key,active_ms,basis FROM investigation_records WHERE role='baseline' "
        "AND workspace=? AND kind=? AND subject=? AND version=? ORDER BY endpoint,case_key",
        (workspace, kind, subject, version))]


def validate_portable_baselines(values: Any) -> None:
    require(isinstance(values, list), "Invalid portable time baselines")
    seen = set()
    for entry in values:
        object_fields(entry, {"endpoint", "case_key", "active_ms", "basis"})
        require(entry["endpoint"] in ENDPOINTS and entry["basis"] in ("timed", "estimated")
                and type(entry["active_ms"]) is int and 0 <= entry["active_ms"] <= MAX_MS
                and isinstance(entry["case_key"], str) and SHA256.fullmatch(entry["case_key"]) is not None,
                "Invalid portable time baseline")
        key = (entry["endpoint"], entry["case_key"])
        require(key not in seen, "Duplicate portable time baseline")
        seen.add(key)


def inherit_baselines(store: Store, workspace: str, kind: str, subject: str, version: int,
                      title: str, values: list) -> None:
    # Called inside the accepted version's import transaction. Never import clock spans or reuse receipts.
    for entry in values:
        match = (workspace, kind, subject, version, entry["endpoint"], entry["case_key"])
        episode = "import:" + digest(canonical(match).encode())
        store.db.execute("INSERT INTO investigation_records VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                         "ON CONFLICT DO NOTHING",
                         (workspace, episode, "baseline", *match[1:], title, entry["active_ms"], entry["basis"],
                          None, None, "bundle", now()))
