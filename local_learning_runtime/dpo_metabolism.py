"""DPO preference-pair metabolism: liveness decay, supersession, eviction, and rulepack promotion.

Strictly local, deterministic, zero-model, and vendor-neutral.
- `reconcile_dpo_lifecycle`: verifies DPO pairs against live files and materialized `repo_graph_nodes`,
  transitions dead paths/symbols to `stale` -> `evicted`, auto-heals returning paths, and marks older
  contradicted/superseded pairs as `superseded`.
- `synthesize_rulepack_candidates`: clusters recurring code-contrast anti-patterns (>= min_support_prs
  distinct PRs), backtests candidate regexes against historical `rejected_snippet` vs `chosen_snippet`
  requiring zero false positives on `chosen_snippet`, and saves schema-valid `llr.rulepack.v1` drafts
  awaiting explicit human `--approve`.
"""

import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .core import RuntimeErrorBase, Store, canonical, digest, identifier, now, require
from .learning import load_policy
from .lifecycle import parsed
from .rulepacks import (
    PLATFORM_DEFAULT_SOURCE_EXTENSIONS,
    RULEPACK_SCHEMA,
    set_rulepack,
    validate_rulepack,
)

DPO_LIFECYCLES = ("active", "stale", "superseded", "evicted")
DPO_ORIGINS = ("team_pr", "self_pr_rework", "manual")
CANDIDATE_STATUSES = ("pending", "approved", "dismissed")

DEFAULT_STALE_EVICT_DAYS = 90
MIN_PROMOTION_SUPPORT_PRS = 3
MIN_BACKTEST_RECALL = 0.70

# Extract distinctive code tokens (qualified calls, annotations, directives, PascalCase/camelCase identifiers >= 5 chars).
_CODE_PATTERN_RE = re.compile(
    r"(?:#if\s+[A-Za-z_][A-Za-z0-9_]*|@[A-Za-z_][A-Za-z0-9_]{3,}|"
    r"[A-Za-z_][A-Za-z0-9_]{2,}\.[A-Za-z_][A-Za-z0-9_]{2,}|"
    r"\b[A-Za-z_][A-Za-z0-9_]{5,}\s*\()"
)
_RESET_METHOD_RE = re.compile(
    r"\b((?:reset|clear|softReset|hardReset)[A-Z][A-Za-z0-9_]{2,})\s*\("
)
_WORD_TOK_RE = re.compile(r"[a-z0-9_]{3,}")

_GENERIC_CODE_PATTERNS = frozenset((
    "return", "override", "private", "public", "internal", "protected", "static", "final",
    "import", "package", "struct", "class", "interface", "protocol", "actor", "extension",
    "guard", "switch", "default", "catch", "throw", "throws", "async", "await", "defer",
    "self.init", "super.init", "String(", "Array(", "List(", "Map(", "Set(", "print(",
    "println(", "assert(", "require(", "check(", "error(", "fatalError(", "super.",
    "this.", "self.", "true", "false", "null", "nil", "emptyList(", "emptySet(",
    "emptyMap(", "listOf(", "setOf(", "mapOf(", "mutableListOf(", "mutableMapOf(",
    "mutableSetOf(", "equals(", "hashCode(", "toString(", "copy(", "apply(", "also(",
    "let(", "run(", "with(", "filter(", "forEach(", "compactMap(", "flatMap(",
    "@Override", "@Test", "@Suppress", "@SuppressWarnings", "@Nullable", "@NonNull",
    "@JvmStatic", "@JvmField", "@Composable", "@Inject", "@Published", "@MainActor",
    "@Observable", "@State", "@Binding", "@Environment", "@discardableResult",
))


def _token_set(text: str) -> Set[str]:
    return set(_WORD_TOK_RE.findall((text or "").lower()))


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / float(len(a | b))


def _days_between(older_iso: str, newer_iso: str) -> float:
    t1 = parsed(older_iso)
    t2 = parsed(newer_iso)
    if t1 is None or t2 is None:
        return 0.0
    return max(0.0, (t2 - t1).total_seconds() / 86400.0)


def _normalize_symbol_name(raw: str) -> str:
    """Extract bare identifier from qualified or parameterized symbols like `Foo.bar(a:b:)` or `Foo<T>.baz()`."""
    sym = (raw or "").strip().strip("`")
    if not sym:
        return ""
    sym = re.sub(r"\([^)]*\)", "", sym)
    sym = re.sub(r"<[^>]*>", "", sym)
    sym = sym.split(":")[0].strip()
    if "." in sym:
        sym = sym.rsplit(".", 1)[-1].strip()
    return sym


