"""Cross-platform porting intent detection, black-box isolation, and precedent plan gate."""

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .core import RuntimeErrorBase, Store, canonical, now, object_fields, require
from .discovery import discover, federated_workspaces
from .rulepacks import DEFAULT_TARGET_SOURCE_EXTENSIONS, load_effective_rulepack

_ANDROID_RE = re.compile(r"(?<![a-z0-9_])android(?![a-z0-9_])|安卓", re.I)
_IOS_RE = re.compile(r"(?<![a-z0-9_])ios(?![a-z0-9_])|苹果|\.swift\b", re.I)
_WEB_RE = re.compile(r"(?<![a-z0-9_])web(?![a-z0-9_])|网页端|web\s*端", re.I)

_REF_CUE_Patterns = {
    "ios": re.compile(
        r"(?:看|参考|对比|对照|对齐|移植|复刻|借鉴|port\b[^.\n]{0,30}?\bfrom|align\s+with|match|compare\s+with)"
        r"[^。\n]{0,36}?(?:ios|苹果)",
        re.I,
    ),
    "web": re.compile(
        r"(?:看|参考|对比|对照|对齐|移植|复刻|借鉴|port\b[^.\n]{0,30}?\bfrom|align\s+with|match|compare\s+with)"
        r"[^。\n]{0,36}?(?:web|网页)",
        re.I,
    ),
    "android": re.compile(
        r"(?:看|参考|对比|对照|对齐|移植|复刻|借鉴|port\b[^.\n]{0,30}?\bfrom|align\s+with|match|compare\s+with)"
        r"[^。\n]{0,36}?(?:android|安卓)",
        re.I,
    ),
}

_TARGET_CUE_PATTERNS = {
    "android": re.compile(
        r"(?:android|安卓)\s*(?:这边|端|侧|上|实现|架构|代码|对齐|需要|还需)"
        r"|(?:保持|符合|按照|采用)\s*(?:android|安卓)"
        r"|(?:implement|replicate|port|land)[^.\n]{0,40}?\b(?:on|to)\s+android\b",
        re.I,
    ),
    "ios": re.compile(
        r"(?:ios|苹果)\s*(?:这边|端|侧|上|实现|架构|代码)"
        r"|(?:保持|符合|按照|采用)\s*(?:ios|苹果)"
        r"|(?:implement|replicate|port|land)[^.\n]{0,40}?\b(?:on|to)\s+ios\b",
        re.I,
    ),
}

_META_TOOLING_RE = re.compile(
    r"\b(?:noomesh|rulepack|rulepacks|local_learning(?:_[a-z_]+)?|llr\.[a-z0-9_.]+)\b",
    re.I,
)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:/")

_BASE_FOREIGN_LEAK_RE = re.compile(r"\.swift\b|\.tsx\b|\.jsx\b", re.I)

EDIT_TOOLS = frozenset({
    "edit", "create", "apply_patch", "MultiEdit", "Write", "Edit",
    "replace_string_in_file", "multi_replace_string_in_file", "create_file",
})
READ_TOOLS = frozenset({
    "view", "read_file", "Read", "grep", "Grep",
})


def normalize_track_path(raw: str) -> str:
    clean = raw.strip().replace("\\", "/")
    if clean.startswith("file://"):
        clean = clean[len("file://"):]
    while "//" in clean:
        clean = clean.replace("//", "/")
    return clean.rstrip("/")


