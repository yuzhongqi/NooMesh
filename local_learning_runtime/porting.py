"""Cross-platform porting capability: black-box isolation, precedent mapping, and stack-split gate.

This module is opt-in per workspace via the `cross-platform-porting` capability pack.
Workspaces that have not enabled `cross-platform-porting` experience zero gating or prompts.
"""

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .capabilities import get_capability_config, is_capability_enabled
from .core import RuntimeErrorBase, Store, canonical, now, object_fields, require
from .discovery import _git_toplevel, discover, federated_workspaces

_ANDROID_RE = re.compile(r"(?<![a-z0-9_])android(?![a-z0-9_])|安卓", re.I)
_IOS_RE = re.compile(r"(?<![a-z0-9_])ios(?![a-z0-9_])|苹果|\.swift\b", re.I)
_WEB_RE = re.compile(r"(?<![a-z0-9_])web(?![a-z0-9_])|网页端|web\s*端", re.I)

_REF_VERB_PREFIX = (
    r"(?:看|参考|对比|对照|对齐|移植|复刻|借鉴|搬|"
    r"(?:port|align|replicate|migrate|bring|mirror|follow|match|compare|reference)\b)"
)

_TARGET_CUE_PATTERNS = {
    "android": re.compile(
        r"(?:android|安卓)\s*(?:这边|端|侧|上|实现|架构|代码|对齐|需要|还需|风格)"
        r"|(?:保持|符合|按照|采用|搬到|迁移到|写到|落地到)\s*(?:android|安卓)"
        r"|(?:implement|replicate|port|land|bring|build|align|migrate)[^.\n]{0,80}?\b(?:on|to|in)\s+android\b",
        re.I,
    ),
    "ios": re.compile(
        r"(?:ios|苹果)\s*(?:这边|端|侧|上|实现|架构|代码|对齐|需要|还需|风格)"
        r"|(?:保持|符合|按照|采用|搬到|迁移到|写到|落地到)\s*(?:ios|苹果)"
        r"|(?:implement|replicate|port|land|bring|build|align|migrate)[^.\n]{0,80}?\b(?:on|to|in)\s+ios\b",
        re.I,
    ),
}

_ACTIONABLE_PORT_VERB_RE = re.compile(
    r"(?:对齐|移植|复刻|借鉴|实现|迁移|搬到|落地|保持.{0,8}(?:风格|架构)|"
    r"pull\s+request|\bPR\s*#?\d+|\bport\b|\balign\b|\breplicate\b|\bimplement\b|\bparity\b)",
    re.I,
)

# Meta-discussions about NooMesh, plugins, or capabilities themselves must not trigger porting gates.
_META_DISCUSSION_RE = re.compile(
    r"(?:noomesh|local-learning-runtime|能力插件|插件|能力包|抽出来|解耦|怎么让.{0,12}知道)",
    re.I,
)

_DEFAULT_FOREIGN_LEAK_BY_REF = {
    "ios": re.compile(r"\.swift\b|\.m\b|\.mm\b|(?:/|\b)ios/sources/", re.I),
    "web": re.compile(r"\.tsx\b|\.jsx\b|(?:/|\b)web/src/", re.I),
    "android": re.compile(r"\.kt\b|\.java\b|(?:/|\b)android/.+?/src/main/", re.I),
}

_DEFAULT_TARGET_EXTENSIONS = {
    "android": (".kt", ".java", ".xml", ".gradle.kts"),
    "ios": (".swift", ".m", ".mm", ".h"),
    "generic": (".py", ".ts", ".tsx", ".js", ".go", ".rs", ".kt", ".swift", ".java"),
}

_PLATFORM_DISPLAY = {
    "android": "Android",
    "ios": "iOS",
    "web": "Web",
    "generic": "target-platform",
}

_REF_FILE_HINTS = {
    "ios": "iOS (*.swift / ios/**)",
    "web": "Web (*.ts* / web/**)",
    "android": "Android (*.kt / android/**)",
}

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


