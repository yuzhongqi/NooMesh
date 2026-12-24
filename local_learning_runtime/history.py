"""Local Git activity for authorized workspaces. Commits are unverified history only."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess

from .core import RuntimeErrorBase, canonical, digest, identifier, now, require
from .learning import HISTORY, load_policy, note_session, privacy_key, task_key
from .privacy import sanitize


DEFAULT_LIMIT = 100


def record_task(store, workspace, task, title, approve):
    """Explicit task from a mixed chat. Do not bind other turns or replay client hooks."""
    require(approve is True, "Confirm the scoped task note")
    identifier(task, "Task")
    require(isinstance(title, str) and title.strip() and len(title) <= 200 and title.isprintable(),
            "Supply one short task title")
    store.workspace(workspace)
    load_policy(store, workspace)
    safe = sanitize(title.strip(), privacy_key(store))[0]
    session = note_session(workspace)
    run_id = task_key(workspace, session, task)
    with store.transaction():
        added = store.db.execute("INSERT OR IGNORE INTO task_runs VALUES (?,?,?,?,?,?,?)",
                                 (run_id, workspace, session, task, safe, "AWAITING_EVIDENCE", now())).rowcount
        saved = store.db.execute("SELECT title FROM task_runs WHERE id=?", (run_id,)).fetchone()
        require(saved[0] == safe, "Task ID already used for another title")
    return {"workspace": workspace, "task_run": run_id, "added": added, "model_calls": 0}


def _git(root, *args):
    # Hooks can inherit GIT_DIR or GIT_WORK_TREE from a different checkout.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    try:
        result = subprocess.run(["git", "--no-pager", "--no-replace-objects", *args], cwd=root,
                                env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=8)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeErrorBase("Local Git history is unavailable") from exc
    require(result.returncode == 0, "Check Git availability, local user.email and committed HEAD")
    return result.stdout


def _config(store, workspace):
    row = store.db.execute("SELECT value FROM state WHERE key=?", ("git_history:" + workspace,)).fetchone()
    return json.loads(row[0]) if row else None


def task_counts(store, workspace):
    row = store.db.execute("SELECT count(*), count(CASE WHEN state=? THEN 1 END), "
                           "count(CASE WHEN session=? THEN 1 END) FROM task_runs WHERE workspace=?",
                           (HISTORY, note_session(workspace), workspace)).fetchone()
    return {"recorded_tasks": row[0] - row[1], "task_notes": row[2], "git_commits": row[1],
            "git_enabled": _config(store, workspace) is not None}


def _entries(root, workspace, limit, expected):
    require((root / ".git").exists() and not (root / ".git").is_symlink()
            and Path(os.fsdecode(_git(root, "rev-parse", "--show-toplevel").rstrip(b"\r\n"))).resolve() == root,
            "Git history requires a registered repository root")
    email = _git(root, "config", "--get", "user.email").strip().lower()
    require(email and b"\n" not in email, "Configure a local Git author first")
    config = {"limit": limit, "author": digest(email)}
    require(expected is None or expected == config, "Git author changed. Preview and enable again")
    # Never read diffs, bodies, remotes, or client transcripts. Separate fields with NUL.
    data = _git(root, "log", "--no-show-signature", "--no-merges", "--no-notes", "--encoding=UTF-8",
                "--max-count=" + str(limit), "-z", "--pretty=format:%H%x00%ct%x00%ae%x00%s", "HEAD", "--")
    fields = data.split(b"\0") if data else []
    require(len(fields) % 4 == 0, "Malformed Git history")
    session = "git-history-" + digest(workspace.encode())[:24]
    rows = []
    for index in range(0, len(fields), 4):
        sha, timestamp, author, subject = fields[index:index + 4]
        if author.strip().lower() != email:
            continue
        require(re.fullmatch(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha) is not None, "Invalid commit ID")
        try:
            stamp = datetime.fromtimestamp(int(timestamp), timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError) as exc:
            raise RuntimeErrorBase("Invalid commit time") from exc
        task = "git:" + sha.decode("ascii")
        title = " ".join(subject[:4096].decode("utf-8", "replace").split())
        # Withhold sensitive titles completely. Preview must not create a privacy key.
        if (not title or len(subject) > 4096 or not title.isprintable() or sanitize(title, b"")[1]
                or re.search(r"(?i)://|(?:^|\s)(?:/|~/|[a-z]:[\\/])|\b(?:ghp_|sk-)[\w-]{12,}", title)):
            title = "Git commit " + task[4:16]
        rows.append((task_key(workspace, session, task), workspace, session, task, title[:160], HISTORY, stamp))
    return config, rows, len(fields) // 4


def git_history(store, workspace, action="preview", limit=DEFAULT_LIMIT, approve=False, *, expected=None):
    require(action in ("preview", "import", "enable", "disable"), "Unknown history action")
    require(action == "preview" or approve is True, "Confirm changes to local Git history capture")
    require(type(limit) is int and 1 <= limit <= 500, "Scan between 1 and 500 commits")
    root = Path(store.workspace(workspace)["root"])
    key = "git_history:" + workspace
    if action == "disable":
        with store.transaction():
            store.db.execute("DELETE FROM state WHERE key=?", (key,))
        return {"workspace": workspace, "status": "DISABLED", "model_calls": 0}
    load_policy(store, workspace)
    config, rows, scanned = _entries(root, workspace, limit, expected)
    added = 0
    if action == "preview":
        existing = sum(store.db.execute("SELECT 1 FROM task_runs WHERE id=?", (row[0],)).fetchone()
                       is not None for row in rows)
    else:
        with store.transaction():
            load_policy(store, workspace)
            require(Path(store.workspace(workspace)["root"]) == root, "Workspace changed during import")
            require(expected is None or expected == _config(store, workspace), "Git history preference changed")
            added = store.db.executemany("INSERT OR IGNORE INTO task_runs VALUES (?,?,?,?,?,?,?)", rows).rowcount
            existing = len(rows) - added
            if action == "enable":
                store.db.execute("INSERT INTO state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                 (key, canonical(config)))
    result = {"workspace": workspace, "status": "PREVIEW" if action == "preview" else "APPLIED",
              "scanned": scanned, "matched": len(rows), "existing": existing, "added": added,
              "source": "git", "state": HISTORY, "model_calls": 0, **task_counts(store, workspace)}
    if action == "preview":
        result["sample"] = [{"commit": row[3][4:16], "title": row[4], "time": row[6]} for row in rows[:5]]
    return result


def dream_history(store, workspace, apply):
    config = _config(store, workspace)
    if apply and config:
        try:
            return git_history(store, workspace, "import", config["limit"], True, expected=config)
        except (OSError, RuntimeErrorBase, ValueError) as exc:
            return dict(task_counts(store, workspace), status="SKIPPED", reason=str(exc))
    return task_counts(store, workspace)
