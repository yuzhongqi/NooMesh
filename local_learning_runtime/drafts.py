"""Private, read-only starting points for a developer or agent to edit and review."""

import hmac
import json
import re
import secrets
from pathlib import Path

from .core import (MAX_PACKET_BYTES, Store, canonical, digest, file_digest, identifier,
                   object_fields, require, workspace_file)
from .lifecycle import require_fresh
from .memos import verify_memo_spec
from .privacy import sanitize


_PRIVATE = re.compile(r"https?://|\[private:|(?:^|\s)(?:/|~/|[A-Z]:[\\/]|\\\\)|[\x00-\x1f]", re.I)


def _check_privacy(value):
    # Only the rejection decision is used. Never create a persistent privacy key for a preview.
    _, redactions = sanitize(value, secrets.token_bytes(32))
    require(not redactions, "Remove sensitive literals before drafting a lesson")


def _source_path(path):
    require(isinstance(path, str) and 0 < len(path) <= 500 and not _PRIVATE.search(path)
            and not any(ch in path for ch in ("\\", ":"))
            and not any(part in ("", ".", "..", ".git", ".ssh", ".env") for part in path.split("/")),
            "Use a workspace-relative source path without traversal")


def _draft(source, memo, missing):
    result = {"status": "DRAFT", "source": source, "memo": memo, "missing": missing,
              "model_calls": 0, "notice": "草稿仅供复核。请核对证据、原因和适用范围后再决定是否发布。"}
    _check_privacy(result)
    require(len(canonical(result).encode()) <= MAX_PACKET_BYTES, "Shorten the lesson to fit the draft budget")
    return result


def draft_from_review(store: Store, workspace: str, review: dict) -> dict:
    """Take a local summary and confirm its source. No remote review or history is fetched."""
    prose = {"title", "when", "decision", "why", "trap", "transfer"}
    object_fields(review, prose | {"workspace", "id", "path", "symbols"}, {"basis", "tags", "review_id"})
    identifier(workspace, "Workspace")
    require(review["workspace"] == workspace, "Review belongs to another workspace")
    root = Path(store.workspace(workspace)["root"])
    identifier(review["id"], "Memo ID")
    ref = review.get("review_id", "")
    if "review_id" in review:
        require(isinstance(ref, str) and re.fullmatch(r"[\w.-]{1,80}", ref) and any(c.isalnum() for c in ref),
                "Provide a short local review reference")
    for field in prose:
        value = review[field]
        require(isinstance(value, str) and value == value.strip() and not _PRIVATE.search(value)
                and sum(c.isalnum() for c in value) >= 3 and value.casefold() not in ("todo", "tbd", "unknown"),
                f"Write a short, meaningful {field} without raw transcripts, URLs or local paths")
    require(len({review[k].casefold() for k in ("decision", "why", "trap")}) == 3,
            "Distinguish the decision, its reason and the pitfall")
    path, symbols = review["path"], review["symbols"]
    _source_path(path)
    require(isinstance(symbols, list) and 1 <= len(symbols) <= 16
            and all(isinstance(s, str) and not _PRIVATE.search(s) and any(c.isalnum() for c in s)
                    and len(s) <= 200 for s in symbols), "Provide exact source symbols")
    _check_privacy(review)
    file = workspace_file(root, path)
    require(file.stat().st_size <= 2 * 1024 * 1024, "Choose a source file of at most 2 MiB")
    memo = {"schema": "llr.memo.v2", "workspace": workspace, "id": review["id"], "kind": "rule",
            "title": review["title"], "when": review["when"], "rule": review["decision"], "trap": review["trap"],
            "lesson": {"basis": review.get("basis", "inferred"), "why": review["why"], "transfer": review["transfer"]},
            "verification": {"method": "source_symbol_contract",
                             "summary": "本地评审摘要" + (" " + ref if ref else "") + "。已核对源码和声明，评审理由由作者提供。",
                             "anchors": [{"path": path, "sha256": file_digest(file), "symbols": list(symbols)}]}}
    if "tags" in review:
        require(isinstance(review["tags"], list) and all(isinstance(t, str) and not _PRIVATE.search(t)
                                                        for t in review["tags"]), "Use short local tags")
        memo["tags"] = list(review["tags"])
    verify_memo_spec(store, memo, require_exact=True)
    return _draft({"kind": "review", "review_id": ref or None}, memo, [])


