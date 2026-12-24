"""Deliver recall and stage learning only for confirmed, turn-scoped work."""

from .activity import _turn, scope_session, turn_runs
from .chat_lessons import stage_lesson
from .chat_match import eligible_workspaces
from .chat_recall import recall_memos
from .core import RuntimeErrorBase, canonical, digest, identifier, now, require


def context_for(store, result, session, turn, query):
    workspace = result.get("workspace")
    if not workspace or workspace not in eligible_workspaces(store):
        return {}
    context = {"schema": "llr.chat_scope.v1", "workspace": workspace,
               "basis": result.get("basis", "work_target"),
               "notice": "Use guidance only within this project. Keep actions scoped to actual files."}
    if result.get("task_run"):
        context.update(task_run=result["task_run"], turn=turn, chat_session=session,
                       finish="For a concrete lesson use local_chat_finish with this task_run, session and turn.")
    if result.get("previous_run"):
        previous = store.db.execute("SELECT title FROM task_runs WHERE id=? AND workspace=?",
                                    (result["previous_run"], workspace)).fetchone()
        if previous:
            query = previous["title"]
    budget = 2000 - len(canonical(dict(context, memos=[])).encode()) + 2
    context["memos"] = recall_memos(store, workspace, session, turn, query, budget=min(1400, budget))
    return context


def chat_activity(store, session, turn, title, workspace=None):
    from .chat_scope import associate_chat
    result = associate_chat(store, session, turn, title, agent_workspace=workspace)
    if result["status"] == "MATCHED":
        result.update(context_for(store, result, session, turn, title))
    return result


def _close(store, session, workspace, run, summary):
    result = stage_lesson(store, workspace, run, summary)
    with store.transaction():
        # A completion receipt documents the boundary only. The outcome still needs evidence.
        store.db.execute("INSERT OR IGNORE INTO client_receipts VALUES (?,?,?,?,?,?,?)",
                         (digest(("chatFinish:" + run).encode()), "chat", scope_session(session),
                          "chatFinish", workspace, canonical({"task_run": run}), now()))
    return dict(result, workspace=workspace, task_run=run)


def finish(store, session, turn, task_run, summary=None):
    """The caller names the run. Resolve its workspace from local evidence only."""
    identifier(session, "Session")
    identifier(turn, "Turn")
    identifier(task_run, "Task run")
    runs = [item for item in turn_runs(store, session, turn) if item["id"] == task_run]
    require(len(runs) == 1, "No matching work in this session and turn")
    workspace = runs[0]["workspace"]
    require(workspace in eligible_workspaces(store), "Project is no longer eligible")
    return _close(store, session, workspace, task_run, summary)


def finish_hook(store, session, payload):
    """A mixed turn may contain multiple independent checks. Never broadcast a final message."""
    turn = _turn(store, session, payload)
    runs = turn_runs(store, session, turn)
    if not runs:
        return False
    eligible = eligible_workspaces(store)
    for row in runs:
        if row["workspace"] not in eligible:
            continue
        summary = (payload.get("noomesh_episode") if payload.get("noomesh_task_run") == row["id"] else None)
        try:
            _close(store, session, row["workspace"], row["id"], summary)
        except (RuntimeErrorBase, OSError, TypeError, KeyError, ValueError, RecursionError):
            # A rejected summary cannot prevent the client finishing or redirect it to the launcher.
            continue
    return True
