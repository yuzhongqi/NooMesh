"""Checkout-boundary discovery, independent of chat history or caller cwd."""

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .core import Store, canonical, digest, identifier, now, require
from . import learning_capabilities
from .platform_compat import safe_chmod

DEFAULT_CANDIDATE_SEARCH_DIRS = (
    "Developer", "Projects", "projects", "workspace", "workspaces", "src", "code", "repos",
)
_SKIP_CANDIDATE_DIRS = {
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "build", "dist",
    "target", "__pycache__", "DerivedData", "Pods", ".gradle",
}


def infer_platform(query: str) -> Optional[str]:
    platforms = set()
    if re.search(r"(?<![a-z0-9_])android(?![a-z0-9_])|安卓", query, re.I):
        platforms.add("android")
    if re.search(r"(?<![a-z0-9_])ios(?![a-z0-9_])|苹果", query, re.I):
        platforms.add("ios")
    return next(iter(platforms)) if len(platforms) == 1 else None


def federated_workspaces(store: Store, primary_workspace: str) -> List[str]:
    """Return [primary_workspace, ...] including same-git-checkout sibling workspaces on compatible platforms."""
    primary = store.workspace(primary_workspace)
    primary_root = Path(primary["root"]).expanduser().resolve()
    git_root = _git_toplevel(primary_root)
    if git_root is None:
        return [primary_workspace]
    primary_plat = primary["platform"]
    allowed_plats = {primary_plat, "generic"} if primary_plat != "generic" else {"android", "ios", "generic"}
    siblings: List[str] = [primary_workspace]
    for row in store.db.execute("SELECT id, root, platform FROM workspaces ORDER BY id"):
        ws_id = row["id"]
        if ws_id == primary_workspace or row["platform"] not in allowed_plats:
            continue
        cand_root = Path(row["root"]).expanduser().resolve()
        if not cand_root.is_dir():
            continue
        if _git_toplevel(cand_root) == git_root:
            siblings.append(ws_id)
    return siblings


def _git_toplevel(path: Path) -> Optional[Path]:
    cur = path.expanduser().resolve()
    while True:
        if (cur / ".git").exists():
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent


def _is_noomesh_checkout(root: Path) -> bool:
    resolved = root.expanduser().resolve()
    runtime_root = Path(__file__).resolve().parents[1]
    if resolved == runtime_root:
        return True
    pyproject = resolved / "pyproject.toml"
    init_py = resolved / "local_learning_runtime" / "__init__.py"
    if init_py.is_file() and pyproject.is_file():
        try:
            head = pyproject.read_text(encoding="utf-8", errors="ignore")[:2048]
        except OSError:
            return False
        return 'name = "local-learning-runtime"' in head
    return False


def root_entries(root: Path) -> Sequence[Path]:
    try:
        return tuple(root.iterdir())
    except OSError:
        return ()


def infer_repo_platform(root: Path, *, entries: Optional[Sequence[Path]] = None) -> Tuple[str, str]:
    resolved = root.expanduser().resolve()
    android_markers: List[str] = []
    ios_markers: List[str] = []

    if ((resolved / "AndroidManifest.xml").is_file()
            or (resolved / "app" / "src" / "main" / "AndroidManifest.xml").is_file()
            or (resolved / "src" / "main" / "AndroidManifest.xml").is_file()):
        android_markers.append("AndroidManifest.xml")
    if ((resolved / "app" / "build.gradle").is_file()
            or (resolved / "app" / "build.gradle.kts").is_file()):
        android_markers.append("app/build.gradle")
    elif ((resolved / "build.gradle").is_file() or (resolved / "build.gradle.kts").is_file()
          or (resolved / "settings.gradle").is_file() or (resolved / "settings.gradle.kts").is_file()):
        if "android" in resolved.name.lower() or (resolved / "android").is_dir():
            android_markers.append("gradle+android")

    for entry in entries if entries is not None else root_entries(resolved):
        name = entry.name
        if name.endswith(".xcodeproj") or name.endswith(".xcworkspace"):
            ios_markers.append(name)
            break
    if (resolved / "Podfile").is_file():
        ios_markers.append("Podfile")
    elif (resolved / "Package.swift").is_file() and "ios" in resolved.name.lower():
        ios_markers.append("Package.swift+ios")

    if android_markers and ios_markers:
        return ("generic", "mixed_mobile_markers")
    if android_markers:
        return ("android", android_markers[0])
    if ios_markers:
        return ("ios", ios_markers[0])
    return ("generic", "default")


