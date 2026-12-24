"""Closed-loop Rule & Trap Memos grounded in verified workspace source/symbol anchors."""

import json
import re
from pathlib import Path
from typing import Any, Dict, Optional

from .core import (MAX_PACKET_BYTES, RuntimeErrorBase, Store, canonical, digest,
                   identifier, now, object_fields, require, validate_anchor, verify_anchor)
from .learning import privacy_key
from .privacy import sanitize

MEMO_KINDS = ("rule", "trap")
VERIFICATION_METHODS = ("source_symbol_contract", "test_case", "incident_fix")


def _validate_lesson(spec: Dict[str, Any]) -> None:
    title = spec["title"].strip()
    # Catch obvious task labels and machine output. The author judges the actual lesson.
    require(title == spec["title"] and 6 <= len(title) <= 120 and title.casefold() != spec["id"].casefold()
            and not re.search(r"[\r\n{}]|https?://|\b[a-f0-9]{32,}\b", title, re.I)
            and not re.fullmatch(r"(?:fix|update|refactor|add|implement|debug)\s+\S+(?:\s+\S+)?[.!]?"
                                 r"|(?:修复|处理|更新|解决)(?:了)?[^，。！？：,!?]{0,20}(?:问题|任务|故障|缺陷|bug)[。！]?", title, re.I)
            and (len(re.findall(r"\w+", title)) >= 3 or len(re.findall(r"[\u3400-\u9fff]", title)) >= 4),
            "Write a one-line lesson title that explains a consequence or useful action")
    lesson = spec["lesson"]
    object_fields(lesson, {"basis", "why", "transfer"})
    require(lesson["basis"] in ("observed", "inferred"), "Label the explanation observed or inferred")
    for field in ("why", "transfer"):
        require(isinstance(lesson[field], str) and 0 < len(lesson[field].strip()) <= 600,
                f"lesson.{field} must be 1-600 non-whitespace characters")


def lesson_sections(spec: Dict[str, Any]) -> list:
    """Use the same attribution in the reader, Markdown and offline portal."""
    lesson = spec.get("lesson")
    if not lesson:
        return []
    label = "原因推断，待验证" if lesson["basis"] == "inferred" else "记录者观察到的原因"
    return [{"label": label, "icon": "lightbulb", "body": lesson["why"]},
            {"label": "下次可以怎样做", "icon": "arrow.forward", "body": lesson["transfer"]}]


def validate_memo(store: Store, spec: Dict[str, Any]) -> None:
    fields = {"schema", "id", "workspace", "kind", "title", "when", "rule", "trap", "verification"}
    if isinstance(spec, dict) and spec.get("schema") == "llr.memo.v2":
        fields.add("lesson")
    object_fields(spec, fields, {"tags", "precedents", "acquisition_tokens"})
    require(spec["schema"] in ("llr.memo.v1", "llr.memo.v2"), "Unknown memo schema")
    identifier(spec["id"], "Memo ID")
    store.workspace(spec["workspace"])
    require(spec["kind"] in MEMO_KINDS, "Memo kind must be rule or trap")
    for field, limit in (("title", 240), ("when", 500), ("rule", 2000), ("trap", 1000)):
        value = spec[field]
        require(isinstance(value, str) and 0 < len(value.strip()) <= limit,
                f"Memo {field} must be 1-{limit} non-whitespace characters")
    title_clean = spec["title"].strip()
    require(not title_clean.lower().startswith(("http://", "https://"))
            and "recorded runtime predicates" not in title_clean.lower()
            and not title_clean.startswith(("[{" , "{\"")),
            "Memo title must be a human-readable summary (<phenomenon/scenario>: <cause/rule>), not a URL or raw predicate dump")
    if "lesson" in spec:
        _validate_lesson(spec)
    if "tags" in spec:
        tags = spec["tags"]
        require(isinstance(tags, list) and len(tags) <= 16
                and all(isinstance(t, str) and 0 < len(t.strip()) <= 64 for t in tags),
                "Memo tags must be up to 16 bounded strings")
    if "precedents" in spec:
        precedents = spec["precedents"]
        require(isinstance(precedents, list) and len(precedents) <= 8,
                "Memo precedents must be up to 8 precedent anchor objects")
        for prec in precedents:
            object_fields(prec, {"role", "path", "sha256"}, {"symbols"})
            require(isinstance(prec["role"], str) and 0 < len(prec["role"].strip()) <= 120,
                    "Precedent role must be 1-120 non-whitespace characters")
            validate_anchor({k: v for k, v in prec.items() if k != "role"})
    if "acquisition_tokens" in spec:
        acq = spec["acquisition_tokens"]
        require(type(acq) is int and 1 <= acq <= 10_000_000,
                "Memo acquisition_tokens must be an integer between 1 and 10000000")
    ver = spec["verification"]
    object_fields(ver, {"method", "summary", "anchors"})
    require(ver["method"] in VERIFICATION_METHODS, "Unknown memo verification method")
    require(isinstance(ver["summary"], str) and 0 < len(ver["summary"].strip()) <= 1000,
            "Memo verification summary must be 1-1000 characters")
    anchors = ver["anchors"]
    require(isinstance(anchors, list) and 1 <= len(anchors) <= 16,
            "Memo verification requires 1-16 source anchors")
    for anchor in anchors:
        validate_anchor(anchor)
    require(len(canonical(spec).encode()) <= MAX_PACKET_BYTES,
            "Memo exceeds 12000 UTF-8 bytes")


