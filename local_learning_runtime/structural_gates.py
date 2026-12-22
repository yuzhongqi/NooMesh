"""Deterministic zero-model AST/regex structural gates over git diffs and workspace files.

This engine is opt-in per workspace via the `structural-diff-gates` capability pack.
No repository-specific or vendor-specific identifiers are hardcoded in NooMesh core;
teams declare custom single-owner, composite-eligibility, layer-purity, and guard rules
in their private per-workspace capability configuration.
"""

import json
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .capabilities import get_capability_config
from .core import Store, canonical, require
from .discovery import _git_toplevel, discover, federated_workspaces

_DIFF_FILE_RE = re.compile(r"^diff --git a/(\S+)\s+b/(\S+)", re.M)
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_STATE_COLLECTION_DECL_RE = re.compile(
    r"^\s*private\s+(?:val|var)\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?::[^=\n]+)?=\s*"
    r"(?:MutableStateFlow|mutableMapOf|mutableSetOf|mutableListOf|HashMap|HashSet|"
    r"LinkedHashMap|LinkedHashSet|ConcurrentHashMap|AtomicReference|AtomicBoolean)\b"
)
_PRIVATE_VAR_DECL_RE = re.compile(
    r"^\s*private\s+var\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?::[^=\n]+)?="
)

MAX_SINGLE_PR_PROD_FILES = 35
MAX_SINGLE_PR_TOTAL_FILES = 65
DEFAULT_RESET_METHODS = ("resetForContextChange", "softReset")
DEFAULT_SURVIVOR_TAG = "@IntentionalResetSurvivor"


