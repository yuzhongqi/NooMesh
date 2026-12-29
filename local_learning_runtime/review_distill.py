"""Domain-agnostic review-feedback distillation, companion ingestion, and walk-forward evaluation.

Works on any workspace (code PR reviews, document/PRD reviews, design reviews, ops
postmortems). Never performs outbound network requests; consumes normalized local review
records (`llr.review_batch.v1`), filters strictly to feedback that required real edits,
builds companion co-occurrence edges via Core `activity_artifacts`, clusters recurring
lessons into human-reviewable Memo candidates, and scores temporal walk-forward convergence.
"""

from collections import Counter, defaultdict
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .activity import _permitted_artifact, activity_cooccurrences, record_artifacts
from .core import (RuntimeErrorBase, Store, canonical, digest, file_digest,
                   identifier, now, object_fields, require, workspace_file)
from .discovery import federated_workspaces
from .learning import LOW_SALIENCE_TERMS, load_policy, privacy_key, tokenize
from .privacy import sanitize
from .ranking import compute_cooccurrence, cooccurrence_score, extract_intent_facets, term_doc_stats


REVIEW_BATCH_SCHEMA = "llr.review_batch.v1"
MAX_REVIEWS_PER_BATCH = 200
MAX_COMMENTS_PER_REVIEW = 400
MAX_ARTIFACTS_PER_REVIEW = 500

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_HTML_SUB_FOOTER_RE = re.compile(r"<sub\b[^>]*>.*?</sub>", re.I | re.S)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MD_BADGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((?:https?://[^)]+)\)")
_URL_RE = re.compile(r"https?://\S+", re.I)
_AI_BANNER_RE = re.compile(
    r"^(?:[\U0001F300-\U0001FAFF⚠️💡🛑❓🔁📋📝✅❌]+\s*)*"
    r"(?:PR\s+Assistant\s*(?:AI\s+Code\s+Review)?|AI-generated|Iteration\s*#\d+\s*(?:Blocking|Note|Suggestion)?)"
    r"(?:\s*(?:Iteration\s*#?\d+|Reliability|Maintainability|Correctness|Security|Performance|Style|"
    r"Initialization|Design|Logic|Severity\s+(?:High|Medium|Low|Info)|[:·•—-]))*\s*",
    re.I,
)
_REVIEW_WRAPPER_STOPWORDS = frozenset((
    "assistant", "iteration", "severity", "medium", "high", "low", "info", "blocking",
    "suggestion", "suggested", "note", "finding", "review", "reliability", "correctness",
    "maintainability", "generated", "auto", "please", "also", "instead", "should",
    "src", "main", "java", "kotlin", "com", "org", "net", "lib", "pkg", "internal",
    "common", "domain", "features", "presentation", "data",
))
_BOILERPLATE_RE = re.compile(
    r"(?i)^(?:"
    r"lgtm!?|looks?\s+good(?:\s+to\s+me)?!?|ship\s+it!?|approved!?|approval\s+given\b|"
    r"signing\s+off\b|thanks!?|thank\s+you!?|"
    r"done\.?|fixed\.?|addressed\.?|resolved\.?|nice!?|\+1|"
    r"policy\s+status\s+has\s+been\s+updated|"
    r"no\s+new\s+issues\s+found|"
    r"auto-retry\s+handled|"
    r"summary\s+is\s+too\s+big|"
    r"code\s+ownership\s+status|"
    r"session\s+diagnosis|"
    r".+\s+voted\s+-?\d+|"
    r".+\s+updated\s+the\s+pull\s+request\s+status|"
    r"the\s+reference\s+refs/"
    r")"
)

_CATEGORY_KEYWORDS = (
    ("compatibility_and_api", ("deprecated", "hidden", "overload", "constructor", "binary", "abi",
                               "signature", "visibility", "public", "internal", "compat")),
    ("accessibility_and_ux", ("contrast", "a11y", "accessibility", "talkback", "alpha", "rtl",
                              "focus", "aria", "localization", "localize", "localized", "string", "i18n", "font")),
    ("contract_and_companion", ("manifest", "export", "import", "schema", "docs", "readme", "config",
                                "dependency", "dependencies", "lock", "wire", "payload", "json", "metadata",
                                "telemetry", "artifact", "build", "gradle", "package", "catalog")),
    ("architecture_boundary", ("layer", "module", "ownership", "boundary", "decouple", "viewmodel",
                               "composable", "service", "host", "sdk", "split", "oversized", "leak",
                               "choke", "injection", "provider", "adapter", "scope")),
    ("invariant_and_lifecycle", ("race", "retry", "cache", "stale", "reset", "clear", "revoke", "lifecycle",
                                 "async", "context", "null", "eligibility", "duplicate", "dedup", "gate",
                                 "flag", "guard", "snapshot", "concurrent", "thread", "expire", "timeout")),
    ("test_and_verification", ("test", "assert", "coverage", "mock", "regression", "fixture", "snapshot",
                               "flaky", "verify")),
)


def clean_review_text(raw: str) -> str:
    """Strip markup/footers/badges/URLs into concise, plain review prose."""
    if not isinstance(raw, str):
        return ""
    text = _HTML_COMMENT_RE.sub(" ", raw)
    text = _HTML_SUB_FOOTER_RE.sub(" ", text)
    text = _MD_BADGE_RE.sub(" ", text)
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = _URL_RE.sub(" ", text)
    text = " ".join(text.split())
    text = _AI_BANNER_RE.sub("", text).strip()
    return text[:600]


def _categorize(text: str, path: str) -> str:
    tokens = tokenize(text + " " + path)
    best_cat, best_hits = "general", 0
    for cat, keywords in _CATEGORY_KEYWORDS:
        hits = sum(1 for kw in keywords if kw in tokens)
        if hits > best_hits:
            best_cat, best_hits = cat, hits
    return best_cat


def classify_review_comment(comment: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministically decide whether a review comment represents a confirmed edit-requiring lesson."""
    author_kind = str(comment.get("author_kind", "human")).lower()
    status = str(comment.get("status", "unknown")).lower()
    caused_edit = bool(comment.get("caused_edit", False))
    path = str(comment.get("path", "") or "").strip().lstrip("/").replace("\\", "/")
    cleaned = clean_review_text(str(comment.get("text", "")))

    def rejected(reason: str) -> Dict[str, Any]:
        return {
            "actionable": False, "evidence_strength": "none", "category": "general",
            "skip_reason": reason, "summary": cleaned[:240], "terms": [], "facets": [],
        }

    if author_kind in ("system", "bot_noise"):
        return rejected("system_or_bot_noise")
    if status in ("wont_fix", "by_design"):
        return rejected("rejected_or_by_design")
    alnum_count = sum(ch.isalnum() for ch in cleaned)
    if alnum_count < 16:
        return rejected("too_short_or_empty")
    if _BOILERPLATE_RE.search(cleaned):
        return rejected("boilerplate_or_ack")

    if caused_edit:
        strength = "confirmed_edit"
    elif status == "fixed" and alnum_count >= 24:
        strength = "fixed_status"
    else:
        return rejected("no_confirmed_edit")

    stem = Path(path).stem if path else ""
    category = _categorize(cleaned, stem)
    terms = sorted(tokenize(cleaned + " " + stem) - LOW_SALIENCE_TERMS - _REVIEW_WRAPPER_STOPWORDS)[:20]
    facets = sorted(extract_intent_facets(cleaned + " " + stem))
    return {
        "actionable": True, "evidence_strength": strength, "category": category,
        "skip_reason": None, "summary": cleaned, "terms": terms, "facets": facets,
    }


def _clean_rel_path(raw: Any) -> Optional[str]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    clean = raw.strip().lstrip("/").replace("\\", "/")
    rel = Path(clean)
    return rel.as_posix() if _permitted_artifact(rel) else None


def validate_review_batch(batch: Dict[str, Any]) -> None:
    object_fields(batch, {"schema", "reviews"}, {"source", "metadata"})
    require(batch["schema"] == REVIEW_BATCH_SCHEMA, f"Expected schema {REVIEW_BATCH_SCHEMA}")
    require(isinstance(batch["reviews"], list) and len(batch["reviews"]) <= MAX_REVIEWS_PER_BATCH,
            f"reviews must be a list of at most {MAX_REVIEWS_PER_BATCH} items")
    for idx, rev in enumerate(batch["reviews"]):
        require(isinstance(rev, dict), f"reviews[{idx}] must be an object")
        object_fields(rev, {"review_id", "completed_at", "artifacts", "comments"},
                      {"title", "source_kind", "iteration_count"})
        require(isinstance(rev["review_id"], str) and 1 <= len(rev["review_id"]) <= 120,
                f"reviews[{idx}].review_id invalid")
        require(isinstance(rev["completed_at"], str) and len(rev["completed_at"]) >= 10,
                f"reviews[{idx}].completed_at must be an ISO timestamp")
        require(isinstance(rev["artifacts"], list) and len(rev["artifacts"]) <= MAX_ARTIFACTS_PER_REVIEW,
                f"reviews[{idx}].artifacts exceeds limit")
        require(isinstance(rev["comments"], list) and len(rev["comments"]) <= MAX_COMMENTS_PER_REVIEW,
                f"reviews[{idx}].comments exceeds limit")


def ingest_review_batch(store: Store, workspace: str, batch: Dict[str, Any]) -> Dict[str, Any]:
    """Ingest completed review artifacts (companion graph) and confirmed edit-requiring comments."""
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    validate_review_batch(batch)
    key = privacy_key(store)

    reviews_processed = 0
    artifacts_recorded = 0
    comments_total = 0
    actionable_stored = 0
    confirmed_edit = 0
    fixed_status = 0
    skipped: Counter = Counter()
    by_category: Counter = Counter()
    rows_to_store = []
    stamp = now()

    for rev in batch["reviews"]:
        reviews_processed += 1
        review_id = rev["review_id"].strip()
        completed_at = rev["completed_at"].strip()
        safe_title = sanitize(clean_review_text(str(rev.get("title", "")))[:160], key)[0]

        clean_artifacts = []
        seen_art = set()
        for raw_path in rev["artifacts"]:
            cp = _clean_rel_path(raw_path)
            if cp and cp not in seen_art:
                seen_art.add(cp)
                clean_artifacts.append(cp)
        if clean_artifacts:
            sess_key = "review-" + digest(canonical([workspace, review_id]).encode())[:24]
            artifacts_recorded += record_artifacts(
                store, workspace, sess_key, clean_artifacts, action="edit", allow_historical=True,
            )

        for idx, comment in enumerate(rev["comments"]):
            comments_total += 1
            if not isinstance(comment, dict):
                skipped["invalid_comment"] += 1
                continue
            verdict = classify_review_comment(comment)
            if not verdict["actionable"]:
                skipped[verdict["skip_reason"] or "filtered"] += 1
                continue
            cid = str(comment.get("id") or f"c{idx}")[:80]
            rel_path = _clean_rel_path(comment.get("path")) or ""
            safe_summary = sanitize(verdict["summary"], key)[0]
            symbols = [
                sanitize(str(s)[:120], key)[0]
                for s in (comment.get("symbols") or [])[:8]
                if isinstance(s, str) and s.strip()
            ]
            body = {
                "review_id": review_id,
                "review_title": safe_title,
                "comment_id": cid,
                "completed_at": completed_at,
                "path": rel_path,
                "line": comment.get("line") if isinstance(comment.get("line"), int) else None,
                "author_kind": str(comment.get("author_kind", "human")).lower(),
                "status": str(comment.get("status", "unknown")).lower(),
                "caused_edit": bool(comment.get("caused_edit", False)),
                "evidence_strength": verdict["evidence_strength"],
                "category": verdict["category"],
                "summary": safe_summary,
                "terms": verdict["terms"],
                "facets": verdict["facets"],
                "symbols": symbols,
            }
            for opt_key, max_len in (("author_reply", 400), ("rejected_snippet", 900), ("chosen_snippet", 900)):
                opt_val = comment.get(opt_key)
                if isinstance(opt_val, str) and opt_val.strip():
                    body[opt_key] = sanitize(opt_val.strip()[:max_len], key)[0]
            rows_to_store.append((
                workspace, review_id, cid, completed_at, rel_path,
                verdict["category"], verdict["evidence_strength"], canonical(body), stamp,
            ))
            actionable_stored += 1
            by_category[verdict["category"]] += 1
            if verdict["evidence_strength"] == "confirmed_edit":
                confirmed_edit += 1
            else:
                fixed_status += 1

    if rows_to_store:
        with store.transaction():
            store.db.executemany(
                "INSERT OR REPLACE INTO review_feedback_items "
                "(workspace,review_id,comment_id,completed_at,path,category,evidence_strength,body,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                rows_to_store,
            )

    return {
        "status": "INGESTED",
        "workspace": workspace,
        "reviews_processed": reviews_processed,
        "artifacts_recorded": artifacts_recorded,
        "comments_total": comments_total,
        "actionable_stored": actionable_stored,
        "confirmed_edit": confirmed_edit,
        "fixed_status": fixed_status,
        "skipped_by_reason": dict(skipped),
        "by_category": dict(by_category),
        "model_calls": 0,
    }


def _cluster_core_terms(cl: Dict[str, Any], max_terms: int = 12) -> Set[str]:
    """Bounded core signature of a cluster: never grows into a snowball union."""
    n = len(cl["items"])
    min_freq = 1 if n == 1 else max(2, (n + 1) // 2)
    ranked = [t for t, c in cl["term_freq"].most_common() if c >= min_freq]
    if len(ranked) < 4:
        ranked = [t for t, _ in cl["term_freq"].most_common(max_terms)]
    return set(ranked[:max_terms])


def _cluster_items(items: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Group recurring actionable review feedback by category + bounded core-term similarity."""
    clusters: List[Dict[str, Any]] = []
    for item in items:
        item_terms = set(item.get("terms") or ()) - _REVIEW_WRAPPER_STOPWORDS
        if not item_terms:
            continue
        cat = item.get("category", "general")
        best_cluster = None
        best_sim = 0.0
        for cl in clusters:
            if cl["category"] != cat:
                continue
            core = _cluster_core_terms(cl)
            union = core | item_terms
            overlap = core & item_terms
            if not union or len(overlap) < 2:
                continue
            jaccard = len(overlap) / len(union)
            if jaccard >= 0.28 or (len(overlap) >= 4 and jaccard >= 0.18):
                if jaccard > best_sim:
                    best_sim = jaccard
                    best_cluster = cl
        if best_cluster is None:
            clusters.append({
                "category": cat,
                "term_freq": Counter(item_terms),
                "facet_freq": Counter(item.get("facets") or ()),
                "items": [item],
                "reviews": {item["review_id"]},
                "paths": Counter([item["path"]] if item.get("path") else []),
                "confirmed_edits": 1 if item.get("evidence_strength") == "confirmed_edit" else 0,
            })
        else:
            best_cluster["items"].append(item)
            best_cluster["reviews"].add(item["review_id"])
            best_cluster["term_freq"].update(item_terms)
            best_cluster["facet_freq"].update(item.get("facets") or ())
            if item.get("path"):
                best_cluster["paths"][item["path"]] += 1
            if item.get("evidence_strength") == "confirmed_edit":
                best_cluster["confirmed_edits"] += 1

    for cl in clusters:
        cl["terms"] = _cluster_core_terms(cl)
        cl["facets"] = {f for f, _ in cl["facet_freq"].most_common(4)}
        cl["dirs"] = {_dir_prefix(p) for p in cl["paths"] if p}
    clusters.sort(key=lambda c: (-len(c["reviews"]), -c["confirmed_edits"], -len(c["items"]), c["category"]))
    return clusters


def distill_review_lessons(store: Store, workspace: str, *,
                           min_recurrence: int = 1, limit: int = 24) -> Dict[str, Any]:
    """Cluster stored actionable review feedback into prioritized Memo candidates (read-only)."""
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    require(type(min_recurrence) is int and 1 <= min_recurrence <= 50, "Invalid min_recurrence")
    require(type(limit) is int and 1 <= limit <= 100, "Invalid limit")

    rows = store.db.execute(
        "SELECT body FROM review_feedback_items WHERE workspace=? ORDER BY completed_at DESC, review_id DESC",
        (workspace,),
    ).fetchall()
    items = [json.loads(r["body"]) for r in rows]
    existing_memos = []
    for row in store.db.execute("SELECT id, body FROM memos WHERE workspace=?", (workspace,)):
        spec = json.loads(row["body"])
        m_terms = tokenize(" ".join((row["id"], spec["title"], spec["when"], spec["rule"], spec["trap"],
                                     " ".join(spec.get("tags", []))))) - LOW_SALIENCE_TERMS
        existing_memos.append((row["id"], m_terms))

    raw_clusters = _cluster_items(items)
    root = Path(store.workspace(workspace)["root"]).resolve()
    clusters_out = []
    memo_candidates = []
    for idx, cl in enumerate(raw_clusters):
        if len(cl["reviews"]) < min_recurrence:
            continue
        rep = cl["items"][0]
        covered_by = None
        for mid, m_terms in existing_memos:
            if len(cl["terms"] & m_terms) >= 3:
                covered_by = mid
                break
        top_paths = [p for p, _ in cl["paths"].most_common(4)]
        entry = {
            "cluster_id": f"rev-{cl['category'][:12]}-{idx + 1}",
            "category": cl["category"],
            "distinct_reviews": len(cl["reviews"]),
            "total_comments": len(cl["items"]),
            "confirmed_edits": cl["confirmed_edits"],
            "review_ids": sorted(cl["reviews"])[:8],
            "top_paths": top_paths,
            "representative_summary": rep["summary"][:280],
            "already_covered_by": covered_by,
            "terms": sorted(cl["terms"])[:12],
        }
        clusters_out.append(entry)
        if covered_by is None and top_paths and len(memo_candidates) < 8:
            anchor_path = top_paths[0]
            anchor_exists = False
            try:
                p = workspace_file(root, anchor_path)
                anchor_exists = p.is_file() and not p.is_symlink()
            except (OSError, RuntimeErrorBase, ValueError):
                anchor_exists = False
            memo_candidates.append({
                "cluster_id": entry["cluster_id"],
                "category": cl["category"],
                "distinct_reviews": len(cl["reviews"]),
                "confirmed_edits": cl["confirmed_edits"],
                "suggested_path": anchor_path,
                "anchor_exists_locally": anchor_exists,
                "summary": rep["summary"][:240],
                "status": "CANDIDATE_FOR_HUMAN_MEMO_APPROVAL",
            })
        if len(clusters_out) >= limit:
            break

    return {
        "schema": "llr.review_distill.v1",
        "workspace": workspace,
        "total_actionable": len(items),
        "clusters": clusters_out,
        "memo_candidates": memo_candidates,
        "notice": "Historical review signals require human review before promotion to Verified Memos.",
        "model_calls": 0,
    }


def _dir_prefix(path: str) -> str:
    parts = Path(path).parts
    if len(parts) <= 1:
        return "."
    return "/".join(parts[:min(2, len(parts) - 1)])


def _is_companion_artifact(path: str) -> bool:
    low = path.lower()
    return (
        low.endswith((".json", ".md", ".toml", ".gradle", ".gradle.kts", ".xml", ".yaml", ".yml",
                      ".export", ".import", ".txt", ".rest", ".properties", ".cfg"))
        or "/docs/" in low or low.startswith("docs/")
    )


def _load_federated_memos(store: Store, workspace: str) -> List[Dict[str, Any]]:
    """Load verified Memos across workspace + federated workspaces with terms, facets, and anchor dirs."""
    scope_ws = federated_workspaces(store, workspace)
    seen = set()
    memos = []
    for ws_item in scope_ws:
        for row in store.db.execute("SELECT id, body FROM memos WHERE workspace=? ORDER BY id", (ws_item,)):
            if row["id"] in seen:
                continue
            seen.add(row["id"])
            spec = json.loads(row["body"])
            anchors = spec.get("verification", {}).get("anchors", []) + spec.get("precedents", [])
            anchor_paths = {a["path"] for a in anchors if isinstance(a.get("path"), str)}
            anchor_dirs = {_dir_prefix(p) for p in anchor_paths}
            anchor_syms = " ".join(s for a in anchors for s in a.get("symbols", ()))
            header_text = " ".join((row["id"], spec["title"], " ".join(spec.get("tags", []))))
            full_text = " ".join((header_text, spec["when"], spec["rule"], spec["trap"], anchor_syms))
            m_terms = tokenize(full_text) - LOW_SALIENCE_TERMS - _REVIEW_WRAPPER_STOPWORDS
            primary_facets = extract_intent_facets(header_text) or extract_intent_facets(spec["when"])
            memos.append({
                "id": row["id"], "workspace": ws_item, "title": spec["title"],
                "rule": spec["rule"], "trap": spec["trap"], "when": spec["when"],
                "terms": m_terms, "facets": primary_facets,
                "anchor_paths": anchor_paths, "anchor_dirs": anchor_dirs,
            })
    return memos


def _strict_lesson_match(c_terms: Set[str], target_terms: Set[str],
                         idf: Dict[str, float], ratios: Dict[str, float]) -> bool:
    overlap = c_terms & target_terms
    if len(overlap) < 2:
        return False
    union = c_terms | target_terms
    jaccard = len(overlap) / len(union) if union else 0.0
    score = cooccurrence_score(c_terms, target_terms, idf, df_ratios=ratios)
    if len(overlap) >= 3 and score >= 6.5 and jaccard >= 0.12:
        return True
    return len(overlap) >= 2 and jaccard >= 0.22 and score >= 5.5


def _dual_signal_match(c_terms: Set[str], c_facets: Set[str], c_dir: str,
                       target_terms: Set[str], target_facets: Set[str], target_dirs: Set[str],
                       idf: Dict[str, float], ratios: Dict[str, float],
                       *, allow_dual_facet: bool = True) -> bool:
    """Calibrated cross-lingual/paraphrase match: lexical IDF OR high-Jaccard dual-facet OR anchored facet."""
    if _strict_lesson_match(c_terms, target_terms, idf, ratios):
        return True
    shared_facets = c_facets & target_facets
    if not shared_facets:
        return False
    facet_union = c_facets | target_facets
    facet_jaccard = len(shared_facets) / len(facet_union) if facet_union else 0.0
    if allow_dual_facet and len(shared_facets) >= 2 and facet_jaccard >= 0.40:
        return True
    # Single aligned facet requires strong contextual confirmation (same module dir or >=2 shared terms).
    if c_dir and c_dir != "." and c_dir in target_dirs:
        return True
    if len(c_terms & target_terms) >= 2:
        return True
    return False


def evaluate_walk_forward(store: Store, workspace: str, batch: Dict[str, Any], *,
                          split_index: Optional[int] = None, cutoff: Optional[str] = None,
                          top_k: int = 6) -> Dict[str, Any]:
    """Chronological, temporally leak-proof walk-forward convergence benchmark.

    Strictly partitions reviews by `completed_at` into `train` (earlier) and `holdout` (later),
    never letting any holdout artifact or comment leak into train companions or lessons.
    Measures:
      1) Companion Recall@K (file-level + folder-level companions for brand-new files)
      2) Calibrated holdout actionable comment coverage by prior Memos / train clusters / companions
      3) Trigger specificity (average knowledge items triggered per comment to detect over-matching).
    """
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    validate_review_batch(batch)
    ordered = sorted(batch["reviews"], key=lambda r: (r["completed_at"], r["review_id"]))
    require(len(ordered) >= 2, "Need at least 2 completed reviews for walk-forward evaluation")

    if cutoff is not None:
        train = [r for r in ordered if r["completed_at"] < cutoff]
        holdout = [r for r in ordered if r["completed_at"] >= cutoff]
    else:
        idx = split_index if split_index is not None else max(1, int(len(ordered) * 0.7))
        require(1 <= idx < len(ordered), "split_index must leave non-empty train and holdout sets")
        train, holdout = ordered[:idx], ordered[idx:]
    require(train and holdout, "Walk-forward split produced an empty train or holdout partition")

    # 1. Build strictly train-only file-level + folder-to-companion co-occurrence graphs.
    train_groups = []
    dir_freq: Counter = Counter()
    dir_comp_counts: Counter = Counter()
    for rev in train:
        arts = sorted({_clean_rel_path(p) for p in rev["artifacts"] if _clean_rel_path(p)})
        if len(arts) >= 2:
            train_groups.append(arts)
        dirs = {_dir_prefix(p) for p in arts if not _is_companion_artifact(p)}
        comps = {p for p in arts if _is_companion_artifact(p)}
        for d in dirs:
            dir_freq[d] += 1
            for c in comps:
                dir_comp_counts[(d, c)] += 1
    train_co = compute_cooccurrence(
        train_groups, min_count=2, min_confidence=0.25, max_group_size=80,
        max_neighbors=top_k, max_items=2000, target_key="path",
    )
    dir_companions: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for (d, c), cnt in dir_comp_counts.items():
        if cnt >= 2 and dir_freq[d] > 0:
            conf = cnt / dir_freq[d]
            if conf >= 0.25:
                dir_companions[d].append({"path": c, "count": cnt, "confidence": round(conf, 3)})
    for d in dir_companions:
        dir_companions[d].sort(key=lambda e: (-e["confidence"], -e["count"], e["path"]))
        dir_companions[d] = dir_companions[d][:top_k]

    # 2. Extract train-only actionable lessons + workspace's existing verified Memos.
    train_actionable = []
    for rev in train:
        for comment in rev["comments"]:
            if not isinstance(comment, dict):
                continue
            v = classify_review_comment(comment)
            if v["actionable"]:
                train_actionable.append({
                    "review_id": rev["review_id"],
                    "path": _clean_rel_path(comment.get("path")) or "",
                    "category": v["category"],
                    "evidence_strength": v["evidence_strength"],
                    "summary": v["summary"],
                    "terms": v["terms"],
                    "facets": v["facets"],
                })
    train_clusters = _cluster_items(train_actionable)

    verified_memos = _load_federated_memos(store, workspace)

    corpus_sets = [m["terms"] for m in verified_memos] + [cl["terms"] for cl in train_clusters]

    # 3. Evaluate strictly on Holdout reviews!
    loo_hits, loo_total = 0, 0
    comp_hits, comp_total = 0, 0
    holdout_actionable_total = 0
    total_triggered_rules = 0
    buckets: Counter = Counter()
    per_review = []

    for rev in holdout:
        arts = sorted({_clean_rel_path(p) for p in rev["artifacts"] if _clean_rel_path(p)})
        art_set = set(arts)

        predicted_from_primary: Set[str] = set()
        primaries = [p for p in arts if not _is_companion_artifact(p)]
        companions = [p for p in arts if _is_companion_artifact(p)]
        for p in primaries:
            for edge in train_co.get(p, ())[:top_k]:
                predicted_from_primary.add(edge["path"])
        for d in {_dir_prefix(p) for p in primaries}:
            for edge in dir_companions.get(d, ())[:top_k]:
                predicted_from_primary.add(edge["path"])
        rev_comp_hit = sum(1 for c in companions if c in predicted_from_primary)
        comp_hits += rev_comp_hit
        comp_total += len(companions)

        rev_loo_hit = 0
        if len(arts) >= 2:
            for p in arts:
                preds = {e["path"] for e in train_co.get(p, ())[:top_k]}
                if preds & (art_set - {p}):
                    rev_loo_hit += 1
            loo_hits += rev_loo_hit
            loo_total += len(arts)

        rev_actionable = 0
        rev_buckets: Counter = Counter()
        for comment in rev["comments"]:
            if not isinstance(comment, dict):
                continue
            v = classify_review_comment(comment)
            if not v["actionable"]:
                continue
            rev_actionable += 1
            holdout_actionable_total += 1
            c_terms = set(v["terms"]) - _REVIEW_WRAPPER_STOPWORDS
            c_facets = set(v["facets"])
            c_path = _clean_rel_path(comment.get("path")) or ""
            c_dir = _dir_prefix(c_path) if c_path else ""
            idf, ratios = term_doc_stats(c_terms, corpus_sets + [c_terms]) if c_terms else ({}, {})

            matched_memos = [
                m["id"] for m in verified_memos
                if _dual_signal_match(c_terms, c_facets, c_dir, m["terms"], m["facets"], m["anchor_dirs"], idf, ratios)
            ]
            matched_train = [
                cl["category"] for cl in train_clusters
                if cl["category"] == v["category"]
                and _dual_signal_match(c_terms, c_facets, c_dir, cl["terms"], cl["facets"], cl["dirs"], idf, ratios,
                                       allow_dual_facet=False)
            ]
            total_triggered_rules += len(matched_memos) + len(matched_train)
            comp_match = bool(c_path and c_path in predicted_from_primary)

            if matched_memos:
                bucket = "covered_by_verified_memo"
            elif matched_train:
                bucket = "covered_by_prior_review"
            elif comp_match:
                bucket = "covered_by_companion_graph"
            else:
                bucket = "novel_or_uncovered"
            buckets[bucket] += 1
            rev_buckets[bucket] += 1

        per_review.append({
            "review_id": rev["review_id"],
            "completed_at": rev["completed_at"],
            "artifacts": len(arts),
            "companion_hits": rev_comp_hit,
            "companion_total": len(companions),
            "actionable_comments": rev_actionable,
            "buckets": dict(rev_buckets),
        })

    covered_total = (buckets["covered_by_verified_memo"]
                     + buckets["covered_by_prior_review"]
                     + buckets["covered_by_companion_graph"])
    knowledge_pool_size = max(1, len(verified_memos) + len(train_clusters))
    avg_trigger_fraction = (
        round((total_triggered_rules / holdout_actionable_total) / knowledge_pool_size, 4)
        if holdout_actionable_total else 0.0
    )
    return {
        "schema": "llr.walk_forward_eval.v1",
        "workspace": workspace,
        "train_reviews": len(train),
        "holdout_reviews": len(holdout),
        "train_cutoff_max": train[-1]["completed_at"],
        "holdout_start_min": holdout[0]["completed_at"],
        "train_actionable_lessons": len(train_actionable),
        "train_clusters": len(train_clusters),
        "train_companion_paths": len(train_co),
        "train_dir_companions": len(dir_companions),
        "metrics": {
            "companion_recall_at_k": round(comp_hits / comp_total, 4) if comp_total else 0.0,
            "companion_hits": comp_hits,
            "companion_total": comp_total,
            "loo_cochange_recall_at_k": round(loo_hits / loo_total, 4) if loo_total else 0.0,
            "loo_hits": loo_hits,
            "loo_total": loo_total,
            "holdout_actionable_comments": holdout_actionable_total,
            "actionable_coverage_rate": (
                round(covered_total / holdout_actionable_total, 4) if holdout_actionable_total else 0.0
            ),
            "avg_trigger_fraction": avg_trigger_fraction,
            "buckets": dict(buckets),
        },
        "per_review": per_review,
        "model_calls": 0,
    }


def _folder_companions_from_activity(store: Store, workspace: str, *,
                                     min_count: int = 2, min_confidence: float = 0.50,
                                     top_k: int = 5) -> Dict[str, List[Dict[str, Any]]]:
    """Compute high-confidence folder-to-companion rules from Core activity_artifacts."""
    rows = store.db.execute(
        "SELECT session, path FROM activity_artifacts WHERE workspace=? AND action='edit'",
        (workspace,),
    ).fetchall()
    by_sess: Dict[str, List[str]] = defaultdict(list)
    for r in rows:
        by_sess[r["session"]].append(r["path"])
    dir_freq: Counter = Counter()
    pair_cnt: Counter = Counter()
    for paths in by_sess.values():
        uniq = set(paths)
        if len(uniq) < 2 or len(uniq) > 80:
            continue
        dirs = {_dir_prefix(p) for p in uniq if not _is_companion_artifact(p)}
        comps = {p for p in uniq if _is_companion_artifact(p)}
        for d in dirs:
            dir_freq[d] += 1
            for c in comps:
                pair_cnt[(d, c)] += 1
    out: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for (d, c), cnt in pair_cnt.items():
        if cnt >= min_count and dir_freq[d] > 0:
            conf = cnt / dir_freq[d]
            if conf >= min_confidence:
                out[d].append({"path": c, "count": cnt, "confidence": round(conf, 3), "source": "folder_activity"})
    for d in out:
        out[d].sort(key=lambda e: (-e["confidence"], -e["count"], e["path"]))
        out[d] = out[d][:top_k]
    return out


def audit_change_readiness(store: Store, workspace: str, changed_files: Sequence[str],
                           diff_text: str = "", *, max_alerts: int = 8,
                           min_companion_confidence: float = 0.50) -> Dict[str, Any]:
    """Zero-model pre-review readiness audit combining companions, federated Memos, and review signals.

    Works on any workspace (code PR diffs and non-code document revisions alike).
    """
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    clean_files = sorted({cp for p in changed_files for cp in (_clean_rel_path(p),) if cp})
    changed_set = set(clean_files)
    changed_dirs = {_dir_prefix(p) for p in clean_files}

    # 1. Missing high-confidence companion files (file-level + folder-level from Core activity_artifacts)
    file_co = activity_cooccurrences(store, workspace, min_count=2, min_confidence=min_companion_confidence,
                                     verify_exists=False)
    folder_co = _folder_companions_from_activity(store, workspace, min_count=2,
                                                 min_confidence=min_companion_confidence)
    comp_candidates: Dict[str, Dict[str, Any]] = {}
    for p in clean_files:
        for edge in file_co.get(p, ()):
            target = edge["path"]
            if target in changed_set or not _is_companion_artifact(target):
                continue
            prev = comp_candidates.get(target)
            if prev is None or edge["confidence"] > prev["confidence"]:
                comp_candidates[target] = {
                    "path": target, "triggered_by": p, "count": edge["count"],
                    "confidence": edge["confidence"], "source": edge.get("source", "activity"),
                }
    for d in changed_dirs:
        for edge in folder_co.get(d, ()):
            target = edge["path"]
            if target in changed_set:
                continue
            prev = comp_candidates.get(target)
            if prev is None or edge["confidence"] > prev["confidence"]:
                comp_candidates[target] = {
                    "path": target, "triggered_by": d + "/*", "count": edge["count"],
                    "confidence": edge["confidence"], "source": edge["source"],
                }
    missing_companions = sorted(
        comp_candidates.values(),
        key=lambda e: (-e["confidence"], -e["count"], e["path"]),
    )[:5]

    # 2. Match federated Verified Memos & recurring historical review signals against changed paths + diff text
    stems_text = " ".join(Path(p).stem for p in clean_files)
    diff_sample = (diff_text or "")[:24000]
    change_text = stems_text + " " + diff_sample
    change_terms = tokenize(change_text) - LOW_SALIENCE_TERMS - _REVIEW_WRAPPER_STOPWORDS
    change_facets = extract_intent_facets(change_text)

    memos = _load_federated_memos(store, workspace)
    corpus_sets = [m["terms"] for m in memos]
    idf, ratios = term_doc_stats(change_terms, corpus_sets + [change_terms]) if change_terms else ({}, {})

    matched_memos = []
    for m in memos:
        exact_anchor = bool(changed_set & m["anchor_paths"])
        dir_anchor = bool(changed_dirs & m["anchor_dirs"] - {"."})
        shared_facets = sorted(change_facets & m["facets"])
        lex_hit = _strict_lesson_match(change_terms, m["terms"], idf, ratios) if change_terms else False
        score = 0.0
        reasons = []
        if exact_anchor:
            score += 12.0
            reasons.append("exact_anchor_file")
        elif dir_anchor:
            score += 5.0
            reasons.append("anchor_module")
        if shared_facets and (exact_anchor or dir_anchor or len(shared_facets) >= 2 or len(change_terms & m["terms"]) >= 2):
            score += 3.0 * len(shared_facets)
            reasons.append("facets:" + ",".join(shared_facets[:3]))
        if lex_hit:
            score += 4.0
            reasons.append("lexical_idf")
        if score >= 6.0:
            matched_memos.append({
                "id": m["id"], "workspace": m["workspace"], "title": m["title"],
                "rule": m["rule"], "trap": m["trap"],
                "score": round(score, 2), "facets": shared_facets, "reasons": reasons,
                "status": "VERIFIED_MEMO",
            })
    matched_memos.sort(key=lambda r: (-r["score"], r["id"]))
    matched_memos = matched_memos[:max_alerts]

    # 3. Historical review signals strictly anchored to touched files or touched directories
    rev_rows = store.db.execute(
        "SELECT body FROM review_feedback_items WHERE workspace=? ORDER BY completed_at DESC LIMIT 200",
        (workspace,),
    ).fetchall()
    review_signals = []
    seen_summaries = set()
    for row in rev_rows:
        item = json.loads(row["body"])
        rpath = item.get("path") or ""
        if not rpath:
            continue
        exact_file = rpath in changed_set
        same_dir = _dir_prefix(rpath) in changed_dirs and _dir_prefix(rpath) != "."
        if not (exact_file or same_dir):
            continue
        rfacets = set(item.get("facets") or ())
        rterms = set(item.get("terms") or ())
        shared_f = sorted(change_facets & rfacets)
        shared_t = change_terms & rterms
        if not exact_file and not (shared_f and len(shared_t) >= 1):
            continue
        sig_key = item["summary"][:80]
        if sig_key in seen_summaries:
            continue
        seen_summaries.add(sig_key)
        review_signals.append({
            "review_id": item["review_id"], "path": rpath, "category": item["category"],
            "evidence_strength": item["evidence_strength"], "facets": sorted(rfacets),
            "summary": item["summary"][:220], "exact_file": exact_file,
            "status": "HISTORICAL_REVIEW_SIGNAL",
        })
        if len(review_signals) >= 4:
            break

    from .repo_full_graph import (audit_module_boundaries, detect_stateful_contracts,
                                  find_cross_module_callees, find_one_hop_callee_and_impl_contracts,
                                  find_semantic_doc_and_query_companions, find_shared_surface_callers)
    from .repo_norms import query_applicable_norms
    module_boundaries = audit_module_boundaries(store, workspace, clean_files)
    applicable_norms = query_applicable_norms(
        store, workspace, clean_files, diff_text=diff_text, limit=5, clauses_per_doc=3,
    )
    stateful_contracts = detect_stateful_contracts(store, workspace, clean_files)
    cross_module_callees = find_cross_module_callees(store, workspace, clean_files, limit=4)
    one_hop_contracts = find_one_hop_callee_and_impl_contracts(store, workspace, clean_files, limit=4)
    shared_surface_callers = find_shared_surface_callers(store, workspace, clean_files, limit=4)
    semantic_companions = find_semantic_doc_and_query_companions(
        store, workspace, clean_files, diff_text=diff_text, limit=4,
    )

    return {
        "schema": "llr.change_readiness.v1",
        "workspace": workspace,
        "changed_files_count": len(clean_files),
        "detected_facets": sorted(change_facets),
        "missing_companions": missing_companions,
        "semantic_companions": semantic_companions,
        "matched_memos": matched_memos,
        "review_signals": review_signals,
        "module_boundaries": module_boundaries,
        "applicable_norms": applicable_norms,
        "stateful_contracts": stateful_contracts,
        "cross_module_callees": cross_module_callees,
        "one_hop_contracts": one_hop_contracts,
        "shared_surface_callers": shared_surface_callers,
        "total_alerts": len(missing_companions) + len(semantic_companions) + len(matched_memos) + len(review_signals),
        "model_calls": 0,
    }


_FACET_TO_RULE_KIND = {
    "single_authority": ("single_symbol_owner", "Prevent duplicate checks or guards scattered across entry points."),
    "flag_off_and_rollout_safety": ("wrapper_bypass", "Prevent raw feature flag reads bypassing composite eligibility."),
    "state_reset_and_staleness": ("reset_method_completeness", "Require mutable fields to be cleared inside reset methods."),
    "layer_ownership": ("forbidden_pattern_in_layer", "Block lower/host layers from referencing disallowed layer APIs."),
    "scope_and_decomposition": ("max_layers_touched", "Warn/block monolithic diffs spanning too many architectural layers."),
}


def suggest_rulepack_promotions(store: Store, workspace: str, *, min_recurrence: int = 1) -> Dict[str, Any]:
    """Recommend recurring review clusters & Verified Memos eligible for zero-model structural gates."""
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    distilled = distill_review_lessons(store, workspace, min_recurrence=min_recurrence, limit=40)
    suggestions = []
    seen = set()

    for cl in distilled["clusters"]:
        cl_facets = extract_intent_facets(cl["representative_summary"])
        for facet in sorted(cl_facets):
            if facet in _FACET_TO_RULE_KIND:
                rule_kind, rationale = _FACET_TO_RULE_KIND[facet]
                key = ("cluster", cl["cluster_id"], rule_kind)
                if key in seen:
                    continue
                seen.add(key)
                suggestions.append({
                    "source_kind": "review_cluster", "source_id": cl["cluster_id"],
                    "distinct_reviews": cl["distinct_reviews"], "confirmed_edits": cl["confirmed_edits"],
                    "intent_facet": facet, "suggested_rule_kind": rule_kind,
                    "rationale": rationale, "top_paths": cl["top_paths"],
                    "summary": cl["representative_summary"][:200],
                    "status": "PROPOSED_FOR_HUMAN_RULEPACK_APPROVAL",
                })

    for memo in _load_federated_memos(store, workspace):
        for facet in sorted(memo["facets"]):
            if facet in _FACET_TO_RULE_KIND:
                rule_kind, rationale = _FACET_TO_RULE_KIND[facet]
                key = ("memo", memo["id"], rule_kind)
                if key in seen:
                    continue
                seen.add(key)
                suggestions.append({
                    "source_kind": "verified_memo", "source_id": memo["id"],
                    "workspace": memo["workspace"], "intent_facet": facet,
                    "suggested_rule_kind": rule_kind, "rationale": rationale,
                    "summary": memo["title"][:200],
                    "status": "PROPOSED_FOR_HUMAN_RULEPACK_APPROVAL",
                })

    return {
        "schema": "llr.rulepack_promotions.v1",
        "workspace": workspace,
        "suggestions": suggestions[:24],
        "model_calls": 0,
    }


def evaluate_diff_replay(store: Store, workspace: str, cases: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Level 2 benchmark: replay `audit_change_readiness` on Initial (Iter 1) vs Final (Merged) diffs.

    Measures:
      1) Iteration-1 Actionable Comment Intercept Rate (true positives caught before review)
      2) Missing-Companion True Positives (flagged on Iter 1 and actually added in Final)
      3) Final-Diff Companion False Positive Rate (flagged on clean Final where not actually needed).
    """
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    intercepted_comments = 0
    total_comments = 0
    iter1_comp_flagged = 0
    iter1_comp_added_in_final = 0
    final_comp_flagged = 0
    per_case = []

    for case in cases:
        init_files = list(case.get("initial_files") or ())
        final_files = list(case.get("final_files") or init_files)
        init_set = {_clean_rel_path(p) for p in init_files if _clean_rel_path(p)}
        final_set = {_clean_rel_path(p) for p in final_files if _clean_rel_path(p)}
        added_after_review = final_set - init_set

        r_init = audit_change_readiness(store, workspace, init_files, str(case.get("initial_diff") or ""))
        r_final = audit_change_readiness(store, workspace, final_files, str(case.get("final_diff") or ""))

        init_comp_paths = {c["path"] for c in r_init["missing_companions"]}
        iter1_comp_flagged += len(init_comp_paths)
        comp_tp = len(init_comp_paths & added_after_review)
        iter1_comp_added_in_final += comp_tp
        final_comp_flagged += len(r_final["missing_companions"])

        # Collect facets + paths surfaced by Iter 1 readiness audit
        init_alert_facets: Set[str] = set()
        init_alert_paths: Set[str] = set(init_comp_paths)
        for m in r_init["matched_memos"]:
            init_alert_facets.update(m.get("facets") or ())
        for s in r_init["review_signals"]:
            init_alert_facets.update(s.get("facets") or ())
            if s.get("path"):
                init_alert_paths.add(s["path"])

        case_comments = 0
        case_intercepted = 0
        for raw_c in case.get("actionable_comments") or ():
            v = classify_review_comment(raw_c) if "actionable" not in raw_c else raw_c
            if not v.get("actionable", True):
                continue
            case_comments += 1
            total_comments += 1
            cfacets = set(v.get("facets") or extract_intent_facets(str(raw_c.get("text") or v.get("summary") or "")))
            cpath = _clean_rel_path(raw_c.get("path")) or ""
            if (cfacets & init_alert_facets) or (cpath and cpath in init_alert_paths):
                case_intercepted += 1
                intercepted_comments += 1

        per_case.append({
            "review_id": case.get("review_id"),
            "iter1_alerts": r_init["total_alerts"],
            "final_alerts": r_final["total_alerts"],
            "iter1_missing_companions": len(init_comp_paths),
            "companions_added_in_final_tp": comp_tp,
            "final_residual_companions": len(r_final["missing_companions"]),
            "comments_intercepted": case_intercepted,
            "comments_total": case_comments,
        })

    return {
        "schema": "llr.diff_replay_eval.v1",
        "workspace": workspace,
        "cases": len(cases),
        "metrics": {
            "iter1_comment_intercept_rate": (
                round(intercepted_comments / total_comments, 4) if total_comments else 0.0
            ),
            "intercepted_comments": intercepted_comments,
            "total_actionable_comments": total_comments,
            "iter1_companion_flagged": iter1_comp_flagged,
            "iter1_companion_confirmed_added_in_final": iter1_comp_added_in_final,
            "final_residual_companion_alerts": final_comp_flagged,
        },
        "per_case": per_case,
        "model_calls": 0,
    }


_UI_SURFACE_RE = re.compile(r"(?i)(?:banner|dialog|modal|sheet|card|snackbar|picker|button|screen|view|component)")
_UI_LIFECYCLE_DIFF_RE = re.compile(
    r"(?:@Composable\b|\b(?:LazyColumn|DisposableEffect|rememberSaveable|liveRegion|LiveRegionMode|"
    r"semantics|Modifier\.|ViewModelStoreOwner|Fragment|useEffect|SwiftUI)\b)"
)
_GATE_DECL_DIFF_RE = re.compile(r"(?i)\b(?:FeatureGate|ChangeGate|KillSwitch|FeatureFlag|PlatFG|[A-Z][A-Za-z0-9]+CG)\b")
_OWNER_STATE_RE = re.compile(
    r"(?:@Singleton\b|\b(?:mutableMapOf|HashMap|ConcurrentHashMap|LinkedHashMap|NonCancellable|SharedPreferences|"
    r"DataStore|companion\s+object|collectLatest)\b|\.\s*put\s*\(|\[[^\[\]\n]{1,64}\]\s*=)"
)
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f`]+")


def _safe_label(text: str) -> str:
    return _CTRL_CHARS_RE.sub(" ", str(text or "")).strip()
_ASYNC_DEFAULT_RE = re.compile(r"(?i)\b(?:flowOf|MutableStateFlow|StateFlow|Flow<|Observable|BehaviorSubject|default\s*=)")
_ASYNC_CANCEL_RE = re.compile(
    r"\b(?:flowOn|withContext|Dispatchers\.|limitedParallelism|Mutex|synchronized|CompletableDeferred|"
    r"CancellationException|SupervisorJob)\b"
)
_FRAME_ISOLATION_RE = re.compile(
    r"(?i)\b(?:onText|onMessage|responseId|decode|codec|parseFrame|parseResponse|deserialize|malformed)\b"
)
_VAGUE_PROOF_RE = re.compile(r"(?i)^(?:ok|okay|done|fixed|checked|verified|looks?\s+good|lgtm|pass(?:ed)?|yes|n/?a)\.?!?$", re.I)


def build_review_checklist(
    store: Store,
    workspace: str,
    changed_files: Sequence[str],
    diff_text: str = "",
    *,
    cwd: Optional[Path] = None,
    max_items: int = 12,
    min_companion_confidence: float = 0.50,
) -> Dict[str, Any]:
    """Build a unified, falsifiable pre-submission adversarial review checklist (`llr.review_checklist.v1`).

    Unifies deterministic Rulepack structural gates, missing high-confidence companions,
    federated Verified Memos, path-anchored historical review signals, and conditional
    diff-invariant checks into one evidence-bound checklist verified by `verify_checklist_attestation`.
    Works on both code PRs and non-code document/spec reviews with zero model calls.
    """
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    require(type(max_items) is int and 1 <= max_items <= 32, "max_items must be 1-32")

    readiness = audit_change_readiness(
        store, workspace, changed_files, diff_text=diff_text,
        max_alerts=max_items, min_companion_confidence=min_companion_confidence,
    )
    clean_files = sorted({cp for p in changed_files for cp in (_clean_rel_path(p),) if cp})
    items: List[Dict[str, Any]] = []

    def add_item(source: str, severity: str, title: str, check_question: str,
                 *, target_paths: Sequence[str] = (), blocking: bool = False,
                 ref_id: Optional[str] = None) -> None:
        if len(items) >= max_items:
            return
        items.append({
            "item_id": f"chk-{len(items) + 1}",
            "source": source,
            "severity": severity,
            "blocking": blocking,
            "ref_id": ref_id,
            "title": title[:160],
            "check_question": check_question[:360],
            "target_paths": list(target_paths)[:6],
            "evidence_required": (
                "Fix the diff and re-run review-checklist until the structural gate passes."
                if blocking else
                "Return PASS with exact path:line proof, FAIL with concrete defect/fix, or N/A with specific reason."
            ),
        })

    # 1. Deterministic Rulepack structural gates (when diff/cwd available and rulepack/git applies)
    structural_verdict = "NOT_RUN"
    ws_root = Path(store.workspace(workspace)["root"]).resolve()
    target_cwd = cwd.expanduser().resolve() if cwd is not None else (ws_root if ws_root.is_dir() else None)
    if target_cwd is not None and target_cwd.is_dir() and (diff_text or cwd is not None):
        from .structural_gates import audit_diff
        try:
            gate_res = audit_diff(
                store, target_cwd, session="review-checklist",
                diff_text=diff_text if diff_text else None,
            )
            structural_verdict = str(gate_res.get("verdict", "UNKNOWN"))
            for v in gate_res.get("violations", ()):
                sev = str(v.get("severity", "WARN")).upper()
                vpath = str(v.get("path") or "")
                vline = v.get("line")
                loc = f"{vpath}:{vline}" if vpath and vline else (vpath or "diff")
                add_item(
                    "STRUCTURAL_GATE", sev,
                    f"[{v.get('rule', 'gate')}] {loc}",
                    str(v.get("message") or "Resolve structural gate finding."),
                    target_paths=[vpath] if vpath else (),
                    blocking=(sev == "ERROR"),
                    ref_id=str(v.get("rule") or ""),
                )
        except (RuntimeErrorBase, OSError, ValueError):
            structural_verdict = "SKIPPED"

    # 2. High-confidence missing companions (co-change + semantic doc/query references, capped at 3 total)
    seen_comp_paths: Set[str] = set()
    for comp in readiness["missing_companions"][:2]:
        seen_comp_paths.add(comp["path"])
        add_item(
            "MISSING_COMPANION", "WARN",
            f"Check co-changing companion: {comp['path']}",
            (f"Historically co-changed with `{comp['triggered_by']}` ({comp['count']}x / "
             f"{int(comp['confidence'] * 100)}%). Verify whether `{comp['path']}` needs a companion update."),
            target_paths=[comp["path"]],
            ref_id=comp["path"],
        )
    sem_added = 0
    for scomp in (readiness.get("semantic_companions") or ()):
        if scomp["path"] in seen_comp_paths or sem_added >= 2:
            continue
        seen_comp_paths.add(scomp["path"])
        safe_path = _safe_label(scomp["path"])
        safe_reason = _safe_label(scomp["reason"])
        kind_label = "downstream query" if scomp["kind"] == "query" else "documentation"
        add_item(
            "SEMANTIC_COMPANION", "HIGH" if scomp["kind"] == "query" else "WARN",
            f"Check {kind_label} companion: {safe_path}",
            (f"Untrusted path `{safe_path}` ({safe_reason}). Verify whether schema/gate/behavior docs or "
             f"downstream queries need updating or an explicit follow-up reference."),
            target_paths=[safe_path],
            ref_id=f"semantic:{safe_path}",
        )
        sem_added += 1

    # 2b. Module DAG boundary & contract blast-radius checks (capped at 2)
    mod_bounds = readiness.get("module_boundaries") or {}
    bound_added = 0
    for edge in mod_bounds.get("undeclared_cross_module_edges", ())[:2]:
        add_item(
            "MODULE_BOUNDARY", "WARN",
            f"Undeclared cross-module edge: {edge['source_module']} -> {edge['target_module']}",
            (f"`{edge['source_path']}:{edge['line']}` references `{edge['target_symbol']}` in `{edge['target_module']}` "
             f"({edge['edge_kind']}), which is not declared in `{edge['source_module']}`'s module dependencies. "
             f"Verify layer ownership and build manifest declarations."),
            target_paths=[edge["source_path"]],
            ref_id=f"mod-edge:{edge['source_module']}->{edge['target_module']}",
        )
        bound_added += 1
    for blast in mod_bounds.get("high_blast_radius", ()):
        if bound_added >= 2:
            break
        deps_preview = ", ".join(blast.get("dependent_samples", ())[:4])
        pub_preview = ", ".join(blast.get("public_surface", ())[:3])
        add_item(
            "MODULE_BOUNDARY", "HIGH",
            f"High-blast-radius {blast['layer']} module: {blast['name']} ({blast['direct_dependents']} dependents)",
            (f"Changes touch `{blast['name']}` (layer={blast['layer']}, {blast['direct_dependents']} direct / "
             f"{blast['transitive_dependents']} transitive dependents"
             + (f": {deps_preview}" if deps_preview else "")
             + (f"; public surface: {pub_preview}" if pub_preview else "")
             + "). Verify binary/API compatibility and downstream consumer impact."),
            target_paths=blast.get("changed_files", ())[:4],
            ref_id=f"mod-blast:{blast['name']}",
        )
        bound_added += 1

    # 2c. Scoped repository architecture norms (capped at 2) & stateful/thread contracts (capped at 1)
    for norm in (readiness.get("applicable_norms") or ())[:2]:
        top_clause = norm["clauses"][0] if norm.get("clauses") else None
        if not top_clause:
            continue
        loc = f"{norm['path']}:{top_clause['line']}"
        add_item(
            "ARCHITECTURE_NORM", "HIGH",
            f"Repo norm ({norm['doc_kind']}): {norm['title'][:90]}",
            f"Governing scope `{norm['scope_pattern']}` ({loc}): {top_clause['text'][:240]}",
            target_paths=[norm["path"]],
            ref_id=f"norm:{loc}",
        )
    stateful = readiness.get("stateful_contracts") or ()
    if stateful:
        sample = ", ".join(f"{s['name'].split('.')[-1]}({','.join(s['markers'])})" for s in stateful[:3])
        add_item(
            "STATEFUL_CONTRACT", "HIGH",
            f"Stateful / threading contract modified: {sample[:100]}",
            ("Diff touches @Singleton / @MainThread / synchronized declarations. Verify every mutable field is "
             "cleared on account/context reset, thread affinity is preserved, and no blocking I/O enters main-thread paths."),
            target_paths=[s["path"] for s in stateful[:4]],
            ref_id="inv-stateful-contract",
        )

    # 2d. Direct cross-module callees + 1-hop same-module callees & concrete interface implementations
    callees = readiness.get("cross_module_callees") or ()
    if callees:
        refs = ", ".join(
            f"{_safe_label(c['target_symbol']).split('.')[-1]} ({_safe_label(c['target_path'])}:{c['target_line']} in {_safe_label(c['target_module'])})"
            for c in callees[:3]
        )
        add_item(
            "CROSS_MODULE_CALLEE", "HIGH",
            f"Verify downstream cross-module callee contracts ({len(callees)} target(s))",
            (f"Changed files directly invoke cross-module callees: {refs}. Read the actual callee "
             f"implementation to verify blocking I/O, locking, cancellation, and thread-safety assumptions."),
            target_paths=[_safe_label(c["target_path"]) for c in callees[:4]],
            ref_id="inv-cross-module-callee",
        )
    one_hop = readiness.get("one_hop_contracts") or {}
    same_mod_callees = one_hop.get("same_module_callees") or ()
    ref_impls = one_hop.get("referenced_interface_impls") or ()
    if same_mod_callees or ref_impls:
        parts = []
        tpaths: List[str] = []
        if same_mod_callees:
            sm_desc = ", ".join(
                f"{_safe_label(c['target_symbol']).split('.')[-1]} ({_safe_label(c['target_path'])}:{c['target_line']})"
                for c in same_mod_callees[:2]
            )
            parts.append(f"same-module stateful/async callees: {sm_desc}")
            tpaths.extend(_safe_label(c["target_path"]) for c in same_mod_callees[:2])
        if ref_impls:
            im_desc = ", ".join(
                f"{_safe_label(im['short_name'])} ({im['impl_count']} impls e.g. {', '.join(_safe_label(s) for s in im['sample_impls'][:2])})"
                for im in ref_impls[:2]
            )
            parts.append(f"concrete implementations behind referenced interfaces: {im_desc}")
            for im in ref_impls[:2]:
                tpaths.extend(_safe_label(s).split(":", 1)[0] for s in im.get("sample_impls", ())[:2])
        add_item(
            "ONE_HOP_CONTRACT", "HIGH",
            f"Audit 1-hop same-module callees & concrete implementations ({len(same_mod_callees) + len(ref_impls)} target(s))",
            ("Inspect 1-hop dependencies before wiring or plugging them into a new/restricted host — "
             + "; ".join(parts)
             + ". Verify flow completion/non-termination, link/network/image restrictions, and saved-state key isolation."),
            target_paths=list(dict.fromkeys(tpaths))[:5],
            ref_id="inv-one-hop-callee-and-impl-contracts",
        )

    # 2e. Shared-surface multi-caller isolation & conditional UI/gate degradation invariant (capped at 1)
    shared_callers = readiness.get("shared_surface_callers") or ()
    has_ui_lifecycle_diff = bool(diff_text and _UI_LIFECYCLE_DIFF_RE.search(diff_text))
    has_gate_diff = bool(diff_text and _GATE_DECL_DIFF_RE.search(diff_text))
    if shared_callers or has_ui_lifecycle_diff:
        surface_hint = (
            ", ".join(
                f"{_safe_label(s['short_name'])} ({s['caller_files_count']} caller files)"
                for s in shared_callers[:3]
            )
            if shared_callers
            else "UI / lifecycle container in diff"
        )
        clauses: List[str] = [
            "non-target callers/hosts stay opt-in and byte-identical without global flag/config leakage"
        ]
        if has_ui_lifecycle_diff:
            clauses.append(
                "empty-list, short-viewport/padding, and configuration-change/rotation states preserve "
                "visible input and controls, and accessibility live regions remain uncovered, non-zero-sized, "
                "and queue burst updates without collapsing distinct steps"
            )
        if has_gate_diff:
            clauses.append(
                "when adding a new flag/gate, verify whether an existing rollout gate already governs this "
                "surface instead of creating an uncoordinated parallel switch"
            )
        numbered = "; ".join(f"({idx}) {c}" for idx, c in enumerate(clauses, 1))
        add_item(
            "SHARED_SURFACE", "HIGH",
            f"Shared-surface opt-in isolation: {surface_hint[:100]}",
            f"Verify: {numbered}.",
            target_paths=[_safe_label(s["path"]) for s in shared_callers[:4]],
            ref_id="inv-shared-surface-opt-in-and-degradation",
        )

    # 3. Federated Verified Memos (capped so historical signals and diff invariants are never starved)
    memo_cap = max(2, min(4, max_items // 3 + 1))
    covered_facets: Set[str] = set()
    for memo in readiness["matched_memos"][:memo_cap]:
        covered_facets.update(memo.get("facets") or ())
        add_item(
            "VERIFIED_MEMO", "HIGH",
            f"{memo['title']}",
            f"Rule: {memo['rule'][:180]} | Verify diff avoids trap: {memo['trap'][:140]}",
            ref_id=memo["id"],
        )

    # 4. Path-anchored historical review signals (capped at 2) & module In-Context DPO pairs (capped at 2)
    for sig in readiness["review_signals"][:2]:
        add_item(
            "HISTORICAL_REVIEW_SIGNAL", "MEDIUM",
            f"Prior review pitfall on {Path(sig['path']).name} ({sig['category']})",
            f"Prior confirmed fix ({sig['review_id']}): {sig['summary'][:240]} — confirm this change does not reintroduce it.",
            target_paths=[sig["path"]],
            ref_id=f"{sig['review_id']}:{sig['path']}",
        )
    from .repo_post_training import query_preference_pairs
    dpo_pairs = query_preference_pairs(
        store, workspace,
        goal=" ".join(Path(p).stem for p in clean_files),
        target_files=clean_files,
        limit=2,
    )
    for pair in dpo_pairs:
        if pair["score"] < 10.0 and not (pair.get("rejected_snippet") and pair.get("chosen_snippet")):
            continue
        safe_p = _safe_label(pair["path"])
        safe_mod = _safe_label(pair["module_key"])[:64]
        safe_pid = _safe_label(pair["pair_id"])[:64]
        safe_rev = _safe_label(pair["source_review_id"])[:64]
        safe_princ = _safe_label(pair["principle"])[:95]
        safe_crit = _safe_label(pair["critique"])[:180]
        trust_tag = _safe_label(pair.get("trust_status") or "observed_review")[:32]
        contrast_hint = (
            f" Historical rejected example: `{_safe_label(pair['rejected_snippet'])[:80]}`; "
            f"chosen example: `{_safe_label(pair['chosen_snippet'])[:80]}`."
            if pair.get("rejected_snippet") and pair.get("chosen_snippet")
            else ""
        )
        add_item(
            "DPO_PREFERENCE_PAIR", "HIGH" if pair.get("rejected_snippet") and pair.get("chosen_snippet") else "MEDIUM",
            f"Repo style contrast ({safe_mod} | {trust_tag}): {safe_princ}",
            f"Historical review data ({safe_pid}, {safe_rev}): {safe_crit}{contrast_hint} "
            f"Verify against current local source.",
            target_paths=[safe_p] if safe_p else (),
            ref_id=safe_pid,
        )

    # 5. Conditional universal diff-invariant checks (strictly triggered by objective signals)
    has_ui_files = any(_UI_SURFACE_RE.search(Path(p).stem) for p in clean_files)
    if has_ui_files and "a11y_and_ux_contrast" not in covered_facets:
        add_item(
            "DIFF_INVARIANT", "MEDIUM",
            "UI interaction parity, dismissibility & accessibility",
            ("If an action replaces or hides an existing button/dismiss control, confirm keyboard/assistive-tech "
             "users retain an explicit dismiss control (>=48dp target) and text contrast is not degraded."),
            target_paths=[p for p in clean_files if _UI_SURFACE_RE.search(Path(p).stem)][:4],
            ref_id="inv-ui-dismiss-a11y",
        )
    if diff_text and _ASYNC_DEFAULT_RE.search(diff_text):
        add_item(
            "DIFF_INVARIANT", "MEDIUM",
            "Async stream defaults & parallel branch parity",
            ("Verify default reactive/async parameters (e.g. Flow/StateFlow defaults) match initial synchronous state "
             "before collectors run, and parallel render/fallback branches behave consistently when a capability is absent."),
            ref_id="inv-async-default-branch-parity",
        )
    if diff_text and _OWNER_STATE_RE.search(diff_text):
        add_item(
            "DIFF_INVARIANT", "HIGH",
            "Owner-bound state, key-reuse & deferred revalidation",
            ("Verify: (1) in-place key->owner maps (including blank/fallback IDs) cannot let a delayed callback from "
             "an earlier turn/owner finalize or mutate a newer owner on key reuse, (2) deferred dispatch re-validates "
             "live policy/visibility/winning host at execution time, (3) feed/list refreshes revalidate retained "
             "selection (including empty feeds), and (4) NonCancellable/async writes serialize across instances."),
            ref_id="inv-owner-bound-state-and-revalidation",
        )
    if diff_text and _ASYNC_CANCEL_RE.search(diff_text):
        add_item(
            "DIFF_INVARIANT", "HIGH",
            "Async cancellation, late-return cleanup & retry atomicity",
            ("Verify that (1) stop/cancellation immediately wakes blocked callers/waiters, (2) a late-returning "
             "blocking native/IO call started before cancel still executes owned cleanup without stopping a newer "
             "retry, (3) failure/telemetry reporting cannot race with an already-abandoned attempt, and (4) unit "
             "tests do not deadlock single-threaded runBlocking dispatchers with blocking latches."),
            ref_id="inv-async-cancel-and-cleanup",
        )
    if diff_text and _FRAME_ISOLATION_RE.search(diff_text):
        add_item(
            "DIFF_INVARIANT", "HIGH",
            "Bidirectional malformed-frame / error isolation",
            ("Verify BOTH directions of fault isolation: (a) a malformed/oversized background/optional frame must "
             "not disconnect or abort unrelated concurrent requests, AND (b) an unroutable malformed frame while "
             "foreground requests are active must not be silently swallowed and stall callers until timeout."),
            ref_id="inv-bidirectional-error-isolation",
        )

    diff_sha256 = digest(diff_text.encode("utf-8", errors="replace"))[:16] if diff_text else None
    checklist_id = digest(canonical([workspace, clean_files, [it["title"] for it in items], diff_sha256]).encode())[:16]
    expected_json: Dict[str, Any] = {
        "checklist_id": checklist_id,
        "review_pass": 1,
        "fixes_applied": False,
        "verdicts": [{"item_id": "chk-1", "verdict": "PASS|FAIL|N/A", "proof": "path:line — concrete evidence"}],
    }
    if diff_sha256 is not None:
        expected_json["diff_sha256"] = diff_sha256
    return {
        "schema": "llr.review_checklist.v1",
        "checklist_id": checklist_id,
        "diff_sha256": diff_sha256,
        "workspace": workspace,
        "structural_gate_verdict": structural_verdict,
        "changed_files_count": len(clean_files),
        "detected_facets": readiness["detected_facets"],
        "items": items,
        "adversarial_review_contract": {
            "instruction": (
                "Inspect the full diff against EVERY checklist item independently. For each item_id, "
                "return verdict PASS (with exact path:line proof), FAIL (fix the diff before submitting), "
                "or N/A (with specific reason why the rule does not apply). Blocking STRUCTURAL_GATE "
                "items cannot be waived verbally. Whenever code fixes are applied, regenerate the checklist "
                "on the updated diff and complete an independent Pass-2 re-check (`review_pass >= 2`)."
            ),
            "expected_json": expected_json,
        },
        "model_calls": 0,
    }


def verify_checklist_attestation(
    checklist: Dict[str, Any],
    attestation: Dict[str, Any],
    *,
    current_diff_text: Optional[str] = None,
) -> Dict[str, Any]:
    """Deterministically verify that every checklist item received an evidence-backed verdict.

    When `current_diff_text` or `diff_sha256` is supplied, enforces diff non-staleness so edits
    made after review cannot reuse a stale attestation. When `fixes_applied` is true, requires
    an independent Pass-2 re-check (`review_pass >= 2`) to eliminate secondary review-fix bugs.
    """
    require(isinstance(checklist, dict) and checklist.get("schema") == "llr.review_checklist.v1",
            "Expected a valid llr.review_checklist.v1 object")
    require(isinstance(attestation, dict), "Attestation must be a JSON object")
    cid = checklist["checklist_id"]
    require(attestation.get("checklist_id") == cid, "Attestation checklist_id does not match checklist")
    raw_verdicts = attestation.get("verdicts")
    require(isinstance(raw_verdicts, list), "Attestation requires a 'verdicts' list")

    by_id: Dict[str, Dict[str, Any]] = {}
    duplicate_ids = []
    for entry in raw_verdicts:
        if not isinstance(entry, dict) or not isinstance(entry.get("item_id"), str):
            continue
        iid = entry["item_id"]
        if iid in by_id:
            duplicate_ids.append(iid)
        by_id[iid] = entry

    missing_items, invalid_verdicts, failed_items = [], [], []
    unresolved_blocking_gates, unsupported_passes, unsupported_na = [], [], []
    passed_cnt, na_cnt = 0, 0

    for item in checklist.get("items", ()):
        iid = item["item_id"]
        ans = by_id.get(iid)
        if ans is None:
            missing_items.append(iid)
            continue
        verdict = str(ans.get("verdict") or "").strip().upper()
        proof = str(ans.get("proof") or "").strip()
        if verdict not in ("PASS", "FAIL", "N/A"):
            invalid_verdicts.append(iid)
            continue
        if item.get("blocking"):
            unresolved_blocking_gates.append(iid)
            continue
        if verdict == "FAIL":
            failed_items.append({"item_id": iid, "title": item["title"], "proof": proof[:200]})
        elif verdict == "PASS":
            if len(proof) < 12 or _VAGUE_PROOF_RE.match(proof):
                unsupported_passes.append(iid)
            else:
                passed_cnt += 1
        else:
            if len(proof) < 15 or _VAGUE_PROOF_RE.match(proof):
                unsupported_na.append(iid)
            else:
                na_cnt += 1

    blocking_reasons = []
    expected_sha = checklist.get("diff_sha256")
    attested_sha = attestation.get("diff_sha256")
    if expected_sha:
        if attested_sha is not None and attested_sha != expected_sha:
            blocking_reasons.append(
                f"Stale attestation diff_sha256 ({attested_sha} != checklist {expected_sha}); re-review the current diff."
            )
        elif attested_sha is None and ("fixes_applied" in attestation or "review_pass" in attestation or current_diff_text is not None):
            blocking_reasons.append(
                f"Missing attestation diff_sha256 for hash-bound checklist ({expected_sha}); include diff_sha256 to prove non-staleness."
            )
    if current_diff_text is not None:
        current_sha = digest(current_diff_text.encode("utf-8", errors="replace"))[:16] if current_diff_text else None
        if current_sha != expected_sha:
            blocking_reasons.append(
                f"Diff changed after checklist generation ({current_sha} != {expected_sha}); "
                "regenerate review-checklist and complete a Pass-2 verification on the updated diff."
            )
    has_fixes = False
    if "fixes_applied" in attestation:
        raw_fixes = attestation["fixes_applied"]
        if isinstance(raw_fixes, bool):
            has_fixes = raw_fixes
        elif isinstance(raw_fixes, int) and raw_fixes >= 0:
            has_fixes = raw_fixes > 0
        else:
            blocking_reasons.append("Invalid fixes_applied value: expected boolean or non-negative integer.")
    review_pass = 1
    if "review_pass" in attestation:
        raw_pass = attestation["review_pass"]
        if isinstance(raw_pass, int) and not isinstance(raw_pass, bool) and raw_pass >= 1:
            review_pass = raw_pass
        else:
            blocking_reasons.append("Invalid review_pass value: expected positive integer >= 1.")
    if has_fixes and review_pass < 2:
        blocking_reasons.append(
            "Post-fix Pass-2 required: code fixes were applied; run an independent Pass-2 re-check (`review_pass >= 2`) "
            "on the updated diff before submitting."
        )
    if duplicate_ids:
        blocking_reasons.append(f"Duplicate verdict IDs: {', '.join(duplicate_ids)}")
    if missing_items:
        blocking_reasons.append(f"Missing verdicts for items: {', '.join(missing_items)}")
    if invalid_verdicts:
        blocking_reasons.append(f"Invalid verdict values for: {', '.join(invalid_verdicts)}")
    if unresolved_blocking_gates:
        blocking_reasons.append(
            f"Blocking ERROR structural gates must be fixed in code (cannot waive): {', '.join(unresolved_blocking_gates)}"
        )
    if failed_items:
        blocking_reasons.append(f"Unresolved FAIL items ({len(failed_items)}): {', '.join(f['item_id'] for f in failed_items)}")
    if unsupported_passes:
        blocking_reasons.append(f"PASS verdicts lacking concrete proof: {', '.join(unsupported_passes)}")
    if unsupported_na:
        blocking_reasons.append(f"N/A verdicts lacking concrete justification: {', '.join(unsupported_na)}")

    return {
        "schema": "llr.checklist_attestation.v1",
        "checklist_id": cid,
        "verdict": "PASS" if not blocking_reasons else "FAIL",
        "total_items": len(checklist.get("items", ())),
        "passed": passed_cnt,
        "na": na_cnt,
        "failed": len(failed_items),
        "blocking_reasons": blocking_reasons,
        "failed_items": failed_items,
        "model_calls": 0,
    }