def _normalize_pattern_token(raw: str) -> Optional[str]:
    tok = raw.strip()
    if not tok or len(tok) > 64 or "\n" in tok or "\r" in tok:
        return None
    if tok in _GENERIC_CODE_PATTERNS:
        return None
    if tok.endswith("("):
        base = tok[:-1].strip()
        if len(base) < 5 or base.lower() in ("assert", "require", "check", "print", "println", "string", "array", "error", "super", "while", "catch", "switch", "guard"):
            return None
        if base.startswith(("assert", "XCTAssert", "verify", "mock", "every", "coEvery", "test")):
            return None
        return base + "("
    if "." in tok:
        left, right = tok.split(".", 1)
        if left.lower() in ("self", "this", "super", "it", "item", "list", "map", "set", "data", "state", "value", "result", "args", "context", "view", "text", "string"):
            return None
        if right.lower() in ("size", "count", "length", "isEmpty", "first", "last", "map", "filter", "forEach", "value", "get", "set", "add", "remove", "clear", "contains", "toString", "equals", "hashCode"):
            return None
        return tok
    return tok


def _extract_code_patterns(snippet: str) -> Set[str]:
    found: Set[str] = set()
    if not snippet:
        return found
    for m in _CODE_PATTERN_RE.finditer(snippet):
        norm = _normalize_pattern_token(m.group(0))
        if norm:
            found.add(norm)
    return found


def _safe_pattern_regex(token: str) -> str:
    """Build a strictly ReDoS-safe anchored regex matching a literal code pattern token."""
    if token.endswith("("):
        base = token[:-1]
        return rf"\b({re.escape(base)})\s*\("
    if token.startswith(("#", "@")):
        return rf"({re.escape(token)})\b"
    return rf"\b({re.escape(token)})\b"


