"""Private human feedback is scoped to one Memo version, separate from task outcomes."""

from typing import Any, Dict

from .core import Store, now, require

RATINGS = ("helpful", "not_applicable", "needs_correction")


def rating_for(store: Store, workspace: str, subject: str, version: int) -> str:
    row = store.db.execute(
        "SELECT reason FROM memory_events WHERE workspace=? AND kind='memo' AND subject=? "
        "AND version=? AND event='reader_feedback' AND source='local-reader'",
        (workspace, subject, version)).fetchone()
    return row[0] if row and row[0] in RATINGS else "none"


def record_feedback(store: Store, workspace: str, subject: str, version: int,
                    rating: str, approve: bool) -> Dict[str, Any]:
    from .lifecycle import record
    from .memos import get_memo
    require(approve, "Explicit approval required to record feedback")
    require(type(version) is int and version > 0, "Invalid memo version")
    require(rating in RATINGS, "Unknown feedback rating")
    with store.transaction():
        memo = get_memo(store, workspace, subject)
        require(memo["version"] == version, "Memo version conflict. Reopen the current lesson.")
        require(memo["lifecycle"] == "active", "Only active memos accept feedback")
        previous = rating_for(store, workspace, subject, version)
        # One editable reaction per version. Replaying a click never increases the total.
        if previous == "none":
            record(store, workspace, "memo", subject, version, "reader_feedback", "reader",
                   "local-reader", reason=rating)
        elif previous != rating:
            store.db.execute("UPDATE memory_events SET reason=?,occurred_at=? WHERE workspace=? "
                             "AND kind='memo' AND subject=? AND version=? AND event='reader_feedback' "
                             "AND source='local-reader'", (rating, now(), workspace, subject, version))
        if previous != rating and "needs_correction" in (previous, rating):
            store.db.execute("DELETE FROM session_injected_memos WHERE workspace=? AND memo_id=?",
                             (workspace, subject))
    return {"status": "RECORDED", "rating": rating, "version": version,
            "workspace": workspace, "id": subject, "changed": previous != rating}


def feedback_summary(store: Store, workspace: str, since: str, until: str) -> Dict[str, int]:
    totals = dict.fromkeys(RATINGS, 0)
    for row in store.db.execute(
            "SELECT reason, COUNT(*) AS n FROM memory_events WHERE workspace=? AND kind='memo' "
            "AND event='reader_feedback' AND source='local-reader' AND occurred_at BETWEEN ? AND ? "
            "GROUP BY reason", (workspace, since, until)):
        if row["reason"] in totals:
            totals[row["reason"]] = row["n"]
    return totals
