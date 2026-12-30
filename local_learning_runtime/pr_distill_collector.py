"""Unattended incremental PR review collector & DPO preference-pair distillation pipeline.

Strictly vendor-neutral and zero-model (`model_calls: 0`):
- Never stores tokens or credentials; delegates read-only remote queries to the user's
  already-authenticated local CLI (`gh` for GitHub, `az` for Azure DevOps) only when
  explicitly enabled via `--approve` or invoked by `llr pr-collector run`.
- Extracts before/after code contrast strictly from local git commits (single-file
  `git show`, safe on `blob:none` partial clones) or inline review diff hunks.
- Persists incremental watermarks & processed PR IDs in `repo_pr_cursors` for idempotent,
  bounded background execution inside `dream-pass`.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .core import RuntimeErrorBase, Store, canonical, digest, identifier, now, require
from .discovery import _git_toplevel
from .dream import list_dream_collectors, register_dream_collector, remove_dream_collector
from .learning import load_policy
from .repo_post_training import (
    PREFERENCE_PAIR_BATCH_SCHEMA,
    extract_dpo_pair_from_hunks,
    ingest_preference_pairs,
    synthesize_module_priors,
)
from .repo_reviews import normalize_ado_pr, normalize_github_pr

SUPPORTED_PROVIDERS = ("github", "ado")
DEFAULT_MAX_PRS = 15
DEFAULT_MAX_SECONDS = 65
MAX_PROCESSED_RING = 500
_ADO_RESOURCE_ID = "499b84ac-1321-427f-aa17-267ca6975798"

_GH_REMOTE_RE = re.compile(r"(?:github\.com[:/])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$", re.I)
_ADO_DEV_REMOTE_RE = re.compile(
    r"https?://(?:[^@]+@)?dev\.azure\.com/([^/]+)/([^/]+)/_git/([^/?#]+)", re.I
)
_ADO_VS_REMOTE_RE = re.compile(
    r"https?://(?:[^@]+@)?([^./]+)\.visualstudio\.com/(?:DefaultCollection/)?([^/]+)/_git/([^/?#]+)", re.I
)
_ADO_SSH_REMOTE_RE = re.compile(
    r"ssh\.dev\.azure\.com:v3/([^/]+)/([^/]+)/([^/?#]+)", re.I
)
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def detect_pr_provider(workspace_root: Path) -> Dict[str, Any]:
    """Infer PR host provider (github|ado), repo identifiers, and relative path_prefix from local git metadata."""
    resolved = workspace_root.expanduser().resolve()
    git_root = _git_toplevel(resolved)
    if git_root is None:
        return {"provider": None, "git_root": None, "path_prefix": "", "reason": "not_a_git_repository"}
    rel_prefix = ""
    if resolved != git_root and resolved.is_relative_to(git_root):
        rel_prefix = resolved.relative_to(git_root).as_posix().strip("/")
    try:
        proc = subprocess.run(
            ["git", "-C", str(git_root), "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL,
        )
        remote_url = (proc.stdout or "").strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        remote_url = ""
    if not remote_url:
        return {"provider": None, "git_root": str(git_root), "path_prefix": rel_prefix, "reason": "missing_origin_remote"}

    m_gh = _GH_REMOTE_RE.search(remote_url)
    if m_gh:
        slug = m_gh.group(1)
        return {
            "provider": "github",
            "git_root": str(git_root),
            "path_prefix": rel_prefix,
            "repo_slug": slug,
            "repository_key": f"github.com/{slug.lower()}",
        }

    for rx, is_vs in ((_ADO_DEV_REMOTE_RE, False), (_ADO_VS_REMOTE_RE, True), (_ADO_SSH_REMOTE_RE, False)):
        m_ado = rx.search(remote_url)
        if m_ado:
            org, project, repo = m_ado.group(1), m_ado.group(2), m_ado.group(3)
            org_url = f"https://dev.azure.com/{org}"
            return {
                "provider": "ado",
                "git_root": str(git_root),
                "path_prefix": rel_prefix,
                "org": org,
                "org_url": org_url,
                "project": project,
                "repo_name": repo,
                "repo_slug": f"{org}/{project}/{repo}",
                "repository_key": f"dev.azure.com/{org.lower()}/{project.lower()}/{repo.lower()}",
            }
    return {"provider": None, "git_root": str(git_root), "path_prefix": rel_prefix, "reason": "unsupported_remote_host"}


def _cursor_key(repo_slug: str, path_prefix: str) -> str:
    return digest(canonical([repo_slug.lower(), path_prefix.strip("/")]).encode())[:24]


def load_pr_cursor(store: Store, workspace: str, provider: str, repo_slug: str, path_prefix: str) -> Dict[str, Any]:
    ckey = _cursor_key(repo_slug, path_prefix)
    row = store.db.execute(
        "SELECT last_pr_id, last_completed_at, body, updated_at "
        "FROM repo_pr_cursors WHERE workspace=? AND provider=? AND cursor_key=?",
        (workspace, provider, ckey),
    ).fetchone()
    if row is None:
        return {
            "cursor_key": ckey,
            "last_pr_id": "",
            "last_completed_at": "",
            "processed_ids": [],
            "updated_at": "",
        }
    body = json.loads(row["body"]) if row["body"] else {}
    return {
        "cursor_key": ckey,
        "last_pr_id": row["last_pr_id"] or "",
        "last_completed_at": row["last_completed_at"] or "",
        "processed_ids": list(body.get("processed_ids") or ())[:MAX_PROCESSED_RING],
        "updated_at": row["updated_at"] or "",
    }


def save_pr_cursor(
    store: Store,
    workspace: str,
    provider: str,
    repo_slug: str,
    path_prefix: str,
    *,
    last_pr_id: str,
    last_completed_at: str,
    processed_ids: Sequence[str],
) -> None:
    ckey = _cursor_key(repo_slug, path_prefix)
    ring = list(dict.fromkeys(str(x) for x in processed_ids if x))[-MAX_PROCESSED_RING:]
    body = canonical({"repo_slug": repo_slug, "path_prefix": path_prefix.strip("/"), "processed_ids": ring})
    with store.transaction():
        store.db.execute(
            "INSERT INTO repo_pr_cursors "
            "(workspace, provider, cursor_key, last_pr_id, last_completed_at, body, updated_at) "
            "VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(workspace, provider, cursor_key) DO UPDATE SET "
            "last_pr_id=excluded.last_pr_id, last_completed_at=excluded.last_completed_at, "
            "body=excluded.body, updated_at=excluded.updated_at",
            (workspace, provider, ckey, str(last_pr_id)[:64], str(last_completed_at)[:64], body, now()),
        )


def _git_show_file(git_root: Path, sha: str, repo_rel_path: str, *, timeout: int = 8) -> Tuple[str, bool]:
    """Read one local file revision with `GIT_NO_LAZY_FETCH=1` so partial clones never hang."""
    if not sha or not repo_rel_path:
        return "", False
    clean_sha = sha.strip()
    if not re.match(r"^[0-9a-fA-F]{7,40}(?:\^[12])?$", clean_sha):
        return "", False
    clean_rel = repo_rel_path.strip().lstrip("/").replace("\\", "/")
    if not clean_rel or ".." in Path(clean_rel).parts:
        return "", False
    env = dict(os.environ)
    env["GIT_NO_LAZY_FETCH"] = "1"
    try:
        proc = subprocess.run(
            ["git", "-C", str(git_root), "show", f"{clean_sha}:{clean_rel}"],
            capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env,
        )
        if proc.returncode != 0 or len(proc.stdout) > 512_000:
            return "", False
        return proc.stdout.decode("utf-8", errors="replace"), True
    except (OSError, subprocess.SubprocessError):
        return "", False


def _extract_criticized_code_from_diff_hunk(diff_hunk: str) -> str:
    """Extract criticized code (`+` and context lines) from a GitHub `diff_hunk` (NEVER label it as chosen)."""
    if not diff_hunk or not diff_hunk.strip():
        return ""
    criticized: List[str] = []
    for raw in diff_hunk.splitlines():
        if raw.startswith(("@@", "---", "+++")):
            continue
        if raw.startswith("+") or raw.startswith(" "):
            criticized.append(raw[1:])
    return "\n".join(criticized[-12:]).strip()


def _flatten_slurped_pages(data: Any) -> List[Dict[str, Any]]:
    """Flatten `gh api --paginate --slurp` output (`[[...], [...]]` or `[...]`) into one list."""
    if not isinstance(data, list):
        return []
    out: List[Dict[str, Any]] = []
    for elem in data:
        if isinstance(elem, list):
            for sub in elem:
                if isinstance(sub, dict):
                    out.append(sub)
        elif isinstance(elem, dict):
            out.append(elem)
    return out


def _classify_cli_error(stderr: str) -> str:
    low = (stderr or "").lower()
    if any(tok in low for tok in ("auth", "login", "unauthorized", "401", "403", "token", "credential", "sign in")):
        return "SKIPPED_AUTH_REQUIRED"
    if any(tok in low for tok in ("could not resolve", "network", "timed out", "connection", "dial tcp", "offline", "dns")):
        return "SKIPPED_OFFLINE"
    return "FETCH_ERROR"


def _run_json_cmd(argv: Sequence[str], *, cwd: Path, timeout: int = 25) -> Tuple[Optional[Any], Optional[str], str]:
    try:
        proc = subprocess.run(
            list(argv), cwd=str(cwd), capture_output=True, text=True,
            timeout=timeout, stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return None, "SKIPPED_TOOL_MISSING", f"Executable not found: {argv[0]}"
    except subprocess.TimeoutExpired:
        return None, "SKIPPED_OFFLINE", f"Command timed out after {timeout}s"
    except OSError as exc:
        return None, "FETCH_ERROR", str(exc)[:180]
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return None, _classify_cli_error(err), err[:200]
    out = (proc.stdout or "").strip()
    if not out:
        return [], None, ""
    try:
        return json.loads(out), None, ""
    except ValueError as exc:
        return None, "FETCH_ERROR", f"Invalid JSON output: {exc}"


def _fetch_github_merged_prs(
    meta: Dict[str, Any],
    *,
    path_prefix: str,
    processed_ids: Set[str],
    max_prs: int,
    since_iso: str = "",
    pr_numbers: Optional[Sequence[int]] = None,
    deadline: Optional[float] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str], str]:
    """Read-only fetch of merged GitHub PRs + paginated review comments via local `gh` CLI."""
    if shutil.which("gh") is None:
        return [], "SKIPPED_TOOL_MISSING", "gh CLI is not installed"
    git_root = Path(meta["git_root"])
    slug = meta["repo_slug"]

    if pr_numbers:
        raw_prs = []
        for num in pr_numbers[:max_prs]:
            if deadline and time.monotonic() >= deadline:
                break
            data, err_code, err_msg = _run_json_cmd(
                [
                    "gh", "pr", "view", str(int(num)), "--repo", slug,
                    "--json", "number,title,state,mergedAt,closedAt,mergeCommit,headRefOid,baseRefOid,files",
                ],
                cwd=git_root, timeout=20,
            )
            if err_code:
                return [], err_code, err_msg
            if isinstance(data, dict):
                raw_prs.append(data)
    else:
        fetch_n = min(max(max_prs * 3, 25), 100)
        cmd = [
            "gh", "pr", "list", "--repo", slug, "--state", "merged", "--limit", str(fetch_n),
            "--json", "number,title,mergedAt,mergeCommit,headRefOid,baseRefOid,files",
        ]
        if since_iso and len(since_iso) >= 10:
            cmd.extend(["--search", f"merged:>={since_iso[:10]}"])
        raw_prs, err_code, err_msg = _run_json_cmd(cmd, cwd=git_root, timeout=25)
        if err_code:
            return [], err_code, err_msg
        if not isinstance(raw_prs, list):
            return [], None, ""

    clean_prefix = path_prefix.strip("/")
    collected: List[Dict[str, Any]] = []
    for pr in raw_prs:
        if len(collected) >= max_prs or (deadline and time.monotonic() >= deadline):
            break
        num = pr.get("number")
        if num is None or str(num) in processed_ids:
            continue
        files_list = [
            f.get("path") or f.get("filename") or ""
            for f in (pr.get("files") or ())
            if isinstance(f, dict)
        ]
        if clean_prefix and files_list:
            if not any(fp.lstrip("/") == clean_prefix or fp.lstrip("/").startswith(clean_prefix + "/") for fp in files_list):
                continue

        rc_raw, rc_err, rc_msg = _run_json_cmd(
            ["gh", "api", "--paginate", "--slurp", f"repos/{slug}/pulls/{int(num)}/comments"],
            cwd=git_root, timeout=20,
        )
        if rc_err:
            return collected, rc_err, rc_msg
        rev_raw, rev_err, rev_msg = _run_json_cmd(
            ["gh", "api", "--paginate", "--slurp", f"repos/{slug}/pulls/{int(num)}/reviews"],
            cwd=git_root, timeout=20,
        )
        if rev_err:
            return collected, rev_err, rev_msg

        rc_list = _flatten_slurped_pages(rc_raw)
        rev_list = _flatten_slurped_pages(rev_raw)
        pr_norm_input = {
            "number": int(num),
            "title": pr.get("title") or "",
            "merged_at": pr.get("mergedAt") or pr.get("closedAt") or "",
            "head": {"sha": pr.get("headRefOid") or ""},
        }
        normalized = normalize_github_pr(
            pr_norm_input,
            reviews=rev_list,
            review_comments=rc_list,
            files=[{"filename": fp} for fp in files_list],
            path_prefix=clean_prefix,
        )
        merge_oid = ((pr.get("mergeCommit") or {}).get("oid") or "") if isinstance(pr.get("mergeCommit"), dict) else ""
        head_oid = str(pr.get("headRefOid") or "")
        comment_before_shas: Dict[str, str] = {}
        hunk_map: Dict[str, str] = {}
        for rc in rc_list:
            cid = rc.get("id")
            if cid is None:
                continue
            orig_sha = str(rc.get("original_commit_id") or "")
            if orig_sha and orig_sha not in (merge_oid, head_oid):
                comment_before_shas[str(cid)] = orig_sha
            if rc.get("diff_hunk"):
                hunk_map[str(cid)] = str(rc["diff_hunk"])
        collected.append({
            "pr_id": str(num),
            "completed_at": normalized["completed_at"],
            "comment_before_shas": comment_before_shas,
            "after_sha": merge_oid or head_oid,
            "normalized": normalized,
            "diff_hunks": hunk_map,
            "state": str(pr.get("state") or "MERGED").upper(),
        })
    return collected, None, ""


def _fetch_ado_merged_prs(
    meta: Dict[str, Any],
    *,
    path_prefix: str,
    processed_ids: Set[str],
    max_prs: int,
    since_iso: str = "",
    pr_numbers: Optional[Sequence[int]] = None,
    deadline: Optional[float] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str], str]:
    """Read-only fetch of completed Azure DevOps PRs + iterations + review threads via local `az` CLI."""
    if shutil.which("az") is None:
        return [], "SKIPPED_TOOL_MISSING", "az CLI is not installed"
    git_root = Path(meta["git_root"])
    org_url = meta["org_url"]
    project = meta["project"]
    repo_name = meta["repo_name"]

    base_api = f"{org_url.rstrip('/')}/{project}/_apis/git/repositories/{repo_name}/pullRequests"
    raw_prs: List[Dict[str, Any]] = []
    if pr_numbers:
        for num in pr_numbers[:max_prs]:
            if deadline and time.monotonic() >= deadline:
                break
            data, err_code, err_msg = _run_json_cmd(
                [
                    "az", "rest", "--method", "get",
                    "--resource", _ADO_RESOURCE_ID,
                    "--uri", f"{base_api}/{int(num)}?api-version=7.1",
                ],
                cwd=git_root, timeout=20,
            )
            if err_code:
                return [], err_code, err_msg
            if isinstance(data, dict):
                raw_prs.append(data)
    else:
        page_size = min(max(max_prs * 2, 25), 50)
        for page in range(4):
            if deadline and time.monotonic() >= deadline:
                break
            skip = page * page_size
            data, err_code, err_msg = _run_json_cmd(
                [
                    "az", "rest", "--method", "get",
                    "--resource", _ADO_RESOURCE_ID,
                    "--uri", f"{base_api}?searchCriteria.status=completed&$top={page_size}&$skip={skip}&api-version=7.1",
                ],
                cwd=git_root, timeout=25,
            )
            if err_code:
                if raw_prs:
                    break
                return [], err_code, err_msg
            batch = list(data.get("value") or ()) if isinstance(data, dict) else []
            if not batch:
                break
            raw_prs.extend(batch)
            oldest = str(batch[-1].get("closedDate") or "")
            if since_iso and oldest and oldest < since_iso:
                break
            if len(batch) < page_size:
                break

    clean_prefix = path_prefix.strip("/")
    collected: List[Dict[str, Any]] = []
    for pr in raw_prs:
        if len(collected) >= max_prs or (deadline and time.monotonic() >= deadline):
            break
        pid = pr.get("pullRequestId")
        if pid is None or str(pid) in processed_ids:
            continue
        threads_resp, t_err, t_msg = _run_json_cmd(
            [
                "az", "rest", "--method", "get",
                "--resource", _ADO_RESOURCE_ID,
                "--uri", f"{base_api}/{int(pid)}/threads?api-version=7.1",
            ],
            cwd=git_root, timeout=20,
        )
        if t_err:
            return collected, t_err, t_msg
        threads = list(threads_resp.get("value") or ()) if isinstance(threads_resp, dict) else []

        if clean_prefix:
            anchored_paths = [
                ((th.get("threadContext") or {}).get("filePath") or "").lstrip("/")
                for th in threads if isinstance(th, dict)
            ]
            if not any(fp == clean_prefix or fp.startswith(clean_prefix + "/") for fp in anchored_paths if fp):
                continue

        iters_resp, i_err, i_msg = _run_json_cmd(
            [
                "az", "rest", "--method", "get",
                "--resource", _ADO_RESOURCE_ID,
                "--uri", f"{base_api}/{int(pid)}/iterations?api-version=7.1",
            ],
            cwd=git_root, timeout=20,
        )
        if i_err:
            return collected, i_err, i_msg
        raw_iters = list(iters_resp.get("value") or ()) if isinstance(iters_resp, dict) else []
        iter_commit_by_id: Dict[int, str] = {}
        max_iter_id = 0
        for it in raw_iters:
            if not isinstance(it, dict) or it.get("id") is None:
                continue
            iid = int(it["id"])
            max_iter_id = max(max_iter_id, iid)
            csha = str(((it.get("sourceRefCommit") or {}).get("commitId")) or "")
            if csha:
                iter_commit_by_id[iid] = csha

        pr_enriched = dict(pr)
        thread_files = sorted({
            ((th.get("threadContext") or {}).get("filePath") or "")
            for th in threads if isinstance(th, dict) and (th.get("threadContext") or {}).get("filePath")
        })
        if "changedFilesSummary" not in pr_enriched:
            pr_enriched["changedFilesSummary"] = {
                "secondComparingIteration": max_iter_id or 1,
                "changeEntries": [{"item": {"path": fp}} for fp in thread_files],
            }
        elif max_iter_id and not (pr_enriched["changedFilesSummary"] or {}).get("secondComparingIteration"):
            pr_enriched["changedFilesSummary"] = dict(pr_enriched["changedFilesSummary"], secondComparingIteration=max_iter_id)

        # Pass iterations=None unless per-iteration changed-file maps are populated (empty maps force caused_edit=False).
        normalized = normalize_ado_pr(pr_enriched, threads, path_prefix=clean_prefix)
        merge_sha = ((pr.get("lastMergeCommit") or {}).get("commitId") or "") if isinstance(pr.get("lastMergeCommit"), dict) else ""
        source_sha = ((pr.get("lastMergeSourceCommit") or {}).get("commitId") or "") if isinstance(pr.get("lastMergeSourceCommit"), dict) else ""
        final_sha = merge_sha or source_sha or (iter_commit_by_id.get(max(iter_commit_by_id)) if iter_commit_by_id else "")

        comment_before_shas: Dict[str, str] = {}
        for th in threads:
            if not isinstance(th, dict) or th.get("id") is None:
                continue
            it_ctx = ((th.get("pullRequestThreadContext") or {}).get("iterationContext") or {})
            t_iter = int(it_ctx.get("secondComparingIteration") or 0)
            csha = iter_commit_by_id.get(t_iter, "")
            if csha and csha != final_sha:
                comment_before_shas[str(th["id"])] = csha

        collected.append({
            "pr_id": str(pid),
            "completed_at": normalized["completed_at"],
            "comment_before_shas": comment_before_shas,
            "after_sha": final_sha,
            "normalized": normalized,
            "diff_hunks": {},
            "state": str(pr.get("status") or "completed").upper(),
        })
    return collected, None, ""


def distill_fetched_prs(
    store: Store,
    workspace: str,
    fetched_prs: Sequence[Dict[str, Any]],
    *,
    git_root: Optional[Path],
    path_prefix: str = "",
    origin: str = "team_pr",
    apply: bool = True,
) -> Dict[str, Any]:
    """Convert normalized fetched PRs into verified code-contrast DPO pairs using exact reviewed-vs-fixed commits."""
    clean_prefix = path_prefix.strip("/")
    pairs_to_ingest: List[Dict[str, Any]] = []
    processed_pr_ids: List[str] = []
    incomplete_pr_ids: List[str] = []
    latest_pr_id = ""
    latest_completed_at = ""

    for item in fetched_prs:
        pr_id = str(item.get("pr_id") or "")
        norm = item.get("normalized") or {}
        review_id = str(norm.get("review_id") or f"pr-{pr_id}")
        completed_at = str(item.get("completed_at") or norm.get("completed_at") or now())
        comment_before_shas: Dict[str, str] = dict(item.get("comment_before_shas") or {})
        fallback_before_sha = str(item.get("reviewed_before_sha") or "")
        after_sha = str(item.get("after_sha") or "")
        diff_hunks = item.get("diff_hunks") or {}
        pr_had_missing_blob = False

        file_cache: Dict[Tuple[str, str], Tuple[str, bool]] = {}
        for cm in norm.get("comments") or ():
            if not cm.get("caused_edit"):
                continue
            if cm.get("author_kind") in ("system", "bot_noise"):
                continue
            if cm.get("status") in ("wont_fix", "by_design"):
                continue
            text = (cm.get("text") or "").strip()
            if len(text) < 12:
                continue
            rel_path = (cm.get("path") or "").strip().lstrip("/")
            line = cm.get("line") if isinstance(cm.get("line"), int) and cm.get("line") >= 1 else None
            repo_rel = f"{clean_prefix}/{rel_path}" if (clean_prefix and rel_path) else rel_path
            cid = str(cm.get("id") or "")
            reviewed_sha = comment_before_shas.get(cid) or fallback_before_sha

            before_text, after_text = "", ""
            rej_snip, cho_snip = "", ""
            before_ok, after_ok = False, False

            if git_root is not None and repo_rel and after_sha:
                if (after_sha, repo_rel) not in file_cache:
                    file_cache[(after_sha, repo_rel)] = _git_show_file(git_root, after_sha, repo_rel)
                after_text, after_ok = file_cache[(after_sha, repo_rel)]

                if reviewed_sha and reviewed_sha != after_sha:
                    if (reviewed_sha, repo_rel) not in file_cache:
                        file_cache[(reviewed_sha, repo_rel)] = _git_show_file(git_root, reviewed_sha, repo_rel)
                    before_text, before_ok = file_cache[(reviewed_sha, repo_rel)]
                    if not before_ok or not after_ok:
                        pr_had_missing_blob = True

            if not before_ok:
                hunk = diff_hunks.get(cid) or ""
                if hunk:
                    rej_snip = _extract_criticized_code_from_diff_hunk(hunk)

            if before_ok and after_ok and before_text == after_text:
                continue

            try:
                pair = extract_dpo_pair_from_hunks(
                    review_id,
                    rel_path,
                    text,
                    line=line,
                    before_text=before_text if before_ok else "",
                    after_text=after_text if after_ok else "",
                    rejected_snippet=rej_snip,
                    chosen_snippet=cho_snip,
                    author_reply=str(cm.get("author_reply") or ""),
                    origin=origin,
                    completed_at=completed_at,
                )
            except RuntimeErrorBase:
                continue
            if pair.get("rejected_snippet") and pair["rejected_snippet"] == pair.get("chosen_snippet"):
                pair["rejected_snippet"] = ""
                pair["chosen_snippet"] = ""
            pairs_to_ingest.append(pair)

        if pr_id:
            if pr_had_missing_blob:
                incomplete_pr_ids.append(pr_id)
            else:
                processed_pr_ids.append(pr_id)
                if completed_at >= latest_completed_at:
                    latest_completed_at = completed_at
                    latest_pr_id = pr_id

    ingested = 0
    with_contrast = 0
    modules_touched: List[str] = []
    if apply and pairs_to_ingest:
        for start in range(0, len(pairs_to_ingest), 200):
            chunk = pairs_to_ingest[start:start + 200]
            res = ingest_preference_pairs(
                store,
                workspace,
                {"schema": PREFERENCE_PAIR_BATCH_SCHEMA, "pairs": chunk},
                approve=False,
            )
            ingested += int(res.get("ingested", 0))
            with_contrast += int(res.get("with_code_contrast", 0))
            for m in res.get("modules_touched") or ():
                if m not in modules_touched:
                    modules_touched.append(m)
        for mkey in modules_touched:
            try:
                synthesize_module_priors(store, workspace, module=mkey)
            except (RuntimeErrorBase, OSError, ValueError):
                pass
    else:
        ingested = len(pairs_to_ingest)
        with_contrast = sum(1 for p in pairs_to_ingest if p.get("rejected_snippet") and p.get("chosen_snippet"))

    return {
        "scanned_prs": len(fetched_prs),
        "distilled_pairs": ingested,
        "with_code_contrast": with_contrast,
        "modules_touched": sorted(modules_touched),
        "processed_pr_ids": processed_pr_ids,
        "incomplete_pr_ids": incomplete_pr_ids,
        "latest_pr_id": latest_pr_id,
        "latest_completed_at": latest_completed_at,
    }


def run_pr_collector(
    store: Store,
    workspace: str,
    *,
    provider: Optional[str] = None,
    path_prefix: Optional[str] = None,
    max_prs: int = DEFAULT_MAX_PRS,
    max_seconds: int = DEFAULT_MAX_SECONDS,
    dry_run: bool = False,
    fetcher: Optional[Callable[..., Tuple[List[Dict[str, Any]], Optional[str], str]]] = None,
) -> Dict[str, Any]:
    """Run one bounded incremental PR review -> DPO distillation pass for `workspace`."""
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    require(type(max_prs) is int and 1 <= max_prs <= 50, "max_prs must be an integer 1-50")
    ws_rec = store.workspace(workspace)
    ws_root = Path(ws_rec["root"]).expanduser().resolve()
    if not ws_root.is_dir():
        return {"schema": "llr.pr_collector_run.v1", "workspace": workspace, "status": "SKIPPED_MISSING_WORKSPACE_ROOT", "model_calls": 0}

    meta = detect_pr_provider(ws_root)
    resolved_provider = (provider or meta.get("provider") or "").strip().lower()
    if resolved_provider not in SUPPORTED_PROVIDERS:
        return {
            "schema": "llr.pr_collector_run.v1",
            "workspace": workspace,
            "status": "SKIPPED_UNSUPPORTED_PROVIDER",
            "reason": meta.get("reason") or "specify --provider github|ado",
            "model_calls": 0,
        }
    resolved_prefix = (meta.get("path_prefix") or "") if path_prefix is None else path_prefix.strip("/")
    repo_slug = meta.get("repo_slug") or workspace
    deadline = time.monotonic() + max(10, min(180, int(max_seconds)))
    # High-priority sweep of the user's own watched PRs sharing one bounded wall-clock deadline.
    watchlist_summary: Dict[str, Any] = {"status": "SKIPPED", "checked": 0, "distilled_pairs": 0}
    if fetcher is None:
        from .self_pr_retrospect import sweep_self_pr_watchlist
        watchlist_summary = sweep_self_pr_watchlist(
            store, workspace, max_prs=min(max_prs, 8), dry_run=dry_run, deadline=deadline,
        )
    cursor = load_pr_cursor(store, workspace, resolved_provider, repo_slug, resolved_prefix)
    processed_set = set(cursor["processed_ids"])

    fetch_fn = fetcher or (_fetch_github_merged_prs if resolved_provider == "github" else _fetch_ado_merged_prs)
    if fetcher is not None:
        fetched, err_code, err_msg = fetch_fn(
            meta,
            path_prefix=resolved_prefix,
            processed_ids=processed_set,
            max_prs=max_prs,
        )
    else:
        fetched, err_code, err_msg = fetch_fn(
            meta,
            path_prefix=resolved_prefix,
            processed_ids=processed_set,
            max_prs=max_prs,
            since_iso=cursor["last_completed_at"],
            deadline=deadline,
        )
    if err_code and not fetched:
        return {
            "schema": "llr.pr_collector_run.v1",
            "workspace": workspace,
            "provider": resolved_provider,
            "status": err_code,
            "reason": err_msg[:200],
            "scanned_prs": 0,
            "distilled_pairs": 0,
            "model_calls": 0,
        }

    git_root = Path(meta["git_root"]) if meta.get("git_root") else None
    distilled = distill_fetched_prs(
        store,
        workspace,
        fetched,
        git_root=git_root,
        path_prefix=resolved_prefix,
        origin="team_pr",
        apply=not dry_run,
    )

    if not dry_run and distilled["processed_pr_ids"]:
        merged_ring = list(cursor["processed_ids"]) + list(distilled["processed_pr_ids"])
        save_pr_cursor(
            store,
            workspace,
            resolved_provider,
            repo_slug,
            resolved_prefix,
            last_pr_id=distilled["latest_pr_id"] or cursor["last_pr_id"],
            last_completed_at=max(distilled["latest_completed_at"], cursor["last_completed_at"]),
            processed_ids=merged_ring,
        )

    return {
        "schema": "llr.pr_collector_run.v1",
        "workspace": workspace,
        "provider": resolved_provider,
        "repo_slug": repo_slug,
        "path_prefix": resolved_prefix,
        "mode": "DRY_RUN" if dry_run else "APPLIED",
        "status": "PARTIAL" if (err_code or distilled["incomplete_pr_ids"]) else "OK",
        "warning": err_msg[:200] if err_code else "",
        "scanned_prs": distilled["scanned_prs"],
        "distilled_pairs": distilled["distilled_pairs"],
        "with_code_contrast": distilled["with_code_contrast"],
        "incomplete_pr_ids": distilled["incomplete_pr_ids"],
        "modules_touched": distilled["modules_touched"],
        "self_pr_watchlist_sweep": watchlist_summary,
        "model_calls": 0,
    }


def enable_pr_collector(
    store: Store,
    workspace: str,
    *,
    provider: Optional[str] = None,
    path_prefix: Optional[str] = None,
    max_prs: int = DEFAULT_MAX_PRS,
    approve: bool = False,
) -> Dict[str, Any]:
    """Register the bounded read-only PR DPO collector into the workspace's dream-collectors."""
    require(approve, "Explicit approval required to enable unattended PR review collection")
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    require(type(max_prs) is int and 1 <= max_prs <= 50, "max_prs must be an integer 1-50")
    ws_root = Path(store.workspace(workspace)["root"]).expanduser().resolve()
    meta = detect_pr_provider(ws_root)
    resolved_provider = (provider or meta.get("provider") or "").strip().lower()
    require(resolved_provider in SUPPORTED_PROVIDERS,
            f"Could not infer PR provider ({meta.get('reason', 'unknown')}); pass --provider github|ado")

    argv = [
        sys.executable,
        "-m", "local_learning_runtime.pr_distill_collector",
        "--home", str(store.home),
        "--workspace", workspace,
        "--provider", resolved_provider,
        "--max-prs", str(max_prs),
    ]
    resolved_prefix = (meta.get("path_prefix") or "") if path_prefix is None else path_prefix.strip("/")
    if resolved_prefix:
        argv.extend(["--path-prefix", resolved_prefix])

    reg = register_dream_collector(
        store,
        workspace,
        name=f"pr-dpo-{resolved_provider}",
        argv=argv,
        timeout_seconds=90,
        approve=True,
    )
    return {
        "schema": "llr.pr_collector_config.v1",
        "status": "ENABLED",
        "workspace": workspace,
        "provider": resolved_provider,
        "path_prefix": resolved_prefix,
        "max_prs": max_prs,
        "collector": reg["collector"],
        "model_calls": 0,
    }


