"""Read-only local learning views. Suggestions never modify or corroborate a memo."""

import json
from datetime import timedelta
from typing import Any, Dict, Optional

from .core import Store, now, require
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


def reflection_groups(specs, limit: int = 8) -> list:
    """Suggest comparisons across distinct records with the same author-assigned tag."""
    groups = {}
    for spec in specs:
        for tag in spec.get("tags", []):
            key = tag.strip().casefold()
            groups.setdefault(key, {})[spec["id"]] = spec["title"]
    result = []
    seen = set()
    for tag, members in sorted(groups.items(), key=lambda pair: (-len(pair[1]), pair[0])):
        ids = tuple(sorted(members))
        if len(ids) < 2 or ids in seen:
            continue
        seen.add(ids)
        result.append({"tag": tag, "count": len(ids), "status": "FOR_REVIEW",
                       "examples": [{"id": key, "title": members[key]} for key in ids[:3]]})
        if len(result) >= limit:
            break
    return result
