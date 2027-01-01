"""V2 zero-model change-propagation & mutation-impact engine.

Answers 'what breaks or must co-change when you mutate file/symbol X?' using:
1. Git co-change mandatory companion mining (`P(file_B | file_A)` from workspace git history).
2. Interface / protocol Decorator & Wrapper silent-drop detection when default methods are added.
3. Diff-driven encapsulation & temporal state-machine hazard checks (private data-class copy leak,
   split reactive StateFlow atomicity, async render-vs-dismiss callback races).
"""

from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import re
import select
import subprocess
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .core import Store, canonical, identifier, now
from .discovery import _git_toplevel

CHANGE_IMPACT_SCHEMA = "llr.change_impact.v1"
GIT_COMPANIONS_SCHEMA = "llr.git_companions.v1"

_MAX_COMMITS_DEFAULT = 450
_MAX_FILES_PER_COMMIT = 25
_MIN_CO_COUNT = 3
_MIN_CONFIDENCE = 0.40

_KT_INTERFACE_DECL_RE = re.compile(
    r"^\s*(?:(?:public|internal|sealed|fun)\s+)*interface\s+([A-Z][A-Za-z0-9_]*)\b"
)
_JAVA_INTERFACE_DECL_RE = re.compile(
    r"^\s*(?:public\s+)?interface\s+([A-Z][A-Za-z0-9_]*)\b"
)
_KT_DEFAULT_METHOD_RE = re.compile(
    r"^\s*(?:(?:public|internal)\s+)?(?:suspend\s+)?fun\s+(?:<[^>]+>\s*)?([a-zA-Z_][A-Za-z0-9_]*)\s*\([^)]*\)(?:\s*:\s*[^={]+)?\s*(?:\{|=)"
)
_JAVA_DEFAULT_METHOD_RE = re.compile(
    r"^\s*default\s+[\w<>?,\s\[\]]+\s+([a-zA-Z_][A-Za-z0-9_]*)\s*\("
)
_KT_PRIVATE_DATA_CLASS_RE = re.compile(
    r"\bdata\s+class\s+([A-Z][A-Za-z0-9_]*)(?:<[^>]+>)?\s*(?:@[A-Za-z0-9_().\s]+\s+)*private\s+constructor\b"
)
_REACTIVE_FLOW_DECL_RE = re.compile(
    r"\b(?:private|internal|public)?\s*(?:val|var)\s+([a-zA-Z_][A-Za-z0-9_]*)\s*(?::\s*(?:Mutable)?StateFlow<[^>]+>)?\s*=\s*MutableStateFlow\b"
    r"|\b(?:private|internal|public)?\s*val\s+([a-zA-Z_][A-Za-z0-9_]*)\s*:\s*StateFlow<",
)
_PAIRED_STATE_HINT_RE = re.compile(
    r"(?:telemetry|meta|choice|banner|pending|snapshot|notice|impression|alert|limit|credit|quota)",
    re.I,
)
_IMPRESSION_CALLBACK_RE = re.compile(
    r"\b(?:fun\s+(?:onShown|onBannerShown|onBannerRender|onRender|onAppear)|onShown\s*=|onRender\s*=)"
)
_DISMISS_HANDLER_RE = re.compile(
    r"\b(?:fun\s+(?:dismiss|onDismiss|clear|dismissActive|onHideBanner)|dismissedKey|onDismissBanner\s*=)"
)
_DISMISS_GUARD_RE = re.compile(
    r"dismissedKey\s*(?:\.value)?\s*!=\s*|!isDismissed|dismissed\s*!=\s*key|!dismissed",
    re.I,
)
_TEST_PATH_RE = re.compile(r"(?:^|/)(?:test|tests|androidTest|unitTests|__tests__)/|Test\.kt$|Test\.java$|Tests\.swift$", re.I)


def _companions_state_key(workspace: str) -> str:
    return f"git_companions:{workspace}"


def _classify_companion_kind(rel_path: str) -> str:
    low = rel_path.lower()
    if _TEST_PATH_RE.search(rel_path):
        return "test"
    if low.endswith((".json", ".md", ".yaml", ".yml", ".toml", ".xml", ".gradle", ".gradle.kts", ".api", ".pro")):
        return "manifest_or_doc"
    return "source"


