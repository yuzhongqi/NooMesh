"""Scoped repository architecture norms and convention graph (`module --governed_by--> norm`).

Parses declarative repository guidelines (DESIGN.md, AGENTS.md, ARCHITECTURE.md,
.github/instructions/*.md, etc.), resolves directory-inheritance and `applyTo` glob
scopes, and surfaces the most specific applicable rules during planning and review.
100% vendor-neutral and zero-model.
"""

import fnmatch
import json
import os
import re
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .core import RuntimeErrorBase, Store, canonical, digest, now
from .discovery import _git_toplevel
from .learning import load_policy, privacy_key
from .privacy import redact_text
from .ranking import cooccurrence_score, extract_intent_facets, term_doc_stats
from .repo_index import IGNORED, MAX_FILE, PRIVATE, checked_path, goal_terms, permitted, read_file, terms


MAX_NORM_CLAUSES = 24
MAX_NORM_BYTES = 256 * 1024
REPO_ROOT_PREFIX = "@repo_root/"

_EXACT_NORM_NAMES = {
    "agents.md": "agents",
    "claude.md": "agents",
    "design.md": "design",
    "architecture.md": "architecture",
    "pipeline_architecture.md": "architecture",
    "copilot-instructions.md": "instructions",
    "contributing.md": "contributing",
}
_NORM_PATH_HINTS = re.compile(
    r"(?i)(?:^|/)(?:code[-_]?review[-_]?instructions|guidelines?|conventions?|architecture|standards?|contracts?)/.*\.md$"
)
_NORMATIVE_RE = re.compile(
    r"(?i)(?:\b(?:must(?:\s+not)?|never|do\s+not|don't|always|forbidden|prohibited|avoid|"
    r"required|mandatory|enforce|invariant|prefer|only\s+when|should\s+not|cannot|verify|ensure|trace)\b"
    r"|禁止|严禁|必须|不得|不要|切勿|务必|不可|只能|统一)"
)


def is_norm_doc_path(rel_path: str) -> Optional[str]:
    """Return a norm document kind if `rel_path` is a declarative architecture/convention doc."""
    norm = rel_path.strip().strip("/").replace("\\", "/")
    if norm.startswith(REPO_ROOT_PREFIX):
        norm = norm[len(REPO_ROOT_PREFIX):]
    if not norm or not norm.lower().endswith(".md"):
        return None
    low = norm.lower()
    name = low.rsplit("/", 1)[-1]
    if name.endswith(".guidelines.md") or "/.github/guidelines/" in ("/" + low):
        return "guidelines"
    if name.endswith(".instructions.md"):
        return "instructions"
    if name in _EXACT_NORM_NAMES:
        return _EXACT_NORM_NAMES[name]
    if "/.github/instructions/" in ("/" + low):
        return "instructions"
    if _NORM_PATH_HINTS.search(low):
        return "review_guide"
    return None


