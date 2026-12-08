"""Deterministic zero-model AST/regex structural gates over git diffs and workspace files."""

import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .core import Store, require
from .discovery import _git_toplevel, discover, federated_workspaces

_DIFF_FILE_RE = re.compile(r"^diff --git a/(\S+)\s+b/(\S+)", re.M)
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_OCM_CHANGE_GATE_RE = re.compile(r"\bOcmChangeGates\.([A-Z0-9_]+)\b")
_COMPOSITE_ACTIVE_DECL_RE = re.compile(
    r"\bval\s+CopilotHostConfigProvider\.is([A-Za-z0-9_]+)Active\s*:\s*Boolean\b"
)
_RAW_FG_READ_RE = re.compile(
    r"\bfeatureGator\.(?:enable([A-Za-z0-9_]+)|is([A-Za-z0-9_]+)Enabled)\b"
)
_STATE_COLLECTION_DECL_RE = re.compile(
    r"^\s*private\s+(?:val|var)\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?::[^=\n]+)?=\s*"
    r"(?:MutableStateFlow|mutableMapOf|mutableSetOf|mutableListOf|HashMap|HashSet|"
    r"LinkedHashMap|LinkedHashSet|ConcurrentHashMap|AtomicReference|AtomicBoolean)\b"
)
_PRIVATE_VAR_DECL_RE = re.compile(
    r"^\s*private\s+var\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?::[^=\n]+)?="
)
_RESET_METHOD_RE = re.compile(r"\bfun\s+(resetForContextChange|softReset)\s*\(")
_INTENTIONAL_SURVIVOR_TAG = "@IntentionalResetSurvivor"
_DEFAULT_RESET_SURVIVORS = frozenset({"refreshingModels"})

_STREAMHUB_MUTABLE_STATE_RE = re.compile(
    r"\b(?:ConcurrentHashMap|mutableMapOf|mutableSetOf|mutableListOf|MutableStateFlow|"
    r"LinkedHashMap|LinkedHashSet|HashMap|HashSet)\b|^\s*private\s+var\s+"
)
_VENDOR_MODEL_LITERAL_RE = re.compile(
    r'"((?:Claude|Gpt|Grok|DeepSeek)_[A-Za-z0-9_]+)"'
)
_GUARD_CALL_RE = re.compile(
    r"\b((?:block|hold|shouldBlock|shouldHold|reprompt)[A-Za-z0-9_]*)\s*\("
)