def verify_memo_spec(store: Store, spec: Dict[str, Any],
                     require_exact: bool = False) -> Dict[str, Any]:
    validate_memo(store, spec)
    scope = store.workspace(spec["workspace"])
    root = Path(scope["root"])
    results = [verify_anchor(root, anchor, require_exact=require_exact)
               for anchor in spec["verification"]["anchors"]]
    precedent_results = [
        verify_anchor(root, {k: v for k, v in prec.items() if k != "role"},
                      require_exact=require_exact)
        for prec in spec.get("precedents", [])
    ]
    drift = list(dict.fromkeys(
        item["path"] for item in (results + precedent_results)
        if item["status"] == "SOFT_DRIFT"
    ))
    return {"verdict": "PASS", "anchors": results,
            "precedents": precedent_results, "anchor_drift": drift}


def get_memo(store: Store, workspace: str, memo_id: str) -> Dict[str, Any]:
    row = store.db.execute("SELECT * FROM memos WHERE workspace=? AND id=?",
                           (workspace, memo_id)).fetchone()
    require(row is not None, "Published memo not found")
    body = json.loads(row["body"])
    require(digest(row["body"].encode()) == row["fingerprint"], "Memo fingerprint mismatch")
    return {"id": row["id"], "workspace": row["workspace"], "version": row["version"],
            "lifecycle": row["lifecycle"], "fingerprint": row["fingerprint"],
            "updated_at": row["updated_at"], "spec": body}


def verify_memo_live(store: Store, workspace: str, memo_id: str) -> Dict[str, Any]:
    from .lifecycle import require_fresh
    record = get_memo(store, workspace, memo_id)
    require(record["lifecycle"] == "active", "Memo lifecycle is " + record["lifecycle"])
    require_fresh(store, workspace, "memo", memo_id)
    return verify_memo_spec(store, record["spec"], require_exact=False)


