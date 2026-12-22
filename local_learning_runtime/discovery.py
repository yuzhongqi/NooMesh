"""Checkout-boundary discovery, independent of chat history or caller cwd."""

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .core import Store, canonical, identifier, now, require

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


def infer_repo_platform(root: Path) -> Tuple[str, str]:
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

    try:
        entries = list(resolved.iterdir())
    except OSError:
        entries = []
    for entry in entries:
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


def detect_multiplatform_signals(
    root: Path,
    platform: Optional[str] = None,
    existing_platforms: Sequence[str] = (),
) -> List[Dict[str, str]]:
    """Return objective capability recommendations ONLY when multi-platform repo structure is present."""
    resolved = root.expanduser().resolve()
    inferred_plat = platform or infer_repo_platform(resolved)[0]
    found_plats: set = set()
    if inferred_plat in ("android", "ios"):
        found_plats.add(inferred_plat)

    probe_dirs: List[Path] = [resolved]
    git_top = _git_toplevel(resolved)
    if git_top is not None and git_top != resolved:
        probe_dirs.append(git_top)
    # Handle nested mobile roots like <app>/android/JavaKotlin -> inspect <app>/
    cur = resolved
    for _ in range(2):
        if cur.name.lower() in ("android", "ios", "javakotlin", "java", "kotlin", "swift"):
            if cur.parent != cur and cur.parent not in probe_dirs:
                probe_dirs.append(cur.parent)
            cur = cur.parent
        else:
            break

    for base in probe_dirs:
        if not base.is_dir():
            continue
        if (base / "android").is_dir():
            found_plats.add("android")
        if (base / "ios").is_dir():
            found_plats.add("ios")
        if (base / "web").is_dir():
            found_plats.add("web")

    reg_mobile = (set(existing_platforms) | ({inferred_plat} if inferred_plat in ("android", "ios") else set())) & {
        "android", "ios",
    }
    if len(found_plats) >= 2:
        ordered = ", ".join(sorted(found_plats))
        return [{
            "capability": "cross-platform-porting",
            "reason": f"Detected multi-platform layout ({ordered})",
        }]
    if len(reg_mobile) >= 2:
        ordered = ", ".join(sorted(reg_mobile))
        return [{
            "capability": "cross-platform-porting",
            "reason": f"Multiple mobile platforms registered ({ordered})",
        }]
    return []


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

    existing_plats = [row["platform"] for row in registered_rows]
    candidates_out: List[Dict[str, Any]] = []
    for cand_root, is_current in candidate_roots:
        platform, reason = infer_repo_platform(cand_root)
        reg_id = registered_by_root.get(str(cand_root))
        suggested_caps = (
            [] if _is_noomesh_checkout(cand_root)
            else detect_multiplatform_signals(cand_root, platform=platform, existing_platforms=existing_plats)
        )
        candidates_out.append({
            "root": str(cand_root),
            "suggested_workspace": reg_id or suggest_workspace_id(cand_root, platform),
            "platform": platform,
            "platform_reason": reason,
            "already_registered": reg_id is not None,
            "registered_workspace": reg_id,
            "is_current_cwd": is_current,
            "is_noomesh_self": _is_noomesh_checkout(cand_root),
            "suggested_capabilities": suggested_caps,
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


def discover(store: Store, cwd: Path, session: str, platform: Optional[str] = None) -> Dict[str, Any]:
    identifier(session, "Session")
    require(platform in (None, "android", "ios", "generic"), "Unknown platform")
    cwd = cwd.expanduser().resolve()
    require(cwd.is_dir(), "Current working directory must exist")
    matches = []
    roots = [dict(row, requires_platform=0, is_alias=0) for row in store.db.execute(
        "SELECT * FROM workspaces ORDER BY id")]
    roots.extend(dict(row, is_alias=1) for row in store.db.execute(
        "SELECT w.id,a.root,w.platform,a.requires_platform FROM workspace_aliases a "
        "JOIN workspaces w ON w.id=a.workspace"))
    for row in roots:
        if platform is not None and row["platform"] != platform:
            continue
        root = Path(row["root"]).resolve()
        try:
            cwd.relative_to(root)
        except ValueError:
            continue
        matches.append(dict(row))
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
    result: Dict[str, Any] = {
        "schema": "llr.discovery.v1", "status": status, "cwd": str(cwd),
        "session": session, "state_home": str(store.home), "model_calls": 0,
        "notice": "Discovery locates knowledge; it does not attest current app conditions."}
    with store.transaction():
        revision = store.revision()
        result["revision"] = revision
        if status == "DISCOVERED":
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
