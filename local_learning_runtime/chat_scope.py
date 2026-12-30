"""A conversation may cover several projects without changing its checkout."""

import json
import re
from datetime import timedelta

from .activity import _record, activity_run, scope_session
from .chat_match import eligible_workspaces, match_chat
from .core import canonical, digest, identifier, now, require
from .learning import privacy_key
from .lifecycle import parsed
from .privacy import sanitize
from .pr_scope import origin_matches, parse_pull_request, resolve_pull_request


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
    # Idempotently enroll (or reactivate) in self_pr_watchlist even if receipt already existed.
    from .self_pr_retrospect import watch_self_pull_request
    try:
        watch_self_pull_request(store, workspace, match["repository"], int(match["number"]), session=session)
    except Exception:
        pass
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


def _pr_reference(store, session, text):
    """A bare number is useful only when a PR is already linked in this conversation."""
    urls = re.findall(r"https?://[^\s)\]>]+", text, re.I)
    numbers = re.findall(r"(?i)(?:(?<![a-z0-9_])(?:PR|pull request)\s*#?\s*|(?<![a-z0-9_/])#)([1-9][0-9]{0,17})(?![a-z0-9_])", text)
    if not urls and not numbers:
        return None
    refs = [parse_pull_request(url) for url in urls] + [(None, int(n)) for n in numbers]
    if len(refs) > 8 or any(number is None for _, number in refs):
        return None
    available = eligible_workspaces(store)
    links = _pull_requests(store, session, available)
    owners = set()
    for repository, number in refs:
        choices = [entry for entry in links if entry["number"] == number
                   and (repository is None or repository == entry["repository"])]
        if len(choices) != 1:
            return None
        choice = choices[0]
        ws = choice["workspace"]
        if not origin_matches(available[ws]["root"], choice["repository"]):
            return None
        owners.add((ws, choice["repository"]))
    return owners.pop() if len(owners) == 1 else None


def _corroborated(store, prior, workspace):
    """A topic cue can resume known work, never introduce a new project."""
    available = eligible_workspaces(store)
    if not workspace or _current(prior, available) != workspace:
        return None
    body = json.loads(prior["body"])
    if body.get("basis") == "pull_request":
        repo = body.get("repository")
        if repo and origin_matches(available[workspace]["root"], repo):
            return "pull_request"
    if body.get("basis") == "work_target" and body.get("task_run"):
        run = store.db.execute("SELECT task FROM task_runs WHERE id=? AND workspace=?",
                               (body["task_run"], workspace)).fetchone()
        if run and store.db.execute("SELECT count(DISTINCT workspace) FROM task_runs WHERE task=?",
                                    (run[0],)).fetchone()[0] == 1:
            return "work_target"
    return None


def _recent(store, sessions):
    # A work receipt uses an opaque parent key so its project never receives a chat ID.
    keys = {key: sid for sid in sessions for key in (sid, scope_session(sid))}
    marks = ",".join("?" for _ in keys)
    rows = store.db.execute("SELECT session,workspace,created_at,body,event FROM client_receipts WHERE rowid IN "
                            "(SELECT max(rowid) FROM client_receipts WHERE event IN "
                            "('chatScope','chatPullRequest','chatWork') AND session IN (" + marks + ") "
                            "GROUP BY session) ORDER BY rowid", tuple(keys))
    return {keys[r["session"]]: r for r in rows}


def _latest(store, session):
    return _recent(store, [session]).get(session)


def _current(row, eligible):
    if row and row["workspace"] in eligible:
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
    topics = {}
    for sid, row in _recent(store, sessions).items():
        workspace = _current(row, eligible)
        if workspace:
            run = json.loads(row["body"]).get("task_run")
            title = store.db.execute("SELECT title FROM task_runs WHERE id=? AND workspace=?",
                                     (run, workspace)).fetchone() if run else None
            topics[sid] = (workspace, title[0] if title else None)
    return topics


def session_links(store, sessions):
    """Read durable session evidence for display only. A neutral turn still stops automatic recall."""
    if not sessions:
        return {}
    eligible = eligible_workspaces(store)
    keys = {key: sid for sid in sessions for key in (sid, scope_session(sid))}
    marks = ",".join("?" for _ in keys)
    rows = store.db.execute("SELECT session,workspace,event,body FROM client_receipts "
                            "WHERE session IN (" + marks + ") AND workspace IS NOT NULL "
                            "AND event IN ('chatPullRequest','chatWork','chatScope') ORDER BY rowid DESC", tuple(keys))
    links, task_ids = {}, {}
    for row in rows:
        ws = row["workspace"]
        if ws not in eligible:
            continue
        sid = keys[row["session"]]
        info = json.loads(row["body"])
        if info.get("basis") not in _CONFIRMED:
            continue
        if info.get("task_run"):
            task_ids.setdefault((sid, ws), info["task_run"])
        # A past topic, a conversation title or a search query alone is not a durable link.
        if row["event"] == "chatScope":
            continue
        entry = links.setdefault(sid, {}).setdefault(ws, {"prs": [], "title": None})
        if row["event"] == "chatPullRequest":
            entry["prs"].append(info["number"])
    for sid, projects in links.items():
        if len(projects) == 1:
            ws = next(iter(projects))
            run = task_ids.get((sid, ws))
            if run:
                row = store.db.execute("SELECT title FROM task_runs WHERE id=? AND workspace=?", (run, ws)).fetchone()
                if row:
                    projects[ws]["title"] = row[0]
    return links