def _git_head_sha(git_root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-c", "core.usegvfshelper=false", "-c", "core.gvfs=0", "-C", str(git_root), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL,
        )
        return (proc.stdout or "").strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def discover_git_companions(
    store: Store,
    workspace: str,
    *,
    max_commits: int = _MAX_COMMITS_DEFAULT,
    min_co_count: int = _MIN_CO_COUNT,
    min_confidence: float = _MIN_CONFIDENCE,
    max_files_per_commit: int = _MAX_FILES_PER_COMMIT,
    refresh: bool = False,
) -> Dict[str, Any]:
    """Mine historical git co-change mandatory companions for `workspace` (zero-model, GVFS-safe, cached in state)."""
    identifier(workspace, "Workspace")
    ws_rec = store.workspace(workspace)
    ws_root = Path(ws_rec["root"]).expanduser().resolve()
    git_root = _git_toplevel(ws_root)
    if git_root is None or not ws_root.is_dir():
        return {
            "schema": GIT_COMPANIONS_SCHEMA,
            "workspace": workspace,
            "head_sha": "",
            "commits_scanned": 0,
            "usable_commits": 0,
            "companions": {},
            "model_calls": 0,
        }

    head_sha = _git_head_sha(git_root)
    state_key = _companions_state_key(workspace)
    if not refresh:
        row = store.db.execute("SELECT value FROM state WHERE key=?", (state_key,)).fetchone()
        if row and row["value"]:
            try:
                cached = json.loads(row["value"])
                if isinstance(cached, dict) and cached.get("schema") == GIT_COMPANIONS_SCHEMA:
                    # Reuse cached co-change graph while HEAD matches (or within same session if HEAD unavailable).
                    if not head_sha or cached.get("head_sha") == head_sha:
                        return cached
            except ValueError:
                pass

    rel_prefix = ""
    if ws_root != git_root and ws_root.is_relative_to(git_root):
        rel_prefix = ws_root.relative_to(git_root).as_posix().strip("/")

    cmd = [
        "git", "-c", "core.usegvfshelper=false", "-c", "core.gvfs=0",
        "-C", str(git_root), "log", f"-n{max(20, min(int(max_commits), 600))}",
        "--first-parent", "-m", "--name-only", "--pretty=format:__NOOMESH_COMMIT__",
    ]
    if rel_prefix:
        cmd.extend(["--", rel_prefix])

    commits: List[List[str]] = []
    cur: List[str] = []
    prefix_slash = (rel_prefix + "/") if rel_prefix else ""

    def _consume_line(raw: str) -> None:
        nonlocal cur
        line = raw.strip()
        if line == "__NOOMESH_COMMIT__":
            if cur:
                commits.append(cur)
                cur = []
            return
        if not line:
            return
        norm = line.replace("\\", "/").lstrip("/")
        if prefix_slash:
            if not norm.startswith(prefix_slash):
                return
            norm = norm[len(prefix_slash):]
        if norm:
            cur.append(norm)

    # Stream git log with a strict wall-clock cap so huge GVFS/partial-clone monorepos
    # keep all commits streamed within budget instead of discarding everything on timeout.
    proc = None
    try:
        if os.name == "posix":
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL, bufsize=0,
            )
            deadline = time.monotonic() + 6.0
            assert proc.stdout is not None
            fd = proc.stdout.fileno()
            raw_buf = b""
            while time.monotonic() < deadline:
                rem = max(0.05, min(0.5, deadline - time.monotonic()))
                ready, _, _ = select.select([fd], [], [], rem)
                if ready:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    raw_buf += chunk
                    while b"\n" in raw_buf:
                        line_b, raw_buf = raw_buf.split(b"\n", 1)
                        _consume_line(line_b.decode("utf-8", errors="replace"))
                elif proc.poll() is not None:
                    break
            if raw_buf:
                for line in raw_buf.decode("utf-8", errors="replace").splitlines():
                    _consume_line(line)
        else:
            done = subprocess.run(
                cmd, capture_output=True, text=True, timeout=8, stdin=subprocess.DEVNULL,
            )
            for line in (done.stdout or "").splitlines():
                _consume_line(line)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    finally:
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=1.5)
            except (OSError, subprocess.SubprocessError):
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except (OSError, subprocess.SubprocessError):
                    pass
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
    if cur:
        commits.append(cur)

    # Supplement with per-PR co-changed file sets already stored in SQLite (instant, works even on shallow clones!).
    pr_files: Dict[str, Set[str]] = defaultdict(set)
    for r in store.db.execute(
        "SELECT source_review_id, path FROM repo_preference_pairs WHERE workspace=? AND path IS NOT NULL",
        (workspace,),
    ).fetchall():
        rid = str(r["source_review_id"] or "")
        rp = str(r["path"] or "").strip().lstrip("/").replace("\\", "/")
        if rid and rp:
            pr_files[rid].add(rp)
    for r in store.db.execute(
        "SELECT review_id, path FROM review_feedback_items WHERE workspace=? AND path IS NOT NULL",
        (workspace,),
    ).fetchall():
        rid = str(r["review_id"] or "")
        rp = str(r["path"] or "").strip().lstrip("/").replace("\\", "/")
        if rid and rp:
            pr_files[rid].add(rp)
    for pset in pr_files.values():
        if 2 <= len(pset) <= max_files_per_commit:
            commits.append(sorted(pset))

    file_touches: Counter = Counter()
    pair_counts: Counter = Counter()
    usable_commits = 0
    for flist in commits:
        uniq = sorted(set(flist))
        if len(uniq) < 2 or len(uniq) > max_files_per_commit:
            continue
        usable_commits += 1
        for f in uniq:
            file_touches[f] += 1
        for i in range(len(uniq)):
            a = uniq[i]
            for j in range(i + 1, len(uniq)):
                b = uniq[j]
                pair_counts[(a, b)] += 1
                pair_counts[(b, a)] += 1

    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for (src, dst), co in pair_counts.items():
        dkind = _classify_companion_kind(dst)
        req_co = min(min_co_count, 2) if dkind == "manifest_or_doc" else min_co_count
        req_conf = max(min_confidence, 0.50) if dkind == "manifest_or_doc" and co == 2 else min_confidence
        if co < req_co:
            continue
        touches = file_touches[src]
        if touches < req_co:
            continue
        conf = co / float(touches)
        if conf < req_conf:
            continue
        grouped[src].append({
            "path": dst,
            "kind": dkind,
            "confidence": round(conf, 2),
            "co_count": int(co),
            "source_touches": int(touches),
        })

    companions: Dict[str, List[Dict[str, Any]]] = {}
    for src, items in grouped.items():
        # Prioritize non-test manifest/doc & production source companions before unit tests.
        kind_rank = {"manifest_or_doc": 0, "source": 1, "test": 2}
        items.sort(key=lambda x: (kind_rank.get(x["kind"], 3), -x["confidence"], -x["co_count"], x["path"]))
        companions[src] = items[:6]

    result = {
        "schema": GIT_COMPANIONS_SCHEMA,
        "workspace": workspace,
        "head_sha": head_sha,
        "commits_scanned": len(commits),
        "usable_commits": usable_commits,
        "companions": companions,
        "updated_at": now(),
        "model_calls": 0,
    }
    with store.transaction():
        store.db.execute(
            "INSERT INTO state (key, value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (state_key, canonical(result)),
        )
    return result