def _compile_extra_ref_patterns(config: Optional[Dict[str, Any]]) -> List[str]:
    if not isinstance(config, dict):
        return []
    raw = config.get("foreign_path_patterns") or []
    return [str(p).strip().lower() for p in raw if isinstance(p, str) and p.strip()]


def _extra_web_tokens(config: Optional[Dict[str, Any]]) -> List[str]:
    cfg = config if isinstance(config, dict) else {}
    cfg_refs = set(cfg.get("reference_platforms") or ())
    if "web" not in cfg_refs:
        return []
    out: List[str] = []
    for pat in _compile_extra_ref_patterns(cfg):
        tok = pat.strip("/")
        if tok and "ios" not in tok and "android" not in tok and tok not in out:
            out.append(tok)
    return out


def _matches_ref_cue(query: str, platform: str, web_tokens: Sequence[str] = ()) -> bool:
    if platform == "ios":
        plat_alt = r"(?:ios|苹果)"
    elif platform == "android":
        plat_alt = r"(?:android|安卓)"
    elif platform == "web":
        extra_alt = "|".join(re.escape(t) for t in web_tokens)
        plat_alt = f"(?:web|网页|{extra_alt})" if extra_alt else r"(?:web|网页)"
    else:
        return False
    # Direct Chinese/English cue (e.g. "参考 iOS ...", "对齐 1JS ...", "align with web")
    direct = re.compile(rf"{_REF_VERB_PREFIX}[^。\n]{{0,48}}?{plat_alt}(?![a-z0-9_])", re.I)
    if direct.search(query):
        return True
    # Natural English with object in between (e.g. "Port the billing banner behavior from iOS to Android")
    english_from = re.compile(
        rf"\b(?:port|align|replicate|migrate|bring|mirror|follow|match|compare|reference)\b"
        rf"[^.\n]{{0,80}}?\b(?:from|with)\s+(?:the\s+)?{plat_alt}(?![a-z0-9_])",
        re.I,
    )
    return bool(english_from.search(query))