def draft_from_claim(store: Store, workspace: str, claim_id: str) -> dict:
    """Derive the checked fact only, bound to its locally published and attested observation."""
    identifier(workspace, "Workspace")
    store.workspace(workspace)
    identifier(claim_id, "Claim ID")
    row = store.db.execute("""
        SELECT m.id,m.body,a.signature,c.version,c.body AS claim FROM milestones m
        JOIN milestone_attestations a ON a.id=m.id JOIN task_runs t ON t.id=m.task_run
        JOIN claims c ON c.id=m.claim_id JOIN memory_events e ON e.subject=c.id AND e.version=c.version
        WHERE c.id=? AND t.workspace=? AND e.workspace=t.workspace AND m.state='PUBLISHED'
          AND e.kind='claim' AND e.event='verified_success' AND e.source='milestone:' || m.id
    """, (claim_id, workspace)).fetchone()
    require(row is not None and claim_id == "learned-" + row["id"], "Expected a local published observation")
    key = store.home / "privacy.key"
    require(key.is_file() and not key.is_symlink() and key.stat().st_size == 32, "Local producer key unavailable")
    expected = hmac.new(key.read_bytes(), row["body"].encode(), "sha256").hexdigest()
    require(hmac.compare_digest(expected, row["signature"]), "Stored observation was altered")
    event = json.loads(row["body"])
    claim = store.snapshot().get(claim_id)
    require(claim and claim["version"] == row["version"] and canonical(claim) == row["claim"]
            and claim["lifecycle"] == "active", "Claim is no longer current")
    spec = claim["spec"]
    require(event["workspace"] == spec["workspace"] == workspace and event["outcome"] == "PASS"
            and event["kind"] == spec.get("provenance", {}).get("kind") == "runtime_observation"
            and event["anchors"] == spec["anchors"] and not spec["dependencies"]
            and canonical(spec["conditions"]) == canonical(event["conditions"]), "Observation scope changed")
    # Bind the claim to this producer's tested values, not just any passing local check.
    # Distinct runs may reuse a content-addressed blob first stored by another event.
    proof = store.db.execute("SELECT id FROM evidence WHERE workspace=? AND conditions=? AND sha256=? "
                             "AND media_type='application/json'",
                             (workspace, canonical(event["conditions"]),
                              digest(canonical(event["observation"]).encode()))).fetchone()
    require(proof is not None, "Observation evidence missing")
    checks = [dict(check, kind="json_equals", evidence_id=proof["id"]) for check in event["checks"]]
    require(checks and canonical(spec["checks"]) == canonical(checks), "Observation checks changed")
    require_fresh(store, workspace, "claim", claim_id, actual=spec["conditions"])
    for anchor in spec["anchors"]:
        _source_path(anchor["path"])
    require(store.verify(spec, require_exact_anchors=True)["verdict"] == "PASS", "Observation check failed")
    title = event["title"].strip()
    if not title or _PRIVATE.search(title) or re.search(r"[{}\[\]]|\b[a-f0-9]{32,}\b|recorded runtime predicates", title, re.I):
        title = "本地运行记录"
    anchors = spec["anchors"]
    require(len(anchors) <= 16, "Select a smaller observation for a Memo")
    memo = {"schema": "llr.memo.v2", "workspace": workspace, "id": "lesson-" + row["id"][:24], "kind": "rule",
            "title": f"{title[:80]} · 在记录的条件下通过了 {len(checks)} 项检查",
            "when": "", "rule": "", "trap": "", "lesson": {"why": "", "basis": "", "transfer": ""},
            "verification": {"method": "test_case", "anchors": anchors,
                             "summary": f"本地观察 {claim_id} 第 {row['version']} 版，仅核验当时记录的 {len(checks)} 项检查。"}}
    missing = ["when", "rule", "trap", "lesson.why", "lesson.basis", "lesson.transfer"]
    if not anchors:
        missing.append("verification.anchors")
    return _draft({"kind": "claim", "id": claim_id, "version": row["version"]}, memo, missing)
