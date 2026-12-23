"""Local, outcome-matched investigation time. Retrieval receipts are not time savings."""

import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .core import RuntimeErrorBase, SHA256, Store, canonical, digest, identifier, now, object_fields, require, workspace_file
from .lifecycle import parsed, reference


ENDPOINTS = ("diagnosis", "resolution")
MAX_MS = 365 * 86400 * 1000
MATCH = "workspace=? AND kind=? AND subject=? AND version=? AND endpoint=? AND case_key=?"
EMPTY_CASE_KEY = digest(b"{}")

TIME_GAUGE_MILESTONES_MS = (
    15 * 60 * 1000,       # 15m
    30 * 60 * 1000,       # 30m
    60 * 60 * 1000,       # 1h
    3 * 3600 * 1000,      # 3h
    8 * 3600 * 1000,      # 8h (1 workday)
    24 * 3600 * 1000,     # 24h (3 workdays)
    80 * 3600 * 1000,     # 80h (2 workweeks)
    240 * 3600 * 1000,    # 240h
)

SYNTHETIC_SESSIONS = frozenset({
    "author", "dream-pass", "bundle-import", "trainer", "menubar", "portal", "host-idle",
})
TERMINAL_HOOK_EVENTS = frozenset({"agentStop", "notify", "sessionEnd"})
PURE_DIAG_TOOLS = frozenset({
    "view", "grep", "rg", "glob", "read_file", "list_dir", "find_by_name",
    "grep_search", "file_search", "semantic_search", "usages", "problems",
    "tool_search_tool", "local_learning-local_learning_search",
    "local_learning-local_experience_context", "local_learning-local_learning_status",
    "local_learning_search", "local_experience_context", "local_learning_status",
})
GENERIC_QUERY_TOKENS = frozenset({
    "android", "ios", "web", "mac", "macos", "windows", "linux", "app", "the", "and",
    "for", "with", "from", "into", "this", "that", "what", "why", "how", "when", "where",
    "fix", "bug", "issue", "error", "code", "file", "files", "module", "modules",
    "project", "repo", "repository", "test", "tests", "check", "update", "add", "new",
    "use", "using", "build", "run", "pr", "pull", "request", "review", "branch", "main",
})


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


def format_duration_zh(ms: int) -> str:
    sign = "-" if ms < 0 else ""
    abs_ms = abs(int(ms))
    if abs_ms == 0:
        return "0秒"
    sec = abs_ms / 1000.0
    if sec < 60:
        return f"{sign}{max(1, int(round(sec)))}秒"
    minutes = sec / 60.0
    if minutes < 60:
        return f"{sign}{minutes:.1f}分" if minutes < 10 and abs(minutes - round(minutes)) >= 0.05 else f"{sign}{int(round(minutes))}分"
    hours = minutes / 60.0
    return f"{sign}{hours:.1f}小时" if hours < 100 else f"{sign}{int(round(hours))}小时"


def time_summary(store: Store) -> dict:
    row = store.db.execute("""
        SELECT COUNT(net) AS compared, COUNT(*) - COUNT(net) AS unknown,
               SUM(CASE WHEN timed THEN net END) AS timed_net_ms,
               SUM(CASE WHEN NOT timed THEN net END) AS estimated_net_ms
        FROM (SELECT baseline_ms-active_ms AS net, basis='timed' AND baseline_basis='timed' AS timed
              FROM investigation_records WHERE role='reuse')
    """).fetchone()
    return dict(row)


