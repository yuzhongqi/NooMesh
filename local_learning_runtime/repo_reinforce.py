"""V3 Autonomous Progressive PR Reinforcement Loop & Held-Out Merged-PR Convergence Benchmark.

Implements the continuous cognitive spiral:
  1. Chronological 80/20 zero-leakage Train / Held-out Eval PR split.
  2. Progressive PR Case Studies (`repo_pr_studies`): What -> Why Architecture -> Valuable Comments -> Candidate Laws.
  3. Reinforced Engineering Laws (`repo_laws`): HYPOTHESIS -> CORROBORATED -> RUNTIME_VERIFIED (+ REFINED / FALSIFIED).
  4. Objective Held-Out Merged-PR Convergence Benchmark (`repo_benchmark_runs`):
     measures Architecture/Seam Prediction, Pre-Fix Rejected-Code Catch Rate (Recall),
     Final Merged-Code Zero-FP Clean Rate (Precision), and Law Runtime Backing across epochs.
"""

from collections import Counter, defaultdict
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .change_impact import detect_temporal_and_encapsulation_hazards, discover_git_companions
from .core import Store, canonical, digest, identifier, now, require
from .learning import load_policy, privacy_key
from .privacy import sanitize
from .repo_atlas import (
    _RUNTIME_PROBE_KINDS,
    _TIER2_APP_RUNTIME_KINDS,
    _tokenize_text,
    show_repo_atlas,
    sync_repo_atlas,
)
from .repo_post_training import CATEGORY_LABELS_ZH, summarize_review_critique

PR_STUDY_SCHEMA = "llr.repo_pr_study.v1"
REPO_LAW_SCHEMA = "llr.repo_law.v1"
BENCHMARK_SCHEMA = "llr.repo_benchmark_run.v1"
LOOP_TICK_SCHEMA = "llr.repo_loop_tick.v1"

LAW_LIFECYCLES = ("HYPOTHESIS", "CORROBORATED", "RUNTIME_VERIFIED", "REFINED", "CONSOLIDATED", "FALSIFIED")
LAW_LABELS_ZH = {
    "HYPOTHESIS": "初步假设",
    "CORROBORATED": "多 PR 强化",
    "RUNTIME_VERIFIED": "运行实证定律",
    "REFINED": "边界已细化",
    "CONSOLIDATED": "已抽象升华归并",
    "FALSIFIED": "已证伪淘汰",
}

_GRADLE_MODULE_TASK_RE = re.compile(r"(:[a-zA-Z0-9_:-]+):test[A-Za-z0-9_]*")


def _extract_gradle_tested_modules(command: str) -> Set[str]:
    mods: Set[str] = set()
    for m in _GRADLE_MODULE_TASK_RE.findall(command or ""):
        norm = re.sub(r"/src$", "", m.strip().lower().lstrip(":")).replace("/", ":")
        if norm:
            mods.add(norm)
    return mods


def _extract_law_scoped_modules(title: str, body: Dict[str, Any]) -> Set[str]:
    mods: Set[str] = set()
    for m in (body.get("applies_to_modules") or ()):
        s = re.sub(r"/src$", "", str(m or "").strip().lower().lstrip(":")).replace("/", ":")
        if s and s != "workspace":
            mods.add(s)
    hdr = re.match(r"^\s*([:a-zA-Z0-9_/-]+)\s*·", title or "")
    if hdr:
        s = re.sub(r"/src$", "", hdr.group(1).strip().lower().lstrip(":")).replace("/", ":")
        if s and s != "workspace":
            mods.add(s)
    return mods


def _gradle_command_matches_law_scope(command: str, title: str, body: Dict[str, Any]) -> bool:
    """Return True if `command` tests a Gradle module owned by this law (or has no explicit module scope mismatch)."""
    tested = _extract_gradle_tested_modules(command)
    if not tested:
        return True
    lmods = _extract_law_scoped_modules(title, body)
    if not lmods:
        return True
    for tm in tested:
        for lm in lmods:
            if tm == lm or tm.endswith(":" + lm) or lm.endswith(":" + tm):
                return True
    return False

_SYMBOL_TOKEN_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]{3,48}|[a-z][a-zA-Z0-9_]{3,36}\.[A-Za-z_][A-Za-z0-9_]{2,36})\b")
_CALL_TOKEN_RE = re.compile(r"\b([a-zA-Z_][A-Za-z0-9_]{3,42})\s*\(")
_COMMON_CODE_NOISE = frozenset({
    "String", "Boolean", "Unit", "List", "Map", "Set", "Pair", "Result", "Error", "Exception",
    "Object", "Class", "Override", "Nullable", "NonNull", "Context", "View", "Text", "Column",
    "Row", "Box", "Modifier", "Color", "State", "Flow", "Job", "Scope", "Coroutine", "Suspend",
    "True", "False", "Null", "None", "Todo", "Note", "Test", "Mock", "Assert", "Verify",
    "equals", "hashCode", "toString", "copy", "apply", "also", "let", "run", "with", "takeIf",
    "isNullOrEmpty", "isNotEmpty", "isEmpty", "map", "filter", "forEach", "first", "last",
    "println", "assertEquals", "assertTrue", "assertFalse", "every", "verify", "returns",
})


def _load_workspace_prs(store: Store, workspace: str) -> List[Dict[str, Any]]:
    """Group all active PR preference pairs & feedback items by PR ID sorted chronologically oldest-first."""
    by_pr: Dict[str, Dict[str, Any]] = {}

    for r in store.db.execute(
        "SELECT pair_id, source_review_id, module_key, path, category, evidence_strength, completed_at, origin, symbol_anchor, body "
        "FROM repo_preference_pairs WHERE workspace=? AND lifecycle='active'",
        (workspace,),
    ).fetchall():
        pid = str(r["source_review_id"] or "").strip()
        if not pid:
            continue
        try:
            pb = json.loads(r["body"]) if r["body"] else {}
        except ValueError:
            pb = {}
        rec = by_pr.setdefault(pid, {
            "pr_id": pid,
            "completed_at": str(r["completed_at"] or ""),
            "modules": set(),
            "paths": set(),
            "categories": Counter(),
            "pairs": [],
            "feedback_count": 0,
        })
        comp = str(r["completed_at"] or "")
        if comp and (not rec["completed_at"] or comp > rec["completed_at"]):
            rec["completed_at"] = comp
        mkey = str(r["module_key"] or "").strip()
        rpath = str(r["path"] or "").strip().lstrip("/")
        cat = str(r["category"] or "general").strip().lower()
        if mkey:
            rec["modules"].add(mkey)
        if rpath:
            rec["paths"].add(rpath)
        rec["categories"][cat] += 1
        rec["pairs"].append({
            "pair_id": str(r["pair_id"]),
            "module_key": mkey,
            "path": rpath,
            "category": cat,
            "evidence_strength": str(r["evidence_strength"] or "medium"),
            "origin": str(r["origin"] or "team_pr"),
            "symbol_anchor": str(r["symbol_anchor"] or ""),
            "critique": str(pb.get("critique") or pb.get("principle") or ""),
            "author_reply": str(pb.get("author_reply") or ""),
            "rejected_snippet": str(pb.get("rejected_snippet") or ""),
            "chosen_snippet": str(pb.get("chosen_snippet") or ""),
        })

    for r in store.db.execute(
        "SELECT review_id, path, category, completed_at FROM review_feedback_items WHERE workspace=?",
        (workspace,),
    ).fetchall():
        pid = str(r["review_id"] or "").strip()
        if not pid:
            continue
        rec = by_pr.setdefault(pid, {
            "pr_id": pid,
            "completed_at": str(r["completed_at"] or ""),
            "modules": set(),
            "paths": set(),
            "categories": Counter(),
            "pairs": [],
            "feedback_count": 0,
        })
        rec["feedback_count"] += 1
        comp = str(r["completed_at"] or "")
        if comp and (not rec["completed_at"] or comp > rec["completed_at"]):
            rec["completed_at"] = comp
        rpath = str(r["path"] or "").strip().lstrip("/")
        if rpath:
            rec["paths"].add(rpath)

    ordered = sorted(by_pr.values(), key=lambda x: (x["completed_at"] or "", x["pr_id"]))
    return ordered


