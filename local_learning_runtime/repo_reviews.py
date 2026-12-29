"""Offline code-repository PR adapters normalizing ADO and GitHub merged PRs into Core review batches.

Strictly read-only and offline: never opens sockets or invokes remote APIs. Converts
locally exported or agent-supplied ADO/GitHub PR metadata, changed files, iterations,
and review threads into `llr.review_batch.v1` for Core `review_distill`.
"""

import re
from typing import Any, Dict, List, Optional, Sequence

from .core import require
from .review_distill import REVIEW_BATCH_SCHEMA

_ADO_STATUS = {
    0: "unknown", 1: "active", 2: "fixed", 3: "wont_fix", 4: "closed", 5: "by_design", 6: "pending",
    "unknown": "unknown", "active": "active", "fixed": "fixed", "wontfix": "wont_fix",
    "wont_fix": "wont_fix", "closed": "closed", "bydesign": "by_design",
    "by_design": "by_design", "pending": "pending",
}

_BOT_NOISE_AUTHOR_RE = re.compile(
    r"(?i)(?:visual\s*studio\.?services|tfs|ownership[-_\s]?bot|gitops|pipeline|build|"
    r"compliance|policy|cloudtest|lumos|dependabot|renovate|github-actions|codecov|\[bot\]$|"
    r"validator|auto-merge|release[-_\s]?bot)"
)
_AI_REVIEW_RE = re.compile(r"(?i)(?:ai-generated|agency\s+review|pr\s+assistant|copilot\s+code\s+review)")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_HTML_BADGE_RE = re.compile(r"<(?:span|sub|small)\b[^>]*>.*?</(?:span|sub|small)>", re.I | re.S)
_HTML_TAG_RE = re.compile(r"</?(?:br|p|div|span|sub|small|code|strong|em|b|i|a)\b[^>]*>", re.I)
_AI_HEADER_LINE_RE = re.compile(r"(?im)^\s*(?:🤖\s*)?ai-generated\s*$")