def _is_test_or_snapshot(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lower()
    return (
        "/src/test/" in norm
        or "/src/androidtest/" in norm
        or norm.startswith(("src/test/", "src/androidtest/", "tests/"))
        or norm.endswith(("test.kt", "tests.kt", "test.swift", "tests.swift", ".png"))
    )


def _parse_unified_diff(diff_text: str) -> Dict[str, List[Tuple[int, str]]]:
    """Return {b_rel_path: [(line_no, added_line_text), ...]} excluding removed/context lines."""
    added_by_file: Dict[str, List[Tuple[int, str]]] = {}
    current_file: Optional[str] = None
    line_no = 0
    for raw_line in diff_text.splitlines():
        if raw_line.startswith("diff --git "):
            m = _DIFF_FILE_RE.match(raw_line)
            current_file = m.group(2) if m else None
            if current_file is not None:
                added_by_file.setdefault(current_file, [])
            continue
        if current_file is None:
            continue
        if raw_line.startswith("+++ b/"):
            current_file = raw_line[len("+++ b/"):].strip()
            added_by_file.setdefault(current_file, [])
            continue
        if raw_line.startswith("+++ /dev/null"):
            current_file = None
            continue
        if raw_line.startswith("@@ "):
            hm = _HUNK_HEADER_RE.match(raw_line)
            line_no = int(hm.group(1)) if hm else 1
            continue
        if raw_line.startswith("+") and not raw_line.startswith("+++"):
            added_by_file[current_file].append((line_no, raw_line[1:]))
            line_no += 1
        elif raw_line.startswith("-") and not raw_line.startswith("---"):
            continue
        else:
            line_no += 1
    return added_by_file


def _is_main_source(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    return "/src/main/" in norm or norm.startswith("src/main/") or "/sources/" in norm.lower()


def _module_key(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/")
    idx = norm.find("/src/")
    return norm[:idx] if idx > 0 else norm.rsplit("/", 1)[0]


def _extract_brace_block(text: str, open_brace_idx: int) -> str:
    depth = 0
    for idx in range(open_brace_idx, len(text)):
        ch = text[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace_idx + 1:idx]
    return text[open_brace_idx + 1:]


def _discover_composite_stems(
    roots: Sequence[Path],
    extra_files: Sequence[Path],
    rule: Dict[str, Any],
) -> Dict[str, str]:
    decl_re = re.compile(rule["declaration_regex"])
    globs = list(rule.get("declaration_globs") or [])
    template = str(rule["replacement_template"])
    search_subdirs = list(rule.get("search_subdirs") or [
        "android/core/src/main",
        "core/src/main",
        "src/main",
        ".",
    ])
    candidates: List[Path] = list(extra_files)
    for root in roots:
        if not root.is_dir():
            continue
        for sub_rel in search_subdirs:
            sub = root if sub_rel == "." else (root / sub_rel)
            if sub.is_dir():
                for pat in globs:
                    candidates.extend(sub.rglob(pat))
                break
    stems: Dict[str, str] = {}
    seen: Set[Path] = set()
    for path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        try:
            content = resolved.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for m in decl_re.finditer(content):
            stem = next((g for g in m.groups() if g), "")
            if stem:
                stems[stem.lower()] = template.replace("{stem}", stem)
    return stems


def _resolve_diff_file(rel_path: str, git_root: Optional[Path], ws_roots: Sequence[Path]) -> Optional[Path]:
    norm = rel_path.replace("\\", "/").lstrip("/")
    if git_root is not None:
        cand = (git_root / norm).resolve()
        if cand.is_file():
            return cand
    for root in ws_roots:
        cand = (root / norm).resolve()
        if cand.is_file():
            return cand
    return None


def _collect_git_diff(repo_dir: Path, base_ref: Optional[str]) -> Tuple[str, Optional[str]]:
    if base_ref:
        proc = subprocess.run(
            ["git", "--no-pager", "diff", f"{base_ref}...HEAD"],
            cwd=str(repo_dir), capture_output=True, text=True, timeout=20,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout, base_ref
    proc_head = subprocess.run(
        ["git", "--no-pager", "diff", "HEAD"],
        cwd=str(repo_dir), capture_output=True, text=True, timeout=20,
    )
    if proc_head.returncode == 0 and proc_head.stdout.strip():
        return proc_head.stdout, "HEAD"
    proc_prev = subprocess.run(
        ["git", "--no-pager", "diff", "HEAD~1..HEAD"],
        cwd=str(repo_dir), capture_output=True, text=True, timeout=20,
    )
    if proc_prev.returncode == 0:
        return proc_prev.stdout, "HEAD~1"
    return "", base_ref


def _run_external_checker(
    checker_cfg: Dict[str, Any],
    repo_dir: Path,
    workspace: Optional[str],
    used_ref: Optional[str],
    changed_files: List[str],
    diff_text: str,
) -> List[Dict[str, Any]]:
    argv = list(checker_cfg["argv"])
    timeout = int(checker_cfg.get("timeout_seconds", 30))
    payload = canonical({
        "workspace": workspace,
        "base_ref": used_ref,
        "changed_files": changed_files,
        "diff": diff_text[:512_000],
    })
    try:
        proc = subprocess.run(
            argv,
            input=payload,
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [{
            "rule": "external_checker",
            "severity": "WARN",
            "message": f"External structural checker failed to execute: {exc}",
        }]
    if not proc.stdout.strip():
        return []
    try:
        parsed = json.loads(proc.stdout)
    except ValueError:
        return []
    raw_items = parsed.get("violations") if isinstance(parsed, dict) else None
    if not isinstance(raw_items, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in raw_items[:32]:
        if isinstance(item, dict) and isinstance(item.get("message"), str):
            sev = item.get("severity")
            out.append({
                "rule": str(item.get("rule") or "external_checker"),
                "severity": sev if sev in ("ERROR", "WARN") else "WARN",
                "file": str(item.get("file", "")),
                "line": int(item["line"]) if isinstance(item.get("line"), int) else None,
                "message": item["message"][:500],
            })
    return out


def audit_diff(
    store: Store,
    cwd: Path,
    session: str = "audit",
    diff_text: Optional[str] = None,
    base_ref: Optional[str] = None,
    platform: Optional[str] = None,
    config_override: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run deterministic structural checks configured for the workspace's `structural-diff-gates` capability."""
    resolved_cwd = cwd.expanduser().resolve()
    require(resolved_cwd.is_dir(), "cwd must be an existing directory")

    found = discover(store, resolved_cwd, session, platform)
    if found["status"] != "DISCOVERED":
        prev = store.db.execute(
            "SELECT workspace FROM task_runs WHERE session=? ORDER BY updated_at DESC LIMIT 1",
            (session,),
        ).fetchone()
        if prev and prev[0]:
            found = discover(store, resolved_cwd, session, store.workspace(prev[0])["platform"])

    ws_roots: List[Path] = []
    workspace: Optional[str] = None
    if found["status"] == "DISCOVERED":
        workspace = found["workspace"]
        for ws_id in federated_workspaces(store, workspace):
            ws_roots.append(Path(store.workspace(ws_id)["root"]).resolve())
    else:
        ws_roots.append(resolved_cwd)

    if config_override is not None:
        cfg: Optional[Dict[str, Any]] = dict(config_override)
    elif workspace is not None:
        cfg = get_capability_config(store, workspace, "structural-diff-gates", check_federated=True)
    else:
        cfg = None

    if cfg is None:
        return {
            "schema": "llr.audit_diff.v1",
            "status": "CAPABILITY_DISABLED",
            "verdict": "SKIPPED",
            "workspace": workspace,
            "capability": "structural-diff-gates",
            "base_ref": base_ref,
            "changed_files": 0,
            "error_count": 0,
            "warn_count": 0,
            "violations": [],
            "model_calls": 0,
            "notice": (
                "Optional capability 'structural-diff-gates' is not enabled for this workspace. "
                f"Enable with: llr capability-enable structural-diff-gates --workspace {workspace or '<workspace>'} --approve"
            ),
        }

    git_root = _git_toplevel(resolved_cwd)
    used_ref = base_ref
    if diff_text is None:
        target_git = git_root or resolved_cwd
        diff_text, used_ref = _collect_git_diff(target_git, base_ref)

    added_by_file = _parse_unified_diff(diff_text or "")
    changed_files = sorted(added_by_file.keys())
    violations: List[Dict[str, Any]] = []

    # ------------------------------------------------------------------
    # Rule 1: single_gate_owner (workspace-configured symbol ownership)
    # ------------------------------------------------------------------
    for rule in cfg.get("single_owner_rules") or []:
        sym_re = re.compile(rule["symbol_regex"])
        prefix = str(rule.get("symbol_prefix") or "")
        exempt_files = tuple(rule.get("exempt_files") or ())
        forbidden_paths = tuple(rule.get("forbidden_path_substrings") or ())
        forbid_msg = str(
            rule.get("forbidden_message")
            or "Lower layer ({file}) reads {symbol}. Emit objective wire metadata and evaluate the gate in a single owner."
        )
        multi_msg = str(
            rule.get("multi_module_message")
            or "{symbol} is read across {count} modules ({modules}). Consolidate gate evaluation into a single owner."
        )

        gate_modules: Dict[str, Set[str]] = {}
        gate_locations: Dict[str, List[str]] = {}
        for rel_file, added_lines in added_by_file.items():
            if not _is_main_source(rel_file):
                continue
            if exempt_files and any(rel_file.endswith(ex) for ex in exempt_files):
                continue
            mod_key = _module_key(rel_file)
            norm = rel_file.replace("\\", "/")
            for line_no, text in added_lines:
                stripped = text.strip()
                if stripped.startswith(("//", "*", "/*")):
                    continue
                for gm in sym_re.finditer(text):
                    gname = next((g for g in gm.groups() if g), gm.group(0))
                    full_sym = f"{prefix}{gname}" if prefix and not gname.startswith(prefix) else gname
                    gate_modules.setdefault(full_sym, set()).add(mod_key)
                    gate_locations.setdefault(full_sym, []).append(f"{rel_file}:{line_no}")
                    if forbidden_paths and any(fp in norm for fp in forbidden_paths):
                        violations.append({
                            "rule": "single_gate_owner",
                            "severity": "ERROR",
                            "file": rel_file,
                            "line": line_no,
                            "symbol": full_sym,
                            "message": forbid_msg.format(file=rel_file, symbol=full_sym),
                        })
        for full_sym, mods in sorted(gate_modules.items()):
            if len(mods) > 1:
                violations.append({
                    "rule": "single_gate_owner",
                    "severity": "ERROR",
                    "file": gate_locations[full_sym][0].split(":", 1)[0],
                    "symbols": sorted(mods),
                    "message": multi_msg.format(
                        symbol=full_sym, count=len(mods), modules=", ".join(sorted(mods))
                    ),
                })

    # ------------------------------------------------------------------
    # Rule 2: composite_eligibility_bypass (workspace-configured wrappers)
    # ------------------------------------------------------------------
    resolved_changed_files = [
        p for p in (_resolve_diff_file(f, git_root, ws_roots) for f in changed_files)
        if p is not None
    ]
    for rule in cfg.get("composite_eligibility_rules") or []:
        composite_stems = _discover_composite_stems(ws_roots, resolved_changed_files, rule)
        if not composite_stems:
            continue
        raw_re = re.compile(rule["raw_read_regex"])
        target_suffixes = tuple(rule.get("target_file_suffixes") or (
            "UseCase.kt", "ViewModel.kt", "RepositoryImpl.kt", "Coordinator.kt", "Mode.kt",
        ))
        exempt_contains = tuple(rule.get("exempt_name_contains") or ())
        for rel_file, added_lines in added_by_file.items():
            if not _is_main_source(rel_file):
                continue
            base_name = rel_file.rsplit("/", 1)[-1]
            if exempt_contains and any(ex in base_name for ex in exempt_contains):
                continue
            if target_suffixes and not base_name.endswith(target_suffixes):
                continue
            for line_no, text in added_lines:
                stripped = text.strip()
                if stripped.startswith(("//", "*", "/*")):
                    continue
                for fm in raw_re.finditer(text):
                    stem = next((g for g in fm.groups() if g), "").lower()
                    if stem in composite_stems:
                        violations.append({
                            "rule": "composite_eligibility_bypass",
                            "severity": "ERROR",
                            "file": rel_file,
                            "line": line_no,
                            "symbol": fm.group(0),
                            "replacement": composite_stems[stem],
                            "message": (
                                f"{base_name} reads raw `{fm.group(0)}` instead of composite eligibility "
                                f"`{composite_stems[stem]}`, causing ineligible sessions to diverge."
                            ),
                        })

    # ------------------------------------------------------------------
    # Rule 3: state_reset_completeness (generic stateful reset invariant)
    # ------------------------------------------------------------------
    reset_methods = list(cfg.get("reset_methods") or DEFAULT_RESET_METHODS)
    survivor_tag = str(cfg.get("survivor_tag") or DEFAULT_SURVIVOR_TAG)
    default_survivors = frozenset(cfg.get("default_survivors") or ())
    reset_exts = tuple(str(e).lower() for e in (cfg.get("state_reset_extensions") or (".kt",)))
    reset_re = re.compile(r"\bfun\s+(" + "|".join(re.escape(m) for m in reset_methods) + r")\s*\(") if reset_methods else None

    if reset_re is not None:
        for rel_file, added_lines in added_by_file.items():
            if not _is_main_source(rel_file) or not rel_file.lower().endswith(reset_exts):
                continue
            disk_file = _resolve_diff_file(rel_file, git_root, ws_roots)
            if disk_file is None:
                continue
            try:
                full_text = disk_file.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            reset_match = reset_re.search(full_text)
            if not reset_match:
                continue
            reset_name = reset_match.group(1)
            brace_idx = full_text.find("{", reset_match.end())
            if brace_idx < 0:
                continue
            reset_body = _extract_brace_block(full_text, brace_idx)
            added_field_names: Set[str] = set()
            for _, line_text in added_lines:
                m1 = _STATE_COLLECTION_DECL_RE.match(line_text)
                m2 = _PRIVATE_VAR_DECL_RE.match(line_text) if m1 is None else None
                fname = m1.group(1) if m1 else (m2.group(1) if m2 else None)
                if fname and survivor_tag not in line_text and fname not in default_survivors:
                    added_field_names.add(fname)
            all_lines = full_text.splitlines()
            for idx, fline in enumerate(all_lines):
                prev_line = all_lines[idx - 1] if idx > 0 else ""
                if survivor_tag in fline or survivor_tag in prev_line:
                    continue
                m1 = _STATE_COLLECTION_DECL_RE.match(fline)
                m2 = _PRIVATE_VAR_DECL_RE.match(fline) if m1 is None else None
                fname = m1.group(1) if m1 else (m2.group(1) if m2 else None)
                if fname and fname in added_field_names:
                    if not re.search(rf"\b{re.escape(fname)}\b", reset_body):
                        violations.append({
                            "rule": "state_reset_completeness",
                            "severity": "ERROR",
                            "file": rel_file,
                            "line": idx + 1,
                            "symbol": fname,
                            "message": (
                                f"Mutable state field `{fname}` in `{rel_file.rsplit('/', 1)[-1]}` is not cleared "
                                f"inside `{reset_name}()`. Clear it on context/session reset or annotate with "
                                f"`// {survivor_tag}` if intentionally preserved."
                            ),
                        })

    # ------------------------------------------------------------------
    # Rule 4: layer_purity_and_choke_point (workspace-configured rules)
    # ------------------------------------------------------------------
    for rule in cfg.get("forbidden_pattern_rules") or []:
        pat_re = re.compile(rule["regex"])
        path_includes = tuple(rule["path_includes"])
        exts = tuple(str(e).lower() for e in (rule.get("extensions") or (".kt", ".java", ".swift")))
        sev = str(rule.get("severity") or "ERROR")
        subrule = str(rule["subrule"])
        msg_tpl = str(rule["message"])
        for rel_file, added_lines in added_by_file.items():
            if not _is_main_source(rel_file) or not rel_file.lower().endswith(exts):
                continue
            norm = rel_file.replace("\\", "/")
            if not all(seg in norm for seg in path_includes):
                continue
            base_name = norm.rsplit("/", 1)[-1]
            for line_no, text in added_lines:
                stripped = text.strip()
                if stripped.startswith(("//", "*", "/*")):
                    continue
                m = pat_re.search(text)
                if m:
                    matched_sym = next((g for g in m.groups() if g), m.group(0))
                    item: Dict[str, Any] = {
                        "rule": "layer_purity_and_choke_point",
                        "subrule": subrule,
                        "severity": sev,
                        "file": rel_file,
                        "line": line_no,
                        "message": msg_tpl.format(file=base_name, path=rel_file, match=matched_sym),
                    }
                    if matched_sym:
                        item["symbol"] = matched_sym
                    violations.append(item)

    for rule in cfg.get("scattered_guard_rules") or []:
        guard_re = re.compile(rule["guard_call_regex"])
        caller_suffixes = tuple(rule["caller_file_suffixes"])
        min_files = int(rule.get("min_files", 3))
        sev = str(rule.get("severity") or "ERROR")
        subrule = str(rule.get("subrule") or "scattered_caller_guard")
        msg_tpl = str(
            rule.get("message")
            or "Guard `{guard}(...)` is scattered across {count} caller files ({files}). Consolidate into a single choke point."
        )
        guard_call_files: Dict[str, Set[str]] = {}
        for rel_file, added_lines in added_by_file.items():
            if not _is_main_source(rel_file):
                continue
            base_name = rel_file.replace("\\", "/").rsplit("/", 1)[-1]
            if not base_name.endswith(caller_suffixes):
                continue
            for _, text in added_lines:
                stripped = text.strip()
                if stripped.startswith(("//", "*", "/*")):
                    continue
                for gm in guard_re.finditer(text):
                    gname = next((g for g in gm.groups() if g), gm.group(0))
                    if "fun " + gname not in text and "func " + gname not in text:
                        guard_call_files.setdefault(gname, set()).add(rel_file)
        for guard_fn, caller_files in sorted(guard_call_files.items()):
            if len(caller_files) >= min_files:
                violations.append({
                    "rule": "layer_purity_and_choke_point",
                    "subrule": subrule,
                    "severity": sev,
                    "symbols": sorted(caller_files),
                    "message": msg_tpl.format(
                        guard=guard_fn,
                        count=len(caller_files),
                        files=", ".join(f.rsplit("/", 1)[-1] for f in sorted(caller_files)),
                    ),
                })

    # ------------------------------------------------------------------
    # Rule 5: pr_scope_and_stack_split (generic budget + optional layers)
    # ------------------------------------------------------------------
    max_prod = int(cfg.get("max_prod_files", MAX_SINGLE_PR_PROD_FILES))
    max_total = int(cfg.get("max_total_files", MAX_SINGLE_PR_TOTAL_FILES))
    stacked_markers = tuple(cfg.get("stacked_base_markers") or ())
    is_stacked_base = bool(used_ref and any(marker in used_ref for marker in stacked_markers))
    prod_changed_files = [f for f in changed_files if not _is_test_or_snapshot(f)]

    if len(prod_changed_files) > max_prod or len(changed_files) > max_total:
        violations.append({
            "rule": "pr_scope_and_stack_split",
            "severity": "WARN",
            "changed_file_count": len(changed_files),
            "production_file_count": len(prod_changed_files),
            "message": (
                f"Diff touches {len(prod_changed_files)} production files ({len(changed_files)} total, "
                f"limit {max_prod} prod / {max_total} total). "
                "Split prerequisite transport/baseline changes and gated UX into stacked PRs."
            ),
        })

    layer_rules = cfg.get("layer_rules") or {}
    if isinstance(layer_rules, dict) and layer_rules:
        min_layers = int(cfg.get("min_layers_for_split", 3))
        layers_touched: Set[str] = set()
        for rel_file in changed_files:
            if not _is_main_source(rel_file):
                continue
            norm = rel_file.replace("\\", "/")
            for layer_name, patterns in layer_rules.items():
                if any(pat in norm for pat in patterns):
                    layers_touched.add(layer_name)
                    break
        if len(layers_touched) >= min_layers and not is_stacked_base:
            violations.append({
                "rule": "pr_scope_and_stack_split",
                "severity": "WARN",
                "layers": sorted(layers_touched),
                "message": (
                    f"Single branch modifies {len(layers_touched)} layers together ({', '.join(sorted(layers_touched))}). "
                    "Extract lower-layer prerequisite changes into standalone gate-protected PRs."
                ),
            })

    # Optional pre-approved external checker
    ext_cfg = cfg.get("external_checker")
    if isinstance(ext_cfg, dict) and ext_cfg.get("argv"):
        violations.extend(
            _run_external_checker(ext_cfg, git_root or resolved_cwd, workspace, used_ref, changed_files, diff_text or "")
        )

    error_count = sum(1 for v in violations if v["severity"] == "ERROR")
    warn_count = sum(1 for v in violations if v["severity"] == "WARN")
    verdict = "FAIL" if error_count > 0 else ("SPLIT_ADVISORY" if warn_count > 0 else "PASS")
    return {
        "schema": "llr.audit_diff.v1",
        "verdict": verdict,
        "workspace": workspace,
        "base_ref": used_ref,
        "changed_files": len(changed_files),
        "error_count": error_count,
        "warn_count": warn_count,
        "violations": violations,
        "model_calls": 0,
    }
