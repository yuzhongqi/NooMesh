"""Command, host and approval boundaries for the personal learning loop."""

import os
import subprocess
import sys
import time

from . import learning_capabilities
from .core import MAX_PACKET_BYTES, RuntimeErrorBase, canonical, identifier, require
from .history import DEFAULT_LIMIT, git_history, record_task

COMMANDS = ("chat-finish", "chat-pr", "chat-catalog", "chat-activity", "chat-workspaces", "work-activity", "task-note", "git-history",
            "dream-status", "capture-hints", "episode", "dream-host", "dream-job", "study", "strategy", "learning-action", "growth-report")


def add_commands(commands):
    def command(name, actions=()):
        p = commands.add_parser(name)
        p.add_argument("--workspace", required=True)
        p.add_argument("--approve", action="store_true")
        if actions:
            p.add_argument("action", choices=actions)
        return p

    close = commands.add_parser("chat-finish", help="Stage an evidence-bound lesson for review")
    for field in ("session", "turn", "task-run"):
        close.add_argument("--" + field, required=True)
    close.add_argument("--spec", help="Optional episode summary JSON")
    pr = commands.add_parser("chat-pr", help="Link an observed PR to its registered Git origin")
    pr.add_argument("--session", required=True)
    pr.add_argument("--url", required=True)
    pr.add_argument("--path", help="Absolute path of a file changed by the PR for a scoped checkout")
    catalog = commands.add_parser("chat-catalog", help="List eligible projects and short topic labels")
    catalog.add_argument("--cursor", type=int, default=0)
    topics = commands.add_parser("chat-workspaces", help="Show this chat's active and earlier topics")
    topics.add_argument("--session", required=True)
    chat = commands.add_parser("chat-activity", help="Associate a project topic without a file path")
    for field in ("session", "turn", "title"):
        chat.add_argument("--" + field, required=True)
    chat.add_argument("--workspace")
    activity = commands.add_parser("work-activity", help="Record work in the checkout that owns the supplied path")
    for field in ("path", "session", "turn", "title"):
        activity.add_argument("--" + field, required=True)
    command("dream-status")
    note = command("task-note")
    note.add_argument("--task", required=True)
    note.add_argument("--title", required=True)
    history = command("git-history", ("preview", "import", "enable", "disable"))
    history.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    reminder = command("capture-hints", ("enable", "disable"))
    weekly = command("growth-report")
    weekly.add_argument("--days", type=int, default=7)
    episode = command("episode", ("capture", "list", "show", "patterns", "edit", "ignore", "publish"))
    episode.add_argument("--spec")
    episode.add_argument("--expected-version", type=int, default=0)
    episode.add_argument("--id")
    host = command("dream-host")
    choice = host.add_mutually_exclusive_group(required=True)
    choice.add_argument("--host", choices=("codex", "copilot"))
    choice.add_argument("--disable", action="store_true")
    host.add_argument("--model", default="auto")
    host.add_argument("--background", action="store_true")
    host.add_argument("--profile")
    job = command("dream-job", ("status", "preview", "enqueue", "claim", "submit", "run", "wake",
                                "cancel", "retry", "review", "show"))
    job.add_argument("--host", choices=("codex", "copilot"))
    job.add_argument("--job")
    job.add_argument("--lease")
    job.add_argument("--report")
    study = command("study", ("history", "detail", "ask", "record", "migrate"))
    for key in ("id", "event", "value", "request-id", "subject", "since", "until"):
        study.add_argument("--" + key)
    study.add_argument("--intent", choices=("why", "counterexample", "quiz"))
    study.add_argument("--query", default="")
    study.add_argument("--category", default="")
    for p in (study, episode):
        p.add_argument("--cursor", type=int, default=0)
        p.add_argument("--limit", type=int, default=20)
    strategy = command("strategy", ("configure", "report", "consider", "respond", "measure"))
    for name in ("memo", "mode", "task", "rule", "model", "task-type", "complexity", "suggestion", "response"):
        strategy.add_argument("--" + name)
    strategy.add_argument("--stage", choices=("plan", "edit", "review"), action="append")
    strategy.add_argument("--prompt", default="")
    strategy.add_argument("--path", action="append", default=[])
    strategy.add_argument("--version", type=int)
    strategy.add_argument("--expected-revision", type=int, default=0)
    strategy.add_argument("--restore", type=int)
    review = command("learning-action")
    review.add_argument("--kind", choices=("episode", "dream", "study"), required=True)
    review.add_argument("--id", required=True)
    review.add_argument("--version", type=int, required=True)
    review.add_argument("--action", required=True)
    review.add_argument("--value-stdin", action="store_true")


