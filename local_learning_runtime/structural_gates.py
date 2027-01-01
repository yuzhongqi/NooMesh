"""Deterministic zero-model structural gate engine driven by workspace rulepacks."""

import json
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .core import RuntimeErrorBase, Store, require
from .discovery import _git_toplevel, discover, federated_workspaces
from .rulepacks import (
    DEFAULT_PRIVATE_VAR_REGEX,
    DEFAULT_STATE_COLLECTION_REGEX,
    DEFAULT_SWIFT_PRIVATE_VAR_REGEX,
    DEFAULT_SWIFT_STATE_COLLECTION_REGEX,
    DEFAULT_SURVIVOR_ANNOTATION,
    load_effective_rulepack,
    merge_rulepack_specs,
    validate_rulepack,
)

_DIFF_FILE_RE = re.compile(r"^diff --git a/(\S+)\s+b/(\S+)", re.M)
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_TEMPLATE_KEY_RE = re.compile(r"\{([a-z_]+)\}")


def _render_template(template: str, values: Dict[str, Any]) -> str:
    """Safely substitute simple `{key}` placeholders without Python str.format attribute traversal or KeyError."""
    return _TEMPLATE_KEY_RE.sub(
        lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0),
        template,
    )


_NON_PROD_FILENAMES = frozenset((
    "package.swift", "project.swift", "workspace.swift", "podfile", "podfile.lock",
    "cmakelists.txt", "makefile", "dockerfile", "build.gradle", "build.gradle.kts",
    "settings.gradle", "settings.gradle.kts",
))
_NON_PROD_SUFFIXES = (
    ".md", ".rst", ".txt", ".json", ".yaml", ".yml", ".toml", ".xml", ".pro", ".api",
    ".gradle", ".gradle.kts", ".podspec", ".pbxproj", ".xcworkspacedata", ".plist",
    ".strings", ".xcstrings", ".storyboard", ".xib", ".png", ".jpg", ".svg", ".pdf",
    ".lock", ".kql", ".sql",
)
_PROD_CODE_SUFFIXES = (
    ".kt", ".java", ".swift", ".m", ".mm", ".h", ".hpp", ".c", ".cpp", ".cc",
    ".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".cs", ".rb", ".scala",
)


_TEST_STEM_RE = re.compile(r"(?:^test_|_tests?$|\.test$|\.spec$|(?<=[a-z0-9])Tests?$|(?<=[a-z0-9])Spec$|^Tests?$)")


