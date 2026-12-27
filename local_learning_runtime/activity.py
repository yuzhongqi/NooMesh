"""Attribute work to the checkout a tool targeted, without rebinding its chat."""

import json
import re
from collections import defaultdict
from pathlib import Path

from .core import RuntimeErrorBase, canonical, digest, identifier, now, require, workspace_file
from .discovery import (_git_toplevel, _load_automation_data, federated_workspaces,
                        match_workspace, observe_active_repo)
from .learning import load_policy, privacy_key, record_tool_trace, task_key
from .privacy import EMAIL, JWT, sanitize
from .ranking import compute_cooccurrence
from .tool_targets import tool_kind, tool_name, tool_targets


_ACTIONS = {"read": "查看项目文件", "edit": "修改项目文件", "command": "运行项目命令"}
_ARTIFACT_IGNORED = frozenset(("node_modules", "build", "dist", "target", "out", "__pycache__",
                               "vendor", ".git", ".svn", ".hg", ".venv", "venv"))
_ARTIFACT_PRIVATE = re.compile(
    r"secret|credential|password|private[-_.]?key|keystore|id_rsa|api[-_.]?key|"
    r"(?:^|[._-])(?:token|tokens|auth|env|cookie|cert)(?:$|[._-])", re.I,
)


def _permitted_artifact(rel: Path) -> bool:
    posix = rel.as_posix()
    if (rel.drive or rel.root or not rel.parts or len(rel.parts) > 32 or len(posix) > 400
            or not posix.isprintable() or "\\" in posix or EMAIL.search(posix) or JWT.search(posix)):
        return False
    return all(
        part.lower() not in _ARTIFACT_IGNORED
        and not _ARTIFACT_PRIVATE.search(part)
        and part not in (".", "..")
        and not (part.startswith(".") and part.lower() not in (".editorconfig", ".gitignore"))
        for part in rel.parts
    )


def record_artifacts(store, workspace: str, session: str, paths, *, action: str = "edit",
                     allow_historical: bool = False) -> int:
    """Record permitted workspace-relative artifact touches for cross-session co-occurrence."""
    if not paths or action not in ("edit", "read"):
        return 0
    identifier(workspace, "Workspace")
    identifier(session, "Session")
    load_policy(store, workspace)
    root = Path(store.workspace(workspace)["root"]).resolve()
    rows = []
    stamp = now()
    for raw in paths:
        try:
            if allow_historical and isinstance(raw, str) and not Path(raw).is_absolute():
                clean = raw.strip().lstrip("/").replace("\\", "/")
                rel = Path(clean)
                if not clean or not _permitted_artifact(rel):
                    continue
                rows.append((workspace, session, rel.as_posix(), action, stamp))
                continue
            candidate = Path(raw)
            if not candidate.is_absolute():
                candidate = workspace_file(root, str(raw))
            resolved = candidate.resolve()
            if not resolved.is_relative_to(root) or candidate.is_symlink() or not resolved.is_file():
                continue
            rel = resolved.relative_to(root)
            if not _permitted_artifact(rel):
                continue
            rows.append((workspace, session, rel.as_posix(), action, stamp))
        except (OSError, RuntimeErrorBase, ValueError):
            continue
    if not rows:
        return 0
    with store.transaction():
        store.db.executemany(
            "INSERT INTO activity_artifacts (workspace,session,path,action,updated_at) VALUES (?,?,?,?,?) "
            "ON CONFLICT(workspace,session,path) DO UPDATE SET "
            "action=CASE WHEN activity_artifacts.action='edit' OR excluded.action='edit' THEN 'edit' ELSE excluded.action END, "
            "updated_at=excluded.updated_at",
            rows,
        )
    return len(rows)