def propose_memo(store: Store, spec: Dict[str, Any], expected_version: int,
                 approve: bool, session: str = "author",
                 acquisition_tokens: Optional[int] = None, *, on_publish=None) -> Dict[str, Any]:
    require(approve, "Explicit approval required to publish a rule or trap memo")
    require(type(expected_version) is int and expected_version >= 0, "Invalid expected version")
    identifier(session, "Session")
    if acquisition_tokens is not None:
        spec = dict(spec, acquisition_tokens=acquisition_tokens)
    validate_memo(store, spec)
    safe, redactions = sanitize(spec, privacy_key(store))
    require(not redactions, "Memo contains sensitive literals; sanitize before publishing")
    verification = verify_memo_spec(store, safe, require_exact=True)
    body = canonical(safe)
    fingerprint = digest(body.encode())
    timestamp = now()
    with store.transaction():
        old = store.db.execute("SELECT version,lifecycle,fingerprint FROM memos WHERE workspace=? AND id=?",
                               (safe["workspace"], safe["id"])).fetchone()
        require((old["version"] if old else 0) == expected_version, "Memo version conflict")
        unchanged = old and old["lifecycle"] == "active" and old["fingerprint"] == fingerprint
        # Commit the source draft's compare-and-swap with its published Memo.
        if on_publish is not None:
            on_publish(store, safe, expected_version if unchanged else expected_version + 1)
        if unchanged:
            return {"status": "NOOP", "workspace": safe["workspace"], "id": safe["id"],
                    "version": expected_version, "fingerprint": fingerprint}
        version = expected_version + 1
        store.db.execute("INSERT INTO memos VALUES (?,?,?,?,?,?,?) ON CONFLICT(workspace,id) DO UPDATE SET "
                         "version=excluded.version,lifecycle=excluded.lifecycle,body=excluded.body,"
                         "fingerprint=excluded.fingerprint,updated_at=excluded.updated_at",
                         (safe["id"], safe["workspace"], version, "active", body, fingerprint, timestamp))
        store.db.execute("INSERT INTO memo_versions VALUES (?,?,?,?,?)",
                         (safe["workspace"], safe["id"], version, body, fingerprint))
        # A corrected lesson must reach sessions that already saw the older version.
        store.db.execute("DELETE FROM session_injected_memos WHERE workspace=? AND memo_id=?",
                         (safe["workspace"], safe["id"]))
        from .lifecycle import record as record_usage
        record_usage(store, safe["workspace"], "memo", safe["id"], version,
                     "memo_published", session, "memo-publish:" + fingerprint[:24],
                     occurred_at=timestamp)
    from .tokens import estimate_text_tokens, probe_copilot_turn_tokens, record_token_baseline
    inj_est = max(60, estimate_text_tokens(
        f"{safe['title']} {safe['when']} {safe['rule']} {safe['trap']}"
    ))
    explicit_acq = safe.get("acquisition_tokens")
    if isinstance(explicit_acq, int) and explicit_acq > 0:
        record_token_baseline(store, safe["workspace"], "memo", safe["id"],
                              explicit_acq, injected_tokens=inj_est, basis="measured")
    else:
        turn_tok = probe_copilot_turn_tokens(session)
        if turn_tok is not None:
            record_token_baseline(store, safe["workspace"], "memo", safe["id"],
                                  turn_tok, injected_tokens=inj_est, basis="turn_telemetry")
    return {"status": "PUBLISHED", "workspace": safe["workspace"], "id": safe["id"],
            "version": version, "fingerprint": fingerprint, "verification": verification}


def revise_memo(store: Store, workspace: str, memo_id: str, expected_version: int,
                edits: Dict[str, str], approve: bool) -> Dict[str, Any]:
    """Edit the explanation in place, preserving source identity and history."""
    current = get_memo(store, workspace, memo_id)
    require(current["lifecycle"] == "active", "Only active memos can be revised")
    require(current["version"] == expected_version, "Memo version conflict")
    require(bool(edits), "Supply a correction or a lesson")
    object_fields(edits, set(), {"title", "when", "rule", "trap", "summary", "why", "basis", "transfer"})
    spec = current["spec"]
    spec["schema"] = "llr.memo.v2"
    for field, value in edits.items():
        if field in ("why", "basis", "transfer"):
            spec.setdefault("lesson", {})[field] = value
        elif field == "summary":
            spec["verification"][field] = value
        else:
            spec[field] = value
    return propose_memo(store, spec, expected_version, approve)


def invalidate_memo(store: Store, workspace: str, memo_id: str, expected_version: int,
                    state: str, reason: str, approve: bool) -> Dict[str, Any]:
    require(approve, "Explicit approval required to invalidate a memo")
    require(state in ("stale", "conflicted", "superseded"), "Invalid memo invalidation state")
    require(isinstance(reason, str) and 0 < len(reason.strip()) <= 1000, "Provide a bounded reason")
    with store.transaction():
        row = store.db.execute("SELECT * FROM memos WHERE workspace=? AND id=?",
                               (workspace, memo_id)).fetchone()
        require(row is not None, "Memo not found")
        require(row["version"] == expected_version, "Memo version conflict")
        version = expected_version + 1
        store.db.execute("UPDATE memos SET version=?,lifecycle=?,updated_at=? WHERE workspace=? AND id=?",
                         (version, state, now(), workspace, memo_id))
        store.db.execute("INSERT INTO memo_versions VALUES (?,?,?,?,?)",
                         (workspace, memo_id, version, row["body"], row["fingerprint"]))
    return {"status": "INVALIDATED", "workspace": workspace, "id": memo_id,
            "version": version, "lifecycle": state}