def split_train_and_holdout_prs(
    store: Store,
    workspace: str,
    *,
    holdout_ratio: float = 0.20,
    min_holdout: int = 8,
    max_holdout: int = 35,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Chronologically split PRs with pairs into oldest Training Pool and newest Held-Out Eval Set (zero leakage)."""
    all_prs = [p for p in _load_workspace_prs(store, workspace) if p["pairs"]]
    total = len(all_prs)
    if total < 4:
        return all_prs, []
    # Never place an already-studied PR into the held-out eval set.
    studied_ids = {
        str(r["pr_id"])
        for r in store.db.execute("SELECT pr_id FROM repo_pr_studies WHERE workspace=?", (workspace,)).fetchall()
    }
    eval_n = max(min(min_holdout, total // 3), int(round(total * holdout_ratio)))
    eval_n = min(eval_n, max_holdout, max(1, total - 2))
    # Pick the newest unstudied PRs for held-out evaluation; everything else is training.
    unstudied = [p for p in all_prs if p["pr_id"] not in studied_ids]
    eval_set = unstudied[-eval_n:] if len(unstudied) >= eval_n else unstudied[:]
    eval_ids = {p["pr_id"] for p in eval_set}
    train_set = [p for p in all_prs if p["pr_id"] not in eval_ids]
    return train_set, eval_set


def _map_pair_to_slot(store: Store, workspace: str, pair: Dict[str, Any], slot_cache: List[Dict[str, Any]]) -> str:
    raw = f"{pair['module_key']} {pair['path']} {pair['category']} {pair['critique']}".lower()
    toks = _tokenize_text(raw)
    best_id = "module_boundaries"
    best_score = -1.0
    for s in slot_cache:
        kws = s["keywords"]
        sc = 0.0
        for kw in kws:
            if kw in toks:
                sc += 2.0
            elif len(kw) >= 4 and kw in raw:
                sc += 1.0
        if pair["category"] in s["categories"]:
            sc += 2.0
        if sc > best_score:
            best_score = sc
            best_id = s["slot_id"]
    return best_id


def _load_slot_routing_cache(store: Store, workspace: str) -> List[Dict[str, Any]]:
    from .repo_atlas import SLOT_TEMPLATES, detect_repo_archetype
    arch = detect_repo_archetype(store, workspace)
    tpl_cats = {t["slot_id"]: set(t["categories"]) for t in SLOT_TEMPLATES.get(arch, ())}
    rows = store.db.execute(
        "SELECT slot_id, title, body FROM repo_knowledge_slots WHERE workspace=?",
        (workspace,),
    ).fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        sid = str(r["slot_id"])
        if sid.startswith("custom:"):
            continue
        b = json.loads(r["body"]) if r["body"] else {}
        out.append({
            "slot_id": sid,
            "title": str(r["title"]),
            "keywords": [str(k).lower() for k in (b.get("keywords") or ()) if isinstance(k, str)],
            "categories": tpl_cats.get(sid, set()),
        })
    return out


def _norm_module_key(mkey: str) -> str:
    """Normalize Gradle colon keys (':features:autopilot') and path keys ('features/autopilot', 'core/src') into one canonical key."""
    s = (mkey or "").strip().lower().replace("\\", "/")
    if s.startswith("android/"):
        s = s[len("android/"):]
    if s.endswith("/src"):
        s = s[:-4]
    s = s.strip(":/").replace("/", ":")
    return s


def _extract_contrast_tokens(
    rejected: str,
    chosen: str,
    critique: str = "",
    *,
    approved_corpus: Sequence[str] = (),
) -> Tuple[List[str], List[str]]:
    """Extract high-precision forbidden symbols (explicitly criticized in critique, only in rejected, and zero-FP on approved training code)."""
    if not rejected.strip() or not chosen.strip():
        return [], []

    def _syms(code: str) -> Set[str]:
        found: Set[str] = set()
        for rx in (_SYMBOL_TOKEN_RE, _CALL_TOKEN_RE):
            for m in rx.finditer(code):
                tok = m.group(1).strip()
                if len(tok) >= 5 and tok not in _COMMON_CODE_NOISE:
                    found.add(tok)
        return found

    rej_syms = _syms(rejected)
    cho_syms = _syms(chosen)
    crit_low = (critique or "").lower()
    only_rej_raw = sorted(rej_syms - cho_syms, key=lambda s: (-len(s), s))
    only_cho = sorted(cho_syms - rej_syms, key=lambda s: (-len(s), s))[:4]

    # Precision guard 1: when critique text is present, require the rejected symbol to be mentioned in the critique
    # (otherwise an unrelated variable renamed in the same hunk would become a false-positive forbidden pattern!).
    only_rej: List[str] = []
    for sym in only_rej_raw:
        if crit_low and sym.lower() not in crit_low:
            continue
        # Precision guard 2: negative-reward pruning against other approved training chosen_snippets (must not false-positive!).
        pat = re.compile(r"\b" + re.escape(sym) + r"\b")
        if approved_corpus and any(pat.search(ok_code) for ok_code in approved_corpus):
            continue
        only_rej.append(sym)
        if len(only_rej) >= 4:
            break
    return only_rej, only_cho


def _law_confidence(lifecycle: str, support_count: int, refute_count: int) -> float:
    if lifecycle == "FALSIFIED":
        return 0.1
    penalty = min(0.25, refute_count * 0.08)
    if lifecycle == "RUNTIME_VERIFIED":
        return round(max(0.5, min(1.0, 0.85 + 0.03 * min(support_count, 5) - penalty)), 2)
    if lifecycle == "REFINED":
        return round(max(0.4, min(0.92, 0.70 + 0.05 * min(support_count, 4) - penalty)), 2)
    if lifecycle == "CORROBORATED" or support_count >= 2:
        return round(max(0.35, min(0.85, 0.55 + 0.07 * min(support_count, 4) - penalty)), 2)
    return round(max(0.25, 0.45 - penalty), 2)


def _upsert_or_reinforce_law(
    store: Store,
    workspace: str,
    pr_id: str,
    law_spec: Dict[str, Any],
    *,
    key: bytes,
) -> Dict[str, Any]:
    """Create a new HYPOTHESIS law or reinforce/refine an existing matching law in `repo_laws`."""
    def _c(val: str, cap: int = 320) -> str:
        return str(sanitize(val.strip(), key)[0])[:cap]

    slot_id = str(law_spec.get("slot_id") or "module_boundaries").strip().lower()[:60]
    title = _c(str(law_spec.get("title") or "Repository engineering law"), 120)
    statement = _c(str(law_spec.get("statement") or title), 480)
    rationale = _c(str(law_spec.get("rationale") or ""), 360)
    applies_mods = sorted({str(m).strip()[:120] for m in (law_spec.get("applies_to_modules") or ()) if str(m).strip()})[:8]
    pref_seams = sorted({_c(str(s), 80) for s in (law_spec.get("preferred_seams") or ()) if str(s).strip()})[:8]
    forb_pats = sorted({_c(str(s), 80) for s in (law_spec.get("forbidden_patterns") or ()) if len(str(s).strip()) >= 5})[:8]
    companions = sorted({str(c).strip().lstrip("/")[:200] for c in (law_spec.get("expected_companions") or ()) if str(c).strip()})[:6]
    category = str(law_spec.get("category") or "general").strip().lower()[:40]
    refines_id = str(law_spec.get("refines_law_id") or "").strip()
    counter_example = _c(str(law_spec.get("counter_example") or ""), 280)

    # Try matching an existing law to reinforce or refine (explicit ID first, else same slot + module/category/seam overlap).
    existing_row = None
    explicit_id = str(law_spec.get("law_id") or "").strip()
    if refines_id:
        existing_row = store.db.execute(
            "SELECT * FROM repo_laws WHERE workspace=? AND law_id=?", (workspace, refines_id),
        ).fetchone()
    if existing_row is None and explicit_id:
        existing_row = store.db.execute(
            "SELECT * FROM repo_laws WHERE workspace=? AND law_id=?", (workspace, explicit_id),
        ).fetchone()
    if existing_row is None:
        cand_rows = store.db.execute(
            "SELECT * FROM repo_laws WHERE workspace=? AND slot_id=? AND lifecycle != 'FALSIFIED'",
            (workspace, slot_id),
        ).fetchall()
        new_toks = _tokenize_text(f"{title} {statement} {' '.join(pref_seams)} {' '.join(forb_pats)}")
        best_overlap = 0.0
        for cr in cand_rows:
            cb = json.loads(cr["body"]) if cr["body"] else {}
            same_cat = (cb.get("category") == category)
            same_mod = bool(set(applies_mods) & set(cb.get("applies_to_modules") or ()))
            shared_seams = bool(
                (set(pref_seams) & set(cb.get("preferred_seams") or ()))
                or (set(forb_pats) & set(cb.get("forbidden_patterns") or ()))
            )
            old_toks = _tokenize_text(f"{cr['title']} {cb.get('statement', '')}")
            jacc = (len(new_toks & old_toks) / float(len(new_toks | old_toks))) if (new_toks and old_toks) else 0.0
            score = jacc + (0.35 if shared_seams else 0.0) + (0.20 if (same_cat and same_mod) else 0.0)
            if score >= 0.48 and score > best_overlap:
                best_overlap = score
                existing_row = cr

    stamp = now()
    if existing_row is not None:
        law_id = str(existing_row["law_id"])
        body = json.loads(existing_row["body"]) if existing_row["body"] else {}
        sup_prs = list(body.get("supporting_prs") or ())
        is_new_pr = pr_id not in sup_prs
        if is_new_pr:
            sup_prs.append(pr_id)
        support_count = max(int(existing_row["support_count"]), len(sup_prs))
        refute_count = int(existing_row["refute_count"])
        version = int(existing_row["version"])
        lifecycle = str(existing_row["lifecycle"])
        history = list(body.get("history") or ())

        if counter_example or refines_id:
            version += 1
            if lifecycle != "RUNTIME_VERIFIED":
                lifecycle = "REFINED"
            body["statement"] = statement
            if rationale:
                body["rationale"] = rationale
            counters = list(body.get("counter_examples") or ())
            if counter_example:
                counters.append({"pr_id": pr_id, "detail": counter_example, "recorded_at": stamp})
            body["counter_examples"] = counters[-6:]
            history.append({"event": "refined", "pr_id": pr_id, "version": version, "at": stamp})
        else:
            if lifecycle == "HYPOTHESIS" and support_count >= 2:
                lifecycle = "CORROBORATED"
            if is_new_pr:
                history.append({"event": "reinforced", "pr_id": pr_id, "support_count": support_count, "at": stamp})

        body["applies_to_modules"] = sorted(set(body.get("applies_to_modules") or ()) | set(applies_mods))[:12]
        body["preferred_seams"] = sorted(set(body.get("preferred_seams") or ()) | set(pref_seams))[:12]
        body["forbidden_patterns"] = sorted(set(body.get("forbidden_patterns") or ()) | set(forb_pats))[:12]
        body["expected_companions"] = sorted(set(body.get("expected_companions") or ()) | set(companions))[:8]
        body["supporting_prs"] = sup_prs[-24:]
        body["history"] = history[-16:]
        conf = _law_confidence(lifecycle, support_count, refute_count)
        store.db.execute(
            "UPDATE repo_laws SET title=?, lifecycle=?, version=?, support_count=?, refute_count=?, "
            "confidence=?, body=?, updated_at=? WHERE workspace=? AND law_id=?",
            (
                title if (counter_example or refines_id) else existing_row["title"],
                lifecycle, version, support_count, refute_count, conf,
                canonical(body), stamp, workspace, law_id,
            ),
        )
        return {
            "law_id": law_id,
            "action": "refined" if (counter_example or refines_id) else "reinforced",
            "lifecycle": lifecycle,
            "support_count": support_count,
            "confidence": conf,
        }

    # Create brand-new HYPOTHESIS law.
    law_id = explicit_id or (
        f"law-{slot_id[:14]}-{digest(f'{workspace}|{slot_id}|{category}|{title}'.encode('utf-8'))[:10]}"
    )
    body = {
        "schema": REPO_LAW_SCHEMA,
        "law_id": law_id,
        "slot_id": slot_id,
        "category": category,
        "statement": statement,
        "rationale": rationale,
        "applies_to_modules": applies_mods,
        "preferred_seams": pref_seams,
        "forbidden_patterns": forb_pats,
        "expected_companions": companions,
        "supporting_prs": [pr_id],
        "counter_examples": [],
        "runtime_checks": [],
        "history": [{"event": "created", "pr_id": pr_id, "at": stamp}],
    }
    conf = _law_confidence("HYPOTHESIS", 1, 0)
    store.db.execute(
        "INSERT INTO repo_laws (workspace, law_id, slot_id, title, lifecycle, version, support_count, refute_count, confidence, body, updated_at, verified_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (workspace, law_id, slot_id, title, "HYPOTHESIS", 1, 1, 0, conf, canonical(body), stamp, ""),
    )
    return {
        "law_id": law_id,
        "action": "created",
        "lifecycle": "HYPOTHESIS",
        "support_count": 1,
        "confidence": conf,
    }


def record_pr_case_study(
    store: Store,
    workspace: str,
    pr_id: str,
    *,
    what: str,
    why_architecture: str,
    valuable_comments: Sequence[Dict[str, Any]] = (),
    candidate_laws: Sequence[Dict[str, Any]] = (),
    title: str = "",
    completed_at: str = "",
    touched_modules: Sequence[str] = (),
    touched_files: Sequence[str] = (),
    source: str = "deep_study",
) -> Dict[str, Any]:
    """Persist a structured PR Case Study (What/Why/Comments/Laws) and fuse its laws into `repo_laws`."""
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    clean_pr = str(pr_id or "").strip()
    require(bool(clean_pr) and len(clean_pr) <= 64, "pr_id must be 1-64 characters")
    require(isinstance(what, str) and 8 <= len(what.strip()) <= 1200, "what must be 8-1200 characters")
    require(isinstance(why_architecture, str) and 8 <= len(why_architecture.strip()) <= 1200,
            "why_architecture must be 8-1200 characters")

    key = privacy_key(store)
    clean_what = str(sanitize(what.strip(), key)[0])[:1000]
    clean_why = str(sanitize(why_architecture.strip(), key)[0])[:1000]
    clean_title = str(sanitize((title or clean_pr).strip(), key)[0])[:180]

    clean_comments: List[Dict[str, Any]] = []
    for c in (valuable_comments or ())[:8]:
        if isinstance(c, dict):
            clean_comments.append({
                "path": str(c.get("path") or "").strip().lstrip("/")[:220],
                "category": str(c.get("category") or "general")[:40],
                "summary": str(sanitize(str(c.get("summary") or c.get("critique") or "")[:260], key)[0]),
                "takeaway": str(sanitize(str(c.get("takeaway") or "")[:220], key)[0]),
            })

    stamp = now()
    law_results: List[Dict[str, Any]] = []
    with store.transaction():
        for lspec in (candidate_laws or ())[:6]:
            if isinstance(lspec, dict) and (lspec.get("title") or lspec.get("statement")):
                law_results.append(_upsert_or_reinforce_law(store, workspace, clean_pr, lspec, key=key))

        study_body = {
            "schema": PR_STUDY_SCHEMA,
            "workspace": workspace,
            "pr_id": clean_pr,
            "title": clean_title,
            "what": clean_what,
            "why_architecture": clean_why,
            "valuable_comments": clean_comments,
            "touched_modules": sorted({str(m).strip()[:120] for m in (touched_modules or ()) if str(m).strip()})[:16],
            "touched_files": sorted({str(f).strip().lstrip("/")[:220] for f in (touched_files or ()) if str(f).strip()})[:24],
            "law_ids": [r["law_id"] for r in law_results],
            "source": source,
            "studied_at": stamp,
        }
        store.db.execute(
            "INSERT INTO repo_pr_studies (workspace, pr_id, title, completed_at, status, body, studied_at) "
            "VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(workspace, pr_id) DO UPDATE SET "
            "title=excluded.title, completed_at=excluded.completed_at, status=excluded.status, "
            "body=excluded.body, studied_at=excluded.studied_at",
            (workspace, clean_pr, clean_title, completed_at or stamp, "STUDIED", canonical(study_body), stamp),
        )

    return {
        "schema": PR_STUDY_SCHEMA,
        "workspace": workspace,
        "pr_id": clean_pr,
        "title": clean_title,
        "laws": law_results,
        "study": study_body,
        "model_calls": 0,
    }


def pick_next_pr_case_study(
    store: Store,
    workspace: str,
    *,
    exclude_eval_holdout: bool = True,
) -> Optional[Dict[str, Any]]:
    """Select the highest pedagogical value unstudied PR from the Training Pool (never touches Held-Out Eval PRs)."""
    train_prs, eval_prs = split_train_and_holdout_prs(store, workspace)
    pool = train_prs if exclude_eval_holdout else (train_prs + eval_prs)
    studied_ids = {
        str(r["pr_id"])
        for r in store.db.execute("SELECT pr_id FROM repo_pr_studies WHERE workspace=?", (workspace,)).fetchall()
    }
    candidates = [p for p in pool if p["pr_id"] not in studied_ids]
    if not candidates:
        return None

    def _pedagogical_score(p: Dict[str, Any]) -> Tuple[int, int, int, str]:
        code_contrasts = sum(1 for x in p["pairs"] if x["rejected_snippet"] and x["chosen_snippet"])
        high_str = sum(1 for x in p["pairs"] if x["evidence_strength"] == "high")
        return (-code_contrasts, -high_str, -len(p["modules"]), p["pr_id"])

    candidates.sort(key=_pedagogical_score)
    return candidates[0]


def synthesize_pr_case_study_auto(
    store: Store,
    workspace: str,
    *,
    pr_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Deterministically study one unstudied Training PR -> extract What/Why/Comments/Laws and reinforce `repo_laws`."""
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    if not show_repo_atlas(store, workspace).get("synced"):
        sync_repo_atlas(store, workspace)

    train_prs, eval_prs = split_train_and_holdout_prs(store, workspace)
    eval_ids = {p["pr_id"] for p in eval_prs}
    if pr_id:
        clean_id = pr_id.strip()
        require(clean_id not in eval_ids,
                f"PR '{clean_id}' is reserved in the chronological held-out eval split; study training PRs only")
        target = next((p for p in train_prs if p["pr_id"] == clean_id), None)
        require(target is not None, f"Training PR '{clean_id}' not found in workspace '{workspace}'")
    else:
        target = pick_next_pr_case_study(store, workspace, exclude_eval_holdout=True)
        if target is None:
            return {
                "schema": PR_STUDY_SCHEMA,
                "workspace": workspace,
                "status": "NO_UNSTUDIED_TRAINING_PRS",
                "model_calls": 0,
            }

    slot_cache = _load_slot_routing_cache(store, workspace)
    comp_map = (discover_git_companions(store, workspace).get("companions") or {})
    mods = sorted(target["modules"])
    paths = sorted(target["paths"])
    top_cats = [CATEGORY_LABELS_ZH.get(c, c) for c, _ in target["categories"].most_common(3)]

    what = (
        f"PR {target['pr_id']} modified {len(paths)} file(s) across {', '.join(mods[:4]) or 'workspace'} "
        f"focusing on {', '.join(top_cats)} ({len(target['pairs'])} distilled review contrast(s))."
    )

    # Pull real module-prior architectural context to explain WHY this repo structures changes this way.
    prior_notes: List[str] = []
    for m in mods[:3]:
        prow = store.db.execute(
            "SELECT layer, body FROM repo_module_priors WHERE workspace=? AND module_key=?",
            (workspace, m),
        ).fetchone()
        if prow:
            pb = json.loads(prow["body"]) if prow["body"] else {}
            apis = [str(a.get("short_name") or a.get("name") or "") for a in (pb.get("authoritative_internal_apis") or ())[:3] if isinstance(a, dict)]
            if apis:
                prior_notes.append(f"{m} ({prow['layer']}): seams {', '.join(apis)}")
    why_arch = (
        "Follows repository module layering and authoritative seams"
        + (f" ({'; '.join(prior_notes)})" if prior_notes else "")
        + "; review iterations enforced boundary, lifecycle, and contract invariants before merge."
    )

    # Rank valuable review comments (code contrasts & high evidence first).
    ranked_pairs = sorted(
        target["pairs"],
        key=lambda x: (
            0 if (x["rejected_snippet"] and x["chosen_snippet"]) else 1,
            0 if x["evidence_strength"] == "high" else 1,
            x["pair_id"],
        ),
    )
    valuable_comments: List[Dict[str, Any]] = []
    for p in ranked_pairs[:5]:
        valuable_comments.append({
            "path": p["path"],
            "category": p["category"],
            "summary": summarize_review_critique(p["critique"], max_chars=180),
            "takeaway": p["author_reply"][:160] if p["author_reply"] else p["category"],
        })

    # Synthesize 1..3 concrete, testable candidate laws grouped by (slot_id, category).
    grouped: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    for p in ranked_pairs:
        sid = _map_pair_to_slot(store, workspace, p, slot_cache)
        grouped[(sid, p["category"])].append(p)

    # Collect approved training `chosen_snippet`s from OTHER training PRs for zero-FP negative-reward pruning!
    approved_train_corpus = [
        x["chosen_snippet"]
        for tp in train_prs
        if tp["pr_id"] != target["pr_id"]
        for x in tp["pairs"]
        if x["chosen_snippet"].strip()
    ][:400]

    candidate_laws: List[Dict[str, Any]] = []
    for (sid, cat), group_pairs in sorted(grouped.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:3]:
        forb_all: List[str] = []
        pref_all: List[str] = []
        mods_all: Set[str] = set()
        comps_all: Set[str] = set()
        for gp in group_pairs:
            if gp["module_key"]:
                mods_all.add(gp["module_key"])
            forb, pref = _extract_contrast_tokens(
                gp["rejected_snippet"], gp["chosen_snippet"], gp["critique"],
                approved_corpus=approved_train_corpus,
            )
            forb_all.extend(forb)
            pref_all.extend(pref)
            for comp in (comp_map.get(gp["path"]) or ())[:2]:
                if comp.get("path"):
                    comps_all.add(str(comp["path"]))

        lead = group_pairs[0]
        short_crit = summarize_review_critique(lead["critique"], max_chars=95)
        cat_zh = CATEGORY_LABELS_ZH.get(cat, cat)
        mod_label = sorted(mods_all)[0] if mods_all else sid
        law_title = f"{mod_label} · {cat_zh}：{short_crit}"[:118]
        law_stmt = (
            f"In {mod_label} ({sid}), adhere to {cat_zh} invariant: {summarize_review_critique(lead['critique'], max_chars=240)}"
        )
        candidate_laws.append({
            "slot_id": sid,
            "category": cat,
            "title": law_title,
            "statement": law_stmt,
            "rationale": f"Distilled from {len(group_pairs)} review contrast(s) in {target['pr_id']}.",
            "applies_to_modules": sorted(mods_all),
            "preferred_seams": sorted(set(pref_all))[:6],
            "forbidden_patterns": sorted(set(forb_all))[:6],
            "expected_companions": sorted(comps_all)[:4],
        })

    return record_pr_case_study(
        store,
        workspace,
        target["pr_id"],
        what=what,
        why_architecture=why_arch,
        valuable_comments=valuable_comments,
        candidate_laws=candidate_laws,
        title=f"{target['pr_id']} ({', '.join(mods[:2]) or 'repo'} · {', '.join(top_cats[:2])})",
        completed_at=target["completed_at"],
        touched_modules=mods,
        touched_files=paths,
        source="auto_distill",
    )


def verify_law_runtime(
    store: Store,
    workspace: str,
    law_id: str,
    *,
    kind: str,
    command: str,
    summary: str,
    exit_code: int = 0,
    passed_count: int = 0,
    environment: str = "",
    git_head: str = "",
    excerpt: str = "",
    approve: bool = False,
    enforce_scope: bool = True,
) -> Dict[str, Any]:
    """Bind a law-specific passing Gradle/unit/audit/App Runtime verification directly to `law_id`."""
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    require(approve, "Explicit --approve is required to attest law-specific runtime proof")
    clean_kind = (kind or "").strip().lower()
    allowed = tuple(_RUNTIME_PROBE_KINDS) + ("audit_diff_gate",)
    require(clean_kind in allowed, f"Unsupported verification kind '{clean_kind}'. Allowed: {', '.join(allowed)}")
    require(int(exit_code) == 0, "Only passing checks (exit_code == 0) may verify a law")
    require(isinstance(command, str) and 3 <= len(command.strip()) <= 300, "command must be 3-300 characters")
    require(isinstance(summary, str) and 8 <= len(summary.strip()) <= 500, "summary must be 8-500 characters")

    row = store.db.execute(
        "SELECT * FROM repo_laws WHERE workspace=? AND law_id=?",
        (workspace, law_id.strip()),
    ).fetchone()
    require(row is not None, f"Law '{law_id}' not found in workspace '{workspace}'")

    key = privacy_key(store)
    stamp = now()
    body = json.loads(row["body"]) if row["body"] else {}
    if enforce_scope and clean_kind == "gradle_unit_test":
        require(
            _gradle_command_matches_law_scope(command, str(row["title"] or ""), body),
            f"Gradle test module(s) {_extract_gradle_tested_modules(command)} do not match law scope "
            f"{_extract_law_scoped_modules(str(row['title'] or ''), body)}; run tests owned by this law's module",
        )
    checks = list(body.get("runtime_checks") or ())
    check_obj = {
        "check_id": "law-rt-" + digest(f"{workspace}|{law_id}|{clean_kind}|{command}".encode("utf-8"))[:10],
        "kind": clean_kind,
        "tier": "tier2_app_runtime" if clean_kind in _TIER2_APP_RUNTIME_KINDS else "tier1_unit_test",
        "command": str(sanitize(command.strip(), key)[0])[:260],
        "exit_code": 0,
        "passed_count": max(0, int(passed_count or 0)),
        "environment": str(sanitize(environment.strip(), key)[0])[:140],
        "git_head": git_head.strip()[:40],
        "summary": str(sanitize(summary.strip(), key)[0])[:460],
        "excerpt": str(sanitize(excerpt.strip(), key)[0])[:420],
        "verified_at": stamp,
    }
    checks = [c for c in checks if c.get("check_id") != check_obj["check_id"]]
    checks.insert(0, check_obj)
    body["runtime_checks"] = checks[:8]
    hist = list(body.get("history") or ())
    hist.append({"event": "runtime_verified", "kind": clean_kind, "at": stamp})
    body["history"] = hist[-16:]

    support_count = int(row["support_count"])
    refute_count = int(row["refute_count"])
    conf = _law_confidence("RUNTIME_VERIFIED", support_count, refute_count)
    with store.transaction():
        store.db.execute(
            "UPDATE repo_laws SET lifecycle='RUNTIME_VERIFIED', confidence=?, body=?, updated_at=?, verified_at=? "
            "WHERE workspace=? AND law_id=?",
            (conf, canonical(body), stamp, stamp, workspace, row["law_id"]),
        )
    return {
        "schema": REPO_LAW_SCHEMA,
        "workspace": workspace,
        "law_id": row["law_id"],
        "lifecycle": "RUNTIME_VERIFIED",
        "confidence": conf,
        "runtime_check": check_obj,
        "model_calls": 0,
    }


def list_repo_laws(store: Store, workspace: str, *, limit: int = 50) -> Dict[str, Any]:
    """Return active reinforced laws ordered by lifecycle strength & support count."""
    identifier(workspace, "Workspace")
    store.workspace(workspace)
    order = {"RUNTIME_VERIFIED": 0, "REFINED": 1, "CORROBORATED": 2, "HYPOTHESIS": 3, "CONSOLIDATED": 4, "FALSIFIED": 5}
    rows = store.db.execute(
        "SELECT * FROM repo_laws WHERE workspace=?", (workspace,),
    ).fetchall()
    items: List[Dict[str, Any]] = []
    counts = {k: 0 for k in LAW_LIFECYCLES}
    principles_count = 0
    for r in rows:
        lc = str(r["lifecycle"])
        if lc in counts:
            counts[lc] += 1
        b = json.loads(r["body"]) if r["body"] else {}
        is_principle = bool(b.get("is_abstracted_principle"))
        if is_principle and lc not in ("FALSIFIED", "CONSOLIDATED"):
            principles_count += 1
        if lc == "CONSOLIDATED":
            continue
        items.append({
            "law_id": r["law_id"],
            "slot_id": r["slot_id"],
            "title": r["title"],
            "lifecycle": lc,
            "lifecycle_label": LAW_LABELS_ZH.get(lc, lc),
            "is_abstracted_principle": is_principle,
            "facet_id": str(b.get("facet_id") or ""),
            "mechanism_why": str(b.get("mechanism_why") or ""),
            "scope_variants": list(b.get("scope_variants") or ()),
            "falsifiable_hypothesis": str(b.get("falsifiable_hypothesis") or ""),
            "version": int(r["version"]),
            "support_count": int(r["support_count"]),
            "refute_count": int(r["refute_count"]),
            "confidence": float(r["confidence"]),
            "statement": str(b.get("statement") or ""),
            "applies_to_modules": list(b.get("applies_to_modules") or ()),
            "preferred_seams": list(b.get("preferred_seams") or ()),
            "forbidden_patterns": list(b.get("forbidden_patterns") or ()),
            "supporting_prs": list(b.get("supporting_prs") or ()),
            "runtime_checks": list(b.get("runtime_checks") or ()),
            "updated_at": r["updated_at"],
            "verified_at": r["verified_at"],
        })
    items.sort(key=lambda x: (
        0 if x["is_abstracted_principle"] else 1,
        order.get(x["lifecycle"], 9),
        -x["support_count"],
        -x["confidence"],
        x["law_id"],
    ))
    return {
        "schema": "llr.repo_laws_list.v1",
        "workspace": workspace,
        "total": len(items),
        "principles_count": principles_count,
        "consolidated_fragments_count": counts.get("CONSOLIDATED", 0),
        "lifecycle_counts": counts,
        "laws": items[:limit],
        "model_calls": 0,
    }


def run_held_out_pr_benchmark(
    store: Store,
    workspace: str,
    *,
    holdout_ratio: float = 0.20,
    min_holdout: int = 8,
    max_holdout: int = 35,
    record_checkpoint: bool = True,
) -> Dict[str, Any]:
    """Objectively verify learned laws & architecture graph against chronologically held-out unseen merged PRs."""
    identifier(workspace, "Workspace")
    store.workspace(workspace)

    train_prs, eval_prs = split_train_and_holdout_prs(
        store, workspace, holdout_ratio=holdout_ratio, min_holdout=min_holdout, max_holdout=max_holdout,
    )
    studies_count = int(store.db.execute(
        "SELECT COUNT(*) FROM repo_pr_studies WHERE workspace=?", (workspace,),
    ).fetchone()[0])

    # Load active learned laws (exclude FALSIFIED and CONSOLIDATED raw fragments subsumed by principles).
    law_rows = store.db.execute(
        "SELECT * FROM repo_laws WHERE workspace=? AND lifecycle NOT IN ('FALSIFIED', 'CONSOLIDATED')", (workspace,),
    ).fetchall()
    laws: List[Dict[str, Any]] = []
    runtime_laws_count = 0
    for r in law_rows:
        lc = str(r["lifecycle"])
        if lc == "RUNTIME_VERIFIED":
            runtime_laws_count += 1
        b = json.loads(r["body"]) if r["body"] else {}
        forb_compiled: List[Tuple[str, re.Pattern]] = []
        for pat in (b.get("forbidden_patterns") or ()):
            pstr = str(pat).strip()
            if len(pstr) >= 5:
                forb_compiled.append((pstr, re.compile(r"\b" + re.escape(pstr) + r"\b")))
        cats = {str(c).lower() for c in (b.get("categories") or ()) if str(c).strip()}
        primary_cat = str(b.get("category") or "general").lower()
        cats.add(primary_cat)
        laws.append({
            "law_id": str(r["law_id"]),
            "slot_id": str(r["slot_id"]),
            "lifecycle": lc,
            "category": primary_cat,
            "categories": cats,
            "modules": {_norm_module_key(str(m)) for m in (b.get("applies_to_modules") or ()) if str(m).strip()},
            "preferred_seams": {str(s).lower() for s in (b.get("preferred_seams") or ())},
            "forb_patterns": forb_compiled,
            "tokens": _tokenize_text(
                f"{r['title']} {b.get('statement', '')} {' '.join(b.get('preferred_seams') or ())} "
                f"{' '.join(b.get('absorbed_keywords') or ())}"
            ),
        })

    # Load active rulepack regexes & explored Atlas legacy warnings & module priors.
    rp_patterns: List[re.Pattern] = []
    for r in store.db.execute(
        "SELECT body FROM rulepacks WHERE workspace=? AND lifecycle='active'", (workspace,),
    ).fetchall():
        try:
            sp = json.loads(r["body"]) if r["body"] else {}
        except ValueError:
            sp = {}
        for rule in sp.get("rules") or ():
            pat = str(rule.get("forbidden_regex") or "").strip()
            if pat:
                try:
                    rp_patterns.append(re.compile(pat))
                except re.error:
                    pass

    atlas_legacy_pats: List[re.Pattern] = []
    atlas_explored_tokens: Set[str] = set()
    for r in store.db.execute(
        "SELECT body FROM repo_knowledge_slots WHERE workspace=?", (workspace,),
    ).fetchall():
        b = json.loads(r["body"]) if r["body"] else {}
        exp = b.get("explored") if isinstance(b.get("explored"), dict) else {}
        if exp:
            atlas_explored_tokens |= _tokenize_text(str(exp.get("repo_delta") or ""))
        for leg in (b.get("legacy_do_not_copy") or ()):
            if isinstance(leg, dict) and leg.get("source") in ("explored", "pr_falsification"):
                sym = str(leg.get("symbol") or "").strip()
                if len(sym) >= 5 and re.match(r"^[A-Za-z_][A-Za-z0-9_.]+$", sym):
                    atlas_legacy_pats.append(re.compile(r"\b" + re.escape(sym) + r"\b"))

    prior_modules: Set[str] = set()
    for r in store.db.execute(
        "SELECT module_key, body FROM repo_module_priors WHERE workspace=?", (workspace,),
    ).fetchall():
        b = json.loads(r["body"]) if r["body"] else {}
        if b.get("authoritative_internal_apis") or b.get("canonical_exemplars"):
            prior_modules.add(_norm_module_key(str(r["module_key"])))

    # Evaluate every held-out merged PR!
    seam_hits = 0
    seam_total = 0
    rej_caught = 0
    rej_total = 0
    cho_clean = 0
    cho_total = 0
    missed_gaps: Dict[Tuple[str, str], Dict[str, Any]] = {}
    fp_law_hits: Counter = Counter()

    def _code_matches_forbidden(code: str, mkey_low: str, rel_path: str) -> Tuple[bool, List[str]]:
        if not code.strip():
            return False, []
        hits: List[str] = []
        for rx in rp_patterns:
            if rx.search(code):
                hits.append("rulepack")
        for rx in atlas_legacy_pats:
            if rx.search(code):
                hits.append("atlas_legacy")
        for lw in laws:
            if lw["modules"] and mkey_low and mkey_low not in lw["modules"]:
                continue
            for _, rx in lw["forb_patterns"]:
                if rx.search(code):
                    hits.append(lw["law_id"])
                    break
        # Also run V2 temporal/encapsulation structural checks on the snippet!
        fake_added = {rel_path or "Snippet.kt": [(i + 1, ln) for i, ln in enumerate(code.splitlines())]}
        v2_hazards = detect_temporal_and_encapsulation_hazards(fake_added, None, [])
        if v2_hazards:
            hits.append(v2_hazards[0]["rule"])
        return bool(hits), hits

    for pr in eval_prs:
        # 1) Architecture & Law Prediction: do our learned priors + reinforced laws recognize this PR's modules & domains?
        pr_mods = {_norm_module_key(m) for m in pr["modules"] if m}
        if pr_mods:
            seam_total += 1
            prior_hit = bool(pr_mods & prior_modules)
            law_hit = any(
                (not lw["modules"] or bool(lw["modules"] & pr_mods))
                and (lw["category"] in pr["categories"] or bool(lw["preferred_seams"]))
                for lw in laws
            )
            if prior_hit and law_hit:
                seam_hits += 1.0
            elif prior_hit or law_hit:
                seam_hits += 0.45

        # 2) Pre-fix Rejected Recall vs Final Approved Merged Precision on concrete code contrasts!
        for pair in pr["pairs"]:
            mkey_low = _norm_module_key(pair["module_key"])
            rej = pair["rejected_snippet"]
            cho = pair["chosen_snippet"]
            if rej.strip() and cho.strip():
                rej_total += 1
                cho_total += 1
                caught_rej, _ = _code_matches_forbidden(rej, mkey_low, pair["path"])
                # Also check semantic law coverage when a reinforced law matches (module + category + critique token overlap).
                if not caught_rej:
                    ctoks = _tokenize_text(f"{pair['critique']} {rej[:160]}")
                    for lw in laws:
                        if lw["modules"] and mkey_low and mkey_low not in lw["modules"]:
                            continue
                        if pair["category"] in lw["categories"] and len(ctoks & lw["tokens"]) >= 2:
                            caught_rej = True
                            break
                if caught_rej:
                    rej_caught += 1
                else:
                    gkey = (pair["module_key"] or "(unscoped)", pair["category"])
                    g = missed_gaps.setdefault(gkey, {
                        "module_key": gkey[0],
                        "category": gkey[1],
                        "count": 0,
                        "sample_pr": pr["pr_id"],
                        "sample_critique": summarize_review_critique(pair["critique"], max_chars=150),
                    })
                    g["count"] += 1

                # Precision check on final approved merged code (`chosen_snippet`) using ONLY strict forbidden/V2 checks!
                fp_cho, fp_ids = _code_matches_forbidden(cho, mkey_low, pair["path"])
                if not fp_cho:
                    cho_clean += 1
                else:
                    for fid in fp_ids:
                        if fid.startswith("law-"):
                            fp_law_hits[fid] += 1

    seam_hit_pct = round((seam_hits / float(seam_total)) * 100.0, 1) if seam_total else 0.0
    rejected_catch_pct = round((rej_caught / float(rej_total)) * 100.0, 1) if rej_total else 0.0
    merged_clean_pct = round((cho_clean / float(cho_total)) * 100.0, 1) if cho_total else 100.0
    runtime_law_pct = round((runtime_laws_count / float(len(laws))) * 100.0, 1) if laws else 0.0

    if rej_total > 0:
        convergence_score = round(
            0.35 * seam_hit_pct + 0.30 * rejected_catch_pct + 0.20 * merged_clean_pct + 0.15 * runtime_law_pct, 1,
        )
    else:
        convergence_score = round(0.75 * seam_hit_pct + 0.25 * runtime_law_pct, 1)

    top_gaps = sorted(missed_gaps.values(), key=lambda x: (-x["count"], x["module_key"]))[:6]
    stamp = now()
    run_id = "bench-" + digest(f"{workspace}|{stamp}|{studies_count}|{len(laws)}|{convergence_score}".encode("utf-8"))[:12]

    result: Dict[str, Any] = {
        "schema": BENCHMARK_SCHEMA,
        "run_id": run_id,
        "workspace": workspace,
        "created_at": stamp,
        "train_pr_count": len(train_prs),
        "eval_pr_count": len(eval_prs),
        "eval_pr_ids": [p["pr_id"] for p in eval_prs[:12]],
        "studies_count": studies_count,
        "laws_count": len(laws),
        "runtime_laws_count": runtime_laws_count,
        "seam_hit_pct": seam_hit_pct,
        "rejected_catch_pct": rejected_catch_pct,
        "merged_clean_pct": merged_clean_pct,
        "runtime_law_pct": runtime_law_pct,
        "code_contrasts_evaluated": rej_total,
        "convergence_score": convergence_score,
        "false_positive_laws": dict(fp_law_hits),
        "top_missed_gaps": top_gaps,
        "model_calls": 0,
    }

    if record_checkpoint:
        with store.transaction():
            store.db.execute(
                "INSERT INTO repo_benchmark_runs "
                "(id, workspace, created_at, studies_count, laws_count, runtime_laws_count, eval_pr_count, "
                "seam_hit_pct, rejected_catch_pct, merged_clean_pct, convergence_score, body) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id, workspace, stamp, studies_count, len(laws), runtime_laws_count,
                    len(eval_prs), seam_hit_pct, rejected_catch_pct, merged_clean_pct,
                    convergence_score, canonical(result),
                ),
            )

    return result


