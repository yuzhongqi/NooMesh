"""A conversation may cover several projects without changing its checkout."""

import json
import re
from datetime import timedelta

from .activity import _record
from .chat_match import eligible_workspaces, match_chat
from .core import canonical, digest, identifier, now, require
from .learning import privacy_key
from .lifecycle import parsed
from .privacy import sanitize


_FOLLOW = re.compile(r"(?:继续(?:吧|做|实现|完善|刚才的工作)?|接着做|下一步|展开讲讲|再试一次|"
                     r"keep going|continue|go on|try again|what next)[?.!？。！\s]*", re.I)


def _latest(store, session):
    return store.db.execute("SELECT workspace,created_at,body FROM client_receipts "
                            "WHERE session=? AND event='chatScope' ORDER BY rowid DESC LIMIT 1", (session,)).fetchone()


def _current(row, eligible):
    if row and row["workspace"] in eligible:
        stamp = parsed(row["created_at"])
        if stamp and timedelta(0) <= parsed(now()) - stamp < timedelta(minutes=30):
            return row["workspace"]
    return None


def active_topics(store, sessions):
    if not sessions:
        return {}
    eligible = eligible_workspaces(store)
    marks = ",".join("?" for _ in sessions)
    rows = store.db.execute("SELECT session,workspace,created_at,body FROM client_receipts WHERE rowid IN "
                            "(SELECT max(rowid) FROM client_receipts WHERE event='chatScope' AND session IN ("
                            + marks + ") GROUP BY session)", sessions)
    topics = {}
    for row in rows:
        workspace = _current(row, eligible)
        if workspace:
            run = json.loads(row["body"]).get("task_run")
            title = store.db.execute("SELECT title FROM task_runs WHERE id=? AND workspace=?",
                                     (run, workspace)).fetchone() if run else None
            topics[row["session"]] = (workspace, title[0] if title else None)
    return topics


def chat_workspaces(store, session):
    identifier(session, "Session")
    eligible = eligible_workspaces(store)
    rows = store.db.execute("SELECT workspace,count(*) AS turns FROM client_receipts "
                            "WHERE session=? AND event='chatScope' AND workspace IS NOT NULL "
                            "GROUP BY workspace ORDER BY max(rowid) DESC", (session,))
    return {"current": _current(_latest(store, session), eligible),
            "projects": [dict(row) for row in rows if row["workspace"] in eligible], "model_calls": 0}


def _title(store, text, workspace):
    # Retain a short single-line topic only. Drop pasted code, links, paths and sensitive messages.
    fallback = "讨论 " + workspace.split("/")[0][:80] + " 项目"
    if len(text) > 200 or not text.isprintable() or re.search(
            r"(?i)://|(?:^|\s)(?:/|~/|[a-z]:[\\/])|\b(?:ghp_|sk-)[\w-]{12,}|\x60\x60\x60", text):
        return fallback
    safe, changes = sanitize(text, privacy_key(store))
    return fallback if changes else safe[:100]


def associate_chat(store, session, turn, text, *, primary=None, agent_workspace=None):
    """Classify a user turn or an agent's short topic. Matching grants no execution rights."""
    identifier(session, "Session")
    require(isinstance(turn, str) and 0 < len(turn) <= 200, "Supply a stable turn ID")
    require(isinstance(text, str) and text.strip(), "Supply a chat topic")
    text = text.strip()
    key = digest(canonical(["chatScope", session, turn]).encode())
    previous = store.db.execute("SELECT workspace,body FROM client_receipts WHERE id=?", (key,)).fetchone()
    if previous and previous["workspace"]:
        if previous["workspace"] not in eligible_workspaces(store):
            return {"status": "NO_MATCH", "workspace": None, "basis": "none", "external": False, "model_calls": 0}
        require(agent_workspace in (None, previous["workspace"]), "This turn already has a different project")
        return dict(json.loads(previous["body"]), workspace=previous["workspace"], replay=True)
    match = match_chat(store, text)
    workspace = match["workspace"]
    basis = match["basis"]
    prior = _latest(store, session)
    if agent_workspace is not None:
        require(agent_workspace in eligible_workspaces(store), "Choose an authorized workspace")
        require(match["status"] != "AMBIGUOUS" and workspace in (None, agent_workspace),
                "Project conflicts with topic")
        if not workspace:
            workspace, basis = agent_workspace, "agent"
    elif not workspace and _FOLLOW.fullmatch(text):
        workspace = _current(prior, eligible_workspaces(store))
        if workspace:
            basis = "follow_up"
    external = bool(workspace and workspace != primary)
    body = {"status": "MATCHED" if workspace else match["status"], "basis": basis,
            "external": external, "model_calls": 0}
    if external:
        title = ("继续讨论 " + workspace.split("/")[0][:80] if basis == "follow_up"
                 else _title(store, text, workspace))
        scoped = _record(store, workspace, session, turn, title, kind="chat")
        body["task_run"] = scoped["task_run"]
    if workspace or (prior and prior["workspace"]):
        with store.transaction():
            if workspace:
                require(workspace in eligible_workspaces(store), "Workspace is no longer eligible")
            store.db.execute("INSERT INTO client_receipts VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                             "workspace=excluded.workspace,body=excluded.body WHERE client_receipts.workspace IS NULL",
                             (key, "chat", session, "chatScope", workspace, canonical(body), now()))
    return dict(body, workspace=workspace)


def chat_turn(session, payload, text):
    # A client-provided turn key also lets tool events reuse this record.
    turn = payload.get("turn_id") or payload.get("turn-id")
    if turn is not None:
        if isinstance(turn, str) and turn.strip() and len(turn) <= 200 and payload.get("turn-id", turn) == turn:
            return turn
        return None
    return "chat-" + digest(canonical([session, payload.get("timestamp"), text]).encode())[:32]