def _clean_review_content(content: str) -> str:
    """Strip inline HTML badges, comments, and bot boilerplate so summaries lead with the real finding."""
    text = _HTML_COMMENT_RE.sub(" ", content)
    text = _HTML_BADGE_RE.sub(" ", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = _AI_HEADER_LINE_RE.sub("", text)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return "\n".join(lines).strip()


def _strip_prefix(raw_path: Optional[str], path_prefix: str) -> Optional[str]:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    clean = raw_path.strip().lstrip("/").replace("\\", "/")
    prefix = path_prefix.strip().strip("/").replace("\\", "/")
    if prefix:
        if clean == prefix:
            return None
        if not clean.startswith(prefix + "/"):
            return None
        clean = clean[len(prefix) + 1:]
    return clean or None


def _ado_author_kind(author: str, comment_type: Any, content: str) -> str:
    if comment_type in (2, "system", "System"):
        return "system"
    if _AI_REVIEW_RE.search(author) or _AI_REVIEW_RE.search(content[:260]):
        if "summary is too big" in content.lower() or "no new issues found" in content.lower():
            return "bot_noise"
        return "ai_review"
    if _BOT_NOISE_AUTHOR_RE.search(author):
        return "bot_noise"
    return "human"


def _extract_ado_files(pr_data: Dict[str, Any], path_prefix: str) -> List[str]:
    raw_paths: List[str] = []
    summary = pr_data.get("changedFilesSummary") or {}
    for entry in summary.get("changeEntries", ()):
        p = (entry.get("item") or {}).get("path")
        if p:
            raw_paths.append(p)
    for entry in pr_data.get("changedFiles", ()):
        p = entry.get("path") if isinstance(entry, dict) else entry
        if isinstance(p, str):
            raw_paths.append(p)
    for entry in pr_data.get("changes", ()):
        p = (entry.get("item") or {}).get("path") if isinstance(entry, dict) else None
        if p:
            raw_paths.append(p)
    seen, out = set(), []
    for raw in raw_paths:
        rel = _strip_prefix(raw, path_prefix)
        if rel and rel not in seen:
            seen.add(rel)
            out.append(rel)
    return out


def normalize_ado_pr(
    pr_data: Dict[str, Any],
    threads: Sequence[Dict[str, Any]],
    *,
    path_prefix: str = "",
    iterations: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Normalize one merged Azure DevOps PR + threads into a `llr.review_batch.v1` item."""
    pr_id = pr_data.get("pullRequestId") or pr_data.get("id")
    require(pr_id is not None, "ADO PR missing pullRequestId")
    completed_at = str(pr_data.get("closedDate") or pr_data.get("creationDate") or "1970-01-01T00:00:00Z")
    artifacts = _extract_ado_files(pr_data, path_prefix)
    artifact_set = set(artifacts)
    final_iteration = int((pr_data.get("changedFilesSummary") or {}).get("secondComparingIteration") or 0)
    if iterations:
        iter_ids = [int(it.get("id") or 0) for it in iterations if isinstance(it, dict)]
        if iter_ids:
            final_iteration = max(final_iteration, max(iter_ids))

    # Optional per-iteration changed-file map for exact post-comment edit verification.
    iter_files: Dict[int, set] = {}
    if iterations:
        for it in iterations:
            if not isinstance(it, dict):
                continue
            iid = int(it.get("id") or 0)
            files = {_strip_prefix(f, path_prefix) for f in (it.get("files") or ())}
            iter_files[iid] = {f for f in files if f}

    comments_out: List[Dict[str, Any]] = []
    for thread in threads:
        if not isinstance(thread, dict):
            continue
        t_comments = thread.get("comments") or []
        if not t_comments:
            continue
        first = t_comments[0]
        author = str((first.get("author") or {}).get("displayName") or "")
        content = str(first.get("content") or "").strip()
        if not content:
            continue
        author_kind = _ado_author_kind(author, first.get("commentType", 1), content)
        raw_status = thread.get("status")
        status = _ADO_STATUS.get(raw_status.lower() if isinstance(raw_status, str) else raw_status, "unknown")

        ctx = thread.get("threadContext") or {}
        raw_fp = ctx.get("filePath")
        rel_fp = _strip_prefix(raw_fp, path_prefix) if raw_fp else ""
        if path_prefix and raw_fp and rel_fp is None:
            # Inline comment on a file outside this workspace prefix.
            continue
        line = ((ctx.get("rightFileStart") or {}).get("line")
                or (ctx.get("leftFileStart") or {}).get("line"))

        pr_ctx = thread.get("pullRequestThreadContext") or {}
        it_ctx = pr_ctx.get("iterationContext") or {}
        thread_iter = int(it_ctx.get("secondComparingIteration") or 0)

        caused_edit = False
        if author_kind not in ("system", "bot_noise") and status not in ("wont_fix", "by_design"):
            if iter_files and thread_iter > 0 and rel_fp:
                # Exact proof: a later iteration modified the commented file.
                caused_edit = any(rel_fp in files for iid, files in iter_files.items() if iid > thread_iter)
            elif status == "fixed":
                later_iter = final_iteration > 0 and thread_iter > 0 and final_iteration > thread_iter
                in_pr_diff = bool(rel_fp and rel_fp in artifact_set)
                has_followup = len(t_comments) >= 2
                if later_iter or (in_pr_diff and (has_followup or final_iteration > 1)):
                    caused_edit = True
                elif not raw_fp and later_iter:
                    caused_edit = True

        cleaned_text = _clean_review_content(content) or content
        reply_texts = [
            _clean_review_content(str(c.get("content") or "").strip())
            for c in t_comments[1:]
            if isinstance(c, dict) and c.get("commentType", 1) not in (2, "system", "System")
            and str(c.get("content") or "").strip()
        ]
        author_reply = " ".join(r for r in reply_texts if r)[:400]
        entry = {
            "id": str(thread.get("id") or len(comments_out)),
            "author_kind": author_kind,
            "status": status,
            "path": rel_fp or "",
            "line": line if isinstance(line, int) else None,
            "text": cleaned_text,
            "caused_edit": caused_edit,
            "replies_count": max(0, len(t_comments) - 1),
        }
        if author_reply:
            entry["author_reply"] = author_reply
        comments_out.append(entry)

    return {
        "review_id": f"ado-pr-{pr_id}",
        "title": str(pr_data.get("title") or ""),
        "completed_at": completed_at,
        "source_kind": "ado_pr",
        "iteration_count": final_iteration or 1,
        "artifacts": artifacts,
        "comments": comments_out,
    }


def normalize_github_pr(
    pr_data: Dict[str, Any],
    reviews: Sequence[Dict[str, Any]] = (),
    review_comments: Sequence[Dict[str, Any]] = (),
    files: Sequence[Any] = (),
    *,
    path_prefix: str = "",
) -> Dict[str, Any]:
    """Normalize one merged GitHub PR + review comments into a `llr.review_batch.v1` item."""
    number = pr_data.get("number")
    require(number is not None, "GitHub PR missing number")
    completed_at = str(pr_data.get("merged_at") or pr_data.get("closed_at") or pr_data.get("created_at")
                       or "1970-01-01T00:00:00Z")
    artifacts, seen = [], set()
    for entry in files:
        raw = entry.get("filename") if isinstance(entry, dict) else entry
        rel = _strip_prefix(raw, path_prefix)
        if rel and rel not in seen:
            seen.add(rel)
            artifacts.append(rel)
    head_sha = (pr_data.get("head") or {}).get("sha")

    comments_out: List[Dict[str, Any]] = []
    for rc in review_comments:
        if not isinstance(rc, dict):
            continue
        user = str((rc.get("user") or {}).get("login") or "")
        body = str(rc.get("body") or "").strip()
        if not body:
            continue
        author_kind = ("bot_noise" if _BOT_NOISE_AUTHOR_RE.search(user)
                       else ("ai_review" if _AI_REVIEW_RE.search(user + " " + body[:200]) else "human"))
        raw_fp = rc.get("path")
        rel_fp = _strip_prefix(raw_fp, path_prefix) if raw_fp else ""
        if path_prefix and raw_fp and rel_fp is None:
            continue
        orig_commit = rc.get("original_commit_id")
        curr_commit = rc.get("commit_id")
        outdated = (rc.get("position") is None and rc.get("original_position") is not None)
        advanced = bool(orig_commit and head_sha and orig_commit != head_sha) or bool(
            orig_commit and curr_commit and orig_commit != curr_commit
        )
        resolved = bool(rc.get("is_resolved"))
        caused_edit = author_kind not in ("system", "bot_noise") and (outdated or advanced or resolved)
        comments_out.append({
            "id": str(rc.get("id") or len(comments_out)),
            "author_kind": author_kind,
            "status": "fixed" if caused_edit else "closed",
            "path": rel_fp or "",
            "line": rc.get("line") if isinstance(rc.get("line"), int) else rc.get("original_line"),
            "text": body,
            "caused_edit": caused_edit,
            "replies_count": 0,
        })

    for rev in reviews:
        if not isinstance(rev, dict):
            continue
        body = str(rev.get("body") or "").strip()
        state = str(rev.get("state") or "").upper()
        if not body or state not in ("CHANGES_REQUESTED", "COMMENTED"):
            continue
        user = str((rev.get("user") or {}).get("login") or "")
        author_kind = ("bot_noise" if _BOT_NOISE_AUTHOR_RE.search(user)
                       else ("ai_review" if _AI_REVIEW_RE.search(user + " " + body[:200]) else "human"))
        caused_edit = author_kind not in ("system", "bot_noise") and state == "CHANGES_REQUESTED"
        comments_out.append({
            "id": "rev-" + str(rev.get("id") or len(comments_out)),
            "author_kind": author_kind,
            "status": "fixed" if caused_edit else "closed",
            "path": "",
            "line": None,
            "text": body,
            "caused_edit": caused_edit,
            "replies_count": 0,
        })

    return {
        "review_id": f"gh-pr-{number}",
        "title": str(pr_data.get("title") or ""),
        "completed_at": completed_at,
        "source_kind": "github_pr",
        "artifacts": artifacts,
        "comments": comments_out,
    }


def normalize_pr_bundle(raw: Dict[str, Any], *, fmt: str = "canonical", path_prefix: str = "") -> Dict[str, Any]:
    """Convert canonical, ADO, or GitHub offline export JSON into `llr.review_batch.v1`."""
    require(fmt in ("canonical", "ado", "github"), "Unsupported review batch format")
    if fmt == "canonical":
        return raw
    items = raw.get("prs") if isinstance(raw, dict) else None
    require(isinstance(items, list), "Expected {'prs': [...]} for PR bundle import")
    reviews = []
    for entry in items:
        require(isinstance(entry, dict), "Each PR bundle entry must be an object")
        if fmt == "ado":
            reviews.append(normalize_ado_pr(
                entry["pr"], entry.get("threads") or (),
                path_prefix=path_prefix, iterations=entry.get("iterations"),
            ))
        else:
            reviews.append(normalize_github_pr(
                entry["pr"], entry.get("reviews") or (),
                entry.get("review_comments") or (), entry.get("files") or (),
                path_prefix=path_prefix,
            ))
    return {"schema": REVIEW_BATCH_SCHEMA, "source": fmt, "reviews": reviews}