def _normalize_rel_for_workspace(rel_file: str, git_root: Optional[Path], ws_root: Path) -> Optional[str]:
    clean = rel_file.replace("\\", "/").lstrip("/")
    if (ws_root / clean).exists():
        return clean
    if git_root is not None and ws_root.is_relative_to(git_root):
        prefix = ws_root.relative_to(git_root).as_posix().strip("/")
        if prefix and clean.startswith(prefix + "/"):
            return clean[len(prefix) + 1:]
    return clean if git_root is None else None


def _extract_added_interface_default_methods(
    rel_file: str,
    added_lines: Sequence[Tuple[int, str]],
    full_text: str,
) -> List[Tuple[str, str, int]]:
    """Return [(interface_name, method_name, line_no)] for default methods added to interfaces in `rel_file`."""
    low = rel_file.lower()
    if not low.endswith((".kt", ".java")):
        return []
    is_kt = low.endswith(".kt")
    lines = full_text.splitlines()
    # Map each line index (1-based) to its enclosing interface name via lightweight brace depth tracking.
    iface_at_line: Dict[int, str] = {}
    stack: List[Tuple[str, int]] = []
    depth = 0
    pending_iface: Optional[str] = None
    iface_rx = _KT_INTERFACE_DECL_RE if is_kt else _JAVA_INTERFACE_DECL_RE
    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped.startswith(("//", "*", "/*")):
            m = iface_rx.match(line)
            if m:
                pending_iface = m.group(1)
        opens = line.count("{")
        closes = line.count("}")
        if pending_iface and opens > 0:
            stack.append((pending_iface, depth + 1))
            pending_iface = None
        depth += opens
        if stack:
            iface_at_line[idx] = stack[-1][0]
        depth = max(0, depth - closes)
        while stack and depth < stack[-1][1]:
            stack.pop()

    method_rx = _KT_DEFAULT_METHOD_RE if is_kt else _JAVA_DEFAULT_METHOD_RE
    found: List[Tuple[str, str, int]] = []
    seen: Set[Tuple[str, str]] = set()
    for line_no, text in added_lines:
        stripped = text.strip()
        if stripped.startswith(("//", "*", "/*", "override ", "private ")):
            continue
        iface = iface_at_line.get(line_no)
        if not iface:
            continue
        mm = method_rx.match(text)
        if not mm:
            continue
        mname = mm.group(1)
        if (iface, mname) not in seen:
            seen.add((iface, mname))
            found.append((iface, mname, line_no))
    return found