def disable_pr_collector(
    store: Store,
    workspace: str,
    *,
    provider: Optional[str] = None,
    approve: bool = False,
) -> Dict[str, Any]:
    require(approve, "Explicit approval required to disable unattended PR review collection")
    identifier(workspace, "Workspace")
    removed = []
    targets = [provider] if provider in SUPPORTED_PROVIDERS else list(SUPPORTED_PROVIDERS)
    for prov in targets:
        res = remove_dream_collector(store, workspace, f"pr-dpo-{prov}", approve=True)
        if res["status"] == "COLLECTOR_REMOVED":
            removed.append(f"pr-dpo-{prov}")
    return {
        "schema": "llr.pr_collector_config.v1",
        "status": "DISABLED" if removed else "NOT_FOUND",
        "workspace": workspace,
        "removed": removed,
        "model_calls": 0,
    }


def pr_collector_status(store: Store, workspace: str) -> Dict[str, Any]:
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    ws_root = Path(store.workspace(workspace)["root"]).expanduser().resolve()
    detected = detect_pr_provider(ws_root)
    collectors = [
        c for c in list_dream_collectors(store, workspace)["collectors"]
        if str(c.get("name", "")).startswith("pr-dpo-")
    ]
    cursors = [
        {
            "provider": r["provider"],
            "cursor_key": r["cursor_key"],
            "last_pr_id": r["last_pr_id"],
            "last_completed_at": r["last_completed_at"],
            "processed_count": len(json.loads(r["body"]).get("processed_ids") or ()) if r["body"] else 0,
            "updated_at": r["updated_at"],
        }
        for r in store.db.execute(
            "SELECT provider, cursor_key, last_pr_id, last_completed_at, body, updated_at "
            "FROM repo_pr_cursors WHERE workspace=? ORDER BY updated_at DESC",
            (workspace,),
        )
    ]
    return {
        "schema": "llr.pr_collector_status.v1",
        "workspace": workspace,
        "detected_remote": {k: v for k, v in detected.items() if k != "git_root"},
        "enabled_collectors": collectors,
        "cursors": cursors,
        "model_calls": 0,
    }


def _cli_main() -> int:
    ap = argparse.ArgumentParser(description="Incremental PR review -> DPO dream collector")
    ap.add_argument("--home", type=Path, default=Path(os.environ.get("LLR_STATE_HOME") or (Path.home() / ".local-learning-runtime")))
    ap.add_argument("--workspace", default=os.environ.get("LLR_WORKSPACE", ""))
    ap.add_argument("--provider", choices=["github", "ado"])
    ap.add_argument("--path-prefix")
    ap.add_argument("--max-prs", type=int, default=DEFAULT_MAX_PRS)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not args.workspace:
        print(json.dumps({"status": "ERROR", "reason": "workspace is required"}))
        return 1
    store = Store(args.home)
    try:
        out = run_pr_collector(
            store,
            args.workspace,
            provider=args.provider,
            path_prefix=args.path_prefix,
            max_prs=args.max_prs,
            dry_run=args.dry_run,
        )
        print(json.dumps(out, ensure_ascii=False))
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(_cli_main())