def chat_workspaces(store, session):
    identifier(session, "Session")
    eligible = eligible_workspaces(store)
    rows = store.db.execute("SELECT id,workspace,body FROM client_receipts WHERE workspace IS NOT NULL "
                            "AND ((session=? AND event='chatScope') OR (session=? AND event='chatWork')) "
                            "ORDER BY rowid DESC", (session, scope_session(session)))
    links = _pull_requests(store, session, eligible)
    projects, seen = {}, set()
    for row in rows:
        ws = row["workspace"]
        body = json.loads(row["body"])
        identity = (ws, body.get("task_run") or row["id"])
        if ws in eligible and body.get("basis") in _CONFIRMED and identity not in seen:
            projects.setdefault(ws, {"workspace": ws, "turns": 0})["turns"] += 1
            seen.add(identity)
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
    run = activity_run(workspace, session, turn)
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
        old = json.loads(previous["body"])
        if old.get("basis") == "pull_request" and not origin_matches(
                store.workspace(previous["workspace"])["root"], old.get("repository")):
            return {"status": "NO_MATCH", "workspace": None, "basis": "none", "external": False, "model_calls": 0}
        require(agent_workspace in (None, previous["workspace"]), "This turn already has a different project")
        return dict(json.loads(previous["body"]), workspace=previous["workspace"], replay=True)
    # Never interpret a URL copied into discussion as a creation event. A host-supplied
    # title, a similar topic, or a guessed workspace is insufficient to create an association.
    reference = _pr_reference(store, session, text)
    linked, repository = reference or (None, None)
    # A verified PR outranks shared vocabulary. Explicitly conflicting project names still block.
    match = match_chat(store, re.sub(r"https?://\S+", " ", text, flags=re.I), names_only=bool(linked))
    prior = _latest(store, session)
    workspace = None
    basis = match["basis"]
    if linked and (match["status"] == "AMBIGUOUS" or match["workspace"] not in (None, linked)):
        return {"status": "AMBIGUOUS", "workspace": None, "basis": "ambiguous", "external": False, "model_calls": 0}
    if linked:
        require(agent_workspace in (None, linked), "Linked pull request belongs to another project")
        workspace, basis = linked, "pull_request"
    elif agent_workspace is not None:
        require(agent_workspace in eligible_workspaces(store), "Choose an authorized workspace")
        require(match["status"] != "AMBIGUOUS" and match["workspace"] in (None, agent_workspace),
                "Project conflicts with topic")
        if _work_target(store, session, turn, agent_workspace):
            workspace, basis = agent_workspace, "work_target"
    elif user_event and basis == "workspace_id":
        workspace = match["workspace"]
    if (not workspace and match["workspace"] and agent_workspace in (None, match["workspace"])
            and match["basis"] in ("theme", "symbol", "topic") and not re.search(r"https?://|#\d|PR\s*\d", text, re.I)):
        evidence = _corroborated(store, prior, match["workspace"])
        if evidence:
            workspace, basis = match["workspace"], evidence
    if not workspace and prior and _FOLLOW.fullmatch(text):
        # Retain the last confirmed association without inventing a task for 'continue'.
        current = _current(prior, eligible_workspaces(store))
        previous_body = json.loads(prior["body"])
        if current and previous_body.get("basis") == "pull_request" and not origin_matches(
                store.workspace(current)["root"], previous_body.get("repository")):
            current = None
        if current and prior["event"] == "chatWork":
            task = previous_body["task"]
            if store.db.execute("SELECT count(DISTINCT workspace) FROM task_runs WHERE task=?", (task,)).fetchone()[0] != 1:
                current = None
        if current and agent_workspace in (None, current):
            return {"status": "MATCHED", "workspace": current, "basis": "follow_up",
                    "previous_run": previous_body.get("task_run"),
                    "external": current != primary, "model_calls": 0}
    if not workspace and agent_workspace is not None:
        return {"status": "UNCONFIRMED", "workspace": None, "basis": "none", "external": False,
                "model_calls": 0}
    if not workspace and match["status"] == "MATCHED":
        match = dict(match, status="SUGGESTED")
    external = bool(workspace and workspace != primary)
    body = {"status": "MATCHED" if workspace else match["status"], "basis": basis,
            "external": external, "model_calls": 0}
    if workspace and basis == "pull_request":
        body["repository"] = repository or json.loads(prior["body"])["repository"]
    if external:
        title = _title(store, text, workspace)
        scoped = _record(store, workspace, session, turn, title, kind="chat")
        body["task_run"] = scoped["task_run"]
    if workspace or (prior and prior["workspace"] and user_event and not _work_target(
            store, session, turn, prior["workspace"])):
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