def _layer_id_from_module(module_key: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", module_key.strip().lstrip(":")).strip("_.-")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = "mod_" + (cleaned or "root")
    return cleaned[:64]


def _resolve_module_path_prefix(store: Store, workspace: str, module_key: str, sample_paths: Sequence[str]) -> str:
    row = store.db.execute(
        "SELECT path FROM repo_modules WHERE workspace=? AND name=? LIMIT 1",
        (workspace, module_key),
    ).fetchone()
    if row and row["path"] and row["path"] not in (".", "/"):
        return row["path"].strip("/") + "/"
    # Derive common directory prefix from the cluster's concrete paths
    clean_dirs = [str(Path(p).parent).strip("/") for p in sample_paths if p and "/" in p]
    if clean_dirs:
        parts_list = [d.split("/") for d in clean_dirs]
        common: List[str] = []
        for segs in zip(*parts_list):
            if len(set(segs)) == 1:
                common.append(segs[0])
            else:
                break
        if common:
            return "/".join(common[:4]) + "/"
    clean_mod = module_key.strip().lstrip(":").replace(":", "/").strip("/")
    return (clean_mod + "/") if clean_mod and clean_mod != "." else ""


def _canonical_pr_key(source_review_id: str) -> str:
    """Collapse multi-review / multi-iteration IDs (e.g. `gh-pr-42-rev-2`, `ado-pr-99#iter3`) to one PR key."""
    raw = (source_review_id or "").strip().lower()
    raw = re.split(r"[#@]", raw, maxsplit=1)[0]
    raw = re.sub(r"[-_](?:rev|review|iter|iteration|round|pass)[-_]?\d+$", "", raw)
    return raw or (source_review_id or "").strip().lower()


def _anchored_path_fragment(prefix: str) -> str:
    """Prefix with `/` so structural_gates._matching_layers matches whole path segments (never `hardcore/` for `/core/`)."""
    clean = prefix.strip().strip("/")
    return f"/{clean}/" if clean else ""


def _read_small_file_text(root: Path, rel_path: str) -> Tuple[Optional[str], bool]:
    """Return (text, readable). Oversized or unreadable files return (None, False) so callers never falsely flag deletion."""
    try:
        resolved_root = root.resolve()
        raw = resolved_root / rel_path
        if raw.is_symlink() or not raw.is_file():
            return None, False
        cand = raw.resolve()
        if not cand.is_relative_to(resolved_root):
            return None, False
        if cand.stat().st_size > 512_000:
            return None, False
        return cand.read_text(encoding="utf-8", errors="ignore"), True
    except OSError:
        return None, False


def reconcile_dpo_lifecycle(
    store: Store,
    workspace: str,
    *,
    apply: bool = True,
    stale_evict_days: int = DEFAULT_STALE_EVICT_DAYS,
    now_iso: Optional[str] = None,
) -> Dict[str, Any]:
    """Verify DPO preference pairs against live workspace files & graph; transition stale/superseded/evicted."""
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    ws_rec = store.workspace(workspace)
    root = Path(ws_rec["root"]).expanduser().resolve()
    stamp = now_iso or now()

    rows = store.db.execute(
        "SELECT pair_id, source_review_id, module_key, path, category, completed_at, "
        "body, lifecycle, origin, symbol_anchor, stale_reason, verified_at "
        "FROM repo_preference_pairs WHERE workspace=? ORDER BY completed_at DESC, pair_id ASC",
        (workspace,),
    ).fetchall()
    if not rows:
        return {
            "schema": "llr.dpo_metabolism.v1",
            "workspace": workspace,
            "mode": "APPLIED" if apply else "DRY_RUN",
            "status": "EMPTY",
            "checked": 0,
            "active": 0,
            "stale": 0,
            "superseded": 0,
            "evicted": 0,
            "reactivated": 0,
            "transitions": [],
            "model_calls": 0,
        }

    if not root.is_dir():
        return {
            "schema": "llr.dpo_metabolism.v1",
            "workspace": workspace,
            "mode": "APPLIED" if apply else "DRY_RUN",
            "status": "SKIPPED_MISSING_WORKSPACE_ROOT",
            "checked": len(rows),
            "active": sum(1 for r in rows if r["lifecycle"] == "active"),
            "stale": sum(1 for r in rows if r["lifecycle"] == "stale"),
            "superseded": sum(1 for r in rows if r["lifecycle"] == "superseded"),
            "evicted": sum(1 for r in rows if r["lifecycle"] == "evicted"),
            "reactivated": 0,
            "transitions": [],
            "model_calls": 0,
        }

    # Build fast in-memory path -> symbols lookup from materialized repo_graph_nodes & repo_modules
    by_path_symbols: Dict[str, Set[str]] = defaultdict(set)
    for nr in store.db.execute(
        "SELECT path, kind, name, short_name FROM repo_graph_nodes WHERE workspace=?",
        (workspace,),
    ):
        if nr["kind"] == "symbol":
            by_path_symbols[nr["path"]].add(nr["name"])
            by_path_symbols[nr["path"]].add(nr["short_name"])

    known_modules: Dict[str, str] = {
        mr["name"]: (mr["path"] or "")
        for mr in store.db.execute(
            "SELECT name, path FROM repo_modules WHERE workspace=?", (workspace,),
        )
    }

    items: List[Dict[str, Any]] = []
    file_text_cache: Dict[str, Tuple[Optional[str], bool]] = {}
    for r in rows:
        body = json.loads(r["body"])
        sym = (r["symbol_anchor"] or body.get("symbol") or "").strip()
        items.append({
            "pair_id": r["pair_id"],
            "source_review_id": r["source_review_id"],
            "module_key": r["module_key"],
            "path": r["path"] or "",
            "category": r["category"],
            "completed_at": r["completed_at"] or "",
            "body": body,
            "old_lifecycle": r["lifecycle"] or "active",
            "new_lifecycle": r["lifecycle"] or "active",
            "origin": r["origin"] or body.get("origin") or "team_pr",
            "symbol_anchor": sym,
            "old_reason": r["stale_reason"] or "",
            "new_reason": r["stale_reason"] or "",
            "verified_at": r["verified_at"] or "",
        })

    # Step 1: Verify against current live disk state (never let stale cached graph keep deleted files active).
    for it in items:
        if it["old_lifecycle"] in ("evicted", "superseded"):
            continue
        rel_path = it["path"]
        if not rel_path:
            it["new_lifecycle"] = "active"
            it["new_reason"] = ""
            it["verified_at"] = stamp
            continue

        disk_path = root / rel_path
        on_disk = False
        try:
            if not disk_path.is_symlink() and disk_path.is_file() and disk_path.resolve().is_relative_to(root):
                on_disk = True
        except OSError:
            on_disk = False

        if not on_disk:
            # Start grace period at FIRST confirmed absence (never use historical PR completed_at).
            stale_since = it["body"].get("stale_since") or stamp
            age_days = _days_between(stale_since, stamp)
            # Only treat module as removed when the module had an explicit path whose directory is gone on disk.
            mod_path = known_modules.get(it["module_key"], "")
            mod_dir_gone = bool(mod_path and mod_path not in (".", "/") and not (root / mod_path).is_dir())
            if mod_dir_gone:
                it["new_lifecycle"] = "evicted"
                it["new_reason"] = "module_removed"
            elif age_days >= max(1, int(stale_evict_days)):
                it["new_lifecycle"] = "evicted"
                it["new_reason"] = "path_deleted_expired"
            else:
                it["new_lifecycle"] = "stale"
                it["new_reason"] = "path_deleted"
                it["body"]["stale_since"] = stale_since
            continue

        # File exists on disk: verify symbol_anchor against live disk text (and graph index).
        sym = it["symbol_anchor"]
        if sym:
            short_sym = _normalize_symbol_name(sym)
            if not short_sym:
                it["new_lifecycle"] = "active"
                it["new_reason"] = ""
                it["verified_at"] = stamp
                it["body"].pop("stale_since", None)
                continue
            if rel_path not in file_text_cache:
                file_text_cache[rel_path] = _read_small_file_text(root, rel_path)
            ftext, readable = file_text_cache[rel_path]
            if not readable:
                # Oversized or unreadable file: treat symbol liveness as unknown (do not falsely mark stale).
                it["new_lifecycle"] = it["old_lifecycle"]
                it["new_reason"] = it["old_reason"]
                continue
            sym_found = bool(ftext and re.search(rf"\b{re.escape(short_sym)}\b", ftext))
            if not sym_found:
                stale_since = it["body"].get("stale_since") or stamp
                age_days = _days_between(stale_since, stamp)
                if age_days >= max(1, int(stale_evict_days)):
                    it["new_lifecycle"] = "evicted"
                    it["new_reason"] = "symbol_deleted_expired"
                else:
                    it["new_lifecycle"] = "stale"
                    it["new_reason"] = "symbol_deleted"
                    it["body"]["stale_since"] = stale_since
                continue

        # Healthy & verified (auto-heals previously stale entries if file/symbol returned!)
        it["new_lifecycle"] = "active"
        it["new_reason"] = ""
        it["verified_at"] = stamp
        it["body"].pop("stale_since", None)

    # Step 2: Detect true supersession (actual contradiction or replacement, never agreeing recurring reviews!).
    by_mod: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for it in items:
        if it["new_lifecycle"] == "active":
            by_mod[it["module_key"]].append(it)

    for mod_key, mod_items in by_mod.items():
        mod_items.sort(key=lambda x: (x["completed_at"], x["pair_id"]), reverse=True)
        for idx_old in range(1, len(mod_items)):
            old_it = mod_items[idx_old]
            if old_it["new_lifecycle"] != "active":
                continue
            old_pr = _canonical_pr_key(old_it["source_review_id"])
            old_rej = old_it["body"].get("rejected_snippet") or ""
            old_cho = old_it["body"].get("chosen_snippet") or ""
            old_rej_toks = _token_set(old_rej)
            old_cho_toks = _token_set(old_cho)
            for idx_new in range(idx_old):
                new_it = mod_items[idx_new]
                if new_it["new_lifecycle"] != "active":
                    continue
                if _canonical_pr_key(new_it["source_review_id"]) == old_pr:
                    continue
                if new_it["completed_at"] < old_it["completed_at"]:
                    continue
                new_rej = new_it["body"].get("rejected_snippet") or ""
                new_cho = new_it["body"].get("chosen_snippet") or ""
                new_rej_toks = _token_set(new_rej)
                new_cho_toks = _token_set(new_cho)
                # (a) Direct architectural reversal: newer PR rejects code that older PR chose!
                if len(old_cho) >= 20 and len(new_rej) >= 20 and old_cho.strip() != new_cho.strip():
                    if len(old_cho_toks) >= 3 and _jaccard(old_cho_toks, new_rej_toks) >= 0.55:
                        old_it["new_lifecycle"] = "superseded"
                        old_it["new_reason"] = f"superseded_by:{new_it['pair_id']}"
                        break
                # (b) Same file + category + same rejected anti-pattern, but replaced by a distinctly new chosen pattern!
                if (old_it["path"] and old_it["path"] == new_it["path"]
                        and old_it["category"] == new_it["category"]
                        and len(old_rej) >= 16 and len(new_rej) >= 16
                        and len(old_cho) >= 16 and len(new_cho) >= 16):
                    if (_jaccard(old_rej_toks, new_rej_toks) >= 0.65
                            and _jaccard(old_cho_toks, new_cho_toks) < 0.35):
                        old_it["new_lifecycle"] = "superseded"
                        old_it["new_reason"] = f"superseded_by:{new_it['pair_id']}"
                        break

    transitions: List[Dict[str, Any]] = []
    reactivated = 0
    touched_modules: Set[str] = set()
    updates: List[Tuple[str, str, str, str, str, str]] = []
    for it in items:
        changed = (it["new_lifecycle"] != it["old_lifecycle"] or it["new_reason"] != it["old_reason"])
        if changed:
            if it["old_lifecycle"] == "stale" and it["new_lifecycle"] == "active":
                reactivated += 1
            transitions.append({
                "pair_id": it["pair_id"],
                "module_key": it["module_key"],
                "path": it["path"],
                "from": it["old_lifecycle"],
                "to": it["new_lifecycle"],
                "reason": it["new_reason"],
            })
            touched_modules.add(it["module_key"])
        it["body"]["lifecycle"] = it["new_lifecycle"]
        it["body"]["stale_reason"] = it["new_reason"]
        it["body"]["verified_at"] = it["verified_at"]
        if changed or (it["new_lifecycle"] == "active" and it["verified_at"] != ""):
            updates.append((
                it["new_lifecycle"],
                it["new_reason"],
                it["verified_at"],
                canonical(it["body"]),
                workspace,
                it["pair_id"],
            ))

    if apply and updates:
        with store.transaction():
            store.db.executemany(
                "UPDATE repo_preference_pairs SET lifecycle=?, stale_reason=?, verified_at=?, body=? "
                "WHERE workspace=? AND pair_id=?",
                updates,
            )
        if touched_modules:
            from .repo_post_training import synthesize_module_priors
            for mkey in sorted(touched_modules):
                try:
                    synthesize_module_priors(store, workspace, module=mkey)
                except (RuntimeErrorBase, OSError, ValueError):
                    pass

    counts = {k: sum(1 for it in items if it["new_lifecycle"] == k) for k in DPO_LIFECYCLES}
    return {
        "schema": "llr.dpo_metabolism.v1",
        "workspace": workspace,
        "mode": "APPLIED" if apply else "DRY_RUN",
        "status": "OK",
        "checked": len(items),
        "active": counts["active"],
        "stale": counts["stale"],
        "superseded": counts["superseded"],
        "evicted": counts["evicted"],
        "reactivated": reactivated,
        "transitions": transitions[:32],
        "model_calls": 0,
    }


def synthesize_rulepack_candidates(
    store: Store,
    workspace: str,
    *,
    min_support_prs: int = MIN_PROMOTION_SUPPORT_PRS,
    apply: bool = True,
) -> Dict[str, Any]:
    """Cluster recurring DPO anti-patterns (>= min_support_prs distinct PRs), backtest for 0 FP, and draft rulepack candidates."""
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    ws_rec = store.workspace(workspace)
    platform = ws_rec["platform"] or "generic"
    default_exts = [
        ext for ext in PLATFORM_DEFAULT_SOURCE_EXTENSIONS.get(platform, PLATFORM_DEFAULT_SOURCE_EXTENSIONS["generic"])
        if ext.lower() not in (".xml", ".gradle", ".gradle.kts")
    ] or [".py"]

    rows = store.db.execute(
        "SELECT pair_id, source_review_id, module_key, path, category, body "
        "FROM repo_preference_pairs WHERE workspace=? AND lifecycle='active' ORDER BY completed_at DESC",
        (workspace,),
    ).fetchall()

    pairs: List[Dict[str, Any]] = []
    by_module: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        body = json.loads(r["body"])
        rej = (body.get("rejected_snippet") or "").strip()
        cho = (body.get("chosen_snippet") or "").strip()
        if not rej or not cho:
            continue
        rec = {
            "pair_id": r["pair_id"],
            "source_review_id": r["source_review_id"],
            "module_key": r["module_key"] or ".",
            "path": r["path"] or "",
            "category": r["category"] or "general",
            "critique": body.get("critique") or "",
            "principle": body.get("principle") or "",
            "rejected_snippet": rej,
            "chosen_snippet": cho,
        }
        pairs.append(rec)
        by_module[rec["module_key"]].append(rec)

    existing_by_cluster: Dict[str, Tuple[str, str]] = {
        r["cluster_key"]: (r["candidate_id"], r["status"])
        for r in store.db.execute(
            "SELECT candidate_id, cluster_key, status FROM repo_rulepack_candidates WHERE workspace=?",
            (workspace,),
        )
    }

    proposed: List[Dict[str, Any]] = []
    skipped_false_positive = 0
    stamp = now()

    # Family 1a: Module-scoped recurring code anti-pattern tokens (removed in chosen_snippet)
    proposed_tokens: Set[str] = set()
    for mod_key, mod_pairs in sorted(by_module.items()):
        token_buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for p in mod_pairs:
            rej_toks = _extract_code_patterns(p["rejected_snippet"])
            cho_toks = _extract_code_patterns(p["chosen_snippet"])
            for tok in (rej_toks - cho_toks):
                token_buckets[tok].append(p)

        for tok, bucket in sorted(token_buckets.items()):
            distinct_prs = sorted({_canonical_pr_key(p["source_review_id"]) for p in bucket})
            if len(distinct_prs) < max(2, int(min_support_prs)):
                continue
            cluster_key = f"forbidden_pattern:{mod_key}:{tok}"
            prev = existing_by_cluster.get(cluster_key)
            if prev and prev[1] in ("approved", "dismissed"):
                proposed_tokens.add(tok)
                continue

            rx_str = _safe_pattern_regex(tok)
            try:
                rx = re.compile(rx_str)
            except re.error:
                continue

            raw_prefix = _resolve_module_path_prefix(store, workspace, mod_key, [p["path"] for p in bucket])
            anchored_prefix = _anchored_path_fragment(raw_prefix)
            if not anchored_prefix:
                continue
            layer_name = "auto_" + digest(canonical([workspace, cluster_key]).encode())[:10]
            # Historical zero-false-positive backtest across ALL pairs matching the effective anchored layer scope!
            scope_pairs = [
                p for p in pairs
                if anchored_prefix in p["path"] or p["path"].lstrip("/").startswith(anchored_prefix.lstrip("/"))
            ]
            tp = sum(1 for p in bucket if rx.search(p["rejected_snippet"]))
            recall = tp / float(len(bucket)) if bucket else 0.0
            fp = sum(1 for p in scope_pairs if rx.search(p["chosen_snippet"]))
            if recall < MIN_BACKTEST_RECALL or fp > 0:
                skipped_false_positive += 1
                continue

            rule_id = "auto_" + digest(canonical([workspace, cluster_key]).encode())[:12]
            pack_id = "promoted-" + digest(canonical([workspace, cluster_key]).encode())[:10]
            sample_principle = (bucket[0]["principle"] or bucket[0]["critique"])[:160]
            spec = {
                "schema": RULEPACK_SCHEMA,
                "id": pack_id,
                "workspace": workspace,
                "title": f"Auto-proposed gate for `{tok}` in {mod_key}",
                "layers": [{"name": layer_name, "path_any_contains": [anchored_prefix]}],
                "rules": [{
                    "id": rule_id,
                    "kind": "forbidden_pattern_in_layer",
                    "severity": "WARN",
                    "layer": layer_name,
                    "file_extensions": default_exts,
                    "forbidden_regex": rx_str,
                    "message": f"Recurring review anti-pattern `{{symbol}}` in {mod_key} (`{{file}}`): {sample_principle}"[:480],
                }],
            }
            try:
                validate_rulepack(store, spec, check_workspace=False)
            except (RuntimeErrorBase, ValueError):
                continue

            cand_id = prev[0] if prev else ("rpc-" + digest(canonical([workspace, cluster_key]).encode())[:14])
            proposed_tokens.add(tok)
            proposed.append({
                "candidate_id": cand_id,
                "status": "pending",
                "category": bucket[0]["category"],
                "cluster_key": cluster_key,
                "support_pr_count": len(distinct_prs),
                "precision_score": 1.0,
                "recall_score": round(recall, 3),
                "spec": spec,
                "evidence_pair_ids": sorted({p["pair_id"] for p in bucket})[:16],
            })

    # Family 1b: Workspace-wide recurring anti-pattern tokens across multiple modules (strict 0 FP across entire workspace)
    ws_token_buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for p in pairs:
        rej_toks = _extract_code_patterns(p["rejected_snippet"])
        cho_toks = _extract_code_patterns(p["chosen_snippet"])
        for tok in (rej_toks - cho_toks):
            if tok not in proposed_tokens:
                ws_token_buckets[tok].append(p)

    for tok, bucket in sorted(ws_token_buckets.items()):
        distinct_prs = sorted({_canonical_pr_key(p["source_review_id"]) for p in bucket})
        if len(distinct_prs) < max(2, int(min_support_prs)):
            continue
        cluster_key = f"forbidden_pattern:*:{tok}"
        prev = existing_by_cluster.get(cluster_key)
        if prev and prev[1] in ("approved", "dismissed"):
            continue
        rx_str = _safe_pattern_regex(tok)
        try:
            rx = re.compile(rx_str)
        except re.error:
            continue
        tp = sum(1 for p in bucket if rx.search(p["rejected_snippet"]))
        recall = tp / float(len(bucket)) if bucket else 0.0
        fp = sum(1 for p in pairs if rx.search(p["chosen_snippet"]))
        if recall < MIN_BACKTEST_RECALL or fp > 0:
            skipped_false_positive += 1
            continue
        path_prefixes = sorted({
            _anchored_path_fragment(seg.split("/", 1)[0])
            for p in bucket for seg in (p["path"].strip("/"),) if "/" in seg
        } - {""})[:6]
        if not path_prefixes:
            continue
        layer_name = "auto_ws_" + digest(canonical([workspace, cluster_key]).encode())[:10]
        rule_id = "auto_ws_" + digest(canonical([workspace, cluster_key]).encode())[:10]
        pack_id = "promoted-ws-" + digest(canonical([workspace, cluster_key]).encode())[:8]
        sample_principle = (bucket[0]["principle"] or bucket[0]["critique"])[:160]
        spec = {
            "schema": RULEPACK_SCHEMA,
            "id": pack_id,
            "workspace": workspace,
            "title": f"Auto-proposed workspace gate for `{tok}`",
            "layers": [{"name": layer_name, "path_any_contains": path_prefixes}],
            "rules": [{
                "id": rule_id,
                "kind": "forbidden_pattern_in_layer",
                "severity": "WARN",
                "layer": layer_name,
                "file_extensions": default_exts,
                "forbidden_regex": rx_str,
                "message": f"Recurring review anti-pattern `{{symbol}}` (`{{file}}`): {sample_principle}"[:480],
            }],
        }
        try:
            validate_rulepack(store, spec, check_workspace=False)
        except (RuntimeErrorBase, ValueError):
            continue
        cand_id = prev[0] if prev else ("rpc-" + digest(canonical([workspace, cluster_key]).encode())[:14])
        proposed.append({
            "candidate_id": cand_id,
            "status": "pending",
            "category": bucket[0]["category"],
            "cluster_key": cluster_key,
            "support_pr_count": len(distinct_prs),
            "precision_score": 1.0,
            "recall_score": round(recall, 3),
            "spec": spec,
            "evidence_pair_ids": sorted({p["pair_id"] for p in bucket})[:16],
        })

    # Family 2: Recurring reset_method_completeness patterns backtested against rejected vs chosen snippets
    from .rulepacks import (
        DEFAULT_PRIVATE_VAR_REGEX,
        DEFAULT_STATE_COLLECTION_REGEX,
        DEFAULT_SWIFT_PRIVATE_VAR_REGEX,
        DEFAULT_SWIFT_STATE_COLLECTION_REGEX,
    )
    kt_field_rxs = (re.compile(DEFAULT_STATE_COLLECTION_REGEX, re.M), re.compile(DEFAULT_PRIVATE_VAR_REGEX, re.M))
    sw_field_rxs = (re.compile(DEFAULT_SWIFT_STATE_COLLECTION_REGEX, re.M), re.compile(DEFAULT_SWIFT_PRIVATE_VAR_REGEX, re.M))

    def _extract_state_fields(snippet: str, is_swift: bool) -> Set[str]:
        found_f: Set[str] = set()
        for frx in (sw_field_rxs if is_swift else kt_field_rxs):
            for fm in frx.finditer(snippet):
                if fm.group(1):
                    found_f.add(fm.group(1))
        return found_f

    reset_buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for p in pairs:
        if p["category"] != "invariant_and_lifecycle":
            continue
        for m in _RESET_METHOD_RE.finditer(p["critique"] + "\n" + p["chosen_snippet"]):
            mname = m.group(1)
            reset_buckets[mname].append(p)
    for mname, bucket in sorted(reset_buckets.items()):
        distinct_prs = sorted({_canonical_pr_key(p["source_review_id"]) for p in bucket})
        if len(distinct_prs) < max(2, int(min_support_prs)):
            continue
        cluster_key = f"reset_completeness:{mname}"
        prev = existing_by_cluster.get(cluster_key)
        if prev and prev[1] in ("approved", "dismissed"):
            continue
        # Actually backtest: rejected snippets declare mutable state not cleared in mname(), while chosen clears it.
        tp, fp = 0, 0
        for p in bucket:
            is_sw = p["path"].lower().endswith(".swift")
            rej_fields = _extract_state_fields(p["rejected_snippet"], is_sw)
            if rej_fields and not all(re.search(rf"\b{re.escape(f)}\b", p["rejected_snippet"]) and mname in p["rejected_snippet"] for f in rej_fields):
                tp += 1
            cho_fields = _extract_state_fields(p["chosen_snippet"], is_sw)
            if cho_fields and mname in p["chosen_snippet"]:
                for f in cho_fields:
                    after_reset = p["chosen_snippet"].split(mname, 1)[1]
                    if not re.search(rf"\b{re.escape(f)}\b", after_reset):
                        fp += 1
        recall = tp / float(len(bucket)) if bucket else 0.0
        if recall < MIN_BACKTEST_RECALL or fp > 0:
            skipped_false_positive += 1
            continue
        rule_id = "auto_reset_" + digest(canonical([workspace, cluster_key]).encode())[:10]
        pack_id = "promoted-reset-" + digest(canonical([workspace, cluster_key]).encode())[:8]
        spec = {
            "schema": RULEPACK_SCHEMA,
            "id": pack_id,
            "workspace": workspace,
            "title": f"Auto-proposed reset completeness gate for `{mname}()`",
            "rules": [{
                "id": rule_id,
                "kind": "reset_method_completeness",
                "severity": "WARN",
                "file_extensions": default_exts,
                "reset_method_regex": rf"\b(?:fun|func|def)\s+({re.escape(mname)})\s*\(",
            }],
        }
        try:
            validate_rulepack(store, spec, check_workspace=False)
        except (RuntimeErrorBase, ValueError):
            continue
        cand_id = prev[0] if prev else ("rpc-" + digest(canonical([workspace, cluster_key]).encode())[:14])
        proposed.append({
            "candidate_id": cand_id,
            "status": "pending",
            "category": "invariant_and_lifecycle",
            "cluster_key": cluster_key,
            "support_pr_count": len(distinct_prs),
            "precision_score": 1.0,
            "recall_score": round(recall, 3),
            "spec": spec,
            "evidence_pair_ids": sorted({p["pair_id"] for p in bucket})[:16],
        })

    if apply:
        valid_pending_ids = {c["candidate_id"] for c in proposed}
        with store.transaction():
            # Expire stale pending candidates that no longer pass backtesting / support thresholds.
            stale_pending = [
                cid for cid, st in existing_by_cluster.values()
                if st == "pending" and cid not in valid_pending_ids
            ]
            if stale_pending:
                store.db.executemany(
                    "DELETE FROM repo_rulepack_candidates WHERE workspace=? AND candidate_id=? AND status='pending'",
                    [(workspace, cid) for cid in stale_pending],
                )
            if proposed:
                store.db.executemany(
                    "INSERT INTO repo_rulepack_candidates "
                    "(workspace, candidate_id, status, category, cluster_key, support_pr_count, "
                    "precision_score, spec_json, evidence_pair_ids, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(workspace, candidate_id) DO UPDATE SET "
                    "support_pr_count=excluded.support_pr_count, precision_score=excluded.precision_score, "
                    "spec_json=excluded.spec_json, evidence_pair_ids=excluded.evidence_pair_ids, "
                    "updated_at=excluded.updated_at "
                    "WHERE repo_rulepack_candidates.status='pending'",
                    [
                        (
                            workspace,
                            c["candidate_id"],
                            "pending",
                            c["category"],
                            c["cluster_key"],
                            int(c["support_pr_count"]),
                            float(c["precision_score"]),
                            canonical(c["spec"]),
                            canonical(c["evidence_pair_ids"]),
                            stamp,
                            stamp,
                        )
                        for c in proposed
                    ],
                )

    pending_total = store.db.execute(
        "SELECT count(*) FROM repo_rulepack_candidates WHERE workspace=? AND status='pending'",
        (workspace,),
    ).fetchone()[0]
    return {
        "schema": "llr.rulepack_promotion_scan.v1",
        "workspace": workspace,
        "mode": "APPLIED" if apply else "DRY_RUN",
        "proposed_count": len(proposed),
        "skipped_false_positive": skipped_false_positive,
        "pending_total": pending_total if apply else max(pending_total, len(proposed)),
        "candidates": [
            {
                "candidate_id": c["candidate_id"],
                "cluster_key": c["cluster_key"],
                "category": c["category"],
                "support_pr_count": c["support_pr_count"],
                "precision_score": c["precision_score"],
                "title": c["spec"].get("title", ""),
                "evidence_pair_ids": c["evidence_pair_ids"],
            }
            for c in proposed[:16]
        ],
        "model_calls": 0,
    }


def list_rulepack_candidates(
    store: Store,
    workspace: str,
    *,
    status: Optional[str] = None,
) -> Dict[str, Any]:
    identifier(workspace, "Workspace")
    load_policy(store, workspace)
    if status is not None:
        require(status in CANDIDATE_STATUSES, f"status must be one of: {', '.join(CANDIDATE_STATUSES)}")
        rows = store.db.execute(
            "SELECT * FROM repo_rulepack_candidates WHERE workspace=? AND status=? "
            "ORDER BY support_pr_count DESC, updated_at DESC",
            (workspace, status),
        ).fetchall()
    else:
        rows = store.db.execute(
            "SELECT * FROM repo_rulepack_candidates WHERE workspace=? "
            "ORDER BY CASE status WHEN 'pending' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END, "
            "support_pr_count DESC, updated_at DESC",
            (workspace,),
        ).fetchall()
    items = []
    for r in rows:
        spec_obj = json.loads(r["spec_json"])
        items.append({
            "candidate_id": r["candidate_id"],
            "status": r["status"],
            "category": r["category"],
            "cluster_key": r["cluster_key"],
            "support_pr_count": r["support_pr_count"],
            "precision_score": r["precision_score"],
            "spec_sha256": digest(canonical(spec_obj).encode()),
            "evidence_pair_ids": json.loads(r["evidence_pair_ids"]),
            "spec": spec_obj,
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        })
    return {
        "schema": "llr.rulepack_candidates.v1",
        "workspace": workspace,
        "count": len(items),
        "candidates": items,
        "model_calls": 0,
    }


def approve_rulepack_candidate(
    store: Store,
    workspace: str,
    candidate_id: str,
    *,
    approve: bool = False,
    severity: Optional[str] = None,
    expected_spec_sha256: Optional[str] = None,
) -> Dict[str, Any]:
    require(approve, "Explicit approval required to promote a rulepack candidate into an active structural gate")
    identifier(workspace, "Workspace")
    identifier(candidate_id, "Candidate")
    load_policy(store, workspace)
    row = store.db.execute(
        "SELECT * FROM repo_rulepack_candidates WHERE workspace=? AND candidate_id=?",
        (workspace, candidate_id),
    ).fetchone()
    require(row is not None, f"Rulepack candidate '{candidate_id}' not found in '{workspace}'")
    require(row["status"] == "pending", f"Rulepack candidate '{candidate_id}' is not pending (status={row['status']})")
    spec = json.loads(row["spec_json"])
    current_sha = digest(canonical(spec).encode())
    if expected_spec_sha256 is not None:
        require(current_sha == expected_spec_sha256, "Rulepack candidate spec changed since review (spec_sha256 mismatch)")
    if severity is not None:
        require(severity in ("ERROR", "WARN"), "severity must be ERROR or WARN")
        for rule in spec.get("rules", ()):
            rule["severity"] = severity
    installed = set_rulepack(store, spec, approve=True)
    with store.transaction():
        updated = store.db.execute(
            "UPDATE repo_rulepack_candidates SET status='approved', spec_json=?, updated_at=? "
            "WHERE workspace=? AND candidate_id=? AND status='pending'",
            (canonical(spec), now(), workspace, candidate_id),
        ).rowcount
        require(updated == 1, f"Rulepack candidate '{candidate_id}' changed concurrently during approval")
    return {
        "schema": "llr.rulepack_candidate_decision.v1",
        "workspace": workspace,
        "candidate_id": candidate_id,
        "status": "APPROVED",
        "rulepack": installed,
        "model_calls": 0,
    }


def dismiss_rulepack_candidate(
    store: Store,
    workspace: str,
    candidate_id: str,
    *,
    approve: bool = False,
) -> Dict[str, Any]:
    require(approve, "Explicit approval required to dismiss a rulepack candidate")
    identifier(workspace, "Workspace")
    identifier(candidate_id, "Candidate")
    load_policy(store, workspace)
    row = store.db.execute(
        "SELECT candidate_id FROM repo_rulepack_candidates WHERE workspace=? AND candidate_id=?",
        (workspace, candidate_id),
    ).fetchone()
    require(row is not None, f"Rulepack candidate '{candidate_id}' not found in '{workspace}'")
    with store.transaction():
        store.db.execute(
            "UPDATE repo_rulepack_candidates SET status='dismissed', updated_at=? "
            "WHERE workspace=? AND candidate_id=?",
            (now(), workspace, candidate_id),
        )
    return {
        "schema": "llr.rulepack_candidate_decision.v1",
        "workspace": workspace,
        "candidate_id": candidate_id,
        "status": "DISMISSED",
        "model_calls": 0,
    }