def detect_project_stack(root: Path, platform: Optional[str] = None, *,
                         entries: Optional[Sequence[Path]] = None) -> str:
    """Return a concise, language/stack-agnostic display label for any repository."""
    if platform == "android":
        return "Android"
    if platform == "ios":
        return "iOS"
    resolved = root.expanduser().resolve()
    if not resolved.is_dir():
        return "通用"
    if any((resolved / f).is_file() for f in ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt")):
        return "Python"
    if (resolved / "tsconfig.json").is_file():
        return "TypeScript"
    if (resolved / "package.json").is_file():
        return "Node.js"
    if (resolved / "Cargo.toml").is_file():
        return "Rust"
    if (resolved / "go.mod").is_file():
        return "Go"
    if (resolved / "Package.swift").is_file():
        return "Swift"
    if any((resolved / f).is_file() for f in ("pom.xml", "build.gradle", "build.gradle.kts")):
        return "JVM"
    if (resolved / "CMakeLists.txt").is_file():
        return "C/C++"
    try:
        for entry in entries if entries is not None else resolved.iterdir():
            if entry.name.endswith((".csproj", ".sln", ".fsproj")):
                return ".NET"
    except OSError:
        pass
    return "通用"


def unique_workspace_id(store: Store, root: Path, platform: str) -> str:
    base = suggest_workspace_id(root, platform)
    existing_ids = {row["id"] for row in store.db.execute("SELECT id FROM workspaces")}
    if base not in existing_ids:
        return base
    leaf_slug = base.split("/", 1)[0]
    parent_raw = root.expanduser().resolve().parent.name.lower()
    parent_slug = re.sub(r"[^a-z0-9._-]+", "-", parent_raw).strip("-._")
    if parent_slug:
        combo = f"{parent_slug}-{leaf_slug}"[:158]
        if combo and combo[0].isalnum():
            cand = f"{combo}/{platform}"
            if cand not in existing_ids:
                identifier(cand, "Workspace")
                return cand
    idx = 2
    while f"{leaf_slug[:148]}-{idx}/{platform}" in existing_ids:
        idx += 1
    candidate = f"{leaf_slug[:148]}-{idx}/{platform}"
    identifier(candidate, "Workspace")
    return candidate


def _is_temp_or_ephemeral_dir(path: Path) -> bool:
    """Reject temporary, cache, download, and build directories from auto-discovery."""
    resolved = path.expanduser().resolve()
    home = Path.home().resolve()
    ephemeral_parts = {".Trash", "node_modules", ".venv", "venv", "DerivedData", "__pycache__"}
    if any(part in ephemeral_parts for part in resolved.parts):
        return True
    ephemeral_roots: List[Path] = [
        Path(tempfile.gettempdir()).resolve(),
        home / "Downloads",
        home / ".cache",
        home / "Library" / "Caches",
    ]
    for raw in ("/tmp", "/private/tmp", "/var/folders", "/private/var/folders"):
        p = Path(raw)
        if p.exists():
            ephemeral_roots.append(p.resolve())
    for eroot in ephemeral_roots:
        try:
            resolved.relative_to(eroot)
            return True
        except ValueError:
            continue
    norm_low = str(resolved).replace("\\", "/").lower()
    if "/appdata/local/temp" in norm_low:
        return True
    return False


def _load_automation_data(store: Store) -> Dict[str, Any]:
    policy_path = store.home / "automation.json"
    if not policy_path.is_file():
        return {}
    try:
        data = json.loads(policy_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_automation_data(store: Store, data: Dict[str, Any]) -> None:
    policy_path = store.home / "automation.json"
    tmp_path = store.home / f"automation.json.tmp.{os.getpid()}"
    tmp_path.write_text(canonical(data), encoding="utf-8")
    safe_chmod(tmp_path, 0o600)
    os.replace(str(tmp_path), str(policy_path))


def _git_pointer(path: Path, prefix: str = "") -> Path:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a Git pointer file")
    with path.open("rb") as stream:
        data = stream.read(4097)
    text = os.fsdecode(data).rstrip("\r\n")
    if len(data) > 4096 or not text.startswith(prefix) or not text[len(prefix):]:
        raise ValueError("Invalid Git pointer")
    return (path.parent / text[len(prefix):]).resolve(strict=True)


def linked_worktree_root(store: Store, cwd: Path) -> Optional[Path]:
    """Match only a linked checkout acknowledged by an already registered primary repo."""
    try:
        root = _git_toplevel(cwd)
        if root is None or not (root / ".git").is_file():
            return None
        codex_trees = Path.home().resolve() / ".codex" / "worktrees"
        if (_is_temp_or_ephemeral_dir(root) or root.is_relative_to(store.home)
                or (_is_non_project_dir(root) and codex_trees not in root.parents)):
            return None
        admin = _git_pointer(root / ".git", "gitdir: ")
        common = admin.parent.parent
        primary = common.parent
        if (admin.parent.name != "worktrees" or common.name != ".git"
                or not store.db.execute("SELECT 1 FROM workspaces WHERE root=?", (str(primary),)).fetchone()):
            return None
        ignored = _load_automation_data(store).get("ignored_workspace_roots") or []
        if any(Path(p).expanduser().resolve() in (root, primary) for p in ignored if isinstance(p, str) and p):
            return None
        # A copied .git file is insufficient. Require both links in the registered repo.
        if _git_pointer(admin / "commondir") == common and _git_pointer(admin / "gitdir") == root / ".git":
            return primary
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def _is_root_covered_by_registered(store: Store, repo_root: Path) -> bool:
    resolved = repo_root.expanduser().resolve()
    existing_roots: List[Path] = []
    for row in store.db.execute("SELECT root FROM workspaces"):
        existing_roots.append(Path(row["root"]).expanduser().resolve())
    for row in store.db.execute("SELECT root FROM workspace_aliases"):
        existing_roots.append(Path(row["root"]).expanduser().resolve())
    for eroot in existing_roots:
        if resolved == eroot:
            return True
        try:
            resolved.relative_to(eroot)
            return True
        except ValueError:
            pass
        try:
            eroot.relative_to(resolved)
            return True
        except ValueError:
            pass
    return False


def observe_active_repo(
    store: Store,
    path: Path,
    signal: str = "prompt",
    session: str = "",
) -> Optional[Dict[str, Any]]:
    """Auto-discover and light up an active Git repository under strict anti-pollution guards.

    Qualifies only when:
    - `path` resolves inside a real `.git` repository root;
    - the root is not a system/temp/cache/download/private directory;
    - the root is not already covered by an existing workspace or alias;
    - the root has not been dismissed/ignored by the user; and
    - either a write tool edited a file in the repo (`signal == 'edit'`) or >= 2 prompt turns
      ran directly inside the repo (`signal == 'prompt'`).
    """
    require(signal in ("edit", "prompt"), "Unknown active repo signal")
    try:
        candidate = path.expanduser()
        if not candidate.is_absolute():
            return None
        cur = candidate
        while not cur.exists() and cur.parent != cur:
            cur = cur.parent
        target_dir = cur if cur.is_dir() else cur.parent
        if not target_dir.is_dir():
            return None
        repo_root = _git_toplevel(target_dir)
    except OSError:
        return None
    if repo_root is None:
        return None
    repo_root = repo_root.resolve()
    if _is_non_project_dir(repo_root) or _is_temp_or_ephemeral_dir(repo_root):
        return None

    policy = _load_automation_data(store)
    if policy.get("auto_discover_workspaces") is not True:
        return None
    ignored = {
        str(Path(p).expanduser().resolve())
        for p in (policy.get("ignored_workspace_roots") or [])
        if isinstance(p, str) and p.strip()
    }
    if str(repo_root) in ignored:
        return None
    # Never auto-register linked checkouts, including ones with a dismissed primary.
    marker = repo_root / ".git"
    try:
        if marker.is_file() and _git_pointer(marker, "gitdir: ").parent.name == "worktrees":
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    if _is_root_covered_by_registered(store, repo_root):
        return None

    state_key = "active_repo_turns:" + digest(str(repo_root).encode("utf-8"))[:24]
    if signal == "prompt":
        with store.transaction():
            row = store.db.execute("SELECT value FROM state WHERE key=?", (state_key,)).fetchone()
            turns = 0
            if row is not None:
                try:
                    turns = int(json.loads(row["value"]).get("turns", 0))
                except (ValueError, TypeError):
                    turns = 0
            turns += 1
            store.db.execute(
                "INSERT INTO state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (state_key, canonical({"root": str(repo_root), "turns": turns, "session": session[:64], "updated_at": now()})),
            )
        if turns < 2:
            return None

    platform, _ = infer_repo_platform(repo_root)
    ws_id = unique_workspace_id(store, repo_root, platform)
    reg = store.register(ws_id, repo_root, platform)
    from .learning import authorize
    authorize(store, [ws_id], True)

    policy = _load_automation_data(store)
    auto_list = list(policy.get("auto_discovered_workspaces") or [])
    if ws_id not in auto_list:
        auto_list.append(ws_id)
        policy["auto_discovered_workspaces"] = sorted(set(auto_list))
        _save_automation_data(store, policy)
    with store.transaction():
        store.db.execute("DELETE FROM state WHERE key=?", (state_key,))

    return {
        "workspace": reg["workspace"],
        "root": reg["root"],
        "platform": reg["platform"],
        "learning_capabilities": reg["learning_capabilities"],
        "stack_label": detect_project_stack(repo_root, platform),
        "auto_discovered": True,
    }


def suggest_workspace_id(root: Path, platform: str) -> str:
    require(platform in ("android", "ios", "generic"), "Platform must be android, ios or generic")
    raw = root.expanduser().resolve().name.lower()
    slug = re.sub(r"[^a-z0-9._-]+", "-", raw).strip("-._")
    if not slug:
        slug = "workspace"
    if not slug[0].isalnum():
        slug = "ws-" + slug
    slug = slug[:160]
    candidate = f"{slug}/{platform}"
    identifier(candidate, "Workspace")
    return candidate


def _is_non_project_dir(path: Path) -> bool:
    home = Path.home().resolve()
    resolved = path.expanduser().resolve()
    if resolved == Path(resolved.anchor) or resolved == home:
        return True
    for hidden_root in (home / ".copilot", home / ".codex", home / ".local-learning-runtime"):
        try:
            resolved.relative_to(hidden_root.resolve())
            return True
        except ValueError:
            continue
    return False


def discover_workspace_candidates(store: Store, cwd: Optional[Path] = None,
                                  search_roots: Optional[Sequence[Path]] = None,
                                  max_candidates: int = 24) -> Dict[str, Any]:
    require(isinstance(max_candidates, int) and 1 <= max_candidates <= 100,
            "max_candidates must be between 1 and 100")
    resolved_cwd = (cwd or Path.cwd()).expanduser().resolve()
    require(resolved_cwd.is_dir(), "Current working directory must exist")

    registered_rows = [dict(row) for row in store.db.execute(
        "SELECT id, root, platform FROM workspaces ORDER BY id")]
    registered_workspaces = [
        {
            "id": row["id"],
            "root": row["root"],
            "platform": row["platform"],
            "exists": Path(row["root"]).is_dir(),
            "learning_capabilities": learning_capabilities.names(Path(row["root"])),
        }
        for row in registered_rows
    ]
    registered_by_root = {
        str(Path(row["root"]).expanduser().resolve()): row["id"]
        for row in registered_rows
    }

    candidate_roots: List[Tuple[Path, bool]] = []
    seen: set = set()
    truncated = False

    def _add_candidate(path: Path, is_current: bool = False) -> bool:
        nonlocal truncated
        resolved = path.expanduser().resolve()
        key = str(resolved)
        if key in seen or not resolved.is_dir():
            return True
        if len(candidate_roots) >= max_candidates:
            truncated = True
            return False
        seen.add(key)
        candidate_roots.append((resolved, is_current))
        return True

    cwd_git = _git_toplevel(resolved_cwd)
    if cwd_git is not None:
        _add_candidate(cwd_git, is_current=True)
    elif not _is_non_project_dir(resolved_cwd):
        _add_candidate(resolved_cwd, is_current=True)

    if search_roots is not None:
        roots_to_scan = [Path(r).expanduser().resolve() for r in search_roots]
    else:
        home = Path.home().resolve()
        roots_to_scan = [
            (home / name).resolve()
            for name in DEFAULT_CANDIDATE_SEARCH_DIRS
            if (home / name).is_dir()
        ]

    for scan_root in roots_to_scan:
        if truncated or not scan_root.is_dir():
            continue
        if (scan_root / ".git").exists():
            _add_candidate(scan_root, is_current=(cwd_git == scan_root))
            continue
        try:
            level1 = sorted(scan_root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for child in level1:
            if truncated:
                break
            if child.name.startswith(".") or child.name in _SKIP_CANDIDATE_DIRS or not child.is_dir():
                continue
            if (child / ".git").exists():
                _add_candidate(child, is_current=(cwd_git == child.resolve()))
                continue
            try:
                level2 = sorted(child.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                continue
            for grandchild in level2:
                if truncated:
                    break
                if (grandchild.name.startswith(".") or grandchild.name in _SKIP_CANDIDATE_DIRS
                        or not grandchild.is_dir()):
                    continue
                if (grandchild / ".git").exists():
                    _add_candidate(grandchild, is_current=(cwd_git == grandchild.resolve()))

    candidates_out: List[Dict[str, Any]] = []
    for cand_root, is_current in candidate_roots:
        platform, reason = infer_repo_platform(cand_root)
        reg_id = registered_by_root.get(str(cand_root))
        candidates_out.append({
            "root": str(cand_root),
            "suggested_workspace": reg_id or suggest_workspace_id(cand_root, platform),
            "platform": platform,
            "platform_reason": reason,
            "learning_capabilities": learning_capabilities.names(cand_root),
            "already_registered": reg_id is not None,
            "registered_workspace": reg_id,
            "is_current_cwd": is_current,
            "is_noomesh_self": _is_noomesh_checkout(cand_root),
        })

    return {
        "schema": "llr.workspace_candidates.v1",
        "cwd": str(resolved_cwd),
        "state_home": str(store.home),
        "registered_workspaces": registered_workspaces,
        "candidates": candidates_out,
        "truncated": truncated,
        "notice": "Read-only workspace discovery. Nothing is registered until explicitly selected and approved.",
    }


def register_alias(store: Store, workspace: str, root: Path, require_platform: bool,
                   approve: bool) -> Dict[str, Any]:
    require(approve, "Explicit approval needed for an additional discovery root")
    primary = Path(store.workspace(workspace)["root"]).resolve()
    root = root.expanduser().resolve()
    require(root.is_dir(), "Alias root must exist")
    try:
        primary.relative_to(root)
    except ValueError as exc:
        raise ValueError("Alias must contain the registered checkout; other checkouts require separate registration") from exc
    require(root != Path(root.anchor), "Filesystem root cannot be a knowledge alias")
    with store.transaction():
        store.db.execute("INSERT INTO workspace_aliases VALUES (?,?,?) ON CONFLICT(workspace,root) "
                         "DO UPDATE SET requires_platform=excluded.requires_platform",
                         (workspace, str(root), int(require_platform)))
    return {"workspace": workspace, "discovery_root": str(root),
            "source_anchor_root": str(primary), "requires_platform": require_platform}


def match_workspace(store: Store, cwd: Path, platform: Optional[str] = None):
    """Match a resolved directory without binding a client session or writing a discovery."""
    roots = [dict(row, requires_platform=0, is_alias=0) for row in store.db.execute(
        "SELECT * FROM workspaces ORDER BY id")]
    roots.extend(dict(row, is_alias=1) for row in store.db.execute(
        "SELECT w.id,a.root,w.platform,a.requires_platform FROM workspace_aliases a "
        "JOIN workspaces w ON w.id=a.workspace"))
    matches = [row for row in roots if cwd.is_relative_to(Path(row["root"]).resolve())]
    via_worktree = False
    if not matches:
        primary = linked_worktree_root(store, cwd)
        if primary is not None:
            via_worktree = True
            matches = [row for row in roots if not row["is_alias"] and row["root"] == str(primary)]
    if platform is not None:
        matches = [row for row in matches if row["platform"] == platform]
    if matches:
        specificity = max(len(Path(item["root"]).parts) for item in matches)
        matches = [item for item in matches if len(Path(item["root"]).parts) == specificity]
        deduped = {}
        for item in matches:
            key = (item["id"], item["root"])
            if key not in deduped or item["is_alias"] < deduped[key]["is_alias"]:
                deduped[key] = item
        matches = list(deduped.values())
    status = "DISCOVERED" if len(matches) == 1 else "AMBIGUOUS" if matches else "UNKNOWN_WORKSPACE"
    if any(item["requires_platform"] for item in matches) and platform is None:
        status = "AMBIGUOUS"
    return status, matches, via_worktree


def discover(store: Store, cwd: Path, session: str, platform: Optional[str] = None) -> Dict[str, Any]:
    identifier(session, "Session")
    require(platform in (None, "android", "ios", "generic"), "Unknown platform")
    cwd = cwd.expanduser().resolve()
    require(cwd.is_dir(), "Current working directory must exist")
    status, matches, via_worktree = match_workspace(store, cwd, platform)
    result: Dict[str, Any] = {
        "schema": "llr.discovery.v1", "status": status, "cwd": str(cwd),
        "session": session, "state_home": str(store.home), "model_calls": 0,
        "notice": "Discovery locates knowledge; it does not attest current app conditions."}
    with store.transaction():
        revision = store.revision()
        result["revision"] = revision
        if status == "DISCOVERED":
            if via_worktree:
                result["via_worktree"] = True
            selected = matches[0]
            workspace = selected["id"]
            claims = [item for item in store.snapshot(revision).values()
                      if item["spec"]["workspace"] == workspace]
            legacy = []
            for row in store.db.execute("SELECT body FROM legacy_intake WHERE workspace=? ORDER BY id",
                                       (workspace,)):
                record = json.loads(row["body"])
                node = record["source_node"]
                legacy.append({"id": node["id"], "title": node.get("title", ""),
                               "status": "UNVERIFIED_LEGACY",
                               "original_status": node.get("status")})
            result.update({
                "workspace": workspace, "registered_root": selected["root"],
                "platform": selected["platform"],
                "via_alias": bool(selected["is_alias"]),
                "learning_capabilities": learning_capabilities.names(Path(store.workspace(workspace)["root"])),
                "knowledge_counts": {"published": len(claims), "legacy": len(legacy)},
                "task_types": sorted({item["spec"]["task_type"] for item in claims}),
                "claim_ids": sorted(item["spec"]["id"] for item in claims)[:16],
                "claims_omitted": max(0, len(claims) - 16),
                "legacy_outline": legacy[:16], "legacy_omitted": max(0, len(legacy) - 16),
                "next": "Use catalog for scoped knowledge; recall with the actual task and conditions "
                        "before reuse. Legacy notes are clues, not verified claims."})
        else:
            result["workspace"] = None
            result["candidates"] = [{"workspace": item["id"], "platform": item["platform"]}
                                    for item in matches]
            result["next"] = ("Specify platform or register an unambiguous project root."
                              if matches else "Register this checkout explicitly; do not guess another repo.")
        store.db.execute("INSERT INTO discoveries VALUES (?,?,?,?,?,?) ON CONFLICT(session) DO UPDATE SET "
                         "cwd=excluded.cwd,workspace=excluded.workspace,revision=excluded.revision,"
                         "manifest=excluded.manifest,created_at=excluded.created_at",
                         (session, str(cwd), result["workspace"], revision, canonical(result), now()))
    return result