def time_gauge_summary(store: Store, day_ago_iso: str) -> Dict[str, Any]:
    rows = store.db.execute("""
        SELECT active_ms, baseline_ms, basis, baseline_basis, recorded_at
        FROM investigation_records
        WHERE role='reuse'
    """).fetchall()
    compared = 0
    unknown = 0
    total_net_ms = 0
    today_net_ms = 0
    total_baseline_ms = 0
    total_active_ms = 0
    timed_net_ms: Optional[int] = None
    estimated_net_ms: Optional[int] = None

    for r in rows:
        act = r["active_ms"]
        base = r["baseline_ms"]
        if act is None or base is None:
            unknown += 1
            continue
        compared += 1
        net = int(base) - int(act)
        total_net_ms += net
        total_baseline_ms += int(base)
        total_active_ms += int(act)
        if str(r["recorded_at"] or "") >= day_ago_iso:
            today_net_ms += net
        if r["basis"] == "timed" and r["baseline_basis"] == "timed":
            timed_net_ms = (timed_net_ms or 0) + net
        else:
            estimated_net_ms = (estimated_net_ms or 0) + net

    speedup = round(total_baseline_ms / max(total_active_ms, 1_000), 1) if (
        compared > 0 and total_baseline_ms > 0) else 0.0

    pos_net = max(0, total_net_ms)
    next_milestone = TIME_GAUGE_MILESTONES_MS[-1]
    for m in TIME_GAUGE_MILESTONES_MS:
        if pos_net < m:
            next_milestone = m
            break
    else:
        next_milestone = max(pos_net * 2, TIME_GAUGE_MILESTONES_MS[-1])

    fill_ratio = min(1.0, max(0.06 if pos_net > 0 else 0.0, pos_net / max(next_milestone, 1)))
    return {
        "compared": compared,
        "unknown": unknown,
        "total_net_ms": total_net_ms,
        "total_net_formatted": format_duration_zh(total_net_ms),
        "today_net_ms": today_net_ms,
        "today_net_formatted": format_duration_zh(today_net_ms),
        "total_baseline_ms": total_baseline_ms,
        "total_baseline_formatted": format_duration_zh(total_baseline_ms),
        "total_active_ms": total_active_ms,
        "total_active_formatted": format_duration_zh(total_active_ms),
        "speedup_multiple": speedup,
        "fill_ratio": round(fill_ratio, 3),
        "next_milestone_ms": next_milestone,
        "next_milestone_formatted": format_duration_zh(next_milestone),
        "timed_net_ms": timed_net_ms,
        "estimated_net_ms": estimated_net_ms,
    }


def time_report(store: Store, item: Optional[tuple] = None) -> dict:
    if item is None:
        scope = " WHERE role='reuse'"
    elif len(item) == 3:
        scope = " WHERE workspace=? AND kind=? AND subject=?"
    else:
        scope = " WHERE workspace=? AND kind=? AND subject=? AND version=?"
    rows = store.db.execute("SELECT *,baseline_ms-active_ms AS net_ms FROM investigation_records" + scope
                            + " ORDER BY recorded_at DESC,workspace,episode", item or ())
    return {"records": [dict(row) for row in rows]}


def _specific_tokens(text: str, workspace: str) -> Set[str]:
    ws_parts = set(re.findall(r"[a-z0-9]{2,}", (workspace or "").lower()))
    raw = re.findall(r"[a-z0-9]{3,}|[\u4e00-\u9fff]{2,}", (text or "").lower())
    return {tok for tok in raw if tok not in GENERIC_QUERY_TOKENS and tok not in ws_parts}


def _active_hook_ms(receipts: List[Tuple[float, str]], start_s: float, end_s: float,
                    max_step_s: float = 180.0) -> int:
    if end_s <= start_s:
        return 0
    total_s = 0.0
    cur_t = start_s
    cur_idle = False
    for ev_t, ev_name in receipts:
        if ev_t <= start_s:
            cur_idle = ev_name in TERMINAL_HOOK_EVENTS
            continue
        if ev_t >= end_s:
            break
        if not cur_idle and ev_t > cur_t:
            total_s += min(ev_t - cur_t, max_step_s)
        cur_t = ev_t
        cur_idle = ev_name in TERMINAL_HOOK_EVENTS
    if not cur_idle and end_s > cur_t:
        total_s += min(end_s - cur_t, max_step_s)
    return max(1_000, int(round(total_s * 1000))) if total_s > 0 else 0