def _extract_class_headers_with_supertypes(source_text: str) -> List[Tuple[str, str]]:
    """Return [(class_name, supertype_clause)] skipping balanced constructor parens so param types never mimic supertypes."""
    out: List[Tuple[str, str]] = []
    n = len(source_text)
    for m in re.finditer(r"\bclass\s+([A-Z][A-Za-z0-9_]*)\b", source_text):
        cls_name = m.group(1)
        pos = m.end()
        # Skip optional type params <...> and optional primary constructor (...) with balanced nesting.
        paren_depth = 0
        angle_depth = 0
        super_start = -1
        while pos < n:
            ch = source_text[pos]
            if ch == "(":
                paren_depth += 1
            elif ch == ")":
                paren_depth = max(0, paren_depth - 1)
            elif paren_depth == 0 and ch == "<":
                angle_depth += 1
            elif paren_depth == 0 and ch == ">":
                angle_depth = max(0, angle_depth - 1)
            elif paren_depth == 0 and angle_depth == 0:
                if ch == "{":
                    break
                if ch == ":" and super_start < 0:
                    super_start = pos + 1
                elif source_text.startswith("implements", pos) and super_start < 0:
                    prev_ok = pos == 0 or not source_text[pos - 1].isalnum()
                    next_ok = pos + 10 >= n or not source_text[pos + 10].isalnum()
                    if prev_ok and next_ok:
                        super_start = pos + 10
            pos += 1
        if super_start >= 0 and pos > super_start:
            out.append((cls_name, source_text[super_start:pos]))
    return out


def _is_decorator_for_interface(source_text: str, iface_name: str, method_name: str) -> Optional[str]:
    """If `source_text` defines a Decorator/Wrapper class implementing & holding `iface_name` without overriding `method_name`, return class name."""
    if iface_name not in source_text:
        return None
    iface_word = re.compile(rf"\b{re.escape(iface_name)}\b")
    cls_name: Optional[str] = None
    for cand_cls, supertypes in _extract_class_headers_with_supertypes(source_text):
        if cand_cls != iface_name and iface_word.search(supertypes):
            # Kotlin `by delegate` automatically forwards all interface methods.
            if re.search(rf"\b{re.escape(iface_name)}\s+by\s+", supertypes):
                continue
            cls_name = cand_cls
            break
    if not cls_name:
        return None
    # Must also hold/accept an instance/collection/provider of `iface_name` (Decorator / Wrapper pattern!).
    wrap_rx = re.compile(
        rf"(?::\s*(?:List<|MutableList<|Collection<|Array<|\(\)\s*->\s*)?{re.escape(iface_name)}\b"
        rf"|\b{re.escape(iface_name)}\s+[a-z][A-Za-z0-9_]*\s*[;,=)])"
    )
    if not wrap_rx.search(source_text):
        return None
    # Already overrides or delegates `method_name`?
    ov_rx = re.compile(rf"\boverride\s+(?:suspend\s+)?fun\s+{re.escape(method_name)}\b|@Override\s+[\w<>?,\s]+\s+{re.escape(method_name)}\s*\(")
    if ov_rx.search(source_text):
        return None
    return cls_name


