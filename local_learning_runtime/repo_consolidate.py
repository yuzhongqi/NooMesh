"""V6 Abstractive Consolidation, Zero-FP Precision Pruning, Platform-Isolated Facet Discovery & Incremental Evolution.

Solves the four structural ceilings of deterministic episodic PR learning:
  1. Abstractive Consolidation (`抽象升华`): Compresses hundreds of fragmented single-PR `HYPOTHESIS` rows
     into a tight set of causal, boundary-scoped Master Principles (`is_abstracted_principle=True`),
     folding subsumed fragments into `lifecycle='CONSOLIDATED'` (preserving full PR provenance) and
     publishing callable `llr.memo.v2` rules for instant retrieval via `local_learning_search`.
  2. Strict Zero-FP Precision Gate: Tests every active law's `forbidden_patterns` against approved merged
     training code (`chosen_snippet`, zero eval leakage) and strips noisy patterns before they erode
     Merged Clean Precision.
  3. Platform-Isolated PR Facet Discovery: Extracts recurring cross-cutting engineering facets directly from
     training PRs while rejecting foreign-platform paths (e.g. `ios/*.swift` in an `/android` workspace).
  4. Lightweight Continuous Incremental Evolution: Absorbs only newly merged PRs, prunes drift, and surfaces
     the highest-leverage Facet Brief + Falsifiable Runtime Hypothesis for targeted Tier-R1/R2/R3 verification.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .change_impact import discover_git_companions
from .core import Store, canonical, digest, identifier, now, require
from .learning import load_policy, privacy_key
from .memos import get_memo, propose_memo, revise_memo
from .privacy import sanitize
from .repo_reinforce import (
    _law_confidence,
    _norm_module_key,
    run_autonomous_reinforcement_tick,
    run_held_out_pr_benchmark,
    split_train_and_holdout_prs,
)

FACET_FRONTIER_SCHEMA = "llr.repo_facet_frontier.v1"
CONSOLIDATION_BRIEF_SCHEMA = "llr.repo_consolidation_brief.v1"
CONSOLIDATION_COMMIT_SCHEMA = "llr.repo_consolidation_commit.v1"
PRUNE_FP_SCHEMA = "llr.repo_prune_fp.v1"
EVOLVE_TICK_SCHEMA = "llr.repo_evolve_tick.v1"

# Universal cross-cutting engineering facets applicable to ANY software repository.
UNIVERSAL_FACETS: Tuple[Dict[str, Any], ...] = (
    {
        "facet_id": "exp_and_feature_gates",
        "title_zh": "EXP 与 FeatureGate 开关接入",
        "slot_id": "feature_flags",
        "tags": ("exp", "feature-gate", "changegate", "flag", "flight", "rollout", "开关"),
        "rx": re.compile(r"feature[_-]?gate|feature[_-]?flag|change[_-]?gate|generated-gates|flight|\bexp\b|\becs\b|rollout|is.*enabled|is.*active", re.I),
        "file_rx": re.compile(r"feature[_-]?gate|feature[_-]?flag|change[_-]?gate|generated-gates|flight|flag", re.I),
    },
    {
        "facet_id": "i18n_and_localization",
        "title_zh": "多语言翻译与字符串资源",
        "slot_id": "i18n_resources",
        "tags": ("i18n", "localization", "resT", "strings", "plural", "rtl", "多语言", "翻译"),
        "rx": re.compile(r"\.rest\b|strings\.xml|stringresource|localiz|translat|plural|locale|\bi18n\b|\brtl\b|res/values", re.I),
        "file_rx": re.compile(r"\.rest$|strings\.xml$|stringresource|localiz|i18n", re.I),
    },
    {
        "facet_id": "cross_module_and_host_sdk_bridge",
        "title_zh": "跨模块与 Host-SDK-JNI 调用契约",
        "slot_id": "module_boundaries",
        "tags": ("cross-module", "host-sdk", "wrapper", "bridge", "jni", "decorator", "跨模块", "接口"),
        "rx": re.compile(r"sdk|hostconfig|wrapper|entrypoint|bridge|module-api|hub-api|chat-api|\bjni\b|\.cpp\b|delegate|decorator|contract|boundary", re.I),
        "file_rx": re.compile(r"wrapper|hostconfig|entrypoint|bridge|jni|\.cpp$|module-api|chat-api|provider", re.I),
    },
    {
        "facet_id": "telemetry_and_privacy",
        "title_zh": "遥测埋点与 PII 隐私合规",
        "slot_id": "observability_privacy",
        "tags": ("telemetry", "logger", "pii", "euii", "privacy", "metrics", "遥测", "埋点"),
        "rx": re.compile(r"telemetry|logger|metric|analytics|pii|euii|export|privacy|logevent|logging|mask", re.I),
        "file_rx": re.compile(r"telemetry|logger|metric|analytics|privacy", re.I),
    },
    {
        "facet_id": "ui_compose_navigation_a11y",
        "title_zh": "UI 页面导航与无障碍适配",
        "slot_id": "ui_design_system",
        "tags": ("ui", "compose", "navigation", "banner", "sheet", "a11y", "talkback", "无障碍"),
        "rx": re.compile(r"compose|screen\.kt|banner|bottombar|sheet|dialog|navigation|fragment|talkback|a11y|accessibility|semantics|contentdescription|theme|dark", re.I),
        "file_rx": re.compile(r"screen\.kt$|banner|bottombar|navigation|sheet|dialog|fragment\.kt$|component", re.I),
    },
    {
        "facet_id": "async_lifecycle_state_cache",
        "title_zh": "异步协程状态机与账号缓存",
        "slot_id": "state_concurrency",
        "tags": ("coroutine", "stateflow", "lifecycle", "cache", "account-switch", "reset", "协程", "状态机"),
        "rx": re.compile(r"coroutine|stateflow|sharedflow|viewmodel|lifecycle|reset|dismiss|cancel|cache|ttl|account|signout|switch|race|concurren|deep sleep|reentr", re.I),
        "file_rx": re.compile(r"viewmodel\.kt$|session|coordinator|repository|manager|cache", re.I),
    },
    {
        "facet_id": "transport_protocol_dto_parsing",
        "title_zh": "流式协议网络传输与 DTO 解析",
        "slot_id": "networking_realtime",
        "tags": ("stream", "protocol", "network", "dto", "parser", "http", "网络", "协议"),
        "rx": re.compile(r"stream|socket|rpc|graphql|parser|dto|serializ|json|payload|header|endpoint|request|response|token|http", re.I),
        "file_rx": re.compile(r"stream|socket|parser|dto|payload|serializer|client\.kt$|service\.kt$", re.I),
    },
    {
        "facet_id": "testing_fakes_and_verification",
        "title_zh": "单测 Fake 与回归验证规范",
        "slot_id": "build_test_verify",
        "tags": ("testing", "unit-test", "fake", "mock", "robolectric", "espresso", "单测", "测试"),
        "rx": re.compile(r"test\.kt|test\.java|test\.py|robolectric|espresso|mock|fake|fixture|assert|flaky|coroutine.*test", re.I),
        "file_rx": re.compile(r"test\.|fake.*\.kt$", re.I),
    },
)

_FACET_BY_ID: Dict[str, Dict[str, Any]] = {f["facet_id"]: f for f in UNIVERSAL_FACETS}

_FOREIGN_IOS_RE = re.compile(r"(^|/)ios/|\.swift$|\.mm?$|\.xcodeproj(/|$)|\.xcworkspace(/|$)", re.I)
_FOREIGN_ANDROID_RE = re.compile(r"(^|/)android/|\.kt$|\.java$|\.gradle(\.kts)?$", re.I)


def is_foreign_platform_path(workspace: str, rel_path: str) -> bool:
    """Reject cross-platform path leakage (e.g. iOS Swift files inside an `/android` workspace)."""
    p = (rel_path or "").strip().replace("\\", "/")
    if not p:
        return False
    ws_low = (workspace or "").strip().lower()
    if ws_low.endswith("/android") or "/android-" in ws_low:
        return bool(_FOREIGN_IOS_RE.search(p))
    if ws_low.endswith("/ios") or "/ios-" in ws_low:
        return bool(_FOREIGN_ANDROID_RE.search(p))
    return False


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "-", (text or "").strip()).strip("-").lower() or "facet"


def _collect_clean_training_chosen(
    store: Store, workspace: str,
) -> List[Tuple[str, str, str]]:
    """Return [(module_norm, path, chosen_snippet)] strictly from chronological Training PRs (zero eval leakage)."""
    train_prs, _ = split_train_and_holdout_prs(store, workspace)
    samples: List[Tuple[str, str, str]] = []
    for pr in train_prs:
        for pair in pr.get("pairs") or ():
            path = str(pair.get("path") or "")
            if is_foreign_platform_path(workspace, path):
                continue
            cho = str(pair.get("chosen_snippet") or "")
            if cho.strip():
                samples.append((_norm_module_key(str(pair.get("module_key") or "")), path, cho))
    return samples


def _pattern_fp_hits(
    pattern: str,
    law_modules: Set[str],
    clean_samples: Sequence[Tuple[str, str, str]],
) -> int:
    pstr = (pattern or "").strip()
    if len(pstr) < 5:
        return 1  # Overly short patterns are inherently noisy.
    rx = re.compile(r"\b" + re.escape(pstr) + r"\b")
    hits = 0
    for mkey, _path, cho in clean_samples:
        if law_modules and mkey and mkey not in law_modules:
            continue
        if rx.search(cho):
            hits += 1
    return hits


def prune_false_positive_laws(
    store: Store,
    workspace: str,
    *,
    max_fp_allowed: int = 0,
    retire_empty_hypotheses: bool = True,
    apply: bool = True,
    approve: bool = False,
) -> Dict[str, Any]:
    """Strip any forbidden pattern that fires on clean approved Training PR code (`chosen_snippet`)."""
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    if apply:
        require(approve, "Explicit --approve is required to prune false-positive laws")

    clean_samples = _collect_clean_training_chosen(store, workspace)
    rows = store.db.execute(
        "SELECT * FROM repo_laws WHERE workspace=? AND lifecycle NOT IN ('FALSIFIED', 'CONSOLIDATED')",
        (workspace,),
    ).fetchall()

    stripped_patterns = 0
    laws_modified = 0
    laws_retired = 0
    details: List[Dict[str, Any]] = []
    stamp = now()

    updates: List[Tuple[str, float, str, str, str]] = []
    for r in rows:
        body = json.loads(r["body"]) if r["body"] else {}
        lmods = {_norm_module_key(str(m)) for m in (body.get("applies_to_modules") or ()) if str(m).strip()}
        forb = list(body.get("forbidden_patterns") or ())
        if not forb:
            continue
        kept: List[str] = []
        removed: List[Dict[str, Any]] = []
        for pat in forb:
            hits = _pattern_fp_hits(str(pat), lmods, clean_samples)
            if hits > max_fp_allowed:
                removed.append({"pattern": str(pat), "train_clean_fp_hits": hits})
            else:
                kept.append(str(pat))
        if not removed:
            continue

        stripped_patterns += len(removed)
        laws_modified += 1
        lc = str(r["lifecycle"])
        sup = int(r["support_count"] or 0)
        ref = int(r["refute_count"] or 0) + len(removed)
        new_lc = lc
        # Retire noisy 1-PR raw hypotheses that only contributed false-positive patterns.
        if (
            retire_empty_hypotheses
            and lc == "HYPOTHESIS"
            and not body.get("is_abstracted_principle")
            and sup <= 1
            and not kept
        ):
            new_lc = "FALSIFIED"
            laws_retired += 1
        elif lc == "CORROBORATED" and not body.get("is_abstracted_principle") and not kept and ref >= sup:
            new_lc = "REFINED"

        new_conf = _law_confidence(new_lc, sup, ref)
        body["forbidden_patterns"] = kept
        hist = list(body.get("history") or ())
        hist.append({
            "event": "zero_fp_prune",
            "removed": [x["pattern"] for x in removed[:6]],
            "new_lifecycle": new_lc,
            "at": stamp,
        })
        body["history"] = hist[-16:]
        updates.append((new_lc, new_conf, canonical(body), str(r["law_id"]), str(ref)))
        details.append({
            "law_id": str(r["law_id"]),
            "title": str(r["title"])[:90],
            "old_lifecycle": lc,
            "new_lifecycle": new_lc,
            "removed_patterns": removed[:5],
            "remaining_patterns": len(kept),
        })

    if apply and updates:
        with store.transaction():
            for new_lc, new_conf, body_json, lid, ref_s in updates:
                store.db.execute(
                    "UPDATE repo_laws SET lifecycle=?, refute_count=?, confidence=?, body=?, updated_at=? "
                    "WHERE workspace=? AND law_id=?",
                    (new_lc, int(ref_s), new_conf, body_json, stamp, workspace, lid),
                )

    return {
        "schema": PRUNE_FP_SCHEMA,
        "workspace": workspace,
        "applied": bool(apply),
        "clean_training_samples_checked": len(clean_samples),
        "laws_scanned": len(rows),
        "laws_modified": laws_modified,
        "patterns_stripped": stripped_patterns,
        "laws_retired": laws_retired,
        "details": details[:20],
        "model_calls": 0,
    }


def _match_facet_training_pairs(
    train_prs: Sequence[Dict[str, Any]],
    workspace: str,
    facet_rx: re.Pattern,
) -> List[Dict[str, Any]]:
    matched: List[Dict[str, Any]] = []
    for pr in train_prs:
        pid = str(pr.get("pr_id") or "")
        for pair in pr.get("pairs") or ():
            path = str(pair.get("path") or "")
            if is_foreign_platform_path(workspace, path):
                continue
            blob = (
                f"{pair.get('module_key', '')} {path} {pair.get('category', '')} "
                f"{pair.get('critique', '')} {str(pair.get('rejected_snippet', ''))[:120]}"
            )
            if facet_rx.search(blob):
                matched.append({
                    "pr_id": pid,
                    "module_key": str(pair.get("module_key") or ""),
                    "path": path,
                    "category": str(pair.get("category") or "general"),
                    "critique": str(pair.get("critique") or ""),
                    "rejected_snippet": str(pair.get("rejected_snippet") or ""),
                    "chosen_snippet": str(pair.get("chosen_snippet") or ""),
                })
    return matched


def discover_engineering_facets(
    store: Store,
    workspace: str,
) -> Dict[str, Any]:
    """Autonomously extract & rank PR-driven cross-cutting engineering facets strictly from Training PRs."""
    identifier(workspace, "Workspace")
    store.workspace(workspace)
    train_prs, _ = split_train_and_holdout_prs(store, workspace)

    # Latest held-out benchmark missed gaps
    missed_gaps: List[Dict[str, Any]] = []
    bm = store.db.execute(
        "SELECT body FROM repo_benchmark_runs WHERE workspace=? ORDER BY id DESC LIMIT 1",
        (workspace,),
    ).fetchone()
    if bm and bm["body"]:
        try:
            missed_gaps = list((json.loads(bm["body"]) or {}).get("top_missed_gaps") or ())
        except ValueError:
            pass

    law_rows = store.db.execute(
        "SELECT law_id, slot_id, title, lifecycle, support_count, refute_count, confidence, body "
        "FROM repo_laws WHERE workspace=? AND lifecycle NOT IN ('FALSIFIED', 'CONSOLIDATED')",
        (workspace,),
    ).fetchall()

    facets: List[Dict[str, Any]] = []
    for fdef in UNIVERSAL_FACETS:
        fid = fdef["facet_id"]
        rx = fdef["rx"]
        pairs = _match_facet_training_pairs(train_prs, workspace, rx)
        pr_ids = sorted({p["pr_id"] for p in pairs})
        if not pr_ids:
            continue

        matched_laws = []
        raw_hyp = 0
        principles = 0
        rt_verified = 0
        for lr in law_rows:
            lb = json.loads(lr["body"]) if lr["body"] else {}
            if lr["slot_id"] == fdef["slot_id"] or lb.get("facet_id") == fid or rx.search(f"{lr['title']} {lr['body']}"):
                matched_laws.append(lr)
                if lb.get("is_abstracted_principle"):
                    principles += 1
                elif lr["lifecycle"] == "HYPOTHESIS":
                    raw_hyp += 1
                if lr["lifecycle"] == "RUNTIME_VERIFIED":
                    rt_verified += 1

        fgaps = [
            g for g in missed_gaps
            if rx.search(f"{g.get('module_key', '')} {g.get('category', '')} {g.get('sample_critique', '')}")
        ]
        gap_score = min(1.0, sum(int(g.get("count") or 1) for g in fgaps) / 3.0)
        bloat_score = min(1.0, raw_hyp / 25.0)
        abstraction_deficit = 1.0 if principles == 0 else max(0.0, 1.0 - principles / 3.0)
        rt_deficit = 1.0 if rt_verified == 0 else max(0.0, 1.0 - rt_verified / 3.0)
        priority = round(0.30 * gap_score + 0.30 * abstraction_deficit + 0.25 * bloat_score + 0.15 * rt_deficit, 4)

        mod_counts = Counter(p["module_key"] for p in pairs if p["module_key"])
        facets.append({
            "facet_id": fid,
            "title_zh": fdef["title_zh"],
            "slot_id": fdef["slot_id"],
            "train_pr_count": len(pr_ids),
            "train_pair_count": len(pairs),
            "active_laws": len(matched_laws),
            "raw_hypotheses": raw_hyp,
            "abstracted_principles": principles,
            "runtime_verified_laws": rt_verified,
            "held_out_gaps": len(fgaps),
            "top_modules": [m for m, _ in mod_counts.most_common(5)],
            "priority": priority,
        })

    facets.sort(key=lambda x: (-x["priority"], -x["raw_hypotheses"], -x["train_pr_count"]))
    return {
        "schema": FACET_FRONTIER_SCHEMA,
        "workspace": workspace,
        "facets": facets,
        "model_calls": 0,
    }


def prepare_facet_consolidation_brief(
    store: Store,
    workspace: str,
    facet_id: str,
    *,
    max_raw_laws: int = 80,
    max_traps: int = 12,
) -> Dict[str, Any]:
    """Assemble a bounded, structured evidence packet for agent-driven Abstractive Consolidation (`抽象升华`)."""
    identifier(workspace, "Workspace")
    ws_rec = store.workspace(workspace)
    ws_root = Path(ws_rec["root"])
    fdef = _FACET_BY_ID.get(facet_id)
    require(fdef is not None, f"Unknown facet_id '{facet_id}'. Known: {', '.join(sorted(_FACET_BY_ID))}")

    train_prs, _ = split_train_and_holdout_prs(store, workspace)
    pairs = _match_facet_training_pairs(train_prs, workspace, fdef["rx"])

    # Static baseline: owning modules, anchor files, git companions
    mod_counts = Counter(p["module_key"] for p in pairs if p["module_key"])
    cat_prs: Dict[str, Set[str]] = defaultdict(set)
    stem_prs: Dict[str, Set[str]] = defaultdict(set)
    layer_variants: Dict[str, Dict[str, Any]] = {}
    traps: List[Dict[str, str]] = []
    anchor_files: List[str] = []

    for p in pairs:
        pr_id = p["pr_id"]
        cat_prs[p["category"]].add(pr_id)
        if p["path"]:
            stem_prs[Path(p["path"]).name].add(pr_id)
            rel = p["path"].strip("/")
            if len(anchor_files) < 6 and rel not in anchor_files and (ws_root / rel).is_file():
                anchor_files.append(rel)
        mk = p["module_key"] or "(root)"
        lv = layer_variants.setdefault(mk, {"prs": set(), "cats": Counter(), "sample_paths": []})
        lv["prs"].add(pr_id)
        lv["cats"][p["category"]] += 1
        if p["path"] and p["path"] not in lv["sample_paths"] and len(lv["sample_paths"]) < 3:
            lv["sample_paths"].append(p["path"])
        if p["critique"] and len(traps) < max_traps:
            traps.append({
                "pr_id": pr_id,
                "module": mk,
                "path": p["path"],
                "category": p["category"],
                "critique": re.sub(r"\s+", " ", p["critique"]).strip()[:240],
                "rejected_excerpt": p["rejected_snippet"][:180],
                "chosen_excerpt": p["chosen_snippet"][:180],
            })

    companions: List[Dict[str, Any]] = []
    try:
        comp_res = discover_git_companions(store, workspace, max_commits=300, refresh=False)
        for src_file, clist in (comp_res.get("companions") or {}).items():
            if is_foreign_platform_path(workspace, src_file):
                continue
            if fdef["file_rx"].search(src_file):
                for cp in clist[:2]:
                    companions.append({
                        "source": src_file,
                        "companion": cp.get("path") or cp.get("companion") or cp.get("file") or "",
                        "confidence": cp.get("confidence"),
                        "co_count": cp.get("co_count"),
                    })
                if len(companions) >= 8:
                    break
    except Exception:
        pass

    # Collect raw non-consolidated laws belonging to this facet so the agent can fold/subsume them!
    raw_laws: List[Dict[str, Any]] = []
    for lr in store.db.execute(
        "SELECT law_id, slot_id, title, lifecycle, support_count, refute_count, confidence, body "
        "FROM repo_laws WHERE workspace=? AND lifecycle NOT IN ('FALSIFIED', 'CONSOLIDATED') "
        "ORDER BY support_count DESC, law_id ASC",
        (workspace,),
    ).fetchall():
        lb = json.loads(lr["body"]) if lr["body"] else {}
        if lb.get("is_abstracted_principle"):
            continue
        if lr["slot_id"] == fdef["slot_id"] or fdef["rx"].search(f"{lr['title']} {lr['body']}"):
            raw_laws.append({
                "law_id": str(lr["law_id"]),
                "slot_id": str(lr["slot_id"]),
                "lifecycle": str(lr["lifecycle"]),
                "title": str(lr["title"])[:140],
                "support_count": int(lr["support_count"] or 0),
                "refute_count": int(lr["refute_count"] or 0),
                "modules": list(lb.get("applies_to_modules") or ())[:4],
                "supporting_prs": list(lb.get("supporting_prs") or ())[:6],
                "preferred_seams": list(lb.get("preferred_seams") or ())[:5],
                "forbidden_patterns": list(lb.get("forbidden_patterns") or ())[:5],
            })

    variants_summary = [
        {
            "module": mk,
            "pr_count": len(info["prs"]),
            "top_categories": [c for c, _ in info["cats"].most_common(3)],
            "sample_paths": info["sample_paths"],
        }
        for mk, info in sorted(layer_variants.items(), key=lambda kv: -len(kv[1]["prs"]))[:8]
    ]

    return {
        "schema": CONSOLIDATION_BRIEF_SCHEMA,
        "workspace": workspace,
        "facet_id": facet_id,
        "title_zh": fdef["title_zh"],
        "slot_id": fdef["slot_id"],
        "train_pr_count": len({p["pr_id"] for p in pairs}),
        "train_pair_count": len(pairs),
        "owning_modules": [m for m, _ in mod_counts.most_common(8)],
        "anchor_files": anchor_files,
        "git_companions": companions,
        "recurring_categories": [{"category": c, "pr_count": len(prs)} for c, prs in sorted(cat_prs.items(), key=lambda kv: -len(kv[1]))[:6]],
        "recurring_files": [{"file": f, "pr_count": len(prs)} for f, prs in sorted(stem_prs.items(), key=lambda kv: -len(kv[1]))[:8]],
        "layer_variants": variants_summary,
        "reviewer_traps": traps,
        "raw_laws_total": len(raw_laws),
        "raw_laws": raw_laws[:max_raw_laws],
        "model_calls": 0,
    }


def _upsert_facet_principle_memo(
    store: Store,
    workspace: str,
    fdef: Dict[str, Any],
    principles: Sequence[Dict[str, Any]],
    anchor_rel_paths: Sequence[str],
    supporting_pr_total: int,
) -> Dict[str, Any]:
    ws_rec = store.workspace(workspace)
    ws_root = Path(ws_rec["root"])
    short = workspace.replace("/", " ").strip()[:24] or workspace
    memo_id = f"facet-{_slug(short)}-{_slug(fdef['facet_id'])}"[:64]

    anchors: List[Dict[str, str]] = []
    for rel in anchor_rel_paths:
        clean = str(rel or "").strip("/")
        fp = ws_root / clean
        if clean and fp.is_file():
            try:
                anchors.append({"path": clean, "sha256": _sha256_file(fp)})
            except OSError:
                continue
        if len(anchors) >= 4:
            break
    if not anchors:
        return {"saved": False, "reason": "no_disk_anchors", "memo_id": memo_id}

    title = f"{short} {fdef['title_zh']}：抽象升华核心法则"[:60]
    mods = sorted({m for p in principles for m in (p.get("applies_to_modules") or ()) if m})[:5]
    when_txt = (
        f"在 {workspace} 中涉及「{fdef['title_zh']}」需求设计、跨层改造或 PR Review 时"
        f"（核心模块：{', '.join(mods) or '全仓通用'}）。"
    )[:480]

    rule_chunks: List[str] = []
    trap_chunks: List[str] = []
    why_chunks: List[str] = []
    for idx, p in enumerate(principles[:5], start=1):
        inv = "；".join(str(x).strip() for x in (p.get("invariants") or ())[:3] if str(x).strip())
        vars_txt = "；".join(str(x).strip() for x in (p.get("scope_variants") or ())[:2] if str(x).strip())
        piece = f"{idx}) {p['title']}：{inv}"
        if vars_txt:
            piece += f"（边界：{vars_txt}）"
        rule_chunks.append(piece)
        if p.get("anti_patterns"):
            trap_chunks.append(f"{p['title']}: " + " / ".join(str(x) for x in p["anti_patterns"][:2]))
        if p.get("mechanism_why"):
            why_chunks.append(str(p["mechanism_why"]).strip())

    rule_txt = " ".join(rule_chunks)[:1950]
    trap_txt = (" | ".join(trap_chunks) or "避免绕过单层契约、忽略默认关闭/回滚边界或漏改伴生文件。")[:950]
    why_txt = (" ".join(why_chunks)[:560] or f"综合 {supporting_pr_total} 篇历史 Merged PR 抽象归纳的架构因果规律。")
    transfer_txt = (
        f"涉及 {fdef['title_zh']} 时先按上述 {len(principles)} 条抽象法则核对分层边界、伴生文件与反模式，再用对应模块单测或真机验证。"
    )[:560]
    ver_summary = f"由 {supporting_pr_total} 篇历史 Merged PR 抽象升华并经零误报训练集校验（{len(principles)} 条主法则）。"[:950]
    tags = list(dict.fromkeys([*fdef["tags"], "abstracted-principle", "facet-rulebook"]))[:12]

    try:
        existing = get_memo(store, workspace, memo_id)
    except Exception:
        existing = None

    try:
        if existing and isinstance(existing, dict) and existing.get("version"):
            res = revise_memo(
                store, workspace, memo_id, int(existing["version"]),
                {
                    "title": title,
                    "when": when_txt,
                    "rule": rule_txt,
                    "trap": trap_txt,
                    "summary": ver_summary,
                    "basis": "observed",
                    "why": why_txt,
                    "transfer": transfer_txt,
                },
                approve=True,
            )
            return {"saved": True, "action": "revised", "memo_id": memo_id, "version": res.get("version")}
        spec = {
            "schema": "llr.memo.v2",
            "id": memo_id,
            "workspace": workspace,
            "kind": "rule",
            "title": title,
            "when": when_txt,
            "rule": rule_txt,
            "trap": trap_txt,
            "tags": tags,
            "lesson": {"basis": "observed", "why": why_txt, "transfer": transfer_txt},
            "verification": {"method": "source_symbol_contract", "summary": ver_summary, "anchors": anchors},
        }
        res = propose_memo(store, spec, expected_version=0, approve=True, session="v6-abstractive-consolidation")
        return {"saved": True, "action": "created", "memo_id": memo_id, "version": res.get("version")}
    except Exception as exc:
        return {"saved": False, "memo_id": memo_id, "reason": str(exc)[:200]}


def commit_abstracted_principles(
    store: Store,
    workspace: str,
    facet_id: str,
    principles: Sequence[Dict[str, Any]],
    *,
    publish_memo: bool = True,
    approve: bool = False,
) -> Dict[str, Any]:
    """Persist abstracted Master Principles, retire subsumed raw fragments (`CONSOLIDATED`), and update Memo."""
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    require(approve, "Explicit --approve is required to commit abstracted principles")
    fdef = _FACET_BY_ID.get(facet_id)
    require(fdef is not None, f"Unknown facet_id '{facet_id}'")
    require(isinstance(principles, (list, tuple)) and 1 <= len(principles) <= 12, "Provide 1-12 abstracted principles")

    clean_samples = _collect_clean_training_chosen(store, workspace)
    key = privacy_key(store)
    stamp = now()

    # Fetch existing raw laws for provenance union & folding
    existing_rows = {
        str(r["law_id"]): r
        for r in store.db.execute("SELECT * FROM repo_laws WHERE workspace=?", (workspace,)).fetchall()
    }

    committed: List[Dict[str, Any]] = []
    subsumed_total: Set[str] = set()
    all_supporting_prs: Set[str] = set()
    stripped_fp_total = 0

    with store.transaction():
        for idx, p in enumerate(principles, start=1):
            require(isinstance(p, dict), f"Principle #{idx} must be an object")
            title = str(p.get("title") or "").strip()
            mechanism_why = str(p.get("mechanism_why") or "").strip()
            invariants = [str(x).strip() for x in (p.get("invariants") or ()) if str(x).strip()]
            require(8 <= len(title) <= 180, f"Principle #{idx} title must be 8-180 chars")
            require(12 <= len(mechanism_why) <= 1200, f"Principle #{idx} mechanism_why must be 12-1200 chars")
            require(bool(invariants), f"Principle #{idx} must declare at least 1 invariant")

            scope_variants = [str(x).strip() for x in (p.get("scope_variants") or ()) if str(x).strip()][:8]
            anti_patterns = [str(x).strip() for x in (p.get("anti_patterns") or ()) if str(x).strip()][:8]
            falsifiable_hyp = str(p.get("falsifiable_hypothesis") or "").strip()[:500]
            category = str(p.get("category") or "architecture_boundary").strip().lower()
            slot_id = str(p.get("slot_id") or fdef["slot_id"]).strip()

            subsumes = [str(x).strip() for x in (p.get("subsumes_law_ids") or ()) if str(x).strip() in existing_rows]
            modules: Set[str] = {str(m).strip() for m in (p.get("applies_to_modules") or ()) if str(m).strip()}
            seams: Set[str] = {str(s).strip() for s in (p.get("preferred_seams") or ()) if str(s).strip()}
            supporting_prs: Set[str] = {str(x).strip() for x in (p.get("supporting_prs") or ()) if str(x).strip()}
            inherited_rt_checks: List[Dict[str, Any]] = []
            has_rt = False

            for sid in subsumes:
                sr = existing_rows[sid]
                sb = json.loads(sr["body"]) if sr["body"] else {}
                for m in (sb.get("applies_to_modules") or ()):
                    if m:
                        modules.add(str(m))
                for s in (sb.get("preferred_seams") or ()):
                    if s:
                        seams.add(str(s))
                for pr_id in (sb.get("supporting_prs") or ()):
                    if pr_id:
                        supporting_prs.add(str(pr_id))
                if str(sr["lifecycle"]) == "RUNTIME_VERIFIED" or sb.get("runtime_checks"):
                    for ck in (sb.get("runtime_checks") or ()):
                        if ck not in inherited_rt_checks:
                            inherited_rt_checks.append(ck)
                            has_rt = True

            # Preserve existing verified runtime_checks when revising an already-committed Master Principle
            prev_row = existing_rows.get(str(p.get("law_id") or "").strip())
            if prev_row is not None:
                pb = json.loads(prev_row["body"]) if prev_row["body"] else {}
                for ck in (pb.get("runtime_checks") or ()):
                    if ck not in inherited_rt_checks:
                        inherited_rt_checks.append(ck)
                        has_rt = True

            # Inherit zero-FP forbidden patterns & evidence keywords/categories from subsumed fragments so abstraction NEVER loses recall!
            inherited_forb: List[str] = list(p.get("forbidden_patterns") or ())
            inherited_categories: Set[str] = {category}
            inherited_terms: List[str] = []
            for sid in subsumes:
                sr = existing_rows[sid]
                sb = json.loads(sr["body"]) if sr["body"] else {}
                sub_cat = str(sb.get("category") or "").strip().lower()
                if sub_cat:
                    inherited_categories.add(sub_cat)
                for fp in (sb.get("forbidden_patterns") or ()):
                    fstr = str(fp).strip()
                    if fstr and fstr not in inherited_forb:
                        inherited_forb.append(fstr)
                for kw in (sb.get("absorbed_keywords") or ()):
                    if kw and kw not in inherited_terms:
                        inherited_terms.append(str(kw))
                inherited_terms.append(str(sr["title"] or ""))
                inherited_terms.append(str(sb.get("statement") or "")[:160])

            # Compact deduplicated token index from absorbed fragments for semantic recall without raw fragment bloat
            from .repo_atlas import _tokenize_text
            absorbed_keywords = sorted(_tokenize_text(" ".join(inherited_terms)))[:240]

            # Pre-admission Zero-FP gate on ALL forbidden_patterns (explicit + inherited)!
            norm_mods = {_norm_module_key(m) for m in modules}
            clean_forb: List[str] = []
            for fp in inherited_forb:
                fstr = str(fp).strip()
                if not fstr or fstr in clean_forb:
                    continue
                if _pattern_fp_hits(fstr, norm_mods, clean_samples) == 0:
                    clean_forb.append(fstr)
                else:
                    stripped_fp_total += 1

            law_id = str(p.get("law_id") or "").strip() or (
                "law-prin-" + digest(f"{workspace}|{facet_id}|{title}".encode("utf-8"))[:12]
            )
            support_count = max(len(supporting_prs), len(subsumes), 2)
            lc = "RUNTIME_VERIFIED" if has_rt else "CORROBORATED"
            conf = _law_confidence(lc, support_count, 0)
            statement = (
                f"{'; '.join(invariants[:4])}. Why: {mechanism_why}"
                + (f" Variants: {'; '.join(scope_variants[:3])}" if scope_variants else "")
            )[:1600]

            body = {
                "schema": "llr.repo_law.v1",
                "law_id": law_id,
                "facet_id": facet_id,
                "slot_id": slot_id,
                "category": category,
                "categories": sorted(inherited_categories),
                "is_abstracted_principle": True,
                "title": str(sanitize(title, key)[0])[:180],
                "statement": str(sanitize(statement, key)[0])[:1600],
                "mechanism_why": str(sanitize(mechanism_why, key)[0])[:1200],
                "scope_variants": [str(sanitize(v, key)[0])[:300] for v in scope_variants],
                "invariants": [str(sanitize(v, key)[0])[:300] for v in invariants[:8]],
                "anti_patterns": [str(sanitize(v, key)[0])[:240] for v in anti_patterns],
                "falsifiable_hypothesis": str(sanitize(falsifiable_hyp, key)[0])[:500],
                "applies_to_modules": sorted(modules)[:64],
                "preferred_seams": sorted(seams)[:120],
                "forbidden_patterns": clean_forb[:80],
                "absorbed_keywords": absorbed_keywords,
                "supporting_prs": sorted(supporting_prs)[:120],
                "merged_from_law_ids": sorted(set(subsumes))[:400],
                "runtime_checks": inherited_rt_checks[:8],
                "history": [{"event": "abstracted_principle_committed", "subsumed": len(subsumes), "at": stamp}],
            }
            prev = existing_rows.get(law_id)
            version = (int(prev["version"]) + 1) if prev else 1
            verified_at = stamp if lc == "RUNTIME_VERIFIED" else ""
            store.db.execute(
                "INSERT INTO repo_laws "
                "(workspace, law_id, slot_id, title, lifecycle, version, support_count, refute_count, confidence, body, updated_at, verified_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(workspace, law_id) DO UPDATE SET "
                "slot_id=excluded.slot_id, title=excluded.title, lifecycle=excluded.lifecycle, "
                "version=excluded.version, support_count=excluded.support_count, refute_count=excluded.refute_count, "
                "confidence=excluded.confidence, body=excluded.body, updated_at=excluded.updated_at, "
                "verified_at=CASE WHEN excluded.verified_at!='' THEN excluded.verified_at ELSE repo_laws.verified_at END",
                (
                    workspace, law_id, slot_id, body["title"], lc, version,
                    support_count, 0, conf, canonical(body), stamp, verified_at,
                ),
            )

            # Fold every subsumed raw fragment into lifecycle='CONSOLIDATED' preserving full lineage!
            for sid in subsumes:
                if sid == law_id:
                    continue
                sr = existing_rows[sid]
                sb = json.loads(sr["body"]) if sr["body"] else {}
                sb["subsumed_by"] = law_id
                sb["consolidated_at"] = stamp
                shist = list(sb.get("history") or ())
                shist.append({"event": "consolidated_into_principle", "parent_law_id": law_id, "at": stamp})
                sb["history"] = shist[-16:]
                store.db.execute(
                    "UPDATE repo_laws SET lifecycle='CONSOLIDATED', body=?, updated_at=? WHERE workspace=? AND law_id=?",
                    (canonical(sb), stamp, workspace, sid),
                )
                subsumed_total.add(sid)

            all_supporting_prs.update(supporting_prs)
            committed.append({
                "law_id": law_id,
                "title": body["title"],
                "lifecycle": lc,
                "support_count": support_count,
                "subsumed_count": len(subsumes),
                "clean_forbidden_patterns": len(clean_forb),
            })

    memo_res: Dict[str, Any] = {"saved": False, "reason": "skipped"}
    if publish_memo:
        brief = prepare_facet_consolidation_brief(store, workspace, facet_id, max_raw_laws=1, max_traps=1)
        memo_res = _upsert_facet_principle_memo(
            store, workspace, fdef, principles, brief.get("anchor_files") or (), len(all_supporting_prs),
        )

    return {
        "schema": CONSOLIDATION_COMMIT_SCHEMA,
        "workspace": workspace,
        "facet_id": facet_id,
        "principles_committed": len(committed),
        "raw_fragments_consolidated": len(subsumed_total),
        "fp_patterns_blocked": stripped_fp_total,
        "memo": memo_res,
        "principles": committed,
        "model_calls": 0,
    }


def run_incremental_evolution_tick(
    store: Store,
    workspace: str,
    *,
    max_studies: int = 8,
    approve: bool = False,
) -> Dict[str, Any]:
    """Lightweight continuous incremental evolution tick: study new Train PRs, zero-FP prune, benchmark, and surface next abstraction/runtime target."""
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    require(approve, "Explicit --approve is required for incremental evolution")

    reinforce_res = run_autonomous_reinforcement_tick(
        store, workspace, max_studies=max_studies, run_benchmark=False,
    )
    prune_res = prune_false_positive_laws(store, workspace, apply=True, approve=True)
    benchmark = run_held_out_pr_benchmark(store, workspace, record_checkpoint=True)
    frontier = discover_engineering_facets(store, workspace)

    # Identify top unverified falsifiable hypothesis among abstracted principles
    next_runtime_hyp: Optional[Dict[str, Any]] = None
    for lr in store.db.execute(
        "SELECT law_id, title, lifecycle, body FROM repo_laws WHERE workspace=? AND lifecycle != 'RUNTIME_VERIFIED' AND lifecycle NOT IN ('FALSIFIED', 'CONSOLIDATED') ORDER BY support_count DESC LIMIT 30",
        (workspace,),
    ).fetchall():
        lb = json.loads(lr["body"]) if lr["body"] else {}
        if lb.get("is_abstracted_principle") and lb.get("falsifiable_hypothesis"):
            next_runtime_hyp = {
                "law_id": str(lr["law_id"]),
                "facet_id": str(lb.get("facet_id") or ""),
                "title": str(lr["title"]),
                "modules": list(lb.get("applies_to_modules") or ())[:5],
                "falsifiable_hypothesis": str(lb.get("falsifiable_hypothesis")),
            }
            break

    top_facet = (frontier.get("facets") or [None])[0]
    return {
        "schema": EVOLVE_TICK_SCHEMA,
        "workspace": workspace,
        "studies_completed": reinforce_res.get("studies_completed", 0),
        "fp_patterns_stripped": prune_res.get("patterns_stripped", 0),
        "noisy_laws_retired": prune_res.get("laws_retired", 0),
        "benchmark": {
            "convergence_score": benchmark.get("convergence_score"),
            "seam_hit_pct": benchmark.get("seam_hit_pct"),
            "rejected_catch_pct": benchmark.get("rejected_catch_pct"),
            "merged_clean_pct": benchmark.get("merged_clean_pct"),
            "laws_count": benchmark.get("laws_count"),
            "runtime_laws_count": benchmark.get("runtime_laws_count"),
        },
        "next_consolidation_facet": top_facet,
        "next_runtime_hypothesis": next_runtime_hyp,
        "model_calls": 0,
    }