def stage(store, workspace, summary, expected=0):
    from .episodes import capture_episode
    result = capture_episode(store, workspace, summary, expected)
    if result["status"] == "CAPTURED":
        result["dream"] = queue_turn(store, workspace)
    return result


def queue_turn(store, workspace):
    from .host_dream import enqueue
    try:
        return enqueue(store, workspace)["status"]
    except (RuntimeErrorBase, OSError, ValueError, KeyError):
        # The local draft remains reviewable even when the outbound brief is rejected.
        return "HELD"


CODEX_CONTEXT_BYTES = 2000


def prompt_hints(store, workspace, client, prompt=""):
    """Return only routing and complete tool instructions, never lesson or question text."""
    hints = _dream_hints(store, workspace, client)
    host = "codex" if client in ("codex", "codex-hooks") else "copilot"
    providers = learning_capabilities.available(store, workspace)
    if not providers:
        return hints
    rows = store.db.execute(
        "SELECT m.id, json_extract(m.body,'$.questions[0].kind') AS kind FROM missions m "
        "WHERE m.workspace=? AND m.state IN ('RUNNING','WAITING_AGENT') "
        "AND json_extract(m.body,'$.questions[0].mode')='agent' "
        "AND json_extract(m.body,'$.questions[0].host')=? "
        "AND julianday(json_extract(m.body,'$.deadline'))>julianday('now') "
        "AND json_extract(m.body,'$.active_seconds')<json_extract(m.body,'$.budgets.max_seconds') "
        "AND NOT EXISTS (SELECT 1 FROM mission_items i WHERE i.mission=m.id AND i.state='WAITING_AGENT' "
        "AND json_extract(i.result,'$.expires_at')>?) ORDER BY m.updated_at, m.id",
        (workspace, host, time.time()))
    agents = {kind: p for p in providers for kind in p.QUESTIONS if kind in p.STEPS}
    row = next((r for r in rows if r["kind"] in agents), None)
    provider = agents[row["kind"]] if row else next((p for p in providers if p.matches_prompt(prompt)), None)
    if provider is None:
        return hints
    from .learning import load_policy
    try:
        load_policy(store, workspace)
    except (RuntimeErrorBase, OSError, ValueError):
        return hints
    learning = hints.setdefault("learning", {"workspace": workspace})
    learning["host"] = host
    learning[provider.NAME] = provider.agent_hint(queued=row is not None)
    if row:
        learning["mission"] = row["id"]
    if host == "codex":
        for field in ("capture", "pending", "question"):
            if codex_packet_budget(hints) >= 1000:
                break
            learning.pop(field, None)
    return hints


def _dream_hints(store, workspace, client):
    from . import host_dream
    job = host_dream.status(store, workspace)
    if job["host"] is None:
        from .readiness import local_hint_enabled
        if local_hint_enabled(store, workspace):
            return {"learning": {"workspace": workspace, "capture": (
                "Use local_episode_capture only for a concrete decision or correction. Local review only.")}}
        return {}
    host = "codex" if client in ("codex", "codex-hooks") else "copilot"
    if job["host"] != host:
        return {}
    from . import tutor
    learning = {"workspace": workspace, "host": host,
                "capture": "At completion, use local_episode_capture only for decisions, reviews, corrections "
                           "or checked changes. Keep causes tentative. Never publish."}
    if tutor.has_pending(store, workspace, host):
        learning["question"] = "Read local_study_pending and draft a reply via local_study_reply."
    if any(item["status"] == "QUEUED" for item in job["jobs"]):
        learning["pending"] = "After the task, use local_dream_claim and return a draft via local_dream_submit."
    return {"learning": learning}


def codex_packet_budget(hints):
    # Merging into a nonempty packet replaces the hint object's braces with one comma.
    reserved = len(canonical(hints).encode()) - 1 if hints else 0
    return CODEX_CONTEXT_BYTES - reserved