def activity_cooccurrences(store, workspace: str, *, min_count: int = 2,
                           min_confidence: float = 0.25, actions=("edit",),
                           max_sessions: int = 500, verify_exists: bool = True) -> dict:
    """Compute domain-agnostic artifact companion graph from recorded local sessions."""
    if not actions:
        return {}
    root = Path(store.workspace(workspace)["root"]).resolve()
    placeholders = ",".join("?" for _ in actions)
    session_rows = store.db.execute(
        f"SELECT session FROM activity_artifacts WHERE workspace=? AND action IN ({placeholders}) "
        "GROUP BY session ORDER BY max(updated_at) DESC LIMIT ?",
        (workspace, *actions, max_sessions),
    ).fetchall()
    if not session_rows:
        return {}
    sessions = [row["session"] for row in session_rows]
    s_placeholders = ",".join("?" for _ in sessions)
    artifact_rows = store.db.execute(
        f"SELECT session, path FROM activity_artifacts "
        f"WHERE workspace=? AND action IN ({placeholders}) AND session IN ({s_placeholders})",
        (workspace, *actions, *sessions),
    ).fetchall()
    grouped = defaultdict(list)
    exists_cache = {}
    for row in artifact_rows:
        rel = row["path"]
        if verify_exists:
            ok = exists_cache.get(rel)
            if ok is None:
                try:
                    p = workspace_file(root, rel)
                    ok = _permitted_artifact(Path(rel)) and p.is_file() and not p.is_symlink()
                except (OSError, RuntimeErrorBase, ValueError):
                    ok = False
                exists_cache[rel] = ok
            if not ok:
                continue
        grouped[row["session"]].append(rel)
    graph = compute_cooccurrence(
        grouped.values(), min_count=min_count, min_confidence=min_confidence,
        max_group_size=35, max_neighbors=6, max_items=1500, target_key="path",
    )
    for edges in graph.values():
        for edge in edges:
            edge["source"] = "activity"
    return graph


def _scope(store, path):
    directory = path if path.is_dir() else path.parent
    if directory.is_relative_to(store.home.resolve()):
        return None
    status, matches, linked = match_workspace(store, directory)
    if status != "DISCOVERED" or matches[0]["is_alias"]:
        return None
    root = Path(matches[0]["root"])
    # A checkout nested in a registered directory is a different project.
    repo = _git_toplevel(directory)
    if not linked and repo is not None and not root.is_relative_to(repo):
        return None
    ignored = _load_automation_data(store).get("ignored_workspace_roots") or []
    if any(directory.is_relative_to(Path(p).expanduser().resolve()) for p in ignored if isinstance(p, str) and p):
        return None
    return matches[0]["id"]


def _task(session, turn):
    return "activity-" + digest(canonical([session, turn]).encode())[:32]


def scope_session(session):
    return "chat-work-" + digest(session.encode())[:32]


def activity_run(workspace, session, turn):
    scope = "activity-" + digest(canonical([workspace, session]).encode())[:32]
    return task_key(workspace, scope, _task(session, turn))


def turn_runs(store, session, turn):
    if not turn:
        return []
    rows = store.db.execute("SELECT id,workspace FROM task_runs WHERE task=? AND session LIKE 'activity-%'",
                            (_task(session, turn),))
    return [dict(row) for row in rows if row["id"] == activity_run(row["workspace"], session, turn)]


def _turn(store, session, payload):
    turn = payload.get("turn_id") or payload.get("turn-id")
    if turn is not None:
        if (isinstance(turn, str) and turn.strip() and len(turn) <= 200
                and payload.get("turn-id", turn) == turn):
            return turn
        return None
    # Older clients omit turn IDs. Only group calls during the same open prompt.
    row = store.db.execute("SELECT id,event,body FROM client_receipts WHERE session=? AND event IN "
                           "('userPromptSubmitted','agentStop','notify','sessionEnd','sessionStart') "
                           "ORDER BY rowid DESC LIMIT 1", (session,)).fetchone()
    if row and row["event"] == "userPromptSubmitted":
        return json.loads(row["body"]).get("scope_turn") or "prompt:" + row["id"]
    return None