def _item_snapshot(store: Store, workspace: str, kind: str,
                   subject: str, version: int) -> Optional[Dict[str, Any]]:
    ws_root: Optional[Path] = None
    try:
        ws_root = Path(store.workspace(workspace)["root"]).resolve()
    except (RuntimeErrorBase, OSError):
        ws_root = None

    def anchor_size_bonus(anchors: List[Dict[str, Any]]) -> int:
        if ws_root is None:
            return 0
        bonus = 0
        for anc in anchors:
            rel = str(anc.get("path", ""))
            if not rel:
                continue
            try:
                fp = workspace_file(ws_root, rel)
                if fp.is_file():
                    bonus += min(fp.stat().st_size, 32_000)
            except (RuntimeErrorBase, OSError):
                continue
        return bonus

    if kind == "memo":
        row = store.db.execute(
            "SELECT body FROM memo_versions WHERE workspace=? AND id=? AND version=?",
            (workspace, subject, version),
        ).fetchone() or store.db.execute(
            "SELECT body FROM memos WHERE workspace=? AND id=?",
            (workspace, subject),
        ).fetchone()
        if not row:
            return None
        spec = json.loads(row["body"])
        anchors = list(spec.get("verification", {}).get("anchors", []))
        anchor_paths = [str(a.get("path", "")) for a in anchors if a.get("path")]
        est_ms = min(1_200_000, max(240_000, 180_000 + len(anchors) * 120_000 + anchor_size_bonus(anchors) * 2))
        tok_src = " ".join([
            subject.replace("-", " "),
            str(spec.get("title", "")),
            " ".join(str(t) for t in spec.get("tags", [])),
            " ".join(Path(p).stem for p in anchor_paths),
        ])
        return {
            "title": str(spec.get("title") or subject),
            "anchor_paths": anchor_paths,
            "tokens": _specific_tokens(tok_src, workspace),
            "est_baseline_ms": est_ms,
        }

    if kind == "claim":
        row = store.db.execute("SELECT body FROM claims WHERE id=?", (subject,)).fetchone()
        if not row:
            return None
        body = json.loads(row["body"])
        spec = body.get("spec", {})
        if spec.get("workspace") != workspace:
            return None
        prov = spec.get("provenance", {})
        anchors = list(spec.get("anchors", []))
        checks = list(spec.get("checks", []))
        anchor_paths = [str(a.get("path", "")) for a in anchors if a.get("path")]
        title = str(prov.get("title") or spec.get("statement") or subject)[:120]
        est_ms = min(1_200_000, max(240_000, 180_000 + len(anchors) * 110_000
                                    + len(checks) * 75_000 + anchor_size_bonus(anchors) * 2))
        tok_src = " ".join([
            subject.replace("-", " "),
            title,
            str(spec.get("statement", "")),
            " ".join(Path(p).stem for p in anchor_paths),
        ])
        return {
            "title": title,
            "anchor_paths": anchor_paths,
            "tokens": _specific_tokens(tok_src, workspace),
            "est_baseline_ms": est_ms,
        }

    if kind == "solution":
        row = store.db.execute(
            "SELECT body FROM solution_versions WHERE workspace=? AND id=? AND version=?",
            (workspace, subject, version),
        ).fetchone() or store.db.execute(
            "SELECT body FROM solutions WHERE workspace=? AND id=?",
            (workspace, subject),
        ).fetchone()
        if not row:
            return None
        spec = json.loads(row["body"])
        steps = list(spec.get("steps", []))
        title = str(spec.get("problem", {}).get("goal") or subject)[:120]
        est_ms = min(1_200_000, max(240_000, 180_000 + len(steps) * 60_000))
        return {
            "title": title,
            "anchor_paths": [str(s.get("path")) for s in steps if isinstance(s.get("path"), str)],
            "tokens": _specific_tokens(subject.replace("-", " ") + " " + title, workspace),
            "est_baseline_ms": est_ms,
        }
    return None


