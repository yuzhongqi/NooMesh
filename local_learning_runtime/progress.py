"""Weekly comparison using distinct episodes, reader actions and measured tasks."""

import json
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta, timezone

from .core import now, require
from .episodes import _rows
from .lifecycle import parsed


def growth_report(store, workspace, days=7):
    require(type(days) is int and 1 <= days <= 90, "Choose between one and 90 days")
    store.workspace(workspace)
    end = parsed(now())
    first = end.astimezone().date() - timedelta(days=days - 1)
    start = datetime.combine(first, time.min).astimezone(timezone.utc)
    bounds = (workspace, start.isoformat(), end.isoformat())
    totals = Counter()
    cohorts = defaultdict(Counter)
    for item in _rows(store, workspace):
        if not start <= parsed(item["updated_at"]) <= end:
            continue
        totals[item["status"]] += 1
        key = tuple(item.get(k, "unspecified") for k in ("model", "task_type", "complexity"))
        cohort = cohorts[key]
        cohort["episodes"] += 1
        for field in ("corrections", "rework"):
            if field in item:
                cohort[field] += item[field]
                cohort[field + "_reported"] += 1
    # Readers' own assessments do not establish mastery. Include the denominator.
    study = Counter()
    for row in store.db.execute("SELECT body FROM study_events WHERE workspace=? AND created_at BETWEEN ? AND ?",
                                bounds):
        action = json.loads(row[0])
        if action["event"] == "result":
            study["self_scored"] += 1
            study["self_correct"] += int(action["value"] == "correct")
        if action["event"] in ("answer", "reveal", "follow_up", "response"):
            study[action["event"]] += 1
    events = Counter()
    checks = defaultdict(list)
    reached, measured = set(), set()
    for row in store.db.execute("SELECT * FROM strategy_events WHERE workspace=? AND created_at BETWEEN ? AND ? "
                                "ORDER BY rowid", bounds):
        event = row["event"]
        events[event] += 1
        key = (row["memo"], row["version"], row["revision"], row["task"])
        if event in ("shadow", "suggested"):
            reached.add(key)
        elif event == "check":
            measured.add(key)
            checks[key].append(json.loads(row["body"]))
    outcomes = Counter()
    for records in checks.values():
        outcomes["measured"] += 1
        outcomes["first_observed_pass"] += int(records[0]["result"] == "PASS")
        outcomes["resolved_in_window"] += int(records[-1]["result"] == "PASS" and
                                              any(r["result"] == "FAIL" for r in records))
        outcomes["still_failing"] += int(records[-1]["result"] == "FAIL")
    from .self_pr_retrospect import self_pr_rework_summary
    self_pr_rework = self_pr_rework_summary(store, workspace, since_iso=bounds[1], until_iso=bounds[2])
    return {"workspace": workspace, "days": days, "since": bounds[1], "until": bounds[2],
            "episode_states": dict(totals), "reported_work": [
                dict(value, model=k[0], task_type=k[1], complexity=k[2]) for k, value in sorted(cohorts.items())],
            "study": dict(study), "events": dict(events), "checks": dict(outcomes),
            "coverage": {"matched_tasks": len(reached), "also_measured": len(reached & measured)},
            "self_pr_rework": self_pr_rework,
            "scope": "One task per policy version. Unreported work is unknown. Scores are self-assessments. "
                     "No attribution of prevented errors or causal effectiveness."}


def weekly_lines(report):
    lines = []
    episodes, study = Counter(report["episode_states"]), Counter(report["study"])
    events, checks = Counter(report["events"]), Counter(report["checks"])
    if episodes:
        lines.append(f"工作经历 · 已发布 {episodes['PUBLISHED']}，待复核 {episodes['PENDING']}，已忽略 {episodes['IGNORED']}")
    if study:
        lines.append(f"练习 · 作答 {study['answer']} 次，自评正确 {study['self_correct']} / {study['self_scored']} 次")
    if events:
        lines.append(f"提示 · 展示 {events['suggested']} 次，报告采用 {events['adopted']} 次，"
                     f"不适用 {events['not_applicable']} 次")
    if checks:
        lines.append(f"同条件检查 · {checks['measured']} 项，失败后修复 {checks['resolved_in_window']} 项，"
                     f"仍失败 {checks['still_failing']} 项")
    rework = report.get("self_pr_rework") or {}
    if rework.get("retrospected_prs") or rework.get("open_watching"):
        lines.append(
            f"自 PR 返工复盘 · 已复盘 {rework.get('retrospected_prs', 0)} 个 PR，"
            f"均值 {rework.get('avg_rework_per_pr', 0.0)} 条/PR，"
            f"同类复发 {rework.get('repeat_category_hits', 0)} 次，"
            f"盯盘中 {rework.get('open_watching', 0)} 个"
        )
    return lines