def _resolve_disk_path(rel_file: str, git_root: Optional[Path], ws_roots: Sequence[Path]) -> Optional[Path]:
    clean = rel_file.replace("\\", "/").lstrip("/")
    if git_root is not None:
        p = git_root / clean
        if p.is_file():
            return p
    for root in ws_roots:
        p = root / clean
        if p.is_file():
            return p
    return None


def detect_interface_decorator_drops(
    store: Store,
    workspaces: Sequence[str],
    added_by_file: Dict[str, List[Tuple[int, str]]],
    git_root: Optional[Path],
    ws_roots: Sequence[Path],
) -> Tuple[List[Dict[str, Any]], int]:
    """Find Decorator/Wrapper classes implementing an interface whose new default method is not overridden."""
    new_defaults: List[Tuple[str, str, str, int]] = []
    for rel_file, added_lines in added_by_file.items():
        if _TEST_PATH_RE.search(rel_file) or not added_lines:
            continue
        disk = _resolve_disk_path(rel_file, git_root, ws_roots)
        if disk is None:
            continue
        try:
            full_text = disk.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for iface, mname, lno in _extract_added_interface_default_methods(rel_file, added_lines, full_text):
            new_defaults.append((iface, mname, rel_file, lno))

    if not new_defaults:
        return [], 0

    changed_norm = {f.replace("\\", "/").lstrip("/") for f in added_by_file.keys()}
    changed_stems = {Path(f).name for f in changed_norm}
    violations: List[Dict[str, Any]] = []
    scanned_files = 0

    # Collect candidate implementing files per interface from indexed graph first, then bounded local fallback.
    ws_root_by_id: Dict[str, Path] = {}
    for ws in workspaces:
        try:
            ws_root_by_id[ws] = Path(store.workspace(ws)["root"]).expanduser().resolve()
        except Exception:
            pass

    for iface, mname, iface_file, lno in new_defaults:
        candidate_paths: List[Tuple[Path, str]] = []
        seen_abs: Set[Path] = set()
        for ws, wroot in ws_root_by_id.items():
            # Query indexed graph edges targeting any node whose name ends with iface or equals iface.
            rows = store.db.execute(
                "SELECT DISTINCT n_src.path FROM repo_graph_edges e "
                "JOIN repo_graph_nodes n_src ON n_src.workspace=e.workspace AND n_src.id=e.source "
                "JOIN repo_graph_nodes n_tgt ON n_tgt.workspace=e.workspace AND n_tgt.id=e.target "
                "WHERE e.workspace=? AND (n_tgt.name=? OR n_tgt.name LIKE ?) AND n_src.path IS NOT NULL "
                "LIMIT 160",
                (ws, iface, f"%.{iface}"),
            ).fetchall()
            for r in rows:
                rpath = str(r["path"] or "").lstrip("/")
                if not rpath or _TEST_PATH_RE.search(rpath) or not rpath.lower().endswith((".kt", ".java")):
                    continue
                ap = (wroot / rpath).resolve()
                if ap.is_file() and ap not in seen_abs:
                    seen_abs.add(ap)
                    candidate_paths.append((ap, rpath))

        # Bounded workspace fallback when graph has no edges for this interface (e.g. fresh/small repos).
        if not candidate_paths:
            for wroot in ws_roots:
                count = 0
                for ext in ("*.kt", "*.java"):
                    for fp in wroot.rglob(ext):
                        count += 1
                        if count > 400:
                            break
                        rel = fp.relative_to(wroot).as_posix()
                        if _TEST_PATH_RE.search(rel):
                            continue
                        ap = fp.resolve()
                        if ap not in seen_abs:
                            seen_abs.add(ap)
                            candidate_paths.append((ap, rel))

        for abs_p, rel_p in candidate_paths:
            if rel_p in changed_norm or abs_p.name in changed_stems:
                continue
            if abs_p.name == Path(iface_file).name:
                continue
            scanned_files += 1
            try:
                src = abs_p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            decorator_cls = _is_decorator_for_interface(src, iface, mname)
            if decorator_cls:
                violations.append({
                    "rule": "v2_decorator_default_method_drop",
                    "severity": "WARN",
                    "file": rel_p,
                    "line": lno,
                    "interface": iface,
                    "method": mname,
                    "decorator": decorator_cls,
                    "message": (
                        f"Interface `{iface}` added default method `{mname}()` in `{Path(iface_file).name}`, "
                        f"but Decorator/Wrapper `{decorator_cls}` (`{rel_p}`) implements & wraps `{iface}` "
                        "without overriding it — calls routed through this wrapper will silently hit the default no-op."
                    ),
                })

    return violations, scanned_files


