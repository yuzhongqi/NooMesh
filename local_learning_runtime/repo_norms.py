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
from .learning import load_policy, privacy_key
from .privacy import redact_text
from .ranking import cooccurrence_score, extract_intent_facets, term_doc_stats
from .repo_index import IGNORED, MAX_FILE, PRIVATE, checked_path, goal_terms, permitted, read_file, terms


MAX_NORM_CLAUSES = 24
MAX_NORM_BYTES = 256 * 1024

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
    r"required|mandatory|enforce|invariant|prefer|only\s+when|should\s+not|cannot)\b"
    r"|禁止|严禁|必须|不得|不要|切勿|务必|不可|只能|统一)"
)


def is_norm_doc_path(rel_path: str) -> Optional[str]:
    """Return a norm document kind if `rel_path` is a declarative architecture/convention doc."""
    norm = rel_path.strip().strip("/").replace("\\", "/")
    if not norm or not norm.lower().endswith(".md"):
        return None
    low = norm.lower()
    name = low.rsplit("/", 1)[-1]
    if name.endswith(".instructions.md"):
        return "instructions"
    if name in _EXACT_NORM_NAMES:
        return _EXACT_NORM_NAMES[name]
    if "/.github/instructions/" in ("/" + low):
        return "instructions"
    if _NORM_PATH_HINTS.search(low):
        return "review_guide"
    return None


def _parse_frontmatter(text: str) -> Tuple[Dict[str, str], str, int]:
    """Parse simple YAML frontmatter (`description`, `applyTo`) without external deps."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text, 0
    meta: Dict[str, str] = {}
    end_idx = None
    for i in range(1, min(len(lines), 40)):
        if lines[i].strip() == "---":
            end_idx = i
            break
        m = re.match(r"^\s*([A-Za-z0-9_-]+)\s*:\s*(.+?)\s*$", lines[i])
        if m:
            k = m.group(1).strip().lower()
            v = m.group(2).strip().strip('"').strip("'")
            meta[k] = v
    if end_idx is None:
        return {}, text, 0
    body = "\n".join(lines[end_idx + 1:])
    return meta, body, end_idx + 1


def extract_norm_document(rel_path: str, text: str, key: bytes) -> Optional[Dict[str, Any]]:
    """Extract scope metadata and sanitized normative clauses from a Markdown architecture doc."""
    doc_kind = is_norm_doc_path(rel_path)
    if not doc_kind:
        return None
    norm_path = rel_path.strip().strip("/").replace("\\", "/")
    meta, body, line_offset = _parse_frontmatter(text)

    # Determine scope_kind & scope_pattern
    apply_to = meta.get("applyto", "").strip()
    parent_dir = Path(norm_path).parent.as_posix()
    if apply_to:
        if apply_to in ("**", "**/*", "*"):
            scope_kind, scope_pattern = "workspace", "**"
        else:
            scope_kind, scope_pattern = "glob", apply_to
    elif norm_path.lower().startswith(".github/"):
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

    title = meta.get("description", "").strip()[:160]
    section = ""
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
        if not stripped or PRIVATE.search(stripped):
            continue
        h_match = re.match(r"^(#{1,4})\s+(.+?)\s*$", stripped)
        if h_match:
            heading = redact_text(h_match.group(2).strip("# ").strip()[:120], key)
            if not title and len(h_match.group(1)) == 1:
                title = heading
            section = heading
            continue
        # Extract concise normative bullets, numbered directives, or bold rules
        is_item = bool(re.match(r"^(?:[-*+]|\d+[.)]|>)\s+", stripped) or stripped.startswith("**"))
        if not is_item:
            continue
        cleaned = re.sub(r"^(?:[-*+]|\d+[.)]|>)\s+", "", stripped).strip()
        if len(cleaned) < 18 or not _NORMATIVE_RE.search(cleaned):
            continue
        safe_text = redact_text(cleaned[:240], key)
        dedup_key = safe_text.lower()[:80]
        if dedup_key in seen_texts:
            continue
        seen_texts.add(dedup_key)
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
                            # Only descend into .github and .github/instructions
                            if low == ".github" or low == ".github/instructions" or low.startswith(".github/instructions/"):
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


def sync_repo_norms(store: Store, workspace: str, *, root: Optional[Path] = None,
                    key: Optional[bytes] = None) -> Dict[str, int]:
    """Discover and persist declarative architecture norm documents into `repo_norms`."""
    load_policy(store, workspace)
    ws_root = (root or Path(store.workspace(workspace)["root"])).resolve()
    if not ws_root.is_dir():
        return {"norms": 0, "clauses": 0, "updated": 0, "removed": 0}
    key = key or privacy_key(store)

    existing = {
        r["path"]: r["sha256"]
        for r in store.db.execute("SELECT path, sha256 FROM repo_norms WHERE workspace=?", (workspace,))
    }
    discovered = _walk_norm_docs(ws_root)
    discovered_set = set(discovered)
    saved_at = now()
    upserts = []
    kept_paths = set()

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
        doc = extract_norm_document(rel, text, key)
        if doc is None:
            continue
        kept_paths.add(rel)
        upserts.append((
            workspace, doc["path"], doc["doc_kind"], doc["scope_kind"], doc["scope_pattern"],
            doc["title"], canonical(doc["clauses"]), sha, saved_at,
        ))

    to_delete = [p for p in existing if p not in kept_paths or p not in discovered_set]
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
        kind_bonus = {"instructions": 2.5, "agents": 2.0, "design": 2.0, "architecture": 2.0, "review_guide": 1.5}.get(rec["doc_kind"], 0.5)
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