def _is_test_or_snapshot(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    low = norm.lower()
    if low.endswith(".png"):
        return True
    parts = [seg for seg in norm.split("/") if seg]
    if any(
        seg.lower() in ("test", "tests", "androidtest", "uitests", "unittests", "__tests__", "snapshots", "__snapshots__")
        or seg.lower().endswith(("tests", "uitests", "unittests"))
        for seg in parts[:-1]
    ):
        return True
    stem = Path(norm).stem
    return bool(_TEST_STEM_RE.search(stem))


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
    """Return True for production source files across JVM, Swift/ObjC, and multi-language layouts."""
    if _is_test_or_snapshot(rel_path):
        return False
    norm = rel_path.replace("\\", "/")
    low = norm.lower()
    base = low.rsplit("/", 1)[-1]
    if base in _NON_PROD_FILENAMES or low.endswith(_NON_PROD_SUFFIXES):
        return False
    if low.endswith((".kt", ".java")):
        if "/src/" in low or low.startswith("src/"):
            return "/src/main/" in low or low.startswith("src/main/")
        return True
    return low.endswith(_PROD_CODE_SUFFIXES)


def _gradle_module_key(rel_path: str) -> str:
    """Derive a stable module/target key across Gradle, SwiftPM/Tuist/CocoaPods, and generic layouts."""
    norm = rel_path.replace("\\", "/").strip("/")
    for marker in ("/src/", "/Sources/", "/Source/", "/sources/"):
        idx = norm.find(marker)
        if idx > 0:
            return norm[:idx]
    parts = norm.split("/")
    if len(parts) >= 3:
        return "/".join(parts[:2])
    return parts[0] if len(parts) == 2 else norm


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


def _matching_layers(norm_path: str, layers: Sequence[Dict[str, Any]]) -> Set[str]:
    matched: Set[str] = set()
    for layer in layers:
        for frag in layer["path_any_contains"]:
            if frag in norm_path or norm_path.startswith(frag.lstrip("/")):
                matched.add(layer["name"])
                break
    return matched


def _first_matching_layer(norm_path: str, layers: Sequence[Dict[str, Any]]) -> Optional[str]:
    for layer in layers:
        for frag in layer["path_any_contains"]:
            if frag in norm_path or norm_path.startswith(frag.lstrip("/")):
                return layer["name"]
    return None


def _first_group(match: re.Match) -> str:
    for grp in match.groups():
        if grp is not None and grp != "":
            return grp
    return match.group(0)


def _matches_extensions(rel_file: str, extensions: Optional[Sequence[str]]) -> bool:
    if not extensions:
        return True
    low = rel_file.lower()
    return any(low.endswith(ext.lower()) for ext in extensions)


def _resolve_diff_file(rel_path: str, git_root: Optional[Path], ws_roots: Sequence[Path]) -> Optional[Path]:
    norm = rel_path.replace("\\", "/").lstrip("/")
    if not norm or ".." in Path(norm).parts:
        return None
    roots: List[Path] = []
    if git_root is not None:
        roots.append(git_root)
    roots.extend(ws_roots)
    for root in roots:
        try:
            resolved_root = root.resolve()
            raw = resolved_root / norm
            if raw.is_symlink():
                continue
            cand = raw.resolve()
            if cand.is_relative_to(resolved_root) and cand.is_file():
                return cand
        except OSError:
            continue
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


def _make_violation(rule: Dict[str, Any], default_severity: str, **extra: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "rule": rule.get("rule_name", rule["id"]),
        "severity": rule.get("severity", default_severity),
    }
    if rule.get("subrule"):
        out["subrule"] = rule["subrule"]
    out.update(extra)
    return out


def _eval_single_symbol_owner(
    rule: Dict[str, Any],
    added_by_file: Dict[str, List[Tuple[int, str]]],
    layers: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    violations: List[Dict[str, Any]] = []
    sym_rx = re.compile(rule["symbol_regex"])
    sym_prefix = rule.get("symbol_prefix", "")
    ignore_suffixes = tuple(rule.get("ignore_file_suffixes", ()))
    forbidden_layers = set(rule.get("forbidden_layers", ()))
    max_modules = int(rule.get("max_modules", 1))
    forbidden_msg = rule.get(
        "forbidden_layer_message",
        "Forbidden layer ({file}) reads `{symbol}`. Consolidate evaluation in a single policy owner.",
    )
    spread_msg = rule.get(
        "spread_message",
        "`{symbol}` is read across {count} modules ({modules}). Consolidate evaluation into a single owner.",
    )

    gate_modules: Dict[str, Set[str]] = {}
    gate_locations: Dict[str, List[str]] = {}
    for rel_file, added_lines in added_by_file.items():
        if not _is_main_source(rel_file):
            continue
        if ignore_suffixes and rel_file.endswith(ignore_suffixes):
            continue
        mod_key = _gradle_module_key(rel_file)
        norm = rel_file.replace("\\", "/")
        file_layers = _matching_layers(norm, layers) if forbidden_layers else set()
        for line_no, text in added_lines:
            stripped = text.strip()
            if stripped.startswith(("//", "*", "/*")):
                continue
            for gm in sym_rx.finditer(text):
                gname = _first_group(gm)
                full_sym = f"{sym_prefix}{gname}"
                gate_modules.setdefault(gname, set()).add(mod_key)
                gate_locations.setdefault(gname, []).append(f"{rel_file}:{line_no}")
                if forbidden_layers and (file_layers & forbidden_layers):
                    violations.append(_make_violation(
                        rule, "ERROR",
                        file=rel_file,
                        line=line_no,
                        symbol=full_sym,
                        message=_render_template(forbidden_msg, {"file": rel_file, "symbol": full_sym, "name": gname}),
                    ))
    for gname, mods in sorted(gate_modules.items()):
        if len(mods) > max_modules:
            full_sym = f"{sym_prefix}{gname}"
            violations.append(_make_violation(
                rule, "ERROR",
                file=gate_locations[gname][0].split(":", 1)[0],
                symbols=sorted(mods),
                message=_render_template(spread_msg, {
                    "symbol": full_sym, "name": gname, "count": len(mods), "modules": ", ".join(sorted(mods)),
                }),
            ))
    return violations


def _discover_wrapper_stems(
    roots: Sequence[Path],
    extra_files: Sequence[Path],
    search_roots: Sequence[str],
    file_globs: Sequence[str],
    decl_rx: re.Pattern,
    replacement_template: str,
    git_root: Optional[Path] = None,
) -> Dict[str, str]:
    stems: Dict[str, str] = {}
    candidates: List[Tuple[Path, Path]] = [(p, p.parent) for p in extra_files]
    explicit_roots = list(search_roots) if search_roots else []
    for root in roots:
        if not root.is_dir():
            continue
        resolved_root = root.resolve()
        sub_list = explicit_roots if explicit_roots else ["Sources", "src/main"]
        matched_any = False
        for rel_sub in sub_list:
            sub = resolved_root if rel_sub in ("", ".") else (resolved_root / rel_sub)
            if sub.is_symlink() or not sub.is_dir():
                continue
            try:
                if not sub.resolve().is_relative_to(resolved_root):
                    continue
            except OSError:
                continue
            matched_any = True
            for pat in file_globs:
                for hit in sub.rglob(pat):
                    candidates.append((hit, resolved_root))
        if not explicit_roots and not matched_any:
            for pat in file_globs:
                for hit in resolved_root.rglob(pat):
                    candidates.append((hit, resolved_root))
    # For monorepo alias checkouts where a federated subproject sits under git_root,
    # only inspect explicit relative search_roots (never rglob a bare monorepo root).
    if git_root is not None and git_root.is_dir() and explicit_roots:
        resolved_git = git_root.resolve()
        resolved_ws = {r.resolve() for r in roots if r.is_dir()}
        if resolved_git not in resolved_ws:
            for rel_sub in explicit_roots:
                if rel_sub in ("", "."):
                    continue
                sub = resolved_git / rel_sub
                if sub.is_symlink() or not sub.is_dir():
                    continue
                try:
                    if not sub.resolve().is_relative_to(resolved_git):
                        continue
                except OSError:
                    continue
                for pat in file_globs:
                    for hit in sub.rglob(pat):
                        candidates.append((hit, resolved_git))
    seen: Set[Path] = set()
    for path, boundary in candidates:
        if path.is_symlink():
            continue
        try:
            resolved = path.resolve()
            if not resolved.is_relative_to(boundary.resolve()):
                continue
        except OSError:
            continue
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        try:
            content = resolved.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for m in decl_rx.finditer(content):
            stem = _first_group(m)
            stems[stem.lower()] = _render_template(replacement_template, {"stem": stem})
    return stems


def _eval_wrapper_bypass(
    rule: Dict[str, Any],
    added_by_file: Dict[str, List[Tuple[int, str]]],
    ws_roots: Sequence[Path],
    resolved_changed_files: Sequence[Path],
    git_root: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    violations: List[Dict[str, Any]] = []
    decl_rx = re.compile(rule["wrapper_decl_regex"])
    raw_rx = re.compile(rule["raw_read_regex"])
    replacement_tmpl = rule.get("replacement_template", "is{stem}Active")
    msg_tmpl = rule.get(
        "message_template",
        "{file} reads raw `{symbol}` instead of composite wrapper `{replacement}`.",
    )
    stems = _discover_wrapper_stems(
        ws_roots,
        resolved_changed_files,
        rule.get("wrapper_search_roots", ()),
        rule["wrapper_file_globs"],
        decl_rx,
        replacement_tmpl,
        git_root=git_root,
    )
    if not stems:
        return violations

    skip_subs = tuple(rule.get("skip_name_substrings", ()))
    target_suffixes = tuple(rule.get("target_file_suffixes", ()))

    for rel_file, added_lines in added_by_file.items():
        if not _is_main_source(rel_file):
            continue
        base_name = rel_file.rsplit("/", 1)[-1]
        if skip_subs and any(sub in base_name for sub in skip_subs):
            continue
        if target_suffixes and not base_name.endswith(target_suffixes):
            continue
        for line_no, text in added_lines:
            stripped = text.strip()
            if stripped.startswith(("//", "*", "/*")):
                continue
            for fm in raw_rx.finditer(text):
                stem = _first_group(fm).lower()
                if stem in stems:
                    violations.append(_make_violation(
                        rule, "ERROR",
                        file=rel_file,
                        line=line_no,
                        symbol=fm.group(0),
                        replacement=stems[stem],
                        message=_render_template(msg_tmpl, {
                            "file": base_name, "symbol": fm.group(0), "replacement": stems[stem],
                        }),
                    ))
    return violations


def _eval_reset_method_completeness(
    rule: Dict[str, Any],
    added_by_file: Dict[str, List[Tuple[int, str]]],
    git_root: Optional[Path],
    ws_roots: Sequence[Path],
    default_exts: Sequence[str] = (".kt",),
) -> List[Dict[str, Any]]:
    violations: List[Dict[str, Any]] = []
    exts = rule.get("file_extensions", default_exts)
    reset_rx = re.compile(rule["reset_method_regex"])
    explicit_coll = "state_collection_regex" in rule
    explicit_var = "private_var_regex" in rule
    coll_rx_default = re.compile(rule.get("state_collection_regex", DEFAULT_STATE_COLLECTION_REGEX))
    var_rx_default = re.compile(rule.get("private_var_regex", DEFAULT_PRIVATE_VAR_REGEX))
    swift_coll_rx = re.compile(DEFAULT_SWIFT_STATE_COLLECTION_REGEX)
    swift_var_rx = re.compile(DEFAULT_SWIFT_PRIVATE_VAR_REGEX)
    survivor_tag = rule.get("survivor_annotation", DEFAULT_SURVIVOR_ANNOTATION)
    default_survivors = frozenset(rule.get("default_survivors", ()))
    msg_tmpl = rule.get(
        "message_template",
        "Mutable state field `{symbol}` in `{file}` is not cleared inside `{reset_name}()`. "
        "Clear it on context/session reset or annotate with `// {survivor_tag}` if intentionally preserved.",
    )

    for rel_file, added_lines in added_by_file.items():
        if not _is_main_source(rel_file) or not _matches_extensions(rel_file, exts):
            continue
        is_swift = rel_file.lower().endswith(".swift")
        coll_rx = coll_rx_default if (explicit_coll or not is_swift) else swift_coll_rx
        var_rx = var_rx_default if (explicit_var or not is_swift) else swift_var_rx
        disk_file = _resolve_diff_file(rel_file, git_root, ws_roots)
        if disk_file is None:
            continue
        try:
            full_text = disk_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        reset_match = reset_rx.search(full_text)
        if not reset_match:
            continue
        reset_name = _first_group(reset_match)
        brace_idx = full_text.find("{", reset_match.end())
        if brace_idx < 0:
            continue
        reset_body = _extract_brace_block(full_text, brace_idx)
        added_field_names: Set[str] = set()
        for _, line_text in added_lines:
            m1 = coll_rx.match(line_text)
            m2 = var_rx.match(line_text) if m1 is None else None
            fname = _first_group(m1) if m1 else (_first_group(m2) if m2 else None)
            if fname and survivor_tag not in line_text and fname not in default_survivors:
                added_field_names.add(fname)
        if not added_field_names:
            continue
        all_lines = full_text.splitlines()
        for idx, fline in enumerate(all_lines):
            prev_line = all_lines[idx - 1] if idx > 0 else ""
            if survivor_tag in fline or survivor_tag in prev_line:
                continue
            m1 = coll_rx.match(fline)
            m2 = var_rx.match(fline) if m1 is None else None
            fname = _first_group(m1) if m1 else (_first_group(m2) if m2 else None)
            if fname and fname in added_field_names:
                if not re.search(rf"\b{re.escape(fname)}\b", reset_body):
                    violations.append(_make_violation(
                        rule, "ERROR",
                        file=rel_file,
                        line=idx + 1,
                        symbol=fname,
                        message=_render_template(msg_tmpl, {
                            "symbol": fname,
                            "file": rel_file.rsplit("/", 1)[-1],
                            "reset_name": reset_name,
                            "survivor_tag": survivor_tag,
                        }),
                    ))
    return violations


def _eval_stateless_path_rule(
    rule: Dict[str, Any],
    added_by_file: Dict[str, List[Tuple[int, str]]],
    default_exts: Sequence[str] = (".kt",),
) -> List[Dict[str, Any]]:
    violations: List[Dict[str, Any]] = []
    exts = rule.get("file_extensions", default_exts)
    path_frags = rule["path_all_contains"]
    forbidden_rx = re.compile(rule["forbidden_regex"])
    msg_tmpl = rule.get("message", "Stateful field added to stateless path `{file}`.")

    for rel_file, added_lines in added_by_file.items():
        if not _is_main_source(rel_file) or not _matches_extensions(rel_file, exts):
            continue
        norm = rel_file.replace("\\", "/")
        if not all(seg in norm for seg in path_frags):
            continue
        base_name = norm.rsplit("/", 1)[-1]
        for line_no, text in added_lines:
            stripped = text.strip()
            if stripped.startswith(("//", "*", "/*")):
                continue
            if forbidden_rx.search(text):
                violations.append(_make_violation(
                    rule, "ERROR",
                    file=rel_file,
                    line=line_no,
                    message=_render_template(msg_tmpl, {"file": base_name, "path": rel_file}),
                ))
    return violations


def _eval_forbidden_pattern_in_layer(
    rule: Dict[str, Any],
    added_by_file: Dict[str, List[Tuple[int, str]]],
    layers: Sequence[Dict[str, Any]],
    default_exts: Sequence[str] = (".kt",),
) -> List[Dict[str, Any]]:
    violations: List[Dict[str, Any]] = []
    exts = rule.get("file_extensions", default_exts)
    ignore_suffixes = tuple(rule.get("ignore_file_suffixes", ()))
    target_layer = rule["layer"]
    forbidden_rx = re.compile(rule["forbidden_regex"])
    msg_tmpl = rule.get("message", "Forbidden pattern `{symbol}` added to layer `{layer}` (`{file}`).")

    for rel_file, added_lines in added_by_file.items():
        if not _is_main_source(rel_file) or not _matches_extensions(rel_file, exts):
            continue
        if ignore_suffixes and rel_file.endswith(ignore_suffixes):
            continue
        norm = rel_file.replace("\\", "/")
        if target_layer not in _matching_layers(norm, layers):
            continue
        base_name = norm.rsplit("/", 1)[-1]
        for line_no, text in added_lines:
            stripped = text.strip()
            if stripped.startswith(("//", "*", "/*")):
                continue
            m = forbidden_rx.search(text)
            if m:
                sym = _first_group(m)
                violations.append(_make_violation(
                    rule, "ERROR",
                    file=rel_file,
                    line=line_no,
                    symbol=sym,
                    message=_render_template(msg_tmpl, {"symbol": sym, "layer": target_layer, "file": base_name}),
                ))
    return violations


def _eval_max_call_spread(
    rule: Dict[str, Any],
    added_by_file: Dict[str, List[Tuple[int, str]]],
    default_exts: Sequence[str] = (".kt",),
) -> List[Dict[str, Any]]:
    violations: List[Dict[str, Any]] = []
    exts = rule.get("file_extensions", default_exts)
    target_suffixes = tuple(rule.get("target_file_suffixes", ()))
    call_rx = re.compile(rule["call_regex"])
    explicit_def_prefix = "def_prefix" in rule
    def_prefixes = (rule["def_prefix"],) if explicit_def_prefix else ("fun ", "func ", "def ")
    max_files = int(rule["max_files"])
    msg_tmpl = rule.get(
        "message_template",
        "Guard `{symbol}(...)` is scattered across {count} caller files ({files}). "
        "Consolidate into a single choke point returning a typed outcome.",
    )

    guard_call_files: Dict[str, Set[str]] = {}
    for rel_file, added_lines in added_by_file.items():
        if not _is_main_source(rel_file) or not _matches_extensions(rel_file, exts):
            continue
        base_name = rel_file.replace("\\", "/").rsplit("/", 1)[-1]
        if target_suffixes and not base_name.endswith(target_suffixes):
            continue
        for _, text in added_lines:
            stripped = text.strip()
            if stripped.startswith(("//", "*", "/*")):
                continue
            for gm in call_rx.finditer(text):
                fn_name = _first_group(gm)
                if any(pref and (pref + fn_name) in text for pref in def_prefixes):
                    continue
                guard_call_files.setdefault(fn_name, set()).add(rel_file)

    for fn_name, caller_files in sorted(guard_call_files.items()):
        if len(caller_files) > max_files:
            sorted_files = sorted(caller_files)
            violations.append(_make_violation(
                rule, "ERROR",
                symbols=sorted_files,
                message=_render_template(msg_tmpl, {
                    "symbol": fn_name,
                    "count": len(sorted_files),
                    "files": ", ".join(f.rsplit("/", 1)[-1] for f in sorted_files),
                }),
            ))
    return violations


def _eval_max_layers_touched(
    rule: Dict[str, Any],
    changed_files: Sequence[str],
    layers: Sequence[Dict[str, Any]],
    is_stacked_base: bool,
) -> List[Dict[str, Any]]:
    if rule.get("skip_on_stacked_base", True) and is_stacked_base:
        return []
    touched: Set[str] = set()
    for rel_file in changed_files:
        if not _is_main_source(rel_file):
            continue
        matched = _first_matching_layer(rel_file.replace("\\", "/"), layers)
        if matched:
            touched.add(matched)
    if len(touched) > int(rule["max_layers"]):
        msg = rule.get(
            "message",
            "Single branch modifies {count} architectural layers ({layers}) together. "
            "Split prerequisite protocol/domain fixes from gated UX changes into stacked PRs.",
        )
        return [_make_violation(
            rule, "WARN",
            layers=sorted(touched),
            message=_render_template(msg, {"count": len(touched), "layers": ", ".join(sorted(touched))}),
        )]
    return []


def audit_diff(
    store: Store,
    cwd: Path,
    session: str = "audit",
    diff_text: Optional[str] = None,
    base_ref: Optional[str] = None,
    platform: Optional[str] = None,
    rulepack_override: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run deterministic structural gate primitives configured by the workspace's active rulepacks."""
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

    if rulepack_override is not None:
        validate_rulepack(store, rulepack_override, check_workspace=False)
        effective = merge_rulepack_specs([rulepack_override], [workspace] if workspace else [])
    else:
        effective = load_effective_rulepack(store, workspace)

    git_root = _git_toplevel(resolved_cwd)
    used_ref = base_ref
    if diff_text is None:
        target_git = git_root or resolved_cwd
        diff_text, used_ref = _collect_git_diff(target_git, base_ref)

    added_by_file = _parse_unified_diff(diff_text or "")
    changed_files = sorted(added_by_file.keys())
    resolved_changed_files = [
        p for p in (_resolve_diff_file(f, git_root, ws_roots) for f in changed_files)
        if p is not None
    ]

    diff_limits = effective["diff_limits"]
    stacked_prefix = str(diff_limits.get("stacked_base_prefix", "user/"))
    is_stacked_base = bool(used_ref and stacked_prefix in used_ref)
    layers = effective["layers"]
    raw_target_exts = effective.get("porting", {}).get("target_source_extensions") or [".kt"]
    default_code_exts = tuple(
        ext for ext in raw_target_exts
        if ext.lower() not in (".xml", ".gradle", ".gradle.kts")
    ) or (".kt",)

    violations: List[Dict[str, Any]] = []
    for rule in effective["rules"]:
        before = len(violations)
        kind = rule["kind"]
        if kind == "single_symbol_owner":
            violations.extend(_eval_single_symbol_owner(rule, added_by_file, layers))
        elif kind == "wrapper_bypass":
            violations.extend(_eval_wrapper_bypass(rule, added_by_file, ws_roots, resolved_changed_files, git_root=git_root))
        elif kind == "reset_method_completeness":
            violations.extend(_eval_reset_method_completeness(rule, added_by_file, git_root, ws_roots, default_exts=default_code_exts))
        elif kind == "stateless_path_rule":
            violations.extend(_eval_stateless_path_rule(rule, added_by_file, default_exts=default_code_exts))
        elif kind == "forbidden_pattern_in_layer":
            violations.extend(_eval_forbidden_pattern_in_layer(rule, added_by_file, layers, default_exts=default_code_exts))
        elif kind == "max_call_spread":
            violations.extend(_eval_max_call_spread(rule, added_by_file, default_exts=default_code_exts))
        elif kind == "max_layers_touched":
            violations.extend(_eval_max_layers_touched(rule, changed_files, layers, is_stacked_base))
        if "memo_id" in rule and len(violations) > before:
            # A check can explain its finding. The memo cannot change the verdict.
            from .memos import get_memo, verify_memo_live
            owner, memo_id = rule["memo_workspace"], rule["memo_id"]
            link = {"workspace": owner, "id": memo_id, "source_status": "UNAVAILABLE"}
            if owner in effective["workspaces"]:
                try:
                    record = get_memo(store, owner, memo_id)
                    verification = verify_memo_live(store, owner, memo_id)
                    spec = record["spec"]
                    link.update(title=spec["title"], version=record["version"],
                                basis=spec.get("lesson", {}).get("basis", "unspecified"),
                                source_status="SOFT_DRIFT" if verification["anchor_drift"] else "EXACT")
                except (RuntimeErrorBase, ValueError, OSError):
                    pass  # A missing or stale reference must never suppress the finding.
            for violation in violations[before:]:
                violation["memo"] = link

    # Built-in Periodic Table ('Repo Atlas') legacy anti-pattern advisory check & build/test hints.
    recommended_verification: List[Dict[str, str]] = []
    if workspace:
        slot_rows = store.db.execute(
            "SELECT slot_id, title, body FROM repo_knowledge_slots WHERE workspace=?",
            (workspace,),
        ).fetchall()
        legacy_checks: List[Tuple[str, str, str, re.Pattern, str]] = []
        seen_leg_syms: Set[str] = set()
        for srow in slot_rows:
            try:
                sbody = json.loads(srow["body"]) if srow["body"] else {}
            except ValueError:
                continue
            if srow["slot_id"] == "build_test_verify":
                for oc in (sbody.get("observed_commands") or ())[:2]:
                    if isinstance(oc, dict) and oc.get("command"):
                        recommended_verification.append({
                            "kind": str(oc.get("kind") or "observed_pass"),
                            "command": str(oc["command"]),
                            "source": f"observed_in_session(x{int(oc.get('pass_count', 1))})",
                        })
                for c in ((sbody.get("explored") or {}).get("build_test_commands") or ())[:3]:
                    recommended_verification.append({"kind": "explored", "command": str(c), "source": "repo_atlas"})
                for h in (sbody.get("build_test_hints") or ())[:3]:
                    if isinstance(h, dict) and h.get("command"):
                        recommended_verification.append({
                            "kind": str(h.get("kind") or "check"),
                            "command": str(h["command"]),
                            "source": str(h.get("source") or "manifest"),
                        })
            for leg in sbody.get("legacy_do_not_copy") or ():
                if not isinstance(leg, dict):
                    continue
                if leg.get("source") not in ("explored", "pr_falsification"):
                    continue
                sym = str(leg.get("symbol") or "").strip()
                if not re.match(r"^[A-Za-z_][A-Za-z0-9_.]{4,64}$", sym) or sym in seen_leg_syms:
                    continue
                seen_leg_syms.add(sym)
                legacy_checks.append((
                    srow["slot_id"],
                    srow["title"],
                    sym,
                    re.compile(r"\b" + re.escape(sym) + r"\b"),
                    str(leg.get("reason") or "Marked legacy_do_not_copy in Repo Atlas")[:180],
                ))
        if legacy_checks:
            for fpath, added_lines in sorted(added_by_file.items()):
                if _is_test_or_snapshot(fpath):
                    continue
                if default_code_exts and not any(fpath.lower().endswith(ext.lower()) for ext in default_code_exts):
                    continue
                for line_no, text in added_lines:
                    stripped = text.strip()
                    if not stripped or stripped.startswith(("//", "/*", "*", "#", "import ", "package ")):
                        continue
                    for slot_id, slot_title, sym, pat, reason in legacy_checks:
                        if pat.search(stripped):
                            violations.append({
                                "rule": "atlas_legacy_do_not_copy",
                                "severity": "WARN",
                                "slot_id": slot_id,
                                "symbol": sym,
                                "file": fpath,
                                "line": line_no,
                                "message": (
                                    f"Added code references '{sym}', marked legacy_do_not_copy in Repo Atlas "
                                    f"slot '{slot_id}' ({slot_title}): {reason}"
                                ),
                            })

    # Built-in V2 change-propagation & temporal/encapsulation impact audit (zero-model, advisory WARN).
    change_impact_summary: Dict[str, Any] = {
        "git_companions_checked": 0,
        "decorators_scanned": 0,
        "findings": 0,
    }
    if added_by_file:
        from .change_impact import audit_change_impact
        scope_ws = list(federated_workspaces(store, workspace)) if workspace else []
        impact = audit_change_impact(
            store, scope_ws, added_by_file, git_root, ws_roots,
        )
        impact_viols = impact.get("violations") or []
        violations.extend(impact_viols)
        change_impact_summary = {
            "git_companions_checked": int(impact.get("git_companions_checked", 0)),
            "decorators_scanned": int(impact.get("decorators_scanned", 0)),
            "findings": len(impact_viols),
        }

    # Built-in diff scope baseline (always active, thresholds configurable via diff_limits).
    max_prod = int(diff_limits["max_prod_files"])
    max_total = int(diff_limits["max_total_files"])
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
                "Split prerequisite protocol/domain changes from gated UX work into stacked PRs."
            ),
        })

    error_count = sum(1 for v in violations if v["severity"] == "ERROR")
    warn_count = sum(1 for v in violations if v["severity"] == "WARN")
    verdict = "FAIL" if error_count > 0 else ("SPLIT_ADVISORY" if warn_count > 0 else "PASS")
    return {
        "schema": "llr.audit_diff.v1",
        "verdict": verdict,
        "workspace": workspace,
        "rulepacks": effective["rulepack_ids"],
        "base_ref": used_ref,
        "changed_files": len(changed_files),
        "error_count": error_count,
        "warn_count": warn_count,
        "violations": violations,
        "change_impact": change_impact_summary,
        "recommended_verification": recommended_verification[:4],
        "model_calls": 0,
    }