def get_reinforcement_status(store: Store, workspace: str) -> Dict[str, Any]:
    """Return full reinforcement-loop dashboard: PR case studies, reinforced laws, and longitudinal convergence curve."""
    identifier(workspace, "Workspace")
    store.workspace(workspace)
    train_prs, eval_prs = split_train_and_holdout_prs(store, workspace)
    studies_rows = store.db.execute(
        "SELECT pr_id, title, completed_at, studied_at, body FROM repo_pr_studies "
        "WHERE workspace=? ORDER BY studied_at DESC LIMIT 20",
        (workspace,),
    ).fetchall()
    studies = []
    for r in studies_rows:
        b = json.loads(r["body"]) if r["body"] else {}
        studies.append({
            "pr_id": r["pr_id"],
            "title": r["title"],
            "studied_at": (r["studied_at"] or "")[:19].replace("T", " "),
            "what": str(b.get("what") or ""),
            "why_architecture": str(b.get("why_architecture") or ""),
            "valuable_comments": list(b.get("valuable_comments") or ())[:3],
            "law_ids": list(b.get("law_ids") or ()),
            "source": str(b.get("source") or "auto_distill"),
        })
    total_studies = int(store.db.execute(
        "SELECT COUNT(*) FROM repo_pr_studies WHERE workspace=?", (workspace,),
    ).fetchone()[0])

    laws_res = list_repo_laws(store, workspace, limit=40)
    bench_rows = store.db.execute(
        "SELECT id, created_at, studies_count, laws_count, runtime_laws_count, eval_pr_count, "
        "seam_hit_pct, rejected_catch_pct, merged_clean_pct, convergence_score, body "
        "FROM repo_benchmark_runs WHERE workspace=? ORDER BY created_at ASC LIMIT 30",
        (workspace,),
    ).fetchall()
    curve = []
    latest_gaps = []
    for idx, r in enumerate(bench_rows, start=1):
        b = json.loads(r["body"]) if r["body"] else {}
        latest_gaps = list(b.get("top_missed_gaps") or ())
        curve.append({
            "epoch": idx,
            "run_id": r["id"],
            "created_at": (r["created_at"] or "")[:19].replace("T", " "),
            "studies_count": int(r["studies_count"]),
            "laws_count": int(r["laws_count"]),
            "runtime_laws_count": int(r["runtime_laws_count"]),
            "eval_pr_count": int(r["eval_pr_count"]),
            "seam_hit_pct": float(r["seam_hit_pct"]),
            "rejected_catch_pct": float(r["rejected_catch_pct"]),
            "merged_clean_pct": float(r["merged_clean_pct"]),
            "convergence_score": float(r["convergence_score"]),
        })

    return {
        "schema": "llr.repo_reinforcement_status.v1",
        "workspace": workspace,
        "train_pr_pool": len(train_prs),
        "held_out_eval_prs": len(eval_prs),
        "total_pr_studies": total_studies,
        "total_laws": laws_res["total"],
        "principles_count": laws_res.get("principles_count", 0),
        "consolidated_fragments_count": laws_res.get("consolidated_fragments_count", 0),
        "law_lifecycle_counts": laws_res["lifecycle_counts"],
        "recent_studies": studies,
        "laws": laws_res["laws"],
        "convergence_curve": curve,
        "latest_missed_gaps": latest_gaps,
        "model_calls": 0,
    }