def detect_temporal_and_encapsulation_hazards(
    added_by_file: Dict[str, List[Tuple[int, str]]],
    git_root: Optional[Path],
    ws_roots: Sequence[Path],
) -> List[Dict[str, Any]]:
    """Diff-driven checks for private data-class copy leaks, split StateFlows, and async render-vs-dismiss races."""
    violations: List[Dict[str, Any]] = []

    for rel_file, added_lines in added_by_file.items():
        if _TEST_PATH_RE.search(rel_file) or not added_lines:
            continue
        low = rel_file.lower()
        if not low.endswith((".kt", ".java", ".swift")):
            continue
        disk = _resolve_disk_path(rel_file, git_root, ws_roots)
        full_text = ""
        if disk is not None:
            try:
                full_text = disk.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                full_text = ""
        added_joined = "\n".join(text for _, text in added_lines)

        # 1. Kotlin `data class ... private constructor` still exposes public `.copy(...)`!
        if low.endswith(".kt"):
            for line_no, text in added_lines:
                if text.strip().startswith(("//", "*", "/*")):
                    continue
                m = _KT_PRIVATE_DATA_CLASS_RE.search(text)
                if m and "@ConsistentCopyVisibility" not in full_text:
                    cls = m.group(1)
                    violations.append({
                        "rule": "v2_kotlin_private_data_class_copy_leak",
                        "severity": "WARN",
                        "file": rel_file,
                        "line": line_no,
                        "symbol": cls,
                        "message": (
                            f"`data class {cls} private constructor` still generates a public `copy(...)` method in Kotlin, "
                            "allowing callers to bypass factory validation. Prefer a plain `class` or `@ConsistentCopyVisibility`."
                        ),
                    })

        # 2. Split reactive state atomicity: adding a new paired StateFlow alongside an existing StateFlow in the same class.
        added_flows: List[Tuple[int, str]] = []
        for line_no, text in added_lines:
            if text.strip().startswith(("//", "*", "/*")):
                continue
            fm = _REACTIVE_FLOW_DECL_RE.search(text)
            if fm:
                fname = fm.group(1) or fm.group(2) or ""
                if fname and _PAIRED_STATE_HINT_RE.search(fname):
                    added_flows.append((line_no, fname))
        if added_flows and full_text:
            all_flows = [
                (m.group(1) or m.group(2) or "")
                for m in _REACTIVE_FLOW_DECL_RE.finditer(full_text)
                if (m.group(1) or m.group(2))
            ]
            # Trigger when the class holds >= 2 paired StateFlows (e.g., pendingChoice + pendingChoiceTelemetry).
            paired_flows = sorted(set(f for f in all_flows if _PAIRED_STATE_HINT_RE.search(f)))
            if len(paired_flows) >= 2:
                lno, fname = added_flows[0]
                violations.append({
                    "rule": "v2_split_reactive_state_atomicity",
                    "severity": "WARN",
                    "file": rel_file,
                    "line": lno,
                    "symbol": fname,
                    "message": (
                        f"Added reactive state `{fname}` alongside sibling flow(s) ({', '.join(paired_flows[:4])}) in `{Path(rel_file).name}`. "
                        "If these describe the same logical UI event (e.g. state + telemetry/metadata), combine them into ONE atomic snapshot "
                        "StateFlow so collectors cannot observe mismatched pairs across threads."
                    ),
                })

        # 3. Async render/impression callback vs dismiss/preemption race.
        has_render_touch = bool(_IMPRESSION_CALLBACK_RE.search(added_joined))
        has_dismiss_context = bool(_DISMISS_HANDLER_RE.search(full_text or added_joined))
        if has_render_touch and has_dismiss_context:
            if not _DISMISS_GUARD_RE.search(full_text or added_joined):
                first_lno = next(
                    (ln for ln, txt in added_lines if _IMPRESSION_CALLBACK_RE.search(txt)),
                    added_lines[0][0],
                )
                violations.append({
                    "rule": "v2_async_callback_vs_dismiss_race",
                    "severity": "WARN",
                    "file": rel_file,
                    "line": first_lno,
                    "message": (
                        f"`{Path(rel_file).name}` wires an async render/impression callback alongside a dismiss/clear flow "
                        "without an explicit dismissed-key guard on render. Verify: (1) late `onShown` after `dismiss()` is rejected "
                        "under the same lock, (2) impression IDs reset when superseded by another banner, and (3) owner identity/conversation matches."
                    ),
                })

    return violations


