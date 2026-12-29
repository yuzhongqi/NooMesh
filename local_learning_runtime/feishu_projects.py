"""Local workspace choices for a paired Feishu chat. Never accept a path from a DM."""

import json
from pathlib import Path
from typing import Optional

from .core import Store, canonical, digest, require
from .discovery import _is_non_project_dir


def projects(store: Store) -> list:
    try:
        policy = json.loads((store.home / "automation.json").read_text(encoding="utf-8"))
        if (not isinstance(policy, dict) or policy.get("local_only") is not True
                or not isinstance(policy.get("workspaces"), list)):
            return []
        allowed = {s for s in policy["workspaces"] if isinstance(s, str)}
    except (OSError, ValueError, RecursionError):
        return []
    output = []
    for row in store.db.execute("SELECT id,root FROM workspaces ORDER BY id"):
        if row["id"] not in allowed:
            continue
        root = Path(row["root"])
        try:
            if (not root.is_absolute() or root.resolve(strict=True) != root or not root.is_dir()
                    or _is_non_project_dir(root) or root == store.home or store.home in root.parents
                    or root in store.home.parents or root in Path.home().resolve().parents):
                continue
            stat = root.stat()
        except (OSError, ValueError, RuntimeError):
            continue
        # A stale card or queued task must not follow a renamed/replaced project.
        identity = digest(canonical([row["id"], str(root), stat.st_dev, stat.st_ino]).encode())
        output.append({"id": row["id"], "root": str(root), "identity": identity})
    return output


def selected_project(store: Store, dialog: str, expected: Optional[str] = None) -> Optional[dict]:
    row = store.db.execute("SELECT value FROM state WHERE key=?", ("feishu:project:" + dialog,)).fetchone()
    if row is None and not expected:
        return None
    project = next((item for item in projects(store) if row and item["identity"] == row[0]), None)
    require(project is not None and (not expected or project["id"] == expected),
            "项目已移除、移动或不再可用。请发 /projects 重新选择。")
    return project


def bind_project(store: Store, dialog: str, project: dict) -> None:
    require(project in projects(store), "项目已变更，请重新发送 /projects。")
    with store.transaction():
        store.db.execute("INSERT INTO state VALUES (?,?)", ("feishu:project:" + dialog, project["identity"]))