def run_autonomous_reinforcement_tick(
    store: Store,
    workspace: str,
    *,
    max_studies: int = 3,
    run_benchmark: bool = True,
) -> Dict[str, Any]:
    """Execute one bounded autonomous cognitive reinforcement cycle (PR studies -> law fusion -> held-out benchmark)."""
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    bounded = max(1, min(int(max_studies), 25))

    studied: List[Dict[str, Any]] = []
    for _ in range(bounded):
        res = synthesize_pr_case_study_auto(store, workspace)
        if res.get("status") == "NO_UNSTUDIED_TRAINING_PRS":
            break
        studied.append({
            "pr_id": res["pr_id"],
            "laws_touched": len(res.get("laws") or ()),
            "law_actions": [f"{x['action']}:{x['lifecycle']}" for x in (res.get("laws") or ())],
        })

    benchmark = None
    if run_benchmark and (studied or store.db.execute(
        "SELECT 1 FROM repo_benchmark_runs WHERE workspace=? LIMIT 1", (workspace,),
    ).fetchone() is None):
        benchmark = run_held_out_pr_benchmark(store, workspace, record_checkpoint=True)

    return {
        "schema": LOOP_TICK_SCHEMA,
        "workspace": workspace,
        "status": "STUDIED" if studied else "NO_NEW_TRAINING_PRS",
        "studies_completed": len(studied),
        "studied": studied,
        "benchmark": benchmark,
        "model_calls": 0,
    }
