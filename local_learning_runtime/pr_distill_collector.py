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
import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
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
MAX_PROCESSED_RING = 1000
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


def _git_show_file(
    git_root: Path,
    sha: str,
    repo_rel_path: str,
    *,
    timeout: int = 8,
    deadline: Optional[float] = None,
) -> Tuple[str, bool]:
    """Read one local file revision without lazy-fetch or GVFS/Scalar network fallback."""
    if not sha or not repo_rel_path:
        return "", False
    clean_sha = sha.strip()
    if not re.match(r"^[0-9a-fA-F]{7,40}(?:\^[12])?$", clean_sha):
        return "", False
    clean_rel = repo_rel_path.strip().lstrip("/").replace("\\", "/")
    if not clean_rel or ".." in Path(clean_rel).parts:
        return "", False
    if deadline is not None:
        rem = deadline - time.monotonic()
        if rem <= 0.5:
            return "", False
        timeout = max(1, min(timeout, int(rem)))
    env = dict(os.environ)
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(
            [
                "git", "-C", str(git_root),
                "-c", "core.usegvfshelper=false",
                "-c", "core.gvfs=0",
                "show", f"{clean_sha}:{clean_rel}",
            ],
            capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env,
        )
        if proc.returncode != 0 or len(proc.stdout) > 512_000:
            return "", False
        return proc.stdout.decode("utf-8", errors="replace"), True
    except (OSError, subprocess.SubprocessError):
        return "", False