def infer_porting_intent(
    query: str,
    sticky_platform: Optional[str] = None,
    registered_platforms: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Classify target implementation platform vs cross-platform reference platforms."""
    if not isinstance(query, str) or not query.strip():
        return {
            "is_porting": False,
            "target_platform": sticky_platform,
            "reference_platforms": [],
        }

    # Meta/tooling discussions about NooMesh or rulepacks themselves are never porting tasks.
    if _META_TOOLING_RE.search(query):
        return {
            "is_porting": False,
            "target_platform": sticky_platform,
            "reference_platforms": [],
        }

    mentioned = set()
    if _ANDROID_RE.search(query):
        mentioned.add("android")
    if _IOS_RE.search(query):
        mentioned.add("ios")
    if _WEB_RE.search(query):
        mentioned.add("web")

    reg_mobile = set(registered_platforms or ()) & {"android", "ios"}
    ref_hits = {plat for plat, pat in _REF_CUE_Patterns.items() if pat.search(query)}
    target_hits = {plat for plat, pat in _TARGET_CUE_PATTERNS.items() if pat.search(query)}

    if not mentioned:
        return {
            "is_porting": False,
            "target_platform": sticky_platform,
            "reference_platforms": [],
        }

    # Single platform mentioned without sticky mismatch.
    if len(mentioned) == 1:
        only = next(iter(mentioned))
        if only == "web":
            if "web" not in ref_hits:
                return {"is_porting": False, "target_platform": sticky_platform, "reference_platforms": []}
            target = sticky_platform or (next(iter(reg_mobile)) if len(reg_mobile) == 1 else None)
            if target in ("android", "ios"):
                return {
                    "is_porting": True,
                    "target_platform": target,
                    "reference_platforms": ["web"],
                }
            return {"is_porting": False, "target_platform": None, "reference_platforms": []}
        if sticky_platform in ("android", "ios") and only != sticky_platform:
            if only in ref_hits or (reg_mobile and only not in reg_mobile):
                return {
                    "is_porting": True,
                    "target_platform": sticky_platform,
                    "reference_platforms": [only],
                }
        if reg_mobile and only not in reg_mobile and len(reg_mobile) == 1 and only in ref_hits:
            target = next(iter(reg_mobile))
            return {
                "is_porting": True,
                "target_platform": target,
                "reference_platforms": [only],
            }
        return {
            "is_porting": False,
            "target_platform": only if only in ("android", "ios") else sticky_platform,
            "reference_platforms": [],
        }

    # Multiple platforms mentioned (e.g. iOS + Android, Web + Android, Web + iOS + Android).
    # Require at least one explicit porting/target/reference cue so casual conceptual comparisons do not trigger.
    if not ref_hits and not target_hits:
        return {
            "is_porting": False,
            "target_platform": sticky_platform if sticky_platform in ("android", "ios") else None,
            "reference_platforms": [],
        }
    candidate_targets: List[str] = []
    for plat in ("android", "ios"):
        if plat in target_hits and plat not in ref_hits:
            candidate_targets.append(plat)
    if not candidate_targets:
        for plat in ("android", "ios"):
            if plat in target_hits:
                candidate_targets.append(plat)
    if not candidate_targets and sticky_platform in ("android", "ios") and sticky_platform in mentioned:
        candidate_targets.append(sticky_platform)
    if not candidate_targets and len(reg_mobile & mentioned) == 1:
        candidate_targets.append(next(iter(reg_mobile & mentioned)))
    if not candidate_targets and sticky_platform in ("android", "ios"):
        candidate_targets.append(sticky_platform)
    if not candidate_targets and len(reg_mobile) == 1:
        candidate_targets.append(next(iter(reg_mobile)))

    target_plat = candidate_targets[0] if candidate_targets else None
    refs = sorted(p for p in mentioned if p != target_plat)
    return {
        "is_porting": bool(target_plat and refs),
        "target_platform": target_plat,
        "reference_platforms": refs if target_plat else [],
    }


def get_porting_state(store: Store, session: str) -> Tuple[int, str, List[str]]:
    row = store.db.execute(
        "SELECT epoch, porting_state, porting_refs FROM session_epoch_state WHERE session=?",
        (session,),
    ).fetchone()
    if row is None:
        return 0, "NONE", []
    try:
        refs = json.loads(row["porting_refs"] or "[]")
        if not isinstance(refs, list):
            refs = []
    except ValueError:
        refs = []
    return int(row["epoch"]), str(row["porting_state"] or "NONE"), [str(x) for x in refs]


def set_porting_state(
    store: Store,
    session: str,
    state: str,
    reference_platforms: Optional[Sequence[str]] = None,
) -> None:
    require(state in ("NONE", "NEEDS_PLAN", "PLANNED"), "Invalid porting_state")
    with store.transaction():
        row = store.db.execute(
            "SELECT epoch, porting_refs FROM session_epoch_state WHERE session=?",
            (session,),
        ).fetchone()
        epoch = int(row["epoch"]) if row is not None else 0
        existing_refs: List[str] = []
        if row is not None:
            try:
                existing_refs = json.loads(row["porting_refs"] or "[]")
            except ValueError:
                existing_refs = []
        merged_refs = sorted(set(existing_refs) | set(reference_platforms or ()))
        store.db.execute(
            "INSERT INTO session_epoch_state (session, epoch, pending_prompt, updated_at, porting_state, porting_refs) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(session) DO UPDATE SET "
            "porting_state=excluded.porting_state, porting_refs=excluded.porting_refs, updated_at=excluded.updated_at",
            (session, epoch, "", now(), state, canonical(merged_refs)),
        )


def record_viewed_paths(store: Store, session: str, epoch: int, paths: Sequence[str]) -> None:
    cleaned: List[str] = []
    for p in paths:
        if not isinstance(p, str) or not p.strip():
            continue
        candidate = p
        try:
            as_path = Path(p)
            if as_path.is_absolute() and as_path.exists():
                candidate = str(as_path.resolve())
        except OSError:
            pass
        cleaned.append(normalize_track_path(candidate))
    if not cleaned:
        return
    ts = now()
    with store.transaction():
        for item in cleaned[:32]:
            store.db.execute(
                "INSERT OR IGNORE INTO session_viewed_paths VALUES (?,?,?,?)",
                (session, epoch, item, ts),
            )


def has_viewed_file(store: Store, session: str, epoch: int, resolved_file: Path) -> bool:
    target_norm = normalize_track_path(str(resolved_file.resolve()))
    target_lower = target_norm.lower()
    target_base = resolved_file.name.lower()
    rows = store.db.execute(
        "SELECT norm_path FROM session_viewed_paths WHERE session=? AND epoch=?",
        (session, epoch),
    ).fetchall()
    for row in rows:
        recorded = row["norm_path"]
        rec_lower = recorded.lower()
        if recorded == target_norm or rec_lower == target_lower:
            return True
        if target_norm.endswith("/" + recorded.lstrip("/")) or target_lower.endswith("/" + rec_lower.lstrip("/")):
            return True
        if recorded.rsplit("/", 1)[-1].lower() == target_base and len(recorded.split("/")) >= 2:
            if target_lower.endswith(rec_lower.lstrip("/")):
                return True
    return False


def _matches_foreign_prefix(norm_lower: str, prefixes: Sequence[str]) -> bool:
    for pref in prefixes:
        clean = pref.strip().replace("\\", "/").lower()
        if not clean:
            continue
        stripped = clean.lstrip("/")
        if clean in norm_lower or norm_lower.startswith(stripped) or ("/" + stripped) in norm_lower:
            return True
    return False


def _has_foreign_leak(text: str, porting_cfg: Optional[Dict[str, Any]] = None) -> bool:
    if _BASE_FOREIGN_LEAK_RE.search(text):
        return True
    if porting_cfg:
        for rx in porting_cfg.get("foreign_leak_regexes") or ():
            if re.search(rx, text, re.I):
                return True
    return False


def _is_absolute_track_path(norm: str) -> bool:
    return norm.startswith("/") or bool(_WINDOWS_DRIVE_RE.match(norm))


def _resolve_native_path_variants(raw_norm: str) -> List[str]:
    variants = [raw_norm]
    is_win_drive = bool(_WINDOWS_DRIVE_RE.match(raw_norm))
    is_native = is_win_drive if sys.platform == "win32" else (raw_norm.startswith("/") and not is_win_drive)
    if not is_native:
        return variants
    try:
        p = Path(raw_norm)
        resolved = normalize_track_path(str(p.resolve()))
        if resolved not in variants:
            variants.append(resolved)
        # Also resolve the deepest existing ancestor so Windows 8.3 short paths (e.g. RUNNER~1)
        # and macOS /var symlinks normalize reliably even when the leaf file does not exist yet.
        tail: List[str] = []
        cur = p
        while not cur.exists() and cur.parent != cur:
            tail.append(cur.name)
            cur = cur.parent
        if cur.exists():
            anc = cur.resolve()
            rebuilt = anc.joinpath(*reversed(tail)) if tail else anc
            rebuilt_norm = normalize_track_path(str(rebuilt))
            if rebuilt_norm not in variants:
                variants.append(rebuilt_norm)
    except OSError:
        pass
    return variants


def _path_within_repo_roots(raw_norm: str, repo_roots: Sequence[Path]) -> bool:
    """Return True if an absolute path falls within any root (handling POSIX symlinks and Windows 8.3/drives)."""
    if not _is_absolute_track_path(raw_norm):
        return True
    cand_lower = [c.lower() for c in _resolve_native_path_variants(raw_norm)]
    for root in repo_roots:
        root_variants = _resolve_native_path_variants(normalize_track_path(str(root)))
        for rv in root_variants:
            rv_low = rv.lower()
            for cl in cand_lower:
                if cl == rv_low or cl.startswith(rv_low + "/"):
                    return True
    return False


def is_foreign_reference_source(
    path: str,
    target_platform: str,
    reference_platforms: Sequence[str],
    porting_cfg: Optional[Dict[str, Any]] = None,
    repo_roots: Optional[Sequence[Path]] = None,
) -> bool:
    raw_norm = normalize_track_path(path)
    if repo_roots is not None and not _path_within_repo_roots(raw_norm, repo_roots):
        return False
    norm = raw_norm.lower()
    refs = set(reference_platforms)
    extra_prefixes = (porting_cfg or {}).get("foreign_path_prefixes") or {}
    if target_platform == "android":
        if "ios" in refs:
            if (norm.endswith((".swift", ".m", ".mm")) or "/ios/" in norm or norm.startswith("ios/")
                    or _matches_foreign_prefix(norm, extra_prefixes.get("ios", ()))):
                return True
        if "web" in refs:
            if (norm.endswith((".tsx", ".jsx")) or "/web/" in norm or norm.startswith("web/")
                    or _matches_foreign_prefix(norm, extra_prefixes.get("web", ()))):
                return True
    elif target_platform == "ios" and "android" in refs:
        if (norm.endswith(".kt") or "/android/" in norm or norm.startswith("android/")
                or _matches_foreign_prefix(norm, extra_prefixes.get("android", ()))):
            return True
    return False


def is_target_production_source(
    path: str,
    workspace_roots: Sequence[Path],
    porting_cfg: Optional[Dict[str, Any]] = None,
) -> bool:
    norm = normalize_track_path(path)
    low = norm.lower()
    exts = tuple(
        ext.lower()
        for ext in ((porting_cfg or {}).get("target_source_extensions") or DEFAULT_TARGET_SOURCE_EXTENSIONS)
    )
    if not low.endswith(exts):
        return False
    if "/test/" in low or "/androidtest/" in low or low.endswith("test.kt") or low.endswith("tests.kt"):
        return False
    if "/.copilot/" in low or "/.codex/" in low or "/.local-learning-runtime/" in low:
        return False
    candidates = [norm]
    try:
        as_path = Path(norm)
        if as_path.is_absolute():
            resolved_norm = normalize_track_path(str(as_path.resolve()))
            if resolved_norm != norm:
                candidates.append(resolved_norm)
    except OSError:
        pass
    for root in workspace_roots:
        root_str = normalize_track_path(str(root.resolve()))
        if any(c.startswith(root_str + "/") for c in candidates):
            return True
    return "/src/main/" in low or "/loc/" in low


def collect_workspace_precedents(store: Store, primary_workspace: str) -> List[Dict[str, Any]]:
    scope = federated_workspaces(store, primary_workspace)
    seen = set()
    out: List[Dict[str, Any]] = []
    for ws_id in scope:
        ws_root = Path(store.workspace(ws_id)["root"]).resolve()
        for row in store.db.execute(
            "SELECT id, body FROM memos WHERE workspace=? AND lifecycle='active' ORDER BY id",
            (ws_id,),
        ):
            spec = json.loads(row["body"])
            for prec in spec.get("precedents", []):
                key = (ws_id, prec["path"])
                if key in seen:
                    continue
                seen.add(key)
                out.append({
                    "memo_id": row["id"],
                    "workspace": ws_id,
                    "role": prec["role"],
                    "path": prec["path"],
                    "abs_path": str((ws_root / prec["path"]).resolve()),
                    "symbols": prec.get("symbols", []),
                })
    return out


def build_porting_directive(
    store: Store,
    primary_workspace: str,
    reference_platforms: Sequence[str],
    epoch: int,
) -> Dict[str, Any]:
    precedents = collect_workspace_precedents(store, primary_workspace)
    porting_cfg = load_effective_rulepack(store, primary_workspace)["porting"]
    gate_term = porting_cfg.get("prerequisite_gate_term", "ChangeGate")
    target_plat = store.workspace(primary_workspace)["platform"]
    target_label = "Android" if target_plat == "android" else ("iOS" if target_plat == "ios" else "target-platform")
    return {
        "schema": "llr.porting_gate.v1",
        "workspace": primary_workspace,
        "epoch": epoch,
        "porting_state": "NEEDS_PLAN",
        "reference_platforms": list(reference_platforms),
        "mandatory_workflow": [
            "STEP 1 (Black-Box Subagent Isolation): NEVER read foreign-platform source files or PR diffs directly in the main agent. Delegate reference reading to a read-only `explore` subagent that returns ONLY a code-free Black-Box Behavior & Protocol Table (triggers, network call counts, DTO fields, UI state transitions, edge cases; zero foreign class/method/file names).",
            f"STEP 2 (1:1 Local {target_label} Precedent Mapping): Read the matching existing {target_label} precedent files in `precedent_catalog` below with `view` before designing any class or UseCase.",
            f"STEP 3 (Baseline-Gap vs Feature Stack Split): Call `local_learning_porting_plan` to register (a) the black-box behaviors, (b) the viewed {target_label} precedent files, and (c) `stack_plan` separating `prerequisite` baseline/transport/catalog fixes (each with its own default-on `{gate_term}` and separate PR branch) from `feature` UX changes.",
        ],
        "precedent_catalog": precedents[:12],
    }


def _resolve_in_federated_workspaces(
    store: Store,
    primary_workspace: str,
    cwd: Path,
    raw_path: str,
) -> Optional[Path]:
    scope = federated_workspaces(store, primary_workspace)
    roots = [Path(store.workspace(ws)["root"]).resolve() for ws in scope]
    cand = Path(normalize_track_path(raw_path)).expanduser()
    candidates: List[Path] = []
    if cand.is_absolute():
        candidates.append(cand.resolve())
    else:
        candidates.append((cwd.expanduser().resolve() / cand).resolve())
        for r in roots:
            candidates.append((r / cand).resolve())
    for resolved in candidates:
        if not resolved.is_file():
            continue
        for r in roots:
            try:
                resolved.relative_to(r)
                return resolved
            except ValueError:
                continue
    return None


def submit_porting_plan(
    store: Store,
    cwd: Path,
    session: str,
    black_box_behaviors: List[Dict[str, Any]],
    local_precedents: List[Dict[str, Any]],
    stack_plan: List[Dict[str, Any]],
    platform: Optional[str] = None,
) -> Dict[str, Any]:
    found = discover(store, cwd, session, platform)
    if found["status"] != "DISCOVERED":
        prev = store.db.execute(
            "SELECT workspace FROM task_runs WHERE session=? ORDER BY updated_at DESC LIMIT 1",
            (session,),
        ).fetchone()
        if prev and prev[0]:
            found = discover(store, cwd, session, store.workspace(prev[0])["platform"])
    require(found["status"] == "DISCOVERED", "Porting plan workspace discovery: " + found["status"])
    workspace = found["workspace"]

    porting_cfg = load_effective_rulepack(store, workspace)["porting"]
    require(isinstance(black_box_behaviors, list) and 1 <= len(black_box_behaviors) <= 24,
            "black_box_behaviors must contain 1-24 behavior rows")
    for idx, row in enumerate(black_box_behaviors):
        object_fields(row, {"trigger", "expected_behavior"}, {"protocol_fields"})
        for key in ("trigger", "expected_behavior"):
            val = row.get(key)
            require(isinstance(val, str) and 1 <= len(val.strip()) <= 600,
                    f"black_box_behaviors[{idx}].{key} must be 1-600 chars")
            require(not _has_foreign_leak(val, porting_cfg),
                    f"black_box_behaviors[{idx}].{key} leaks foreign source paths/classes; keep strictly black-box")

    require(isinstance(local_precedents, list) and 1 <= len(local_precedents) <= 16,
            "local_precedents must contain 1-16 verified target-repo precedent mappings")
    epoch, _, refs = get_porting_state(store, session)
    verified_precedents: List[Dict[str, str]] = []
    unread_precedents: List[str] = []
    for idx, item in enumerate(local_precedents):
        object_fields(item, {"capability", "path"}, {"notes"})
        cap = item.get("capability")
        raw_p = item.get("path")
        require(isinstance(cap, str) and 1 <= len(cap.strip()) <= 200,
                f"local_precedents[{idx}].capability must be 1-200 chars")
        require(isinstance(raw_p, str) and 1 <= len(raw_p.strip()) <= 500,
                f"local_precedents[{idx}].path must be non-empty")
        resolved = _resolve_in_federated_workspaces(store, workspace, cwd, raw_p)
        require(resolved is not None,
                f"Precedent file does not exist inside federated target workspaces: {raw_p}")
        if not has_viewed_file(store, session, epoch, resolved):
            unread_precedents.append(str(resolved))
        verified_precedents.append({"capability": cap.strip(), "path": str(resolved)})

    require(
        not unread_precedents,
        "UNREAD_PRECEDENT_FILES: Read each target-platform precedent file with `view` before registering the plan: "
        + ", ".join(unread_precedents[:6]),
    )

    require(isinstance(stack_plan, list) and 1 <= len(stack_plan) <= 8,
            "stack_plan must contain 1-8 PR stack items")
    prereq_branches = set()
    feature_branches = set()
    normalized_stack: List[Dict[str, str]] = []
    for idx, layer in enumerate(stack_plan):
        object_fields(layer, {"concern", "kind", "branch", "gate"})
        concern = str(layer["concern"]).strip()
        kind = str(layer["kind"]).strip()
        branch = str(layer["branch"]).strip()
        gate = str(layer["gate"]).strip()
        require(kind in ("prerequisite", "feature"),
                f"stack_plan[{idx}].kind must be 'prerequisite' or 'feature'")
        require(1 <= len(concern) <= 240 and 1 <= len(branch) <= 160,
                f"stack_plan[{idx}] concern/branch must be bounded non-empty strings")
        require(1 <= len(gate) <= 160 and gate.lower() not in ("none", "n/a", "ungated", "null"),
                f"stack_plan[{idx}] ({kind}) must specify a concrete ChangeGate or FeatureGate name")
        if kind == "prerequisite":
            prereq_branches.add(branch)
        else:
            feature_branches.add(branch)
        normalized_stack.append({
            "concern": concern,
            "kind": kind,
            "branch": branch,
            "gate": gate,
        })

    overlap = prereq_branches & feature_branches
    require(
        not overlap,
        "STACK_SPLIT_REQUIRED: Prerequisite baseline/transport fixes cannot share the same branch as feature UX: "
        + ", ".join(sorted(overlap)),
    )

    plan_doc = {
        "schema": "llr.porting_plan.v1",
        "workspace": workspace,
        "epoch": epoch,
        "reference_platforms": refs,
        "black_box_behaviors": black_box_behaviors,
        "local_precedents": verified_precedents,
        "stack_plan": normalized_stack,
    }
    ts = now()
    with store.transaction():
        store.db.execute(
            "INSERT INTO porting_plans VALUES (?,?,?,?,?) ON CONFLICT(session,epoch) DO UPDATE SET "
            "workspace=excluded.workspace, body=excluded.body, created_at=excluded.created_at",
            (session, epoch, workspace, canonical(plan_doc), ts),
        )
    set_porting_state(store, session, "PLANNED", refs)
    return {
        "status": "PORTING_PLAN_APPROVED",
        "workspace": workspace,
        "epoch": epoch,
        "verified_precedents": len(verified_precedents),
        "stack_layers": len(normalized_stack),
        "porting_state": "PLANNED",
    }