def _parse_frontmatter(text: str) -> Tuple[Dict[str, Any], str, int]:
    """Parse simple YAML frontmatter (`description`, `applyTo` scalar or list) without external deps."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text, 0
    meta: Dict[str, Any] = {}
    end_idx = None
    active_list_key: Optional[str] = None
    active_scalar_key: Optional[str] = None
    for i in range(1, min(len(lines), 400)):
        raw_line = lines[i]
        stripped = raw_line.strip()
        if stripped == "---":
            end_idx = i
            break
        if not stripped or stripped.startswith("#"):
            continue
        if active_list_key and re.match(r"^\s*-\s+(.+)$", raw_line):
            item = re.match(r"^\s*-\s+(.+)$", raw_line).group(1).strip().strip('"').strip("'")
            if item:
                meta[active_list_key].append(item)
            continue
        m = re.match(r"^\s*([A-Za-z0-9_-]+)\s*:\s*(.*)$", raw_line)
        if m:
            active_list_key = None
            active_scalar_key = None
            k = m.group(1).strip().lower()
            v = m.group(2).strip()
            if not v:
                meta[k] = []
                active_list_key = k
            elif v.startswith("[") and v.endswith("]"):
                meta[k] = [x.strip().strip('"').strip("'") for x in v[1:-1].split(",") if x.strip()]
            else:
                meta[k] = v.strip('"').strip("'")
                active_scalar_key = k
        elif active_scalar_key and raw_line.startswith((" ", "\t")):
            meta[active_scalar_key] = (str(meta[active_scalar_key]) + " " + stripped).strip()
    if end_idx is None:
        return {}, text, 0
    body = "\n".join(lines[end_idx + 1:])
    return meta, body, end_idx + 1


def _incompatible_platform(doc_path: str, title: str, platform: Optional[str]) -> bool:
    if platform not in ("android", "ios"):
        return False
    blob = (doc_path + " " + title).lower()
    if platform == "android":
        has_ios = bool(re.search(r"(?:^|[^a-z])(?:ios|swiftui|swift|uikit|xcode|xcuitest)(?:[^a-z]|$)", blob))
        has_android = bool(re.search(r"(?:^|[^a-z])(?:android|kotlin|gradle|compose|jvm)(?:[^a-z]|$)", blob))
        return has_ios and not has_android
    has_android = bool(re.search(r"(?:^|[^a-z])(?:android|kotlin|gradle|compose)(?:[^a-z]|$)", blob))
    has_ios = bool(re.search(r"(?:^|[^a-z])(?:ios|swiftui|swift|uikit)(?:[^a-z]|$)", blob))
    return has_android and not has_ios


def _project_monorepo_patterns(patterns: Sequence[str], ws_rel_prefix: str, *,
                               doc_path: str = "", title: str = "",
                               platform: Optional[str] = None) -> Optional[List[str]]:
    """Project monorepo-root `applyTo` patterns into workspace-relative patterns, dropping unrelated subprojects."""
    if _incompatible_platform(doc_path, title, platform):
        return None
    ws_pref = ws_rel_prefix.strip().strip("/").replace("\\", "/")
    if not ws_pref:
        return list(patterns)
    projected: List[str] = []
    seen: Set[str] = set()
    for raw in patterns:
        pat = raw.strip().strip("/").replace("\\", "/")
        if not pat:
            continue
        rel_pat: Optional[str] = None
        if pat in ("**", "**/*", "*"):
            rel_pat = "**"
        elif pat == ws_pref:
            rel_pat = "**"
        elif pat.startswith(ws_pref + "/"):
            rel_pat = pat[len(ws_pref) + 1:]
        elif pat.endswith("/**"):
            base = pat[:-3].strip("/")
            if base and (ws_pref == base or ws_pref.startswith(base + "/")):
                rel_pat = "**"
        elif "**/" in pat and pat.startswith("**/"):
            rel_pat = pat
        if rel_pat and rel_pat not in seen:
            seen.add(rel_pat)
            projected.append(rel_pat)
    return projected if projected else None


def extract_norm_document(rel_path: str, text: str, key: bytes, *,
                          repo_rel_prefix: str = "",
                          platform: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Extract scope metadata and sanitized normative clauses from a Markdown architecture doc."""
    doc_kind = is_norm_doc_path(rel_path)
    if not doc_kind:
        return None
    norm_path = rel_path.strip().strip("/").replace("\\", "/")
    meta, body, line_offset = _parse_frontmatter(text)

    title = str(meta.get("description") or "").strip()[:160]
    raw_apply = meta.get("applyto")
    apply_list: List[str] = []
    if isinstance(raw_apply, list):
        apply_list = [str(x).strip() for x in raw_apply if str(x).strip()]
    elif isinstance(raw_apply, str) and raw_apply.strip():
        apply_list = [x.strip() for x in raw_apply.split(",") if x.strip()]

    if repo_rel_prefix:
        if apply_list:
            projected = _project_monorepo_patterns(
                apply_list, repo_rel_prefix, doc_path=norm_path, title=title, platform=platform,
            )
            if not projected:
                return None
            apply_list = projected
        else:
            # At monorepo root, only root copilot-instructions.md applies globally without applyTo;
            # specialized guidelines/instructions without applyTo are skipped to avoid cross-stack noise.
            if not norm_path.lower().endswith("copilot-instructions.md"):
                return None
            if _incompatible_platform(norm_path, title, platform):
                return None

    # Determine scope_kind & scope_pattern
    parent_dir = Path(norm_path).parent.as_posix()
    if apply_list:
        if apply_list == ["**"] or all(p in ("**", "**/*", "*") for p in apply_list):
            scope_kind, scope_pattern = "workspace", "**"
        else:
            scope_kind, scope_pattern = "glob", ", ".join(apply_list[:64])
    elif norm_path.lower().startswith((".github/", REPO_ROOT_PREFIX)):
        scope_kind, scope_pattern = "workspace", "**"
    elif parent_dir in ("", "."):
        scope_kind, scope_pattern = "workspace", "**"
    elif doc_kind == "review_guide" and "/code-review-instructions" in ("/" + norm_path.lower()):
        # Review instructions under `<subproj>/code-review-instructions/*.md` govern `<subproj>`
        base_parent = Path(parent_dir).parent.as_posix()
        scope_kind = "workspace" if base_parent in ("", ".") else "dir"
        scope_pattern = "**" if scope_kind == "workspace" else base_parent
    else:
        scope_kind, scope_pattern = "dir", parent_dir

    section = ""
    section_has_clause = False
    fence = None
    clauses: List[Dict[str, Any]] = []
    seen_texts: Set[str] = set()

    for idx, raw in enumerate(body.splitlines(), 1):
        lineno = line_offset + idx
        stripped = raw.strip()
        if fence:
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = None
            continue
        marker = re.match(r"^(?:`{3,}|~{3,})", stripped)
        if marker:
            fence = marker.group(0)
            continue
        if not stripped or stripped == "---" or PRIVATE.search(stripped):
            continue
        h_match = re.match(r"^(#{1,4})\s+(.+?)\s*$", stripped)
        if h_match:
            heading = redact_text(h_match.group(2).strip("# ").strip()[:120], key)
            if not title and len(h_match.group(1)) == 1:
                title = heading
            section = heading
            section_has_clause = False
            continue
        # Extract concise normative bullets, numbered directives, bold rules, or guideline section paragraphs
        is_item = bool(re.match(r"^(?:[-*+]|\d+[.)]|>)\s+", stripped) or stripped.startswith("**"))
        is_guideline_prose = (doc_kind == "guidelines" and bool(section) and not section_has_clause
                              and not stripped.lower().startswith("category:"))
        if not (is_item or is_guideline_prose):
            continue
        cleaned = re.sub(r"^(?:[-*+]|\d+[.)]|>)\s+", "", stripped).strip()
        if len(cleaned) < 18 or not _NORMATIVE_RE.search(cleaned):
            continue
        safe_text = redact_text(cleaned[:240], key)
        dedup_key = safe_text.lower()[:80]
        if dedup_key in seen_texts:
            continue
        seen_texts.add(dedup_key)
        section_has_clause = True
        clauses.append({
            "section": section[:100],
            "line": lineno,
            "text": safe_text,
            "facets": sorted(extract_intent_facets(section + " " + safe_text)),
        })
        if len(clauses) >= MAX_NORM_CLAUSES:
            break

    if not title:
        title = section or Path(norm_path).name
    if not clauses:
        return None
    return {
        "path": norm_path,
        "doc_kind": doc_kind,
        "scope_kind": scope_kind,
        "scope_pattern": scope_pattern,
        "title": redact_text(title[:160], key),
        "clauses": clauses,
    }


