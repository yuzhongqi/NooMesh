"""Read-only local learning views. Suggestions never modify or corroborate a memo."""

import json
from datetime import datetime, time, timedelta, timezone
from typing import Any, Dict, Optional

from .core import MAX_PACKET_BYTES, RuntimeErrorBase, Store, canonical, now, require
from .lifecycle import parsed
from .feedback import feedback_summary, rating_for
from .outcomes import verified_reuse


def learning_digest(store: Store, workspace: Optional[str], days: int = 1, *,
                    calendar_end: Optional[datetime] = None, include_review: bool = True) -> Dict[str, Any]:
    """Local lessons and scoped observations, ordered by publication, independent of Dream."""
    require(type(days) is int and days in (1, 7), "Choose a one-day or seven-day digest")
    if workspace is not None:
        store.workspace(workspace)
    if calendar_end is None:
        end = parsed(now())
        start = end - timedelta(days=days)
    else:
        # Interpret midnight on the target date using that day's local offset (including DST).
        end = calendar_end.astimezone(timezone.utc)
        first = end.astimezone().date() - timedelta(days=days - 1)
        start = datetime.combine(first, time.min).astimezone(timezone.utc)
    args = [start.isoformat(), end.isoformat()]
    scope = ""
    if workspace is not None:
        scope = " AND e.workspace=?"
        args.append(workspace)
    # Publication time is independent of memos.updated_at. A re-anchor changes the latter.
    # Keep the latest local revision only. A later imported replacement is not our lesson.
    rows = store.db.execute(
        "SELECT m.id,m.workspace,m.version,m.body,e.version AS written_version,e.occurred_at "
        "FROM memory_events e JOIN memos m ON e.workspace=m.workspace AND e.subject=m.id "
        "WHERE e.kind='memo' AND m.lifecycle='active' AND e.occurred_at>=? AND e.occurred_at<=? "
        "AND e.source LIKE 'memo-publish:%' AND e.event IN ('verified_success','memo_published') "
        "AND NOT EXISTS (SELECT 1 FROM memory_events newer WHERE newer.workspace=m.workspace "
        "AND newer.kind='memo' AND newer.subject=m.id AND newer.version>e.version "
        "AND (newer.source LIKE 'memo-publish:%' OR newer.event='memo_imported' "
        "OR (newer.session='bundle-import' AND newer.event='verified_success')))" + scope +
        " ORDER BY e.occurred_at DESC,m.workspace,m.id", args)
    items = []
    for row in rows:
        spec = json.loads(row["body"])
        lesson = spec.get("lesson", {})
        held = rating_for(store, row["workspace"], row["id"], row["version"]) == "needs_correction"
        items.append({"kind": "memo", "workspace": row["workspace"], "subject": row["id"], "version": row["version"],
                      "title": spec["title"], "published_at": row["occurred_at"],
                      "change": "new" if row["written_version"] == 1 else "revised",
                      "basis": lesson.get("basis", "unspecified"), "why": lesson.get("why"),
                      "needs_correction": held,
                      **({"tags": spec.get("tags", [])} if calendar_end is not None else {}),
                      "verification": spec["verification"]["summary"],
                      "takeaway": lesson.get("transfer", spec["rule"]), "when": spec["when"]})
    # Only locally attested, published milestones may contribute an observation.
    # Keep the task context and check count. Never expose raw tool output or predicate values.
    observations = store.db.execute(
        "SELECT e.subject,e.workspace,e.version,e.occurred_at,c.body FROM memory_events e "
        "JOIN claims c ON e.subject=c.id AND e.version=c.version "
        "JOIN milestones m ON m.claim_id=c.id AND m.state='PUBLISHED' AND e.source='milestone:' || m.id "
        "JOIN milestone_attestations a ON a.id=m.id "
        "WHERE e.kind='claim' AND e.event='verified_success' AND e.occurred_at>=? AND e.occurred_at<=?"
        + scope, args)
    for row in observations:
        claim = json.loads(row["body"])
        spec = claim["spec"]
        provenance = spec.get("provenance", {})
        if (claim.get("lifecycle") != "active" or spec["workspace"] != row["workspace"]
                or provenance.get("kind") != "runtime_observation" or not spec["checks"]):
            continue
        title = " ".join(provenance.get("title", "").split())[:120]
        if not title or title.lower().startswith(("http", "recorded runtime predicates", "{", "[")):
            title = "本地运行检查"
        items.append({"kind": "claim", "workspace": row["workspace"], "subject": row["subject"],
                      "version": row["version"], "published_at": row["occurred_at"],
                      "change": "observation", "basis": "observed", "why": None,
                      "title": f"{title} · 当时有 {len(spec['checks'])} 项检查通过",
                      "when": "仅适用于当时记录的环境和检查条件。",
                      "verification": "请打开验证记录，查看当时的条件和证据。",
                      "takeaway": "原因待提炼。复用前请比较当前环境和当时的条件。"})
    items.sort(key=lambda item: (item["published_at"], item["workspace"], item["subject"]), reverse=True)
    review = {}
    if workspace is not None and include_review:
        from .dream import recovery_candidates
        bounds = (store, workspace, start.isoformat(), end.isoformat())
        review = {"feedback": feedback_summary(*bounds), "solution_runs": verified_reuse(*bounds),
                  "recovery_candidates": recovery_candidates(*bounds)}
    return {"schema": "llr.learning_digest.v1", "workspace": workspace, "days": days, "review": review,
            "observation_count": sum(item["kind"] == "claim" for item in items),
            "since": start.isoformat(), "until": end.isoformat(), "items": items,
            "counts": {k: sum(i["change"] == k for i in items) for k in ("new", "revised")},
            "notice": "Reading history only. Check the source and scope before applying a lesson."}