def turn_context(store, workspace, session, client, event, context, *, paths=(), reviewing=False, hints=None,
                 prompt=""):
    from . import strategies
    extra = {}
    if event == "userPromptSubmitted":
        extra = prompt_hints(store, workspace, client, prompt) if hints is None else dict(hints)
    budget = CODEX_CONTEXT_BYTES if client == "codex-hooks" else 6000
    if len(canonical(dict(context or {}, **extra)).encode()) > budget:
        # A fixed directive (e.g. porting) takes precedence over optional hints.
        extra.clear()
    stage = "plan" if event == "userPromptSubmitted" else "review" if reviewing else "edit"
    row = store.db.execute("SELECT id,title FROM task_runs WHERE workspace=? AND session=? AND state='in_progress' "
                           "ORDER BY rowid DESC LIMIT 1", (workspace, session)).fetchone()
    if row and (stage != "edit" or paths):
        try:
            remaining = budget - len(canonical(dict(context or {}, **extra)).encode()) - 24
            tip = strategies.consider(store, workspace, row["id"], stage, row["title"], paths, remaining)
            if tip:
                extra["strategy_tip"] = tip
        except (OSError, ValueError, RuntimeErrorBase):
            pass  # A concurrent source or policy change cancels this optional hint.
        for provider in learning_capabilities.available(store, workspace):
            try:
                key = provider.TIP_KEY
                remaining = budget - len(canonical(dict(context or {}, **extra)).encode()) - len(canonical(key).encode()) - 2
                tip = provider.tip(store, workspace, stage, row["title"], paths, remaining)
                if tip and len(canonical(tip).encode()) <= remaining:
                    extra[key] = tip
            except (OSError, ValueError, RuntimeErrorBase):
                continue
    return dict(context or {}, **extra) if extra else context


def idle_host(store, workspace):
    from . import host_dream
    from .platform_compat import detached_popen_kwargs, reap_detached_process
    job = host_dream.status(store, workspace)
    if job["status"] == "DISABLED":
        return "DISABLED"
    status = queue_turn(store, workspace)
    if not job.get("background") or (status != "QUEUED" and not any(
            j["status"] == "QUEUED" for j in job["jobs"])):
        return status
    try:
        from pathlib import Path
        # Keep the existing Host idle window independent from provider latency.
        worker = subprocess.Popen([sys.executable, "-m", "local_learning_runtime", "--home", str(store.home),
                                   "dream-job", "wake", "--workspace", workspace, "--approve"],
                                  cwd=str(Path(__file__).resolve().parents[1]), stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **detached_popen_kwargs())
        reap_detached_process(worker)
        return "SCHEDULED"
    except OSError:
        return "PENDING"


def accept_job(store, workspace, job_id, approve):
    from . import host_dream, study
    require(approve is True, "Review the original sources and explicitly approve the teaching draft")
    with store.transaction():
        draft = host_dream.reviewable(store, workspace, job_id)
        result = study.save_from_memos(store, workspace, draft["report"], draft["references"], True, origin=job_id)
        host_dream.mark_reviewed(store, workspace, job_id)
    return result


def _job(store, args, read_json):
    from . import host_dream as jobs
    ws, action = args.workspace, args.action
    if action in ("preview", "status", "enqueue"):
        return getattr(jobs, action)(store, ws)
    if action == "claim":
        require(args.host, "Specify a host")
        return jobs.claim(store, ws, args.host)
    if action in ("run", "wake"):
        require(args.approve and not os.environ.get("NOOMESH_DREAM_CHILD"), "Explicit local invocation required")
        if action == "wake":
            return wake(store, ws)
        return jobs.run_background(store, ws)
    identifier(args.job, "Job ID")
    if action == "submit":
        require(args.host and args.lease and args.report, "Supply the host, lease and reviewed output file")
        return jobs.submit(store, ws, args.host, args.job, args.lease, read_json(args.report))
    if action == "review":
        return accept_job(store, ws, args.job, args.approve)
    if action == "show":
        return jobs.reviewable(store, ws, args.job)
    return getattr(jobs, action)(store, ws, args.job, args.approve)


def wake(store, ws):
    """A single external scheduler tick. No long-lived agent or chat window required."""
    from . import host_dream as jobs
    if not jobs.status(store, ws).get("background"):
        return {"status": "DISABLED"}
    if any(store.db.execute(f"SELECT 1 FROM {table} WHERE workspace=? AND state IN ('RUNNING','WAITING_AGENT') LIMIT 1",
                            (ws,)).fetchone() for table in ("missions", "solution_runs")):
        return {"status": "BUSY"}
    queued = jobs.enqueue(store, ws)
    if any(job["status"] == "QUEUED" for job in jobs.status(store, ws)["jobs"]):
        # Scheduled output contains no source material or generated text.
        queued = jobs.run_background(store, ws)
    return {k: queued[k] for k in ("status", "job_id", "source_count") if k in queued}