def _glob_matches_path(pattern: str, rel_path: str) -> Tuple[bool, int]:
    """Match a comma-separated glob pattern against a workspace-relative path and return specificity."""
    norm = rel_path.strip().strip("/").replace("\\", "/")
    best_spec = -1
    for raw_pat in pattern.split(","):
        pat = raw_pat.strip().strip("/").replace("\\", "/")
        if not pat:
            continue
        if pat in ("**", "**/*", "*"):
            best_spec = max(best_spec, 0)
            continue
        # Segment-aware matching supporting leading/middle/trailing **
        matched = False
        if pat.endswith("/**"):
            prefix = pat[:-3].strip("/")
            matched = norm == prefix or norm.startswith(prefix + "/")
        elif "**" in pat:
            regex = "^" + re.escape(pat).replace(r"\*\*/", "(?:.*/)?").replace(r"\*\*", ".*").replace(r"\*", "[^/]*") + "$"
            matched = bool(re.match(regex, norm))
        else:
            matched = fnmatch.fnmatchcase(norm, pat) or norm.startswith(pat.rstrip("/") + "/")
        if matched:
            literal_segs = sum(1 for seg in pat.split("/") if seg and "*" not in seg and "?" not in seg)
            best_spec = max(best_spec, literal_segs + 1)
    return (best_spec >= 0), max(0, best_spec)


