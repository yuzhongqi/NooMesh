"""Self-PR rework auto-retrospective loop: watch created PRs, distill own rework into high-priority DPO, and track convergence.

Strictly vendor-neutral, bounded, and zero-model (`model_calls: 0`):
- Automatically enrolls PRs created in chat (`chatPullRequest`) into `self_pr_watchlist`, recording
  the local `initial_head_sha` (the first-draft commit before human review).
- Supports both real-time retrospective (right after addressing review comments) and unattended
  post-merge sweeping via `run_pr_collector` / `dream-pass`.
- Tags distilled lessons with `origin='self_pr_rework'` (receiving x1.35 retrieval priority in
  `query_preference_pairs`) and reports weekly rework convergence metrics in `growth_report`.
"""

import json
import re
import subprocess
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .core import Store, canonical, identifier, now, require
from .discovery import _git_toplevel
from .learning import load_policy
from .lifecycle import parsed
from .pr_distill_collector import (
    SUPPORTED_PROVIDERS,
    _fetch_ado_merged_prs,
    _fetch_github_merged_prs,
    _get_ado_access_token,
    _make_remote_file_fetcher,
    detect_pr_provider,
    distill_fetched_prs,
)

WATCHLIST_STATUSES = ("OPEN_WATCHING", "MERGED_DISTILLED", "ABANDONED_CLOSED", "EXPIRED")
MAX_OPEN_WATCHED_PRS = 32
WATCHLIST_EXPIRY_DAYS = 30