def _study(store, args):
    from . import study, teaching
    ws = args.workspace
    if args.action == "migrate":
        return teaching.migrate_legacy(store, ws, args.approve)
    if args.action == "history":
        return study.history(store, ws, query=args.query, category=args.category, subject=args.subject or "",
                             since=args.since, until=args.until, cursor=args.cursor, limit=args.limit)
    identifier(args.id, "Explanation ID")
    if args.action == "detail":
        return study.detail(store, ws, args.id)
    if args.action == "ask":
        return study.follow_up(store, ws, args.id, args.intent)
    require(args.request_id and args.value and args.event, "Include event, value and request ID")
    return study.record(store, ws, args.id, args.event, args.value, args.request_id, args.approve)


def _strategy(store, args):
    from . import strategies as st
    ws = args.workspace
    if args.action == "report":
        return st.report(store, ws)
    if args.action == "respond":
        return st.respond(store, ws, args.suggestion, args.response, args.approve)
    if args.action == "consider":
        require(not args.stage or len(args.stage) == 1, "Select one stage")
        return {"suggestion": st.consider(store, ws, args.task, (args.stage or ["plan"])[0], args.prompt, args.path)}
    if args.action == "measure":
        return st.measure(store, ws, args.memo, args.version, args.task, args.rule, args.approve,
                          model=args.model, task_type=args.task_type, complexity=args.complexity)
    return st.configure(store, ws, args.memo, args.version, args.mode, args.expected_revision,
                        args.approve, args.stage or st.STAGES, args.restore)


def dispatch(store, args, read_json):
    if args.command == "chat-pr":
        from .chat_scope import link_pull_request
        return link_pull_request(store, args.session, args.url, args.path)
    if args.command == "chat-catalog":
        from .chat_catalog import chat_catalog
        return chat_catalog(store, args.cursor)
    if args.command == "chat-workspaces":
        from .chat_scope import chat_workspaces
        return chat_workspaces(store, args.session)
    if args.command == "chat-activity":
        from .chat_flow import chat_activity
        return chat_activity(store, args.session, args.turn, args.title, args.workspace)
    if args.command == "chat-finish":
        from .chat_flow import finish
        return finish(store, args.session, args.turn, args.task_run, read_json(args.spec) if args.spec else None)
    if args.command == "work-activity":
        from .activity import work_activity
        return work_activity(store, args.path, args.session, args.turn, args.title)
    ws = args.workspace
    store.workspace(ws)
    if args.command == "task-note":
        return record_task(store, ws, args.task, args.title, args.approve)
    if args.command == "git-history":
        return git_history(store, ws, args.action, args.limit, args.approve)
    if args.command == "dream-status":
        from .readiness import dream_status
        return dream_status(store, ws)
    if args.command == "capture-hints":
        from .readiness import set_local_hint
        return set_local_hint(store, ws, args.action == "enable", args.approve)
    if args.command == "growth-report":
        from .progress import growth_report
        return growth_report(store, ws, args.days)
    if args.command == "dream-host":
        from .host_dream import configure
        return configure(store, ws, args.host, args.model, args.approve,
                         background=args.background, profile=args.profile)
    if args.command == "dream-job":
        return _job(store, args, read_json)
    if args.command == "study":
        return _study(store, args)
    if args.command == "strategy":
        return _strategy(store, args)
    if args.command == "learning-action":
        from .review import review_action
        value = None
        if args.value_stdin:
            raw = sys.stdin.buffer.read(12001)
            require(len(raw) <= MAX_PACKET_BYTES, "Shorten reader input")
            value = raw.decode("utf-8-sig").strip()
        return review_action(store, ws, args.kind, args.id, args.version, args.action, value, args.approve)
    from . import episodes
    if args.action == "capture":
        require(args.spec, "Provide a private episode summary file")
        return stage(store, ws, read_json(args.spec), args.expected_version)
    if args.action == "list":
        return episodes.episode_list(store, ws, args.limit, args.cursor)
    if args.action == "patterns":
        return {"patterns": episodes.patterns(store, ws)}
    identifier(args.id, "Episode ID")
    if args.action == "show":
        return episodes.get_episode(store, ws, args.id)
    result = episodes.review_episode(store, ws, args.id, args.expected_version, args.action, args.approve,
                                     read_json(args.spec) if args.spec else None)
    if args.action == "edit":
        result["dream"] = queue_turn(store, ws)
    return result
