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
from .learning import LOW_SALIENCE_TERMS, load_policy, privacy_key, tokenize
from .privacy import sanitize
from .ranking import compute_cooccurrence, cooccurrence_score, term_doc_stats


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
            "skip_reason": reason, "summary": cleaned[:240], "terms": [],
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
    return {
        "actionable": True, "evidence_strength": strength, "category": category,
        "skip_reason": None, "summary": cleaned, "terms": terms,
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
                "symbols": symbols,
            }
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
                "items": [item],
                "reviews": {item["review_id"]},
                "paths": Counter([item["path"]] if item.get("path") else []),
                "confirmed_edits": 1 if item.get("evidence_strength") == "confirmed_edit" else 0,
            })
        else:
            best_cluster["items"].append(item)
            best_cluster["reviews"].add(item["review_id"])
            best_cluster["term_freq"].update(item_terms)
            if item.get("path"):
                best_cluster["paths"][item["path"]] += 1
            if item.get("evidence_strength") == "confirmed_edit":
                best_cluster["confirmed_edits"] += 1

    for cl in clusters:
        cl["terms"] = _cluster_core_terms(cl)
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
                })
    train_clusters = _cluster_items(train_actionable)

    verified_memos = []
    for row in store.db.execute("SELECT id, body FROM memos WHERE workspace=?", (workspace,)):
        spec = json.loads(row["body"])
        m_terms = tokenize(" ".join((row["id"], spec["title"], spec["when"], spec["rule"], spec["trap"],
                                     " ".join(spec.get("tags", []))))) - LOW_SALIENCE_TERMS - _REVIEW_WRAPPER_STOPWORDS
        verified_memos.append({"id": row["id"], "terms": m_terms})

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
            c_path = _clean_rel_path(comment.get("path")) or ""
            idf, ratios = term_doc_stats(c_terms, corpus_sets + [c_terms]) if c_terms else ({}, {})

            matched_memos = [
                m["id"] for m in verified_memos
                if _strict_lesson_match(c_terms, m["terms"], idf, ratios)
            ]
            matched_train = [
                cl["category"] for cl in train_clusters
                if cl["category"] == v["category"]
                and _strict_lesson_match(c_terms, cl["terms"], idf, ratios)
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
