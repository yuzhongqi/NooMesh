"""Return only complete, relevant Memo cards for one confirmed project."""

from contextlib import nullcontext
import json

from .chat_match import eligible_workspaces
from .core import MAX_PACKET_BYTES, RuntimeErrorBase, canonical, digest, identifier
from .learning import LOW_SALIENCE_TERMS, matching_theme_members, relevance_score, tokenize
from .lifecycle import record, require_fresh
from .memos import get_memo, verify_memo_spec
from .semantic import _safe_text


_INVALID = (RuntimeErrorBase, ValueError, TypeError, OSError, KeyError, AttributeError)


def _rank(store, workspace, terms):
    themes = matching_theme_members(store, {workspace}, terms)
    ranked = []
    for row in store.db.execute("SELECT id,version,body FROM memos WHERE workspace=? AND lifecycle='active'",
                                (workspace,)):
        try:
            spec = json.loads(row["body"])
            anchors = spec["verification"]["anchors"] + spec.get("precedents", [])
            symbols = [s for anchor in anchors for s in anchor.get("symbols", [])]
            header = tokenize(" ".join([row["id"], spec["title"], spec["when"], *spec.get("tags", []), *symbols]))
            score = relevance_score(terms, header | tokenize(spec["rule"] + " " + spec["trap"]), header)
            if "memo:" + workspace + ":" + row["id"] in themes:
                score += 5
            if score >= 2:
                ranked.append((-score, row["id"], row["version"]))
        except _INVALID:
            continue
    return sorted(ranked)


def recall_memos(store, workspace, session, turn, query, budget=1000):
    """The caller supplies a confirmed workspace and the byte budget for the JSON list."""
    if (type(budget) is not int or budget < 2 or not isinstance(query, str) or not query.strip()
            or not isinstance(turn, str) or not turn.strip() or len(turn) > 200):
        return []
    terms = tokenize(query[:2000]) - LOW_SALIENCE_TERMS
    if not terms or workspace not in eligible_workspaces(store):
        return []
    try:
        identifier(session, "Session")
        ranked = _rank(store, workspace, terms)
    except _INVALID:
        return []
    if not ranked:
        return []
    source = "chat-recall:" + digest(turn.encode())[:32]
    cards = []
    # Recheck versions under the same transaction as the retrieval receipts.
    with nullcontext() if store.db.in_transaction else store.transaction():
        if workspace not in eligible_workspaces(store):
            return []
        for _, key, version in ranked:
            try:
                item = get_memo(store, workspace, key)
                spec = item["spec"]
                if item["version"] != version or spec["workspace"] != workspace or spec["id"] != key:
                    continue
                card = {k: spec[k] for k in ("id", "kind", "title", "when", "rule")}
                if spec["kind"] == "trap":
                    card["trap"] = spec["trap"]
                if "lesson" in spec:
                    card["basis"] = spec["lesson"]["basis"]
                for value in card.values():
                    _safe_text(value)
                card["version"] = version
                if len(canonical(cards + [card]).encode()) > min(budget, MAX_PACKET_BYTES):
                    continue
                require_fresh(store, workspace, "memo", key)
                verify_memo_spec(store, spec, require_exact=True)
            except _INVALID:
                continue
            record(store, workspace, "memo", key, version, "retrieved", session, source)
            cards.append(card)
            if len(cards) == 5:
                break
    return cards