def _is_git_ancestor(git_root: Path, ancestor_sha: str, descendant_sha: str) -> bool:
    if not ancestor_sha or not descendant_sha or ancestor_sha == descendant_sha:
        return False
    if not (re.match(r"^[0-9a-fA-F]{7,40}$", ancestor_sha) and re.match(r"^[0-9a-fA-F]{7,40}$", descendant_sha)):
        return False
    try:
        proc = subprocess.run(
            ["git", "-C", str(git_root), "merge-base", "--is-ancestor", ancestor_sha, descendant_sha],
            capture_output=True, timeout=3, stdin=subprocess.DEVNULL,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _current_head_sha(workspace_root: Path) -> str:
    git_root = _git_toplevel(workspace_root)
    if git_root is None:
        return ""
    try:
        proc = subprocess.run(
            ["git", "-C", str(git_root), "rev-parse", "--verify", "HEAD"],
            capture_output=True, text=True, timeout=3, stdin=subprocess.DEVNULL,
        )
        return (proc.stdout or "").strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _expire_stale_watchlist_entries(store: Store, workspace: str, *, now_iso: Optional[str] = None) -> int:
    stamp = now_iso or now()
    cur_dt = parsed(stamp)
    if cur_dt is None:
        return 0
    cutoff = (cur_dt - timedelta(days=WATCHLIST_EXPIRY_DAYS)).isoformat()
    with store.transaction():
        expired = store.db.execute(
            "UPDATE self_pr_watchlist SET status='EXPIRED', updated_at=? "
            "WHERE workspace=? AND status='OPEN_WATCHING' AND updated_at < ?",
            (stamp, workspace, cutoff),
        ).rowcount
        # Cap total OPEN_WATCHING entries to MAX_OPEN_WATCHED_PRS (oldest expired first)
        open_rows = store.db.execute(
            "SELECT repository, pr_number FROM self_pr_watchlist "
            "WHERE workspace=? AND status='OPEN_WATCHING' ORDER BY updated_at DESC",
            (workspace,),
        ).fetchall()
        if len(open_rows) > MAX_OPEN_WATCHED_PRS:
            overflow = open_rows[MAX_OPEN_WATCHED_PRS:]
            store.db.executemany(
                "UPDATE self_pr_watchlist SET status='EXPIRED', updated_at=? "
                "WHERE workspace=? AND repository=? AND pr_number=?",
                [(stamp, workspace, r["repository"], r["pr_number"]) for r in overflow],
            )
            expired += len(overflow)
    return int(expired)


def watch_self_pull_request(
    store: Store,
    workspace: str,
    repository: str,
    pr_number: int,
    *,
    initial_head_sha: str = "",
    session: str = "",
) -> Dict[str, Any]:
    """Enroll a user/agent-created PR into `self_pr_watchlist` for rework retrospective."""
    identifier(workspace, "Workspace")
    require(isinstance(repository, str) and 0 < len(repository.strip()) <= 256, "repository is required")
    require(type(pr_number) is int and pr_number >= 1, "pr_number must be a positive integer")
    ws_rec = store.workspace(workspace)
    ws_root = Path(ws_rec["root"]).expanduser().resolve()
    sha = (initial_head_sha or "").strip()[:64]
    if not sha and ws_root.is_dir():
        sha = _current_head_sha(ws_root)[:64]
    stamp = now()
    repo_clean = repository.strip().lower()

    existing = store.db.execute(
        "SELECT status, initial_head_sha, body FROM self_pr_watchlist "
        "WHERE workspace=? AND repository=? AND pr_number=?",
        (workspace, repo_clean, pr_number),
    ).fetchone()
    if existing is not None:
        if existing["status"] in ("EXPIRED", "ABANDONED_CLOSED"):
            with store.transaction():
                store.db.execute(
                    "UPDATE self_pr_watchlist SET status='OPEN_WATCHING', updated_at=? "
                    "WHERE workspace=? AND repository=? AND pr_number=?",
                    (stamp, workspace, repo_clean, pr_number),
                )
            return {
                "schema": "llr.self_pr_watch.v1",
                "status": "OPEN_WATCHING",
                "workspace": workspace,
                "repository": repo_clean,
                "pr_number": pr_number,
                "initial_head_sha": existing["initial_head_sha"],
                "added": 0,
                "reactivated": 1,
                "model_calls": 0,
            }
        return {
            "schema": "llr.self_pr_watch.v1",
            "status": existing["status"],
            "workspace": workspace,
            "repository": repo_clean,
            "pr_number": pr_number,
            "initial_head_sha": existing["initial_head_sha"],
            "added": 0,
            "model_calls": 0,
        }

    body = canonical({
        "session": (session or "")[:120],
        "enrolled_at": stamp,
        "rework_comments_count": 0,
        "repeat_category_hits": 0,
        "categories": [],
    })
    with store.transaction():
        store.db.execute(
            "INSERT INTO self_pr_watchlist "
            "(workspace, repository, pr_number, initial_head_sha, status, last_checked_at, distilled_count, body, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (workspace, repo_clean, pr_number, sha, "OPEN_WATCHING", "", 0, body, stamp),
        )
    _expire_stale_watchlist_entries(store, workspace, now_iso=stamp)
    return {
        "schema": "llr.self_pr_watch.v1",
        "status": "OPEN_WATCHING",
        "workspace": workspace,
        "repository": repo_clean,
        "pr_number": pr_number,
        "initial_head_sha": sha,
        "added": 1,
        "model_calls": 0,
    }


def list_self_pr_watchlist(
    store: Store,
    workspace: str,
    *,
    status: Optional[str] = None,
) -> Dict[str, Any]:
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    if status is not None:
        require(status in WATCHLIST_STATUSES, f"status must be one of: {', '.join(WATCHLIST_STATUSES)}")
        rows = store.db.execute(
            "SELECT * FROM self_pr_watchlist WHERE workspace=? AND status=? ORDER BY updated_at DESC",
            (workspace, status),
        ).fetchall()
    else:
        rows = store.db.execute(
            "SELECT * FROM self_pr_watchlist WHERE workspace=? ORDER BY updated_at DESC",
            (workspace,),
        ).fetchall()
    items = []
    for r in rows:
        body = json.loads(r["body"]) if r["body"] else {}
        items.append({
            "repository": r["repository"],
            "pr_number": r["pr_number"],
            "initial_head_sha": r["initial_head_sha"],
            "status": r["status"],
            "last_checked_at": r["last_checked_at"],
            "distilled_count": r["distilled_count"],
            "repeat_category_hits": int(body.get("repeat_category_hits", 0)),
            "categories": list(body.get("categories") or ()),
            "updated_at": r["updated_at"],
        })
    return {
        "schema": "llr.self_pr_watchlist.v1",
        "workspace": workspace,
        "count": len(items),
        "items": items,
        "model_calls": 0,
    }


def _count_repeat_category_hits(
    store: Store,
    workspace: str,
    review_id: str,
    pr_completed_at: str,
    distilled_pairs: Sequence[Tuple[str, str]],
) -> int:
    """Count how many (module_key, category) rework pairs already existed strictly BEFORE this PR completed."""
    hits = 0
    for mod_key, cat in distilled_pairs:
        if pr_completed_at:
            row = store.db.execute(
                "SELECT 1 FROM repo_preference_pairs "
                "WHERE workspace=? AND module_key=? AND category=? "
                "AND source_review_id != ? AND lifecycle='active' AND completed_at < ? LIMIT 1",
                (workspace, mod_key, cat, review_id, pr_completed_at),
            ).fetchone()
        else:
            row = store.db.execute(
                "SELECT 1 FROM repo_preference_pairs "
                "WHERE workspace=? AND module_key=? AND category=? "
                "AND source_review_id != ? AND lifecycle='active' LIMIT 1",
                (workspace, mod_key, cat, review_id),
            ).fetchone()
        if row is not None:
            hits += 1
    return hits


def retrospect_self_pr(
    store: Store,
    workspace: str,
    pr_number: int,
    *,
    repository: Optional[str] = None,
    provider: Optional[str] = None,
    path_prefix: Optional[str] = None,
    after_sha: Optional[str] = None,
    dry_run: bool = False,
    deadline: Optional[float] = None,
    fetcher: Optional[Callable[..., Tuple[List[Dict[str, Any]], Optional[str], str]]] = None,
) -> Dict[str, Any]:
    """Run real-time or post-merge rework retrospective on one of the user's own PRs."""
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    require(type(pr_number) is int and pr_number >= 1, "pr_number must be a positive integer")
    ws_rec = store.workspace(workspace)
    ws_root = Path(ws_rec["root"]).expanduser().resolve()
    if not ws_root.is_dir():
        return {"schema": "llr.self_pr_retrospect.v1", "workspace": workspace, "status": "SKIPPED_MISSING_WORKSPACE_ROOT", "model_calls": 0}

    meta = detect_pr_provider(ws_root)
    resolved_provider = (provider or meta.get("provider") or "").strip().lower()
    if resolved_provider not in SUPPORTED_PROVIDERS:
        return {
            "schema": "llr.self_pr_retrospect.v1",
            "workspace": workspace,
            "pr_number": pr_number,
            "status": "SKIPPED_UNSUPPORTED_PROVIDER",
            "reason": meta.get("reason") or "specify --provider github|ado",
            "model_calls": 0,
        }
    resolved_prefix = (meta.get("path_prefix") or "") if path_prefix is None else path_prefix.strip("/")
    origin_repo_key = (meta.get("repository_key") or meta.get("repo_slug") or workspace).strip().lower()
    repo_key = (repository or origin_repo_key).strip().lower()
    if repository and origin_repo_key and repo_key != origin_repo_key and not origin_repo_key.endswith("/" + repo_key):
        return {
            "schema": "llr.self_pr_retrospect.v1",
            "workspace": workspace,
            "pr_number": pr_number,
            "status": "REPOSITORY_MISMATCH",
            "reason": f"Requested repository '{repo_key}' does not match workspace origin '{origin_repo_key}'",
            "model_calls": 0,
        }

    wrow = store.db.execute(
        "SELECT * FROM self_pr_watchlist WHERE workspace=? AND repository=? AND pr_number=?",
        (workspace, repo_key, pr_number),
    ).fetchone()
    initial_sha = (wrow["initial_head_sha"] or "") if wrow is not None else ""
    existing_body = json.loads(wrow["body"]) if (wrow is not None and wrow["body"]) else {}
    existing_repo_key = wrow["repository"] if wrow is not None else repo_key

    git_root = Path(meta["git_root"]) if meta.get("git_root") else None
    ado_token: Optional[str] = None
    remote_fetcher = None
    if fetcher is None:
        if resolved_provider == "ado" and git_root is not None:
            ado_token = _get_ado_access_token(git_root)
        remote_fetcher = _make_remote_file_fetcher(resolved_provider, meta, ado_token=ado_token)

    fetch_fn = fetcher or (_fetch_github_merged_prs if resolved_provider == "github" else _fetch_ado_merged_prs)
    if fetcher is not None:
        fetched, err_code, err_msg = fetch_fn(
            meta,
            path_prefix=resolved_prefix,
            processed_ids=set(),
            max_prs=1,
            pr_numbers=[pr_number],
        )
    else:
        fetch_kwargs: Dict[str, Any] = {
            "path_prefix": resolved_prefix,
            "processed_ids": set(),
            "max_prs": 1,
            "pr_numbers": [pr_number],
            "deadline": deadline,
        }
        if resolved_provider == "ado":
            fetch_kwargs["ado_token"] = ado_token
        fetched, err_code, err_msg = fetch_fn(meta, **fetch_kwargs)
    stamp = now()
    if err_code and not fetched:
        if not dry_run and wrow is not None:
            with store.transaction():
                store.db.execute(
                    "UPDATE self_pr_watchlist SET last_checked_at=? WHERE workspace=? AND repository=? AND pr_number=?",
                    (stamp, workspace, existing_repo_key, pr_number),
                )
        return {
            "schema": "llr.self_pr_retrospect.v1",
            "workspace": workspace,
            "pr_number": pr_number,
            "status": err_code,
            "reason": err_msg[:200],
            "model_calls": 0,
        }
    if not fetched:
        if not dry_run and wrow is not None:
            with store.transaction():
                store.db.execute(
                    "UPDATE self_pr_watchlist SET last_checked_at=? WHERE workspace=? AND repository=? AND pr_number=?",
                    (stamp, workspace, existing_repo_key, pr_number),
                )
        return {
            "schema": "llr.self_pr_retrospect.v1",
            "workspace": workspace,
            "pr_number": pr_number,
            "status": "NOT_FOUND",
            "model_calls": 0,
        }

    pr_item = dict(fetched[0])
    pr_state = str(pr_item.get("state") or "").upper()
    if after_sha:
        pr_item["after_sha"] = after_sha.strip()
    elif not pr_item.get("after_sha"):
        pr_item["after_sha"] = _current_head_sha(ws_root)

    # Only use recorded initial_head_sha as reviewed_before_sha when verified to be an ancestor of after_sha!
    if (initial_sha and not pr_item.get("reviewed_before_sha")
            and git_root is not None and pr_item.get("after_sha")
            and _is_git_ancestor(git_root, initial_sha, str(pr_item["after_sha"]))):
        pr_item["reviewed_before_sha"] = initial_sha

    # On OPEN PRs, exclude unaddressed top-level CHANGES_REQUESTED comments without a file path / verified post-review edit.
    if pr_state == "OPEN":
        norm_copy = dict(pr_item.get("normalized") or {})
        norm_copy["comments"] = [
            cm for cm in (norm_copy.get("comments") or ())
            if cm.get("path") and not str(cm.get("id") or "").startswith("rev-")
        ]
        pr_item["normalized"] = norm_copy

    distilled = distill_fetched_prs(
        store,
        workspace,
        [pr_item],
        git_root=git_root,
        path_prefix=resolved_prefix,
        origin="self_pr_rework",
        apply=not dry_run,
        remote_file_fetcher=remote_fetcher,
        deadline=deadline if fetcher is None else None,
    )

    is_incomplete = bool(distilled.get("incomplete_pr_ids"))
    review_id = str((pr_item.get("normalized") or {}).get("review_id") or f"pr-{pr_number}")
    pr_completed_at = str(pr_item.get("completed_at") or (pr_item.get("normalized") or {}).get("completed_at") or stamp)
    stored_pairs = store.db.execute(
        "SELECT module_key, category FROM repo_preference_pairs "
        "WHERE workspace=? AND source_review_id=? AND origin='self_pr_rework'",
        (workspace, review_id),
    ).fetchall()
    pair_keys = [(r["module_key"], r["category"]) for r in stored_pairs]
    repeat_hits = _count_repeat_category_hits(store, workspace, review_id, pr_completed_at, pair_keys) if not dry_run else 0
    categories = sorted({cat for _, cat in pair_keys})

    next_status = "OPEN_WATCHING"
    if not is_incomplete:
        if pr_state in ("MERGED", "COMPLETED"):
            next_status = "MERGED_DISTILLED"
        elif pr_state in ("CLOSED", "ABANDONED"):
            next_status = "ABANDONED_CLOSED"

    if not dry_run:
        updated_body = dict(existing_body)
        # Preserve immutable completion timestamp for stable weekly bucketing across reruns.
        immutable_completed = updated_body.get("completed_at") or (pr_completed_at if next_status == "MERGED_DISTILLED" else "")
        updated_body.update({
            "review_id": review_id,
            "pr_state": pr_state,
            "rework_comments_count": len(pair_keys) or distilled["distilled_pairs"],
            "repeat_category_hits": repeat_hits,
            "categories": categories,
            "last_retrospected_at": stamp,
        })
        if immutable_completed:
            updated_body["completed_at"] = immutable_completed
        total_distilled = max(len(pair_keys), int(distilled["distilled_pairs"]))
        with store.transaction():
            store.db.execute(
                "INSERT INTO self_pr_watchlist "
                "(workspace, repository, pr_number, initial_head_sha, status, last_checked_at, distilled_count, body, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(workspace, repository, pr_number) DO UPDATE SET "
                "status=excluded.status, last_checked_at=excluded.last_checked_at, "
                "distilled_count=excluded.distilled_count, body=excluded.body, updated_at=excluded.updated_at",
                (
                    workspace, existing_repo_key, pr_number, initial_sha,
                    next_status, stamp, total_distilled, canonical(updated_body), stamp,
                ),
            )

    return {
        "schema": "llr.self_pr_retrospect.v1",
        "workspace": workspace,
        "pr_number": pr_number,
        "repository": existing_repo_key,
        "pr_state": pr_state,
        "watchlist_status": next_status,
        "mode": "DRY_RUN" if dry_run else "APPLIED",
        "status": "PARTIAL" if is_incomplete else "OK",
        "distilled_pairs": distilled["distilled_pairs"],
        "with_code_contrast": distilled["with_code_contrast"],
        "repeat_category_hits": repeat_hits,
        "categories": categories,
        "modules_touched": distilled["modules_touched"],
        "model_calls": 0,
    }


def sweep_self_pr_watchlist(
    store: Store,
    workspace: str,
    *,
    max_prs: int = 8,
    dry_run: bool = False,
    deadline: Optional[float] = None,
    fetcher: Optional[Callable[..., Tuple[List[Dict[str, Any]], Optional[str], str]]] = None,
) -> Dict[str, Any]:
    """Check active `OPEN_WATCHING` self PRs and automatically retrospect merged/updated ones."""
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    expired = 0 if dry_run else _expire_stale_watchlist_entries(store, workspace)
    # Order by oldest last_checked_at first so failed/missing PRs rotate to the back instead of starving newer PRs.
    rows = store.db.execute(
        "SELECT repository, pr_number FROM self_pr_watchlist "
        "WHERE workspace=? AND status='OPEN_WATCHING' "
        "ORDER BY COALESCE(last_checked_at, '') ASC, updated_at ASC LIMIT ?",
        (workspace, max(1, min(max_prs, 16))),
    ).fetchall()
    checked = 0
    failed = 0
    distilled_total = 0
    merged_done = 0
    for r in rows:
        if deadline and time.monotonic() >= deadline:
            return {
                "status": "PARTIAL_DEADLINE",
                "checked": checked,
                "failed": failed,
                "merged_distilled": merged_done,
                "distilled_pairs": distilled_total,
                "expired": expired,
            }
        res = retrospect_self_pr(
            store,
            workspace,
            int(r["pr_number"]),
            repository=r["repository"],
            dry_run=dry_run,
            deadline=deadline,
            fetcher=fetcher,
        )
        st = res.get("status")
        if st in ("SKIPPED_OFFLINE", "SKIPPED_AUTH_REQUIRED", "SKIPPED_TOOL_MISSING", "SKIPPED_UNSUPPORTED_PROVIDER"):
            return {
                "status": st,
                "checked": checked,
                "failed": failed,
                "merged_distilled": merged_done,
                "distilled_pairs": distilled_total,
                "expired": expired,
            }
        if st in ("NOT_FOUND", "FETCH_ERROR", "REPOSITORY_MISMATCH", "PARTIAL"):
            failed += 1
        checked += 1
        distilled_total += int(res.get("distilled_pairs", 0))
        if res.get("watchlist_status") == "MERGED_DISTILLED":
            merged_done += 1
    return {
        "status": "PARTIAL" if failed else "OK",
        "checked": checked,
        "failed": failed,
        "merged_distilled": merged_done,
        "distilled_pairs": distilled_total,
        "expired": expired,
    }


def self_pr_rework_summary(
    store: Store,
    workspace: str,
    *,
    since_iso: str = "",
    until_iso: str = "",
) -> Dict[str, Any]:
    """Compute weekly self-PR rework convergence metrics bucketed by immutable PR completion time."""
    open_watching = store.db.execute(
        "SELECT count(*) FROM self_pr_watchlist WHERE workspace=? AND status='OPEN_WATCHING'",
        (workspace,),
    ).fetchone()[0]
    rows = store.db.execute(
        "SELECT distilled_count, body, updated_at FROM self_pr_watchlist "
        "WHERE workspace=? AND status='MERGED_DISTILLED'",
        (workspace,),
    ).fetchall()
    matched = []
    for r in rows:
        body = json.loads(r["body"]) if r["body"] else {}
        ts = str(body.get("completed_at") or r["updated_at"] or "")
        if since_iso and until_iso:
            if not (since_iso <= ts <= until_iso):
                continue
        matched.append((int(r["distilled_count"] or 0), int(body.get("repeat_category_hits") or 0)))
    prs = len(matched)
    total_rework = sum(c for c, _ in matched)
    repeat_hits = sum(h for _, h in matched)
    avg_rework = round(total_rework / float(prs), 2) if prs > 0 else 0.0
    repeat_rate = round(repeat_hits / float(total_rework), 3) if total_rework > 0 else 0.0
    return {
        "retrospected_prs": prs,
        "open_watching": int(open_watching),
        "total_rework_comments": total_rework,
        "avg_rework_per_pr": avg_rework,
        "repeat_category_hits": repeat_hits,
        "repeat_category_rate": repeat_rate,
    }