def infer_porting_intent(
    query: str,
    sticky_platform: Optional[str] = None,
    registered_platforms: Optional[Sequence[str]] = None,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Classify actionable cross-platform porting intent vs ordinary discussion/single-platform work."""
    if not isinstance(query, str) or not query.strip():
        return {
            "is_porting": False,
            "target_platform": sticky_platform,
            "reference_platforms": [],
        }

    # Never misfire on meta-discussions about NooMesh or capability/plugin architecture.
    if _META_DISCUSSION_RE.search(query):
        return {
            "is_porting": False,
            "target_platform": sticky_platform,
            "reference_platforms": [],
        }

    cfg = config if isinstance(config, dict) else {}
    require_explicit = bool(cfg.get("require_explicit_porting_intent", True))
    web_tokens = _extra_web_tokens(cfg)

    mentioned: Set[str] = set()
    if _ANDROID_RE.search(query):
        mentioned.add("android")
    if _IOS_RE.search(query):
        mentioned.add("ios")
    if _WEB_RE.search(query) or any(
        re.search(rf"(?<![a-z0-9_]){re.escape(tok)}(?![a-z0-9_])", query, re.I)
        for tok in web_tokens
    ):
        mentioned.add("web")

    reg_mobile = set(registered_platforms or ()) & {"android", "ios"}
    ref_hits = {plat for plat in ("ios", "web", "android") if _matches_ref_cue(query, plat, web_tokens)}
    target_hits = {plat for plat, pat in _TARGET_CUE_PATTERNS.items() if pat.search(query)}
    has_actionable_verb = bool(_ACTIONABLE_PORT_VERB_RE.search(query))

    if not mentioned:
        return {
            "is_porting": False,
            "target_platform": sticky_platform,
            "reference_platforms": [],
        }

    # Single platform mentioned.
    if len(mentioned) == 1:
        only = next(iter(mentioned))
        if only == "web":
            target = sticky_platform or (next(iter(reg_mobile)) if len(reg_mobile) == 1 else None)
            if target in ("android", "ios") and (not require_explicit or only in ref_hits or has_actionable_verb):
                return {
                    "is_porting": True,
                    "target_platform": target,
                    "reference_platforms": ["web"],
                }
            return {"is_porting": False, "target_platform": None, "reference_platforms": []}
        if sticky_platform in ("android", "ios") and only != sticky_platform:
            if only in ref_hits:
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

    # Multiple platforms mentioned (e.g., iOS + Android, Web + Android).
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
    if not target_plat or not refs:
        return {"is_porting": False, "target_platform": target_plat, "reference_platforms": []}

    # Pure comparative/conceptual questions without explicit porting/alignment cues do not trigger the gate.
    explicit_signal = bool((ref_hits & set(refs)) or (target_plat in target_hits and has_actionable_verb))
    if require_explicit and not explicit_signal:
        return {
            "is_porting": False,
            "target_platform": target_plat,
            "reference_platforms": [],
        }
    return {
        "is_porting": True,
        "target_platform": target_plat,
        "reference_platforms": refs,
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
    cleaned = [normalize_track_path(p) for p in paths if isinstance(p, str) and p.strip()]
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
    target_base = resolved_file.name.lower()
    rows = store.db.execute(
        "SELECT norm_path FROM session_viewed_paths WHERE session=? AND epoch=?",
        (session, epoch),
    ).fetchall()
    for row in rows:
        recorded = row["norm_path"]
        if recorded == target_norm or target_norm.endswith("/" + recorded.lstrip("/")):
            return True
        if recorded.rsplit("/", 1)[-1].lower() == target_base and len(recorded.split("/")) >= 2:
            if target_norm.lower().endswith(recorded.lower().lstrip("/")):
                return True
    return False


def _repo_boundaries(
    scope_roots: Sequence[Path],
    foreign_roots: Sequence[str] = (),
) -> List[str]:
    roots: List[str] = []
    seen: Set[str] = set()
    for root in scope_roots:
        resolved = Path(root).expanduser().resolve()
        top = _git_toplevel(resolved) or resolved
        norm = normalize_track_path(str(top))
        if norm not in seen:
            seen.add(norm)
            roots.append(norm)
    for raw in foreign_roots:
        if isinstance(raw, str) and raw.strip():
            norm = normalize_track_path(str(Path(raw).expanduser().resolve()))
            if norm not in seen:
                seen.add(norm)
                roots.append(norm)
    return roots


_WIN_ABS_RE = re.compile(r"^[A-Za-z]:/")


def _is_abs_norm_path(norm: str) -> bool:
    return norm.startswith("/") or bool(_WIN_ABS_RE.match(norm))


def _resolve_norm_path(raw: str) -> str:
    norm = normalize_track_path(raw)
    if _is_abs_norm_path(norm):
        try:
            return normalize_track_path(str(Path(norm).expanduser().resolve()))
        except OSError:
            return norm
    return norm


def _path_in_boundaries(norm_path: str, boundaries: Sequence[str]) -> bool:
    if not boundaries or not _is_abs_norm_path(norm_path):
        return True
    resolved = _resolve_norm_path(norm_path)
    case_fold = bool(_WIN_ABS_RE.match(norm_path) or _WIN_ABS_RE.match(resolved))
    for cand in (norm_path, resolved):
        c_cmp = cand.lower() if case_fold else cand
        for b in boundaries:
            b_cmp = b.lower() if case_fold else b
            if c_cmp == b_cmp or c_cmp.startswith(b_cmp + "/"):
                return True
    return False


def is_foreign_reference_source(
    path: str,
    target_platform: str,
    reference_platforms: Sequence[str],
    scope_roots: Sequence[Path] = (),
    config: Optional[Dict[str, Any]] = None,
) -> bool:
    """Return True only when `path` is a foreign-platform source file inside the workspace's repo scope."""
    norm = normalize_track_path(path)
    low = norm.lower()
    cfg = config if isinstance(config, dict) else {}
    foreign_roots = cfg.get("foreign_roots") or []
    extra_patterns = _compile_extra_ref_patterns(cfg)

    boundaries = _repo_boundaries(scope_roots, foreign_roots)
    in_scope = _path_in_boundaries(norm, boundaries)
    matched_extra = any(pat in low for pat in extra_patterns)
    # Ignore unrelated repositories (e.g., reading a Swift file in a totally different project).
    if not in_scope and not matched_extra:
        return False

    if matched_extra:
        return True

    refs = set(reference_platforms)
    if target_platform == "android":
        if "ios" in refs:
            if low.endswith((".swift", ".m", ".mm")) or "/ios/" in low or low.startswith("ios/"):
                return True
        if "web" in refs:
            if low.endswith((".tsx", ".jsx")) or "/web/" in low or low.startswith("web/"):
                return True
    elif target_platform == "ios":
        if "android" in refs:
            if low.endswith((".kt", ".java")) or "/android/" in low or low.startswith("android/"):
                return True
        if "web" in refs:
            if low.endswith((".tsx", ".jsx")) or "/web/" in low or low.startswith("web/"):
                return True
    return False


def is_target_production_source(
    path: str,
    workspace_roots: Sequence[Path],
    target_platform: str = "android",
    config: Optional[Dict[str, Any]] = None,
) -> bool:
    norm = normalize_track_path(path)
    low = norm.lower()
    cfg = config if isinstance(config, dict) else {}
    raw_exts = cfg.get("target_extensions")
    if isinstance(raw_exts, list) and raw_exts:
        extensions = tuple(str(e).lower() for e in raw_exts)
    else:
        extensions = _DEFAULT_TARGET_EXTENSIONS.get(target_platform, _DEFAULT_TARGET_EXTENSIONS["generic"])

    if not low.endswith(extensions):
        return False
    if any(marker in low for marker in ("/test/", "/tests/", "/androidtest/", "/.copilot/", "/.codex/", "/.local-learning-runtime/")):
        return False
    if low.endswith(("test.kt", "tests.kt", "test.swift", "tests.swift")):
        return False
    if _is_abs_norm_path(norm):
        resolved_norm = _resolve_norm_path(norm)
        case_fold = bool(_WIN_ABS_RE.match(norm) or _WIN_ABS_RE.match(resolved_norm))
        for root in workspace_roots:
            root_str = normalize_track_path(str(root.resolve()))
            r_cmp = root_str.lower() if case_fold else root_str
            for cand in (norm, resolved_norm):
                c_cmp = cand.lower() if case_fold else cand
                if c_cmp.startswith(r_cmp + "/"):
                    return True
        return False
    return "/src/main/" in low or "/sources/" in low or "/loc/" in low


def detect_cross_platform_behavior(
    tool_name: str,
    touched_paths: Sequence[str],
    target_platform: str,
    workspace_roots: Sequence[Path],
) -> Optional[Tuple[str, str]]:
    """Lightweight behavioral signal for passive one-time hints when capability is not yet enabled."""
    if target_platform not in ("android", "ios") or not touched_paths:
        return None
    candidate_refs = ("ios", "web") if target_platform == "android" else ("android", "web")
    if tool_name in READ_TOOLS:
        for raw_path in touched_paths:
            if is_foreign_reference_source(raw_path, target_platform, candidate_refs, scope_roots=workspace_roots):
                low = normalize_track_path(raw_path).lower()
                for ext in (".swift", ".m", ".mm", ".kt", ".java", ".tsx", ".jsx"):
                    if low.endswith(ext):
                        return ("foreign_read", ext)
                return ("foreign_read", "foreign_dir")
    if tool_name in EDIT_TOOLS:
        for raw_path in touched_paths:
            if is_target_production_source(raw_path, workspace_roots, target_platform=target_platform):
                low = normalize_track_path(raw_path).lower()
                suffix = Path(low).suffix or target_platform
                return ("target_edit", suffix)
    return None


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
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    precedents = collect_workspace_precedents(store, primary_workspace)
    target_plat = store.workspace(primary_workspace)["platform"]
    target_label = _PLATFORM_DISPLAY.get(target_plat, target_plat)
    cfg = config if isinstance(config, dict) else {}
    gate_label = str(cfg.get("gate_label") or "ChangeGate or FeatureGate").strip()
    ref_desc = " or ".join(_REF_FILE_HINTS.get(r, r) for r in reference_platforms) or "reference-platform"

    workflow = [
        (
            f"STEP 1 (Black-Box Subagent Isolation): NEVER read {ref_desc} source/PR diffs in the main agent. "
            "Delegate reference reading to a read-only `explore` subagent that returns ONLY a code-free "
            "Black-Box Behavior & Protocol Table (triggers, network call counts, DTO fields, UI state "
            "transitions, edge cases; zero foreign class/method/file names)."
        ),
        (
            f"STEP 2 (1:1 Local {target_label} Precedent Mapping): Read the matching existing {target_label} "
            "precedent files in `precedent_catalog` below with `view` before designing any class or layer."
        ),
        (
            f"STEP 3 (Baseline-Gap vs Feature Stack Split): Call `local_learning_porting_plan` to register "
            f"(a) the black-box behaviors, (b) the viewed {target_label} precedent files, and (c) `stack_plan` "
            f"separating `prerequisite` baseline/transport/catalog fixes (each with its own {gate_label} and "
            "separate PR branch) from `feature` UX changes."
        ),
    ]
    for extra in cfg.get("extra_step_notes") or []:
        if isinstance(extra, str) and extra.strip():
            workflow.append(extra.strip())

    return {
        "schema": "llr.porting_gate.v1",
        "capability": "cross-platform-porting",
        "workspace": primary_workspace,
        "target_platform": target_plat,
        "epoch": epoch,
        "porting_state": "NEEDS_PLAN",
        "reference_platforms": list(reference_platforms),
        "mandatory_workflow": workflow,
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


def _matches_foreign_leak(
    text: str,
    target_platform: str,
    reference_platforms: Sequence[str],
    config: Dict[str, Any],
) -> bool:
    refs = list(reference_platforms) or (["ios", "web"] if target_platform == "android" else ["android", "web"])
    for ref in refs:
        pat = _DEFAULT_FOREIGN_LEAK_BY_REF.get(ref)
        if pat is not None and pat.search(text):
            return True
    for raw_pat in config.get("foreign_leak_patterns") or []:
        if re.search(raw_pat, text, re.I):
            return True
    return False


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
    cap_cfg = get_capability_config(store, workspace, "cross-platform-porting", check_federated=True)
    require(
        cap_cfg is not None,
        f"CAPABILITY_DISABLED: 'cross-platform-porting' is not enabled for workspace '{workspace}'. "
        f"Enable it first with: llr capability-enable cross-platform-porting --workspace {workspace} --approve",
    )

    target_plat = store.workspace(workspace)["platform"]
    epoch, _, refs = get_porting_state(store, session)

    require(isinstance(black_box_behaviors, list) and 1 <= len(black_box_behaviors) <= 24,
            "black_box_behaviors must contain 1-24 behavior rows")
    for idx, row in enumerate(black_box_behaviors):
        object_fields(row, {"trigger", "expected_behavior"}, {"protocol_fields"})
        for key in ("trigger", "expected_behavior"):
            val = row.get(key)
            require(isinstance(val, str) and 1 <= len(val.strip()) <= 600,
                    f"black_box_behaviors[{idx}].{key} must be 1-600 chars")
            require(not _matches_foreign_leak(val, target_plat, refs, cap_cfg),
                    f"black_box_behaviors[{idx}].{key} leaks foreign source paths/classes; keep strictly black-box")

    require(isinstance(local_precedents, list) and 1 <= len(local_precedents) <= 16,
            "local_precedents must contain 1-16 verified target-repo precedent mappings")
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