def audit_change_impact(
    store: Store,
    workspaces: Sequence[str],
    added_by_file: Dict[str, List[Tuple[int, str]]],
    git_root: Optional[Path],
    ws_roots: Sequence[Path],
    *,
    refresh_companions: bool = False,
) -> Dict[str, Any]:
    """Run all V2 change-propagation and temporal/encapsulation checks over parsed diff hunks."""
    violations: List[Dict[str, Any]] = []
    companions_checked = 0

    changed_set_global = {f.replace("\\", "/").lstrip("/") for f in added_by_file.keys()}
    changed_basenames = {Path(f).name for f in changed_set_global}

    # 1. Git co-change mandatory companions across all federated workspaces.
    seen_companion_warns: Set[Tuple[str, str]] = set()
    for ws in workspaces:
        try:
            ws_root = Path(store.workspace(ws)["root"]).expanduser().resolve()
        except Exception:
            continue
        comp_data = discover_git_companions(store, ws, refresh=refresh_companions)
        comp_map = comp_data.get("companions") or {}
        if not comp_map:
            continue
        for rel_file in added_by_file.keys():
            ws_rel = _normalize_rel_for_workspace(rel_file, git_root, ws_root)
            if not ws_rel or ws_rel not in comp_map:
                continue
            companions_checked += 1
            for comp in comp_map[ws_rel]:
                # Only warn on strong non-test companions (>= 45% historical co-change, >= 3 commits)
                # or strong test companions (>= 60% historical co-change, >= 4 commits).
                cpath = str(comp.get("path") or "")
                ckind = str(comp.get("kind") or "source")
                conf = float(comp.get("confidence") or 0.0)
                co_n = int(comp.get("co_count") or 0)
                if not cpath:
                    continue
                if ckind == "test" and (conf < 0.60 or co_n < 4):
                    continue
                if ckind == "manifest_or_doc" and (conf < 0.50 or co_n < 2):
                    continue
                if ckind == "source" and (conf < 0.45 or co_n < 3):
                    continue
                # Check if companion is already in diff (by workspace-relative or repo-relative path).
                if cpath in changed_set_global or any(cf.endswith("/" + cpath) or cf == cpath for cf in changed_set_global):
                    continue
                # Skip deleted/non-existent historical files.
                if not (ws_root / cpath).is_file():
                    continue
                key = (ws_rel, cpath)
                if key in seen_companion_warns:
                    continue
                seen_companion_warns.add(key)
                violations.append({
                    "rule": "v2_missing_git_companion",
                    "severity": "WARN",
                    "workspace": ws,
                    "file": rel_file,
                    "companion": cpath,
                    "companion_kind": ckind,
                    "confidence": conf,
                    "co_count": co_n,
                    "message": (
                        f"Historical git co-change companion missing: `{cpath}` changed alongside `{Path(ws_rel).name}` "
                        f"in {co_n}/{comp.get('source_touches', co_n)} commits ({int(round(conf * 100))}%). "
                        "Verify whether this manifest, config, doc, or companion file needs updating."
                    ),
                })

    # 2. Interface Decorator silent-drop detector.
    dec_violations, dec_scanned = detect_interface_decorator_drops(
        store, workspaces, added_by_file, git_root, ws_roots,
    )
    violations.extend(dec_violations)

    # 3. Encapsulation & temporal state-machine hazard checks.
    violations.extend(detect_temporal_and_encapsulation_hazards(added_by_file, git_root, ws_roots))

    return {
        "schema": CHANGE_IMPACT_SCHEMA,
        "workspaces": list(workspaces),
        "violations": violations,
        "git_companions_checked": companions_checked,
        "decorators_scanned": dec_scanned,
        "model_calls": 0,
    }