def _norm_applies(scope_kind: str, scope_pattern: str, target_paths: Sequence[str]) -> Tuple[bool, int]:
    """Return (applies, specificity) for one norm doc against one or more target paths/dirs."""
    if not target_paths:
        return True, 0
    if scope_kind == "workspace":
        return True, 0
    best = -1
    for tp in target_paths:
        norm = tp.strip().strip("/").replace("\\", "/")
        if not norm:
            continue
        if scope_kind == "dir":
            pat = scope_pattern.strip().strip("/")
            if norm == pat or norm.startswith(pat + "/"):
                best = max(best, len(pat.split("/")) + 1)
            elif pat.startswith(norm + "/"):
                # Norm inside a queried parent scope directory also applies with lower specificity
                best = max(best, 1)
        elif scope_kind == "glob":
            ok, spec = _glob_matches_path(scope_pattern, norm)
            if ok:
                best = max(best, spec)
    return (best >= 0), max(0, best)


def _walk_norm_docs(root: Path) -> List[str]:
    """Walk the workspace to discover declarative norm Markdown files including allowlisted .github/instructions."""
    found: List[str] = []
    queue: deque = deque([""])
    visited = 0
    while queue and visited < 50000:
        rel_dir = queue.popleft()
        folder = root / rel_dir if rel_dir else root
        try:
            if folder.resolve() != folder:
                continue
            with os.scandir(folder) as listing:
                subdirs = []
                for entry in listing:
                    visited += 1
                    if entry.is_symlink():
                        continue
                    name = entry.name
                    if name.lower() in IGNORED or PRIVATE.search(name):
                        continue
                    rel_str = f"{rel_dir}/{name}" if rel_dir else name
                    low = rel_str.lower()
                    if entry.is_dir(follow_symlinks=False):
                        if name.startswith("."):
                            # Only descend into .github and .github/(instructions|guidelines)
                            if (low == ".github"
                                    or low in (".github/instructions", ".github/guidelines")
                                    or low.startswith((".github/instructions/", ".github/guidelines/"))):
                                subdirs.append(rel_str)
                            continue
                        if permitted(Path(rel_str)):
                            subdirs.append(rel_str)
                    elif entry.is_file(follow_symlinks=False):
                        if is_norm_doc_path(rel_str) and permitted(Path(rel_str)):
                            found.append(rel_str)
                subdirs.sort()
                queue.extend(subdirs)
        except (OSError, RuntimeError):
            continue
    return found


def _walk_monorepo_root_norms(toplevel: Path) -> List[str]:
    """Safely discover declarative .github/(guidelines|instructions)/*.md at the Git monorepo root."""
    gh = toplevel / ".github"
    if not gh.is_dir() or gh.is_symlink():
        return []
    found: List[str] = []
    for root_doc in ("copilot-instructions.md", "CONTRIBUTING.md"):
        cand = gh / root_doc
        if cand.is_file() and not cand.is_symlink():
            rel = f".github/{root_doc}"
            if permitted(Path(rel)):
                found.append(rel)
    for sub in ("guidelines", "instructions"):
        sub_dir = gh / sub
        if not sub_dir.is_dir() or sub_dir.is_symlink():
            continue
        queue: deque = deque([f".github/{sub}"])
        visited = 0
        while queue and visited < 2000:
            rel_dir = queue.popleft()
            folder = toplevel / rel_dir
            try:
                if folder.resolve() != folder:
                    continue
                with os.scandir(folder) as listing:
                    for entry in sorted(listing, key=lambda e: e.name):
                        visited += 1
                        if entry.is_symlink() or PRIVATE.search(entry.name) or entry.name.startswith("."):
                            continue
                        rel_str = f"{rel_dir}/{entry.name}"
                        if entry.is_dir(follow_symlinks=False):
                            queue.append(rel_str)
                        elif entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(".md"):
                            if permitted(Path(rel_str)):
                                found.append(rel_str)
            except (OSError, RuntimeError):
                continue
    return found