def _is_test_or_snapshot(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lower()
    return (
        "/src/test/" in norm
        or "/src/androidtest/" in norm
        or norm.startswith(("src/test/", "src/androidtest/", "tests/"))
        or norm.endswith(("test.kt", "tests.kt", ".png"))
    )


MAX_SINGLE_PR_PROD_FILES = 35
MAX_SINGLE_PR_TOTAL_FILES = 65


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
    return "/src/main/" in norm or norm.startswith("src/main/")


def _gradle_module_key(rel_path: str) -> str:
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


def _discover_composite_eligibility_stems(roots: Sequence[Path], extra_files: Sequence[Path]) -> Dict[str, str]:
    """Return {lowercase_stem: 'CopilotHostConfigProvider.is<Stem>Active'}."""
    stems: Dict[str, str] = {}
    candidates: List[Path] = list(extra_files)
    for root in roots:
        if not root.is_dir():
            continue
        for sub in (
            root / "android" / "core" / "src" / "main",
            root / "core" / "src" / "main",
            root / "src" / "main",
            root,
        ):
            if sub.is_dir():
                candidates.extend(sub.rglob("*Eligibility*.kt"))
                candidates.extend(sub.rglob("*HostConfigProvider*.kt"))
                break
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
        for m in _COMPOSITE_ACTIVE_DECL_RE.finditer(content):
            stem = m.group(1)
            stems[stem.lower()] = f"hostConfigProvider.is{stem}Active"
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


def audit_diff(
    store: Store,
    cwd: Path,
    session: str = "audit",
    diff_text: Optional[str] = None,
    base_ref: Optional[str] = None,
    platform: Optional[str] = None,
) -> Dict[str, Any]:
    """Run all 5 deterministic structural checks over a unified diff + current workspace files."""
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

    git_root = _git_toplevel(resolved_cwd)
    used_ref = base_ref
    if diff_text is None:
        target_git = git_root or resolved_cwd
        diff_text, used_ref = _collect_git_diff(target_git, base_ref)

    added_by_file = _parse_unified_diff(diff_text or "")
    changed_files = sorted(added_by_file.keys())
    violations: List[Dict[str, Any]] = []

    # ------------------------------------------------------------------
    # Rule 1: single_gate_owner
    # ------------------------------------------------------------------
    gate_modules: Dict[str, Set[str]] = {}
    gate_locations: Dict[str, List[str]] = {}
    for rel_file, added_lines in added_by_file.items():
        if not _is_main_source(rel_file) or rel_file.endswith("OcmChangeGateProvider.kt"):
            continue
        mod_key = _gradle_module_key(rel_file)
        norm = rel_file.replace("\\", "/")
        for line_no, text in added_lines:
            stripped = text.strip()
            if stripped.startswith(("//", "*", "/*")):
                continue
            for gm in _OCM_CHANGE_GATE_RE.finditer(text):
                gname = gm.group(1)
                gate_modules.setdefault(gname, set()).add(mod_key)
                gate_locations.setdefault(gname, []).append(f"{rel_file}:{line_no}")
                if "services/sydney/" in norm:
                    violations.append({
                        "rule": "single_gate_owner",
                        "severity": "ERROR",
                        "file": rel_file,
                        "line": line_no,
                        "symbol": f"OcmChangeGates.{gname}",
                        "message": (
                            f"Transport/parser layer ({rel_file}) reads OcmChangeGates.{gname}. "
                            "Emit objective wire metadata (e.g. isInterim = true) from Sydney and "
                            "evaluate the change gate in a single :core owner."
                        ),
                    })
    for gname, mods in sorted(gate_modules.items()):
        if len(mods) > 1:
            violations.append({
                "rule": "single_gate_owner",
                "severity": "ERROR",
                "file": gate_locations[gname][0].split(":", 1)[0],
                "symbols": sorted(mods),
                "message": (
                    f"OcmChangeGates.{gname} is read across {len(mods)} modules ({', '.join(sorted(mods))}). "
                    "Consolidate policy/rollback gate evaluation into a single :core owner."
                ),
            })

    # ------------------------------------------------------------------
    # Rule 2: composite_eligibility_bypass
    # ------------------------------------------------------------------
    resolved_changed_files = [
        p for p in (_resolve_diff_file(f, git_root, ws_roots) for f in changed_files)
        if p is not None
    ]
    composite_stems = _discover_composite_eligibility_stems(ws_roots, resolved_changed_files)
    for rel_file, added_lines in added_by_file.items():
        if not _is_main_source(rel_file):
            continue
        base_name = rel_file.rsplit("/", 1)[-1]
        if "Eligibility" in base_name or "HostConfigProvider" in base_name or "FeatureGator" in base_name:
            continue
        if not base_name.endswith(("UseCase.kt", "ViewModel.kt", "RepositoryImpl.kt", "Coordinator.kt", "Mode.kt")):
            continue
        for line_no, text in added_lines:
            stripped = text.strip()
            if stripped.startswith(("//", "*", "/*")):
                continue
            for fm in _RAW_FG_READ_RE.finditer(text):
                stem = (fm.group(1) or fm.group(2) or "").lower()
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
                            f"`{composite_stems[stem]}`, causing profile/account-ineligible sessions to diverge."
                        ),
                    })

    # ------------------------------------------------------------------
    # Rule 3: state_reset_completeness
    # ------------------------------------------------------------------
    for rel_file, added_lines in added_by_file.items():
        if not _is_main_source(rel_file) or not rel_file.endswith(".kt"):
            continue
        disk_file = _resolve_diff_file(rel_file, git_root, ws_roots)
        if disk_file is None:
            continue
        try:
            full_text = disk_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        reset_match = _RESET_METHOD_RE.search(full_text)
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
            if fname and _INTENTIONAL_SURVIVOR_TAG not in line_text and fname not in _DEFAULT_RESET_SURVIVORS:
                added_field_names.add(fname)
        # Also audit all mutable state fields declared in the file unless tagged as survivor.
        all_lines = full_text.splitlines()
        for idx, fline in enumerate(all_lines):
            prev_line = all_lines[idx - 1] if idx > 0 else ""
            if _INTENTIONAL_SURVIVOR_TAG in fline or _INTENTIONAL_SURVIVOR_TAG in prev_line:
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
                            f"`// {_INTENTIONAL_SURVIVOR_TAG}` if intentionally preserved."
                        ),
                    })

    # ------------------------------------------------------------------
    # Rule 4: layer_purity_and_choke_point
    # ------------------------------------------------------------------
    guard_call_files: Dict[str, Set[str]] = {}
    for rel_file, added_lines in added_by_file.items():
        if not _is_main_source(rel_file) or not rel_file.endswith(".kt"):
            continue
        norm = rel_file.replace("\\", "/")
        base_name = norm.rsplit("/", 1)[-1]
        is_streamhub_contributor = (
            "streamhub-chat-service/" in norm and "/contributors/" in norm
        )
        is_ocm_core = (
            norm.startswith("ocm/android/core/src/main/")
            or "/ocm/android/core/src/main/" in norm
            or norm.startswith("android/core/src/main/")
        )
        is_entrypoint_caller = base_name.endswith(("UseCase.kt", "ComposerMode.kt", "ViewModel.kt"))

        for line_no, text in added_lines:
            stripped = text.strip()
            if stripped.startswith(("//", "*", "/*")):
                continue
            if is_streamhub_contributor and _STREAMHUB_MUTABLE_STATE_RE.search(text):
                violations.append({
                    "rule": "layer_purity_and_choke_point",
                    "subrule": "stateless_streamhub_contributor",
                    "severity": "ERROR",
                    "file": rel_file,
                    "line": line_no,
                    "message": (
                        f"Stateful field added to StreamHub contributor `{base_name}`. "
                        "Per PIPELINE_ARCHITECTURE.md, StreamHub contributors must remain stateless; "
                        "keep per-request/conversation state in `:core` `ChatSessionImpl`."
                    ),
                })
            if is_ocm_core:
                vm = _VENDOR_MODEL_LITERAL_RE.search(text)
                if vm:
                    violations.append({
                        "rule": "layer_purity_and_choke_point",
                        "subrule": "core_vendor_model_literal",
                        "severity": "ERROR",
                        "file": rel_file,
                        "line": line_no,
                        "symbol": vm.group(1),
                        "message": (
                            f"Vendor model literal `\"{vm.group(1)}\"` added to `:core` (`{base_name}`). "
                            "Keep `:core` vendor-agnostic; normalize in `:services:sydney` or derive from "
                            "`submittedModel` + server catalog leaves."
                        ),
                    })
            if is_entrypoint_caller:
                for gm in _GUARD_CALL_RE.finditer(text):
                    if "fun " + gm.group(1) not in text:
                        guard_call_files.setdefault(gm.group(1), set()).add(rel_file)

    for guard_fn, caller_files in sorted(guard_call_files.items()):
        if len(caller_files) >= 3:
            violations.append({
                "rule": "layer_purity_and_choke_point",
                "subrule": "scattered_caller_guard",
                "severity": "ERROR",
                "symbols": sorted(caller_files),
                "message": (
                    f"Guard `{guard_fn}(...)` is scattered across {len(caller_files)} caller files "
                    f"({', '.join(f.rsplit('/', 1)[-1] for f in sorted(caller_files))}). "
                    "Consolidate into a single `:core` repository/coordinator choke point returning a typed outcome."
                ),
            })

    # ------------------------------------------------------------------
    # Rule 5: pr_scope_and_stack_split
    # ------------------------------------------------------------------
    layers_touched: Set[str] = set()
    for rel_file in changed_files:
        if not _is_main_source(rel_file):
            continue
        norm = rel_file.replace("\\", "/")
        if "services/sydney/" in norm:
            layers_touched.add("sydney_transport_parser")
        elif "core/src/main/" in norm:
            layers_touched.add("core_domain")
        elif any(seg in norm for seg in ("ui/src/main/", "features/", "officemobile/")):
            layers_touched.add("ui_or_host")

    prod_changed_files = [f for f in changed_files if not _is_test_or_snapshot(f)]
    is_stacked_base = bool(used_ref and "user/" in used_ref)
    if len(prod_changed_files) > MAX_SINGLE_PR_PROD_FILES or len(changed_files) > MAX_SINGLE_PR_TOTAL_FILES:
        violations.append({
            "rule": "pr_scope_and_stack_split",
            "severity": "WARN",
            "changed_file_count": len(changed_files),
            "production_file_count": len(prod_changed_files),
            "message": (
                f"Diff touches {len(prod_changed_files)} production files ({len(changed_files)} total, "
                f"limit {MAX_SINGLE_PR_PROD_FILES} prod / {MAX_SINGLE_PR_TOTAL_FILES} total). "
                "Split transport/protocol prerequisites, domain/catalog isolation, and gated UX into stacked PRs."
            ),
        })
    if len(layers_touched) >= 3 and not is_stacked_base:
        violations.append({
            "rule": "pr_scope_and_stack_split",
            "severity": "WARN",
            "layers": sorted(layers_touched),
            "message": (
                "Single branch modifies Sydney transport/parser + :core domain + UI/Host layers together. "
                "Extract transport/parser and baseline catalog changes into standalone ChangeGate-protected prerequisite PRs."
            ),
        })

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
