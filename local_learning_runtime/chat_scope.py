"""A conversation may cover several projects without changing its checkout."""

import json
import re
from datetime import timedelta

from .activity import _record, _task
from .chat_match import eligible_workspaces, match_chat
from .core import canonical, digest, identifier, now, require
from .learning import privacy_key, task_key
from .lifecycle import parsed
from .privacy import sanitize
from .pr_scope import resolve_pull_request


_CONFIRMED = {"workspace_id", "work_target", "pull_request"}
_FOLLOW = re.compile(r"(?:继续(?:吧|做|实现|完善|刚才的工作)?|接着做|下一步|展开讲讲|再试一次|"
                     r"keep going|continue|go on|try again|what next)[?.!？。！\s]*", re.I)


def link_pull_request(store, session, url, path=None):
    """Link an observed PR to an existing workspace. Never create a task or configure a checkout."""
    identifier(session, "Session")
    match = resolve_pull_request(store, url, path)
    if match["status"] != "MATCHED":
        return {"status": match["status"], "workspace": None, "added": 0, "model_calls": 0}
    workspace = match["workspace"]
    key = digest(canonical(["chatPullRequest", session, match["repository"], match["number"]]).encode())
    body = canonical({k: match[k] for k in ("repository", "number", "basis")})
    with store.transaction():
        require(workspace in eligible_workspaces(store), "Project unavailable")
        prior = store.db.execute("SELECT workspace FROM client_receipts WHERE id=?", (key,)).fetchone()
        if prior and prior[0] is not None and prior[0] != workspace:
            return {"status": "AMBIGUOUS", "workspace": None, "added": 0, "model_calls": 0}
        if prior and prior[0] is None:
            # A deletion boundary is not a live link. Preserve it under a fresh non-project key.
            store.db.execute("UPDATE client_receipts SET id=? WHERE id=? AND workspace IS NULL",
                             (digest(canonical([key, now()]).encode()), key))
        added = store.db.execute("INSERT OR IGNORE INTO client_receipts VALUES (?,?,?,?,?,?,?)",
                                 (key, "chat", session, "chatPullRequest", workspace, body, now())).rowcount
    return dict(match, added=added, model_calls=0)


def _pull_requests(store, session, eligible):
    rows = store.db.execute("SELECT workspace,body FROM client_receipts WHERE session=? "
                            "AND event='chatPullRequest' ORDER BY rowid DESC", (session,))
    links = []
    for row in rows:
        if row["workspace"] in eligible:
            entry = json.loads(row["body"])
            links.append({"workspace": row["workspace"], "repository": entry["repository"], "number": entry["number"]})
    return links


def _latest(store, session):
    return store.db.execute("SELECT workspace,created_at,body,event FROM client_receipts "
                            "WHERE session=? AND event IN ('chatScope','chatPullRequest') ORDER BY rowid DESC LIMIT 1", (session,)).fetchone()


def _current(row, eligible):
    if row and row["workspace"] in eligible:
        if row["event"] == "chatPullRequest":
            return row["workspace"]
        if json.loads(row["body"]).get("basis") not in _CONFIRMED:
            return None
        stamp = parsed(row["created_at"])
        if stamp and timedelta(0) <= parsed(now()) - stamp < timedelta(minutes=30):
            return row["workspace"]
    return None