def digest_page(store: Store, workspace: str, days: int, cursor: int) -> Dict[str, Any]:
    """Only the local HUD may request an all-workspace overview."""
    require(isinstance(workspace, str) and bool(workspace), "Specify a workspace")
    require(type(cursor) is int and cursor >= 0, "Invalid digest cursor")
    page = learning_digest(store, workspace, days)
    items = page["items"]
    page["items"] = []
    page["next_cursor"] = None
    for index in range(cursor, len(items)):
        page["items"].append(items[index])
        if len(canonical(page).encode()) > MAX_PACKET_BYTES - 32:
            page["items"].pop()
            if not page["items"]:
                # Preserve the entire lesson before optional comparison signals.
                page["items"].append(items[index])
                page["review"] = {"omitted": True}
                require(len(canonical(page).encode()) <= MAX_PACKET_BYTES - 32,
                        "Lesson exceeds the MCP packet budget. Use the local reading list.")
                continue
            page["next_cursor"] = index
            break
    return page


def lesson_changes(store: Store, spec: dict, version: int) -> list:
    """Compare against the last distinct explanation, ignoring source-only maintenance."""
    def fields(body):
        lesson = body.get("lesson", {})
        return {"标题": body["title"], "适用场景": body["when"], "建议": body["rule"],
                "陷阱": body["trap"], "原因": lesson.get("why"), "依据类型": lesson.get("basis"),
                "迁移做法": lesson.get("transfer"), "验证说明": body["verification"]["summary"]}

    current = fields(spec)
    for row in store.db.execute(
            "SELECT version,body FROM memo_versions WHERE workspace=? AND id=? AND version<? "
            "ORDER BY version DESC LIMIT 32", (spec["workspace"], spec["id"], version)):
        previous = fields(json.loads(row["body"]))
        changed = [key for key, value in current.items() if previous[key] != value]
        if changed:
            return [{"label": "这条经验如何变化", "icon": "clock.arrow.circlepath",
                     "body": f"与第 {row['version']} 版相比，修订了{'、'.join(changed)}。"}]
    return []


def same_source_lessons(store: Store, spec: dict) -> list:
    """For reading only. A shared source location is a comparison, never corroboration."""
    def anchors(body):
        return {(a["path"], a["sha256"], symbol) for a in body["verification"]["anchors"]
                for symbol in a.get("symbols", [])}

    from .memos import verify_memo_live
    keys = anchors(spec)
    if not keys:
        return []
    titles = []
    for row in store.db.execute(
            "SELECT id,body FROM memos WHERE workspace=? AND lifecycle='active' AND id!=? "
            "ORDER BY updated_at DESC,id", (spec["workspace"], spec["id"])):
        other = json.loads(row["body"])
        if not keys.intersection(anchors(other)):
            continue
        try:
            if verify_memo_live(store, spec["workspace"], row["id"])["anchor_drift"]:
                continue
        except (RuntimeErrorBase, OSError, ValueError):
            continue
        prefix = "推断待验证 · " if other.get("lesson", {}).get("basis") == "inferred" else ""
        titles.append(prefix + other["title"])
        if len(titles) == 3:
            break
    if not titles:
        return []
    return [{"label": "同一源码位置的经验，仅供对照", "icon": "link", "body": "\n".join(titles)}]


def reflection_groups(specs, limit: int = 8) -> list:
    """Suggest comparisons across distinct records with the same author-assigned tag."""
    groups = {}
    for spec in specs:
        for tag in spec.get("tags", []):
            key = tag.strip().casefold()
            groups.setdefault(key, {})[spec["id"]] = spec
    result = []
    seen = set()
    for tag, members in sorted(groups.items(), key=lambda pair: (-len(pair[1]), pair[0])):
        ids = tuple(sorted(members))
        if len(ids) < 2 or ids in seen:
            continue
        seen.add(ids)
        group = {"tag": tag, "count": len(ids), "status": "FOR_REVIEW",
                 "examples": [{"id": key, "title": members[key]["title"],
                               "basis": members[key].get("lesson", {}).get("basis", "unspecified")}
                              for key in ids[:3]]}
        # Repeat the authors' words only when every record agrees. A shared tag alone
        # cannot tell us the cause or even whether the situations are comparable.
        takeaways = {m.get("lesson", {}).get("transfer", "").strip() for m in members.values()}
        sources = {frozenset(a["path"] for a in m["verification"]["anchors"]) for m in members.values()}
        if len(sources) > 1 and len(takeaways) == 1 and "" not in takeaways:
            group["candidate"] = takeaways.pop()
        result.append(group)
        if len(result) >= limit:
            break
    return result