def _ensure_auto_baseline(store: Store, workspace: str, kind: str, subject: str,
                          version: int, endpoint: str, case_key: str,
                          snap: Dict[str, Any]) -> Tuple[int, str]:
    match = (workspace, kind, subject, version, endpoint, case_key)
    existing = store.db.execute(
        "SELECT active_ms,basis FROM investigation_records WHERE role='baseline' AND " + MATCH,
        match,
    ).fetchone()
    if existing and existing["active_ms"] is not None:
        return int(existing["active_ms"]), str(existing["basis"])

    # Carry forward any baseline from an earlier/later version of the same lineage & case.
    lineage = store.db.execute(
        "SELECT active_ms,basis,proof FROM investigation_records "
        "WHERE role='baseline' AND workspace=? AND kind=? AND subject=? AND endpoint=? AND case_key=? "
        "ORDER BY CASE WHEN basis='timed' THEN 0 ELSE 1 END, version DESC LIMIT 1",
        (workspace, kind, subject, endpoint, case_key),
    ).fetchone()
    if lineage and lineage["active_ms"] is not None:
        base_ms, base_basis = int(lineage["active_ms"]), str(lineage["basis"])
        proof = str(lineage["proof"]) if str(lineage["proof"]).startswith("auto:") else "auto:lineage"
    else:
        # Check if an interactive Hook session originally discovered and published this item.
        auth = store.db.execute(
            "SELECT session,occurred_at FROM memory_events "
            "WHERE workspace=? AND kind=? AND subject=? AND event IN ('verified_success','memo_published') "
            "ORDER BY version ASC, occurred_at ASC",
            (workspace, kind, subject),
        ).fetchall()
        timed_ms: Optional[int] = None
        for arow in auth:
            asess = str(arow["session"] or "")
            if not asess or asess in SYNTHETIC_SESSIONS:
                continue
            t_pub = parsed(arow["occurred_at"])
            if t_pub is None:
                continue
            recs_raw = store.db.execute(
                "SELECT event,created_at FROM client_receipts "
                "WHERE session=? AND created_at<=? ORDER BY created_at ASC",
                (asess, arow["occurred_at"]),
            ).fetchall()
            recs = [(dt.timestamp(), str(r["event"])) for r in recs_raw
                    for dt in (parsed(r["created_at"]),) if dt is not None]
            if len(recs) < 2:
                continue
            span_ms = _active_hook_ms(recs, recs[0][0], min(t_pub.timestamp(), recs[-1][0] + 60.0), max_step_s=600.0)
            if span_ms >= 30_000:
                sibling_count = max(1, int(store.db.execute(
                    "SELECT COUNT(DISTINCT kind || ':' || subject) FROM memory_events "
                    "WHERE session=? AND event IN ('verified_success','memo_published')",
                    (asess,),
                ).fetchone()[0]))
                timed_ms = min(3_600_000, max(45_000, span_ms // sibling_count))
                break
        if timed_ms is not None:
            base_ms, base_basis, proof = timed_ms, "timed", "auto:session"
        else:
            base_ms, base_basis, proof = int(snap["est_baseline_ms"]), "estimated", "auto:anchors"

    ep_id = "auto-base-" + digest(canonical(list(match)).encode())[:20]
    store.db.execute(
        "INSERT INTO investigation_records VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
        (workspace, ep_id, "baseline", kind, subject, version, endpoint, case_key,
         snap["title"], base_ms, base_basis, None, None, proof, now()),
    )
    row = store.db.execute(
        "SELECT active_ms,basis FROM investigation_records WHERE role='baseline' AND " + MATCH,
        match,
    ).fetchone()
    if row and row["active_ms"] is not None:
        return int(row["active_ms"]), str(row["basis"])
    return base_ms, base_basis


def sync_hook_investigation_time(store: Store, session: Optional[str] = None,
                                 workspace: Optional[str] = None) -> Dict[str, Any]:
    """Automatically settle completed Hook turns & localSolved contract runs into investigation_records."""
    settled_reuse = 0
    settled_runs = 0

    # 1. Settle Hook-triggered zero-model contract runs (`localSolved` receipts).
    ls_where = ["event='localSolved'"]
    ls_args: List[Any] = []
    if session is not None:
        ls_where.append("session=?")
        ls_args.append(session)
    if workspace is not None:
        ls_where.append("workspace=?")
        ls_args.append(workspace)
    ls_rows = store.db.execute(
        "SELECT session,workspace,body,created_at FROM client_receipts WHERE " + " AND ".join(ls_where),
        tuple(ls_args),
    ).fetchall()
    for lrow in ls_rows:
        ws = str(lrow["workspace"] or "")
        sid = str(lrow["session"] or "")
        if not ws or not sid or sid in SYNTHETIC_SESSIONS:
            continue
        try:
            body = json.loads(lrow["body"])
            res = body.get("result", {})
            sol_id = str(body.get("solution") or "")
            run_id = str(res.get("run_id") or "")
            ver = int(res.get("version") or 1)
        except (TypeError, ValueError):
            continue
        if not sol_id or not run_id:
            continue
        proof = "run:" + run_id
        if store.db.execute("SELECT 1 FROM investigation_records WHERE proof=?", (proof,)).fetchone():
            continue
        ev_row = store.db.execute(
            "SELECT e.case_key,e.occurred_at,x.occurred_at AS started,r.body "
            "FROM memory_events e "
            "JOIN solution_runs r ON r.id=e.source "
            "JOIN memory_events x ON x.source=e.source AND x.workspace=e.workspace "
            "AND x.kind=e.kind AND x.subject=e.subject AND x.event='executed' "
            "WHERE e.workspace=? AND e.kind='solution' AND e.subject=? AND e.version=? "
            "AND e.event='verified_success' AND e.source=? AND r.state='LOCAL_SOLVED'",
            (ws, sol_id, ver, run_id),
        ).fetchone()
        if not ev_row:
            continue
        try:
            if json.loads(ev_row["body"]).get("verification_trial") is not False:
                continue
        except ValueError:
            continue
        t_start = parsed(ev_row["started"])
        t_end = parsed(ev_row["occurred_at"])
        if t_start is None or t_end is None or t_end < t_start:
            continue
        snap = _item_snapshot(store, ws, "solution", sol_id, ver)
        if snap is None:
            continue
        active_ms = max(1, int(round((t_end.timestamp() - t_start.timestamp()) * 1000)))
        ckey = str(ev_row["case_key"])
        with store.transaction():
            base_ms, base_basis = _ensure_auto_baseline(
                store, ws, "solution", sol_id, ver, "resolution", ckey, snap)
            ep_id = "hook-sol-" + digest(canonical([ws, sid, run_id]).encode())[:18]
            cur = store.db.execute(
                "INSERT INTO investigation_records VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                (ws, ep_id, "reuse", "solution", sol_id, ver, "resolution", ckey,
                 snap["title"], active_ms, "timed", base_ms, base_basis, proof, ev_row["occurred_at"]),
            )
            settled_runs += cur.rowcount

    # 2. Settle completed Hook turns (`agentStop` / `notify` / `sessionEnd`) that genuinely reused knowledge.
    mev_where = [
        "event IN ('retrieved','expanded')",
        "(source LIKE 'search:%' OR source LIKE 'recall:%' OR source LIKE 'context:%' OR source LIKE 'expand:%')",
    ]
    mev_args: List[Any] = []
    if session is not None:
        mev_where.append("session=?")
        mev_args.append(session)
    if workspace is not None:
        mev_where.append("workspace=?")
        mev_args.append(workspace)
    mev_rows = store.db.execute(
        "SELECT workspace,session,kind,subject,version,event,source,occurred_at "
        "FROM memory_events WHERE " + " AND ".join(mev_where) + " ORDER BY occurred_at ASC",
        tuple(mev_args),
    ).fetchall()

    by_session: Dict[str, List[Dict[str, Any]]] = {}
    for m in mev_rows:
        sid = str(m["session"] or "")
        if sid and sid not in SYNTHETIC_SESSIONS:
            by_session.setdefault(sid, []).append(dict(m))

    snap_cache: Dict[Tuple[str, str, str, int], Optional[Dict[str, Any]]] = {}
    for sid, hits in by_session.items():
        recs_raw = store.db.execute(
            "SELECT event,body,created_at FROM client_receipts WHERE session=? ORDER BY created_at ASC",
            (sid,),
        ).fetchall()
        if not recs_raw:
            continue
        recs: List[Tuple[float, str]] = []
        searches: List[Tuple[float, str, List[str]]] = []
        has_terminal = False
        for r in recs_raw:
            dt = parsed(r["created_at"])
            if dt is None:
                continue
            ev_name = str(r["event"])
            ts_val = dt.timestamp()
            recs.append((ts_val, ev_name))
            if ev_name in TERMINAL_HOOK_EVENTS:
                has_terminal = True
            elif ev_name == "search":
                try:
                    sb = json.loads(r["body"])
                    searches.append((ts_val, str(sb.get("query", "")),
                                     [str(x) for x in sb.get("knowledge_ids", [])]))
                except ValueError:
                    pass
        if not has_terminal:
            continue

        authored_in_session = {
            (str(r["workspace"]), str(r["kind"]), str(r["subject"]))
            for r in store.db.execute(
                "SELECT workspace,kind,subject FROM memory_events "
                "WHERE session=? AND event IN ('verified_success','memo_published')",
                (sid,),
            )
        }
        tools = [
            (dt.timestamp(), str(r["tool"]), str(r["detail"] or ""))
            for r in store.db.execute(
                "SELECT t.tool,t.detail,t.created_at FROM tool_traces t "
                "JOIN task_runs tr ON tr.id=t.task_run WHERE tr.session=? ORDER BY t.created_at ASC",
                (sid,),
            )
            for dt in (parsed(r["created_at"]),) if dt is not None
        ]

        # Group recalls by enclosing completed turn [t_prompt, t_stop].
        turns: Dict[Tuple[float, float], List[Dict[str, Any]]] = {}
        for h in hits:
            dt_hit = parsed(h["occurred_at"])
            if dt_hit is None:
                continue
            t_hit = dt_hit.timestamp()
            prompts = [t for t, ev in recs if ev == "userPromptSubmitted" and t <= t_hit + 2.0]
            stops = [t for t, ev in recs if ev in TERMINAL_HOOK_EVENTS and t >= t_hit]
            if not stops:
                continue
            t0 = prompts[-1] if prompts else recs[0][0]
            t1 = stops[0]
            if t1 <= t0:
                continue
            h["_t_hit"] = t_hit
            turns.setdefault((t0, t1), []).append(h)

        recorded_subjects_in_session = {
            (str(r["workspace"]), str(r["kind"]), str(r["subject"]))
            for r in store.db.execute(
                "SELECT workspace,kind,subject FROM investigation_records "
                "WHERE role='reuse' AND (proof=? OR episode=?)",
                ("hook:" + sid[:16], sid),
            )
        }

        for (t0, t1), turn_hits in sorted(turns.items()):
            best_candidate: Optional[Tuple[int, Dict[str, Any], Dict[str, Any]]] = None
            for h in turn_hits:
                ws = str(h["workspace"])
                kind = str(h["kind"])
                subj = str(h["subject"])
                ver = int(h["version"])
                if (ws, kind, subj) in authored_in_session or (ws, kind, subj) in recorded_subjects_in_session:
                    continue
                skey = (ws, kind, subj, ver)
                if skey not in snap_cache:
                    snap_cache[skey] = _item_snapshot(store, ws, kind, subj, ver)
                snap = snap_cache[skey]
                if snap is None:
                    continue
                src = str(h["source"] or "")
                t_hit = float(h["_t_hit"])
                priority = 0
                if h["event"] == "expanded" or src.startswith(("expand:", "recall:")):
                    priority = 30
                else:
                    near_searches = [s for s in searches if abs(s[0] - t_hit) <= 5.0]
                    if near_searches:
                        _, q_txt, kids = near_searches[0]
                        overlap = _specific_tokens(q_txt, ws) & snap["tokens"]
                        if kids and kids[0] == subj and len(overlap) >= 2:
                            priority = 20 + min(len(overlap), 5)
                if priority == 0:
                    continue
                if kind == "memo":
                    priority += 2
                if best_candidate is None or priority > best_candidate[0]:
                    best_candidate = (priority, h, snap)

            if best_candidate is None:
                continue
            _, chosen, snap = best_candidate
            ws = str(chosen["workspace"])
            kind = str(chosen["kind"])
            subj = str(chosen["subject"])
            ver = int(chosen["version"])
            t_hit = float(chosen["_t_hit"])

            prev_non_diag = [t for t, tl, _ in tools if t0 <= t < t_hit and tl not in PURE_DIAG_TOOLS]
            next_non_diag = [t for t, tl, _ in tools if t_hit < t <= t1 and tl not in PURE_DIAG_TOOLS]
            d_start = prev_non_diag[-1] if prev_non_diag else t0
            d_end = next_non_diag[0] if next_non_diag else t1
            active_ms = _active_hook_ms(recs, d_start, max(d_end, t_hit + 1.0), max_step_s=180.0)
            if active_ms <= 0:
                continue

            endpoint = "resolution" if kind == "solution" else "diagnosis"
            ep_id = "hook-" + sid[:8] + "-" + digest(canonical([ws, sid, kind, subj, round(t0, 1)]).encode())[:10]
            proof = "hook:" + sid[:16]
            with store.transaction():
                base_ms, base_basis = _ensure_auto_baseline(
                    store, ws, kind, subj, ver, endpoint, EMPTY_CASE_KEY, snap)
                cur = store.db.execute(
                    "INSERT INTO investigation_records VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                    (ws, ep_id, "reuse", kind, subj, ver, endpoint, EMPTY_CASE_KEY,
                     snap["title"], active_ms, "timed", base_ms, base_basis, proof, chosen["occurred_at"]),
                )
                if cur.rowcount:
                    settled_reuse += 1
                    recorded_subjects_in_session.add((ws, kind, subj))

    return {
        "status": "SYNCED",
        "settled_hook_reuses": settled_reuse,
        "settled_contract_runs": settled_runs,
        "summary": time_summary(store),
    }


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
