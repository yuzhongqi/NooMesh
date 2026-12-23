"""Read-only local learning views. Suggestions never modify or corroborate a memo."""

import json
from datetime import timedelta
from typing import Any, Dict, Optional

from .core import MAX_PACKET_BYTES, Store, canonical, now, require
from .lifecycle import parsed


def learning_digest(store: Store, workspace: Optional[str], days: int = 1) -> Dict[str, Any]:
    """One current lesson per local publication, even after a later Dream refresh."""
    require(type(days) is int and days in (1, 7), "Choose a one-day or seven-day digest")
    if workspace is not None:
        store.workspace(workspace)
    end = parsed(now())
    start = end - timedelta(days=days)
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
        items.append({"workspace": row["workspace"], "subject": row["id"], "version": row["version"],
                      "title": spec["title"], "published_at": row["occurred_at"],
                      "change": "new" if row["written_version"] == 1 else "revised",
                      "basis": lesson.get("basis", "unspecified"),
                      "takeaway": lesson.get("transfer", spec["rule"]), "when": spec["when"]})
    return {"schema": "llr.learning_digest.v1", "workspace": workspace, "days": days,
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
            require(bool(page["items"]), "Lesson exceeds the MCP packet budget. Use the local reading list.")
            page["next_cursor"] = index
            break
    return page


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
        sources = {tuple(sorted(a["path"] for a in m["verification"]["anchors"])) for m in members.values()}
        if len(sources) > 1 and len(takeaways) == 1 and "" not in takeaways:
            group["candidate"] = takeaways.pop()
        result.append(group)
        if len(result) >= limit:
            break
    return result