def _record(store, workspace, session, turn, title, *, kind=None, trace=None):
    # Keep this out of sticky platform selection, live session titles and end-of-turn teaching.
    scope = "activity-" + digest(canonical([workspace, session]).encode())[:32]
    task = _task(session, turn)
    run = task_key(workspace, scope, task)
    with store.transaction():
        load_policy(store, workspace)
        added = store.db.execute("INSERT OR IGNORE INTO task_runs VALUES (?,?,?,?,?,?,?)",
                                 (run, workspace, scope, task, title, "AWAITING_EVIDENCE", now())).rowcount
        if not added and kind is None:
            previous = store.db.execute("SELECT title FROM task_runs WHERE id=?", (run,)).fetchone()[0]
            if previous in _ACTIONS.values():
                store.db.execute("UPDATE task_runs SET title=? WHERE id=?", (title, run))
            # Keep an existing discussion title when tools subsequently confirm its location.
        if kind != "chat":
            # Link the observed turn without copying the real session ID into a second project.
            body = {"task_run": run, "basis": "work_target", "task": task}
            store.db.execute("INSERT OR IGNORE INTO client_receipts VALUES (?,?,?,?,?,?,?)",
                             (digest(("chatWork:" + run).encode()), "chat", scope_session(session),
                              "chatWork", workspace, canonical(body), now()))
    if trace:
        record_tool_trace(store, workspace, run, *trace)
    return {"status": "RECORDED" if added else "EXISTING", "workspace": workspace,
            "task_run": run, "session": scope, "model_calls": 0}


def work_activity(store, path, session, turn, title):
    """Agent fallback for clients that deliver only a completion notification."""
    identifier(session, "Session")
    identifier(turn, "Turn")
    require(isinstance(title, str) and title.strip() and title.isprintable() and len(title) <= 200,
            "Provide a short project-specific title")
    require(isinstance(path, str) and len(path) <= 4096 and path.isprintable() and Path(path).is_absolute()
            and not path.replace(chr(92), "/").startswith("//"), "Supply an absolute local work path")
    try:
        target = Path(path).resolve(strict=True)
    except (RuntimeError, OSError, ValueError) as exc:
        raise RuntimeErrorBase("The work target must exist locally") from exc
    workspace = _scope(store, target)
    require(workspace, "Work target must match one registered checkout")
    load_policy(store, workspace)
    safe = sanitize(title.strip(), privacy_key(store))[0]
    result = _record(store, workspace, session, turn, safe[:200])
    from .chat_flow import context_for
    return dict(result, **context_for(store, result, session, turn, safe))


def route_tool(store, cwd, session, payload, primary):
    """None keeps the regular hook path. Explicit unresolved targets must never fall back to cwd."""
    targets = tool_targets(payload, cwd)
    if targets is None:
        return None
    skipped = {"status": "UNRESOLVED"}
    if not targets:
        return skipped
    name = tool_name(payload)
    kind = tool_kind(name)
    raw = payload.get("toolResult", payload.get("tool_response"))
    result = raw.get("resultType", raw.get("result_type")) if isinstance(raw, dict) else None
    if result not in ("success", "failure"):
        result = "unknown"
    try:
        if kind == "edit" and result == "success" and len(targets) == 1 and targets[0].is_file():
            observe_active_repo(store, targets[0], signal="edit", session=session)
        owners = {_scope(store, path) for path in targets}
        if len(owners) != 1 or None in owners:
            return skipped
        workspace = owners.pop()
        turn = _turn(store, session, payload)
        if primary and (workspace == primary or workspace in federated_workspaces(store, primary)):
            if not any(row["workspace"] == workspace for row in turn_runs(store, session, turn)):
                if kind == "edit" and result == "success":
                    try:
                        record_artifacts(store, workspace, scope_session(session), targets, action="edit")
                    except (OSError, RuntimeErrorBase, ValueError):
                        pass
                return None  # Preserve the regular hook for local tasks and porting checks.
        if kind != "command" and result == "failure":
            return skipped
        if not all(path.exists() or (kind == "edit" and result == "success" and path.parent.is_dir())
                   for path in targets):
            return skipped
        if kind == "command" and not all(path.is_dir() for path in targets):
            return skipped
        call = (payload.get("tool_use_id") or payload.get("toolCallId")
                or payload.get("call_id") or payload.get("timestamp"))
        if not turn and ("turn_id" in payload or "turn-id" in payload):
            return skipped
        if not turn:
            if not isinstance(call, (int, str)) or not call:
                return skipped
            turn = "call:" + str(call)
        activity = _record(store, workspace, session, turn, _ACTIONS[kind], kind=kind,
                           trace=(name, result, call))
        if kind == "edit" and result == "success":
            record_artifacts(store, workspace, scope_session(session), targets, action="edit")
        # File stems are ranking input only. Never copy a cross-project prompt or command.
        query = " ".join(path.stem for path in targets if path.is_file())
        return dict(activity, turn=turn, query=query[:1000])
    except (OSError, RuntimeErrorBase, ValueError, RuntimeError):
        return skipped