def active_topics(store, sessions):
    if not sessions:
        return {}
    eligible = eligible_workspaces(store)
    marks = ",".join("?" for _ in sessions)
    rows = store.db.execute("SELECT session,workspace,created_at,body,event FROM client_receipts WHERE rowid IN "
                            "(SELECT max(rowid) FROM client_receipts WHERE event IN ('chatScope','chatPullRequest') AND session IN ("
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
    rows = store.db.execute("SELECT workspace,body FROM client_receipts WHERE session=? AND "
                            "event='chatScope' AND workspace IS NOT NULL ORDER BY rowid DESC", (session,))
    links = _pull_requests(store, session, eligible)
    projects = {}
    for row in rows:
        ws = row["workspace"]
        if ws in eligible and json.loads(row["body"]).get("basis") in _CONFIRMED:
            projects.setdefault(ws, {"workspace": ws, "turns": 0})["turns"] += 1
    for link in links:
        projects.setdefault(link["workspace"], {"workspace": link["workspace"], "turns": 0})
    return {"current": _current(_latest(store, session), eligible), "pull_requests": links,
            "projects": list(projects.values()), "model_calls": 0}


def _title(store, text, workspace):
    # Retain a short single-line topic only. Drop pasted code, links, paths and sensitive messages.
    fallback = "讨论 " + workspace.split("/")[0][:80] + " 项目"
    if len(text) > 200 or not text.isprintable() or re.search(
            r"(?i)://|(?:^|\s)(?:/|~/|[a-z]:[\\/])|\b(?:ghp_|sk-)[\w-]{12,}|\x60\x60\x60", text):
        return fallback
    safe, changes = sanitize(text, privacy_key(store))
    return fallback if changes else safe[:100]


def _work_target(store, session, turn, workspace):
    scope = "activity-" + digest(canonical([workspace, session]).encode())[:32]
    run = task_key(workspace, scope, _task(session, turn))
    return store.db.execute("SELECT 1 FROM task_runs WHERE id=? AND workspace=?", (run, workspace)).fetchone()


def associate_chat(store, session, turn, text, *, primary=None, agent_workspace=None, user_event=False):
    """Classify a user turn or an agent's short topic. Matching grants no execution rights."""
    identifier(session, "Session")
    require(isinstance(turn, str) and 0 < len(turn) <= 200, "Supply a stable turn ID")
    require(isinstance(text, str) and text.strip(), "Supply a chat topic")
    text = text.strip()
    key = digest(canonical(["chatScope", session, turn]).encode())
    previous = store.db.execute("SELECT workspace,body FROM client_receipts WHERE id=?", (key,)).fetchone()
    if previous and previous["workspace"]:
        if (previous["workspace"] not in eligible_workspaces(store)
                or json.loads(previous["body"]).get("basis") not in _CONFIRMED):
            return {"status": "NO_MATCH", "workspace": None, "basis": "none", "external": False, "model_calls": 0}
        require(agent_workspace in (None, previous["workspace"]), "This turn already has a different project")
        return dict(json.loads(previous["body"]), workspace=previous["workspace"], replay=True)
    # Never interpret a URL copied into discussion as a creation event. A host-supplied
    # title, a similar topic, or a guessed workspace is insufficient to create an association.
    match = match_chat(store, re.sub(r"https?://\S+", " ", text, flags=re.I))
    prior = _latest(store, session)
    workspace = None
    basis = match["basis"]
    if agent_workspace is not None:
        require(agent_workspace in eligible_workspaces(store), "Choose an authorized workspace")
        require(match["status"] != "AMBIGUOUS" and match["workspace"] in (None, agent_workspace),
                "Project conflicts with topic")
        if _work_target(store, session, turn, agent_workspace):
            workspace, basis = agent_workspace, "work_target"
    elif user_event and basis == "workspace_id":
        workspace = match["workspace"]
    if not workspace and prior and _FOLLOW.fullmatch(text):
        # Retain the last confirmed association without inventing a task for 'continue'.
        current = _current(prior, eligible_workspaces(store))
        if current and agent_workspace in (None, current):
            return {"status": "MATCHED", "workspace": current, "basis": "follow_up",
                    "external": current != primary, "model_calls": 0}
    if not workspace and agent_workspace is not None:
        return {"status": "UNCONFIRMED", "workspace": None, "basis": "none", "external": False,
                "model_calls": 0}
    if not workspace and match["status"] == "MATCHED":
        match = dict(match, status="SUGGESTED")
    external = bool(workspace and workspace != primary)
    body = {"status": "MATCHED" if workspace else match["status"], "basis": basis,
            "external": external, "model_calls": 0}
    if external:
        title = _title(store, text, workspace)
        scoped = _record(store, workspace, session, turn, title, kind="chat")
        body["task_run"] = scoped["task_run"]
    if workspace or (prior and prior["workspace"] and prior["event"] == "chatScope"):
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