def sync_repo_norms(store: Store, workspace: str, *, root: Optional[Path] = None,
                    key: Optional[bytes] = None) -> Dict[str, int]:
    """Discover and persist declarative architecture norm documents (workspace + monorepo root) into `repo_norms`."""
    load_policy(store, workspace)
    ws_row = store.workspace(workspace)
    ws_root = (root or Path(ws_row["root"])).resolve()
    platform = ws_row["platform"] if "platform" in ws_row.keys() else None
    if not ws_root.is_dir():
        return {"norms": 0, "clauses": 0, "updated": 0, "removed": 0}
    key = key or privacy_key(store)

    existing = {
        r["path"]: r["sha256"]
        for r in store.db.execute("SELECT path, sha256 FROM repo_norms WHERE workspace=?", (workspace,))
    }
    discovered = _walk_norm_docs(ws_root)
    saved_at = now()
    upserts = []
    kept_paths: Set[str] = set()

    for rel in discovered:
        try:
            full = checked_path(ws_root, rel)
            if full.stat().st_size > MAX_NORM_BYTES:
                continue
            data, _ = read_file(ws_root, rel, MAX_NORM_BYTES)
        except (OSError, RuntimeErrorBase, RuntimeError):
            continue
        sha = digest(data)
        if existing.get(rel) == sha:
            kept_paths.add(rel)
            continue
        try:
            text = data.decode("utf-8-sig")
        except UnicodeError:
            continue
        doc = extract_norm_document(rel, text, key, platform=platform)
        if doc is None:
            continue
        kept_paths.add(rel)
        upserts.append((
            workspace, doc["path"], doc["doc_kind"], doc["scope_kind"], doc["scope_pattern"],
            doc["title"], canonical(doc["clauses"]), sha, saved_at,
        ))

    # Upward inheritance: if workspace is a subdirectory inside a Git monorepo, inherit matching
    # `.github/guidelines/**` and `.github/instructions/**` from the Git root projected into this workspace.
    toplevel = _git_toplevel(ws_root)
    if toplevel is not None:
        toplevel = toplevel.resolve()
        if toplevel != ws_root and ws_root.is_relative_to(toplevel):
            ws_rel_prefix = ws_root.relative_to(toplevel).as_posix()
            for root_rel in _walk_monorepo_root_norms(toplevel):
                stored_path = REPO_ROOT_PREFIX + root_rel
                try:
                    full = checked_path(toplevel, root_rel)
                    if full.stat().st_size > MAX_NORM_BYTES:
                        continue
                    data, _ = read_file(toplevel, root_rel, MAX_NORM_BYTES)
                except (OSError, RuntimeErrorBase, RuntimeError):
                    continue
                sha = digest(data)
                if existing.get(stored_path) == sha:
                    kept_paths.add(stored_path)
                    continue
                try:
                    text = data.decode("utf-8-sig")
                except UnicodeError:
                    continue
                doc = extract_norm_document(
                    stored_path, text, key, repo_rel_prefix=ws_rel_prefix, platform=platform,
                )
                if doc is None:
                    continue
                kept_paths.add(stored_path)
                upserts.append((
                    workspace, doc["path"], doc["doc_kind"], doc["scope_kind"], doc["scope_pattern"],
                    doc["title"], canonical(doc["clauses"]), sha, saved_at,
                ))

    to_delete = [p for p in existing if p not in kept_paths]
    if upserts or to_delete:
        with store.transaction():
            if to_delete:
                store.db.executemany(
                    "DELETE FROM repo_norms WHERE workspace=? AND path=?",
                    ((workspace, p) for p in to_delete),
                )
            if upserts:
                store.db.executemany(
                    "INSERT OR REPLACE INTO repo_norms VALUES (?,?,?,?,?,?,?,?,?)",
                    upserts,
                )

    rows = store.db.execute("SELECT clauses FROM repo_norms WHERE workspace=?", (workspace,)).fetchall()
    total_clauses = sum(len(json.loads(r["clauses"])) for r in rows)
    return {
        "norms": len(rows),
        "clauses": total_clauses,
        "updated": len(upserts),
        "removed": len(to_delete),
    }