def _get_ado_access_token(cwd: Path, *, timeout: int = 12) -> Optional[str]:
    """Acquire an in-memory Azure DevOps Bearer token from the user's logged-in `az` CLI (never persisted/logged)."""
    if shutil.which("az") is None:
        return None
    try:
        proc = subprocess.run(
            [
                "az", "account", "get-access-token",
                "--resource", _ADO_RESOURCE_ID,
                "--query", "accessToken",
                "-o", "tsv",
            ],
            cwd=str(cwd), capture_output=True, text=True,
            timeout=timeout, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    tok = (proc.stdout or "").strip()
    return tok if len(tok) >= 20 else None


def _ado_repo_api_base(meta: Dict[str, Any]) -> str:
    org_url = str(meta["org_url"]).rstrip("/")
    project = urllib.parse.quote(str(meta["project"]), safe="")
    repo_name = urllib.parse.quote(str(meta["repo_name"]), safe="")
    return f"{org_url}/{project}/_apis/git/repositories/{repo_name}"


class _AdoSafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTPS downgrade or cross-host redirects so Bearer tokens never leave Azure DevOps hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(newurl)
        if new_p.scheme != "https" or (new_p.hostname or "").lower() != (old_p.hostname or "").lower():
            raise urllib.error.HTTPError(newurl, code, "Blocked cross-host redirect", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _is_allowed_ado_host(hostname: Optional[str]) -> bool:
    host = (hostname or "").strip().lower()
    return host == "dev.azure.com" or host.endswith(".dev.azure.com") or host.endswith(".visualstudio.com")


def _ado_http_json(
    url: str,
    token: str,
    *,
    method: str = "GET",
    body: Optional[Dict[str, Any]] = None,
    timeout: int = 20,
) -> Tuple[Optional[Any], Optional[str], str]:
    """Direct HTTPS JSON call to Azure DevOps REST using an in-memory Bearer token (zero subprocess startup overhead)."""
    parsed_url = urllib.parse.urlparse(url)
    if parsed_url.scheme != "https" or not _is_allowed_ado_host(parsed_url.hostname):
        return None, "FETCH_ERROR", "ADO API URL must use https:// on an Azure DevOps host"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "application/json",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    opener = urllib.request.build_opener(_AdoSafeRedirectHandler)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                return None, "FETCH_ERROR", "ADO response exceeded 8MB safety limit"
            text = raw.decode("utf-8", errors="replace").strip()
            return (json.loads(text) if text else {}), None, ""
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return None, "SKIPPED_AUTH_REQUIRED", f"ADO HTTP {exc.code}"
        return None, "FETCH_ERROR", f"ADO HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return None, "SKIPPED_OFFLINE", f"ADO network error: {type(exc).__name__}"
    except ValueError as exc:
        return None, "FETCH_ERROR", f"Invalid ADO JSON: {exc}"


def _ado_api_json(
    url: str,
    *,
    token: Optional[str],
    cwd: Path,
    method: str = "GET",
    body: Optional[Dict[str, Any]] = None,
    timeout: int = 20,
) -> Tuple[Optional[Any], Optional[str], str]:
    if token:
        return _ado_http_json(url, token, method=method, body=body, timeout=timeout)
    if method != "GET":
        return None, "FETCH_ERROR", "POST requires in-memory ADO access token"
    return _run_json_cmd(
        ["az", "rest", "--method", "get", "--resource", _ADO_RESOURCE_ID, "--uri", url],
        cwd=cwd, timeout=timeout,
    )


def _make_remote_file_fetcher(
    provider: str,
    meta: Dict[str, Any],
    *,
    ado_token: Optional[str] = None,
) -> Optional[Callable[[str, str, Optional[float]], Tuple[str, bool]]]:
    """Create a bounded read-only remote file fetcher fallback for partial clones / unpulled commits."""
    git_root = Path(meta["git_root"]) if meta.get("git_root") else None
    if git_root is None:
        return None

    if provider == "ado" and meta.get("org_url") and meta.get("project") and meta.get("repo_name"):
        repo_api = _ado_repo_api_base(meta)

        def _fetch_ado_item(sha: str, repo_rel: str, deadline: Optional[float] = None) -> Tuple[str, bool]:
            clean_sha = (sha or "").strip()
            clean_rel = (repo_rel or "").strip().lstrip("/").replace("\\", "/")
            if not _SHA_RE.match(clean_sha) or not clean_rel or ".." in Path(clean_rel).parts:
                return "", False
            timeout = 10
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 1.5:
                    return "", False
                timeout = max(2, min(10, int(rem)))
            q = urllib.parse.urlencode({
                "path": "/" + clean_rel,
                "versionDescriptor.version": clean_sha,
                "versionDescriptor.versionType": "commit",
                "includeContent": "true",
                "api-version": "7.1",
            })
            data, err_code, _ = _ado_api_json(
                f"{repo_api}/items?{q}", token=ado_token, cwd=git_root, timeout=timeout,
            )
            if err_code or not isinstance(data, dict):
                return "", False
            content = data.get("content")
            if not isinstance(content, str) or len(content.encode("utf-8")) > 512_000:
                return "", False
            return content, True

        return _fetch_ado_item

    if provider == "github" and meta.get("repo_slug") and shutil.which("gh"):
        slug = str(meta["repo_slug"])

        def _fetch_gh_item(sha: str, repo_rel: str, deadline: Optional[float] = None) -> Tuple[str, bool]:
            clean_sha = (sha or "").strip()
            clean_rel = (repo_rel or "").strip().lstrip("/").replace("\\", "/")
            if not _SHA_RE.match(clean_sha) or not clean_rel or ".." in Path(clean_rel).parts:
                return "", False
            timeout = 10
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 1.5:
                    return "", False
                timeout = max(2, min(10, int(rem)))
            quoted_rel = urllib.parse.quote(clean_rel, safe="/")
            data, err_code, _ = _run_json_cmd(
                ["gh", "api", f"repos/{slug}/contents/{quoted_rel}?ref={clean_sha}"],
                cwd=git_root, timeout=timeout,
            )
            if err_code or not isinstance(data, dict):
                return "", False
            if int(data.get("size") or 0) > 512_000 or data.get("encoding") != "base64":
                return "", False
            raw_b64 = data.get("content")
            if not isinstance(raw_b64, str):
                return "", False
            try:
                decoded = base64.b64decode(raw_b64.encode("ascii"), validate=False)
            except ValueError:
                return "", False
            if len(decoded) > 512_000:
                return "", False
            return decoded.decode("utf-8", errors="replace"), True

        return _fetch_gh_item

    return None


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
    ado_token: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str], str]:
    """Read-only fetch of completed Azure DevOps PRs + iterations + review threads via local `az` CLI."""
    if shutil.which("az") is None:
        return [], "SKIPPED_TOOL_MISSING", "az CLI is not installed"
    git_root = Path(meta["git_root"])
    token = ado_token if ado_token is not None else _get_ado_access_token(git_root)
    repo_api = _ado_repo_api_base(meta)
    base_api = f"{repo_api}/pullRequests"
    clean_prefix = path_prefix.strip("/")
    raw_prs: List[Dict[str, Any]] = []
    path_scoped_discovery = False

    def _req_timeout(cap: int = 20) -> int:
        if deadline is None:
            return cap
        return max(2, min(cap, int(deadline - time.monotonic())))

    if pr_numbers:
        for num in pr_numbers[:max_prs]:
            if deadline and time.monotonic() >= deadline:
                break
            data, err_code, err_msg = _ado_api_json(
                f"{base_api}/{int(num)}?api-version=7.1",
                token=token, cwd=git_root, timeout=_req_timeout(20),
            )
            if err_code:
                return [], err_code, err_msg
            if isinstance(data, dict):
                raw_prs.append(data)
    else:
        # Fast path for monorepos: query commits scoped strictly to `path_prefix` with $skip pagination and batch-resolve PRs.
        if clean_prefix and token and not (deadline and time.monotonic() >= deadline):
            commit_cap = min(max(max_prs * 3, 30), 600)
            page_size = min(commit_cap, 100)
            seen_pids: Set[str] = set()
            unprocessed_found = 0
            for skip_offset in range(0, commit_cap, page_size):
                if deadline and time.monotonic() >= deadline:
                    break
                if unprocessed_found >= max_prs:
                    break
                batch_top = min(page_size, commit_cap - skip_offset)
                q_params = {
                    "searchCriteria.itemPath": "/" + clean_prefix,
                    "$top": str(batch_top),
                    "api-version": "7.1",
                }
                if skip_offset > 0:
                    q_params["$skip"] = str(skip_offset)
                q = urllib.parse.urlencode(q_params)
                commits_resp, c_err, c_msg = _ado_api_json(
                    f"{repo_api}/commits?{q}",
                    token=token, cwd=git_root, timeout=_req_timeout(20),
                )
                if c_err in ("SKIPPED_AUTH_REQUIRED", "SKIPPED_OFFLINE"):
                    if raw_prs:
                        break
                    return [], c_err, c_msg
                commits = list(commits_resp.get("value") or ()) if (not c_err and isinstance(commits_resp, dict)) else []
                if not commits:
                    break
                shas = [str(c.get("commitId") or "") for c in commits if isinstance(c, dict) and c.get("commitId")]
                for start in range(0, len(shas), 50):
                    if deadline and time.monotonic() >= deadline:
                        break
                    chunk = shas[start:start + 50]
                    prq_resp, q_err, _ = _ado_api_json(
                        f"{repo_api}/pullrequestquery?api-version=7.1",
                        token=token, cwd=git_root, method="POST",
                        body={"queries": [{"type": "lastMergeCommit", "items": chunk}]},
                        timeout=_req_timeout(20),
                    )
                    if q_err or not isinstance(prq_resp, dict):
                        break
                    res_list = prq_resp.get("results") or []
                    mapping = res_list[0] if (res_list and isinstance(res_list[0], dict)) else {}
                    for sha in chunk:
                        for pr in mapping.get(sha) or ():
                            if not isinstance(pr, dict):
                                continue
                            pid = pr.get("pullRequestId")
                            if pid is None:
                                continue
                            pid_str = str(pid)
                            if pid_str in seen_pids:
                                continue
                            if str(pr.get("status") or "").lower() != "completed":
                                continue
                            seen_pids.add(pid_str)
                            raw_prs.append(pr)
                            if pid_str not in processed_ids:
                                unprocessed_found += 1
                if len(commits) < batch_top:
                    break
            if raw_prs:
                path_scoped_discovery = True

        if not raw_prs:
            page_size = min(max(max_prs * 2, 25), 50)
            for page in range(4):
                if deadline and time.monotonic() >= deadline:
                    break
                skip = page * page_size
                data, err_code, err_msg = _ado_api_json(
                    f"{base_api}?searchCriteria.status=completed&$top={page_size}&$skip={skip}&api-version=7.1",
                    token=token, cwd=git_root, timeout=_req_timeout(25),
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

    collected: List[Dict[str, Any]] = []
    comment_bearing = 0
    max_total = max(max_prs * 3, max_prs)
    candidates = [
        pr for pr in raw_prs
        if pr.get("pullRequestId") is not None and str(pr.get("pullRequestId")) not in processed_ids
    ]

    def _fetch_one_ado_pr(pr: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], bool, Optional[str], str]:
        """Return (collected_item_or_None, has_matching_comments, err_code, err_msg)."""
        if deadline and time.monotonic() >= deadline:
            return None, False, None, ""
        pid = pr.get("pullRequestId")
        threads_resp, t_err, t_msg = _ado_api_json(
            f"{base_api}/{int(pid)}/threads?api-version=7.1",
            token=token, cwd=git_root, timeout=_req_timeout(20),
        )
        if t_err:
            return None, False, t_err, t_msg
        threads = list(threads_resp.get("value") or ()) if isinstance(threads_resp, dict) else []

        if clean_prefix:
            anchored_paths = [
                ((th.get("threadContext") or {}).get("filePath") or "").lstrip("/")
                for th in threads if isinstance(th, dict)
            ]
            if not any(fp == clean_prefix or fp.startswith(clean_prefix + "/") for fp in anchored_paths if fp):
                if path_scoped_discovery:
                    completed_ts = str(pr.get("closedDate") or pr.get("creationDate") or now())
                    return ({
                        "pr_id": str(pid),
                        "completed_at": completed_ts,
                        "comment_before_shas": {},
                        "after_sha": "",
                        "normalized": {
                            "review_id": f"ado-pr-{pid}",
                            "completed_at": completed_ts,
                            "comments": [],
                        },
                        "diff_hunks": {},
                        "state": str(pr.get("status") or "completed").upper(),
                    }, False, None, "")
                return None, False, None, ""

        if deadline and time.monotonic() >= deadline:
            return None, False, None, ""
        iters_resp, i_err, i_msg = _ado_api_json(
            f"{base_api}/{int(pid)}/iterations?api-version=7.1",
            token=token, cwd=git_root, timeout=_req_timeout(20),
        )
        if i_err:
            return None, False, i_err, i_msg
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

        return ({
            "pr_id": str(pid),
            "completed_at": normalized["completed_at"],
            "comment_before_shas": comment_before_shas,
            "after_sha": final_sha,
            "normalized": normalized,
            "diff_hunks": {},
            "state": str(pr.get("status") or "completed").upper(),
        }, True, None, "")

    wave_size = 4 if (token and len(candidates) > 1) else 1
    for start in range(0, len(candidates), wave_size):
        if comment_bearing >= max_prs or len(collected) >= max_total or (deadline and time.monotonic() >= deadline):
            break
        wave = candidates[start:start + wave_size]
        if wave_size > 1 and len(wave) > 1:
            with ThreadPoolExecutor(max_workers=wave_size) as pool:
                wave_results = list(pool.map(_fetch_one_ado_pr, wave))
        else:
            wave_results = [_fetch_one_ado_pr(pr) for pr in wave]
        for item, has_comments, err_c, err_m in wave_results:
            if err_c:
                return collected, err_c, err_m
            if item is None:
                continue
            collected.append(item)
            if has_comments:
                comment_bearing += 1
            if comment_bearing >= max_prs or len(collected) >= max_total:
                break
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
    remote_file_fetcher: Optional[Callable[[str, str, Optional[float]], Tuple[str, bool]]] = None,
    deadline: Optional[float] = None,
) -> Dict[str, Any]:
    """Convert normalized fetched PRs into verified code-contrast DPO pairs using exact reviewed-vs-fixed commits."""
    clean_prefix = path_prefix.strip("/")
    pairs_to_ingest: List[Dict[str, Any]] = []
    processed_pr_ids: List[str] = []
    incomplete_pr_ids: List[str] = []
    latest_pr_id = ""
    latest_completed_at = ""

    def _read_revision(
        file_cache: Dict[Tuple[str, str], Tuple[str, bool]],
        sha: str,
        repo_rel: str,
    ) -> Tuple[str, bool, bool]:
        """Return (content, ok, deadline_exceeded) trying local git first and remote fallback second."""
        key = (sha, repo_rel)
        if key in file_cache:
            content, ok = file_cache[key]
            return content, ok, False
        if deadline is not None and (deadline - time.monotonic()) <= 0.5:
            return "", False, True
        content, ok = ("", False)
        if git_root is not None:
            content, ok = _git_show_file(git_root, sha, repo_rel, deadline=deadline)
        if not ok and remote_file_fetcher is not None:
            if deadline is not None and (deadline - time.monotonic()) <= 1.5:
                return "", False, True
            content, ok = remote_file_fetcher(sha, repo_rel, deadline)
        file_cache[key] = (content, ok)
        return content, ok, False

    # Process smaller PRs before oversized PRs (stable sort) so one giant PR never head-of-line-blocks a batch.
    ordered_prs = sorted(
        fetched_prs,
        key=lambda it: len(((it.get("normalized") or {}).get("comments")) or ()),
    )

    for idx, item in enumerate(ordered_prs):
        pr_id = str(item.get("pr_id") or "")
        if deadline is not None and time.monotonic() >= deadline:
            for rem_item in ordered_prs[idx:]:
                rem_id = str(rem_item.get("pr_id") or "")
                if rem_id:
                    incomplete_pr_ids.append(rem_id)
            break
        norm = item.get("normalized") or {}
        review_id = str(norm.get("review_id") or f"pr-{pr_id}")
        completed_at = str(item.get("completed_at") or norm.get("completed_at") or now())
        comment_before_shas: Dict[str, str] = dict(item.get("comment_before_shas") or {})
        fallback_before_sha = str(item.get("reviewed_before_sha") or "")
        after_sha = str(item.get("after_sha") or "")
        diff_hunks = item.get("diff_hunks") or {}
        pr_had_missing_blob = False
        pr_hit_deadline = False
        pr_pairs: List[Dict[str, Any]] = []

        file_cache: Dict[Tuple[str, str], Tuple[str, bool]] = {}
        from .repo_consolidate import is_foreign_platform_path
        eligible_comments = [
            cm for cm in (norm.get("comments") or ())
            if cm.get("caused_edit")
            and cm.get("author_kind") not in ("system", "bot_noise")
            and cm.get("status") not in ("wont_fix", "by_design")
            and len((cm.get("text") or "").strip()) >= 12
            and not is_foreign_platform_path(workspace, str(cm.get("path") or ""))
        ]
        # Bounded parallel prefetch of unique (sha, path) revisions when remote fallback is enabled.
        if remote_file_fetcher is not None and after_sha and len(eligible_comments) > 1:
            needed_keys: List[Tuple[str, str]] = []
            seen_keys: Set[Tuple[str, str]] = set()
            for cm in eligible_comments:
                rel_path = (cm.get("path") or "").strip().lstrip("/")
                if not rel_path:
                    continue
                repo_rel = f"{clean_prefix}/{rel_path}" if clean_prefix else rel_path
                cid = str(cm.get("id") or "")
                reviewed_sha = comment_before_shas.get(cid) or fallback_before_sha
                for sha in (after_sha, reviewed_sha):
                    if sha and (sha, repo_rel) not in seen_keys:
                        seen_keys.add((sha, repo_rel))
                        needed_keys.append((sha, repo_rel))
            if len(needed_keys) > 1:
                def _prefetch_one(pair_key: Tuple[str, str]) -> Tuple[Tuple[str, str], str, bool, bool]:
                    s, p = pair_key
                    if deadline is not None and (deadline - time.monotonic()) <= 0.5:
                        return pair_key, "", False, True
                    c, ok_ = ("", False)
                    if git_root is not None:
                        c, ok_ = _git_show_file(git_root, s, p, deadline=deadline)
                    if not ok_:
                        if deadline is not None and (deadline - time.monotonic()) <= 1.5:
                            return pair_key, "", False, True
                        c, ok_ = remote_file_fetcher(s, p, deadline)
                    return pair_key, c, ok_, False

                with ThreadPoolExecutor(max_workers=4) as pool:
                    for pkey, content, ok_, timed_out in pool.map(_prefetch_one, needed_keys):
                        if timed_out:
                            pr_hit_deadline = True
                        else:
                            file_cache[pkey] = (content, ok_)
                if pr_hit_deadline:
                    for rem_item in ordered_prs[idx:]:
                        rem_id = str(rem_item.get("pr_id") or "")
                        if rem_id:
                            incomplete_pr_ids.append(rem_id)
                    break

        for cm in eligible_comments:
            text = (cm.get("text") or "").strip()
            rel_path = (cm.get("path") or "").strip().lstrip("/")
            line = cm.get("line") if isinstance(cm.get("line"), int) and cm.get("line") >= 1 else None
            repo_rel = f"{clean_prefix}/{rel_path}" if (clean_prefix and rel_path) else rel_path
            cid = str(cm.get("id") or "")
            reviewed_sha = comment_before_shas.get(cid) or fallback_before_sha

            before_text, after_text = "", ""
            rej_snip, cho_snip = "", ""
            before_ok, after_ok = False, False

            if (git_root is not None or remote_file_fetcher is not None) and repo_rel and after_sha:
                after_text, after_ok, timed_out = _read_revision(file_cache, after_sha, repo_rel)
                if timed_out:
                    pr_hit_deadline = True
                    break

                if reviewed_sha and reviewed_sha != after_sha:
                    before_text, before_ok, timed_out = _read_revision(file_cache, reviewed_sha, repo_rel)
                    if timed_out:
                        pr_hit_deadline = True
                        break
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
            pr_pairs.append(pair)

        if pr_hit_deadline:
            for rem_item in ordered_prs[idx:]:
                rem_id = str(rem_item.get("pr_id") or "")
                if rem_id:
                    incomplete_pr_ids.append(rem_id)
            break

        pairs_to_ingest.extend(pr_pairs)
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
    require(type(max_prs) is int and 1 <= max_prs <= 200, "max_prs must be an integer 1-200")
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
    budget_sec = max(10, min(300, int(max_seconds)))
    start_mono = time.monotonic()
    deadline = start_mono + budget_sec
    # High-priority sweep of the user's own watched PRs sharing one bounded wall-clock deadline.
    watchlist_summary: Dict[str, Any] = {"status": "SKIPPED", "checked": 0, "distilled_pairs": 0}
    if fetcher is None:
        from .self_pr_retrospect import sweep_self_pr_watchlist
        watchlist_summary = sweep_self_pr_watchlist(
            store, workspace, max_prs=min(max_prs, 8), dry_run=dry_run, deadline=deadline,
        )
    cursor = load_pr_cursor(store, workspace, resolved_provider, repo_slug, resolved_prefix)
    processed_set = set(cursor["processed_ids"])

    git_root = Path(meta["git_root"]) if meta.get("git_root") else None
    ado_token: Optional[str] = None
    remote_fetcher: Optional[Callable[[str, str, Optional[float]], Tuple[str, bool]]] = None
    if fetcher is None:
        if resolved_provider == "ado" and git_root is not None:
            ado_token = _get_ado_access_token(git_root)
        remote_fetcher = _make_remote_file_fetcher(resolved_provider, meta, ado_token=ado_token)

    fetch_fn = fetcher or (_fetch_github_merged_prs if resolved_provider == "github" else _fetch_ado_merged_prs)
    if fetcher is not None:
        fetched, err_code, err_msg = fetch_fn(
            meta,
            path_prefix=resolved_prefix,
            processed_ids=processed_set,
            max_prs=max_prs,
        )
    else:
        # Reserve ~45% of remaining wall-clock budget for code slicing & SQLite persistence.
        rem_sec = max(4.0, deadline - time.monotonic())
        fetch_deadline = min(deadline, time.monotonic() + max(4.0, rem_sec * 0.55))
        fetch_kwargs: Dict[str, Any] = {
            "path_prefix": resolved_prefix,
            "processed_ids": processed_set,
            "max_prs": max_prs,
            "since_iso": cursor["last_completed_at"],
            "deadline": fetch_deadline,
        }
        if resolved_provider == "ado":
            fetch_kwargs["ado_token"] = ado_token
        fetched, err_code, err_msg = fetch_fn(meta, **fetch_kwargs)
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

    distilled = distill_fetched_prs(
        store,
        workspace,
        fetched,
        git_root=git_root,
        path_prefix=resolved_prefix,
        origin="team_pr",
        apply=not dry_run,
        remote_file_fetcher=remote_fetcher,
        deadline=deadline if fetcher is None else None,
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