def query_applicable_norms(store: Store, workspace: str, target_paths: Sequence[str] = (), *,
                           goal: str = "", diff_text: str = "", limit: int = 8,
                           clauses_per_doc: int = 4) -> List[Dict[str, Any]]:
    """Resolve inherited directory and `applyTo` glob norms governing `target_paths`, ranked by specificity."""
    load_policy(store, workspace)
    rows = store.db.execute(
        "SELECT path, doc_kind, scope_kind, scope_pattern, title, clauses "
        "FROM repo_norms WHERE workspace=?",
        (workspace,),
    ).fetchall()
    if not rows:
        return []

    clean_targets = [p.strip().strip("/").replace("\\", "/") for p in target_paths if isinstance(p, str) and p.strip()]
    query_text = " ".join([goal, diff_text[:4000], " ".join(clean_targets)])
    target_terms = goal_terms(goal) | terms(" ".join(clean_targets))
    target_facets = extract_intent_facets(query_text)

    matched_docs = []
    doc_term_sets = []
    for r in rows:
        applies, spec = _norm_applies(r["scope_kind"], r["scope_pattern"], clean_targets)
        if not applies:
            continue
        clauses = json.loads(r["clauses"])
        blob = r["title"] + " " + r["path"] + " " + " ".join(c["section"] + " " + c["text"] for c in clauses)
        dt = terms(blob)
        matched_docs.append((spec, dict(r), clauses, dt))
        doc_term_sets.append(dt)

    idf, ratios = term_doc_stats(target_terms, doc_term_sets) if target_terms and doc_term_sets else ({}, {})
    ranked = []
    for spec, rec, clauses, dt in matched_docs:
        doc_lex = cooccurrence_score(target_terms, dt, idf, header_terms=terms(rec["title"]), df_ratios=ratios) if target_terms else 0.0
        scored_clauses = []
        for c in clauses:
            c_facets = set(c.get("facets") or ())
            f_hits = len(c_facets & target_facets)
            c_terms = terms(c.get("section", "") + " " + c.get("text", ""))
            c_lex = cooccurrence_score(target_terms, c_terms, idf, df_ratios=ratios) if target_terms else 0.0
            c_score = 3.0 * f_hits + c_lex
            scored_clauses.append((c_score, c["line"], c))
        scored_clauses.sort(key=lambda pair: (-pair[0], pair[1]))
        top_clauses = [c for _, _, c in scored_clauses[:clauses_per_doc]]
        best_clause_score = scored_clauses[0][0] if scored_clauses else 0.0
        kind_bonus = {"guidelines": 3.0, "instructions": 2.5, "agents": 2.0, "design": 2.0,
                      "architecture": 2.0, "review_guide": 1.5}.get(rec["doc_kind"], 0.5)
        total_score = spec * 6.0 + kind_bonus + doc_lex + best_clause_score
        ranked.append((total_score, spec, rec, top_clauses))

    ranked.sort(key=lambda item: (-item[0], -item[1], item[2]["path"]))
    return [
        {
            "path": rec["path"],
            "doc_kind": rec["doc_kind"],
            "scope_kind": rec["scope_kind"],
            "scope_pattern": rec["scope_pattern"],
            "specificity": spec,
            "title": rec["title"],
            "clauses": top_clauses,
        }
        for _, spec, rec, top_clauses in ranked[:limit]
    ]
