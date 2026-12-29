"""Route paired Feishu requests to an exact, existing NooMesh session."""

import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .core import RuntimeErrorBase, Store, now, require
from .feishu import (DIRECT, dialog_thread, feishu_binding, read_config,
                     remember_direct_thread, session_prefix)
from .feishu_projects import selected_project
from .learning import privacy_key
from .privacy import redact_text

_DIALOG = re.compile(r"[0-9a-f]{32}")
_ADAPTER = "feishu_adapter:"


def _since(seconds: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _ensure_table(store: Store) -> None:
    # Legacy Teams adapters cannot return Feishu replies. Keep the queues separate.
    store.db.execute("""CREATE TABLE IF NOT EXISTS feishu_jobs (
        message_id TEXT PRIMARY KEY, binding TEXT NOT NULL, session TEXT NOT NULL,
        client TEXT NOT NULL, cwd TEXT NOT NULL, state TEXT NOT NULL,
        text TEXT NOT NULL, updated_at TEXT NOT NULL, dialog TEXT NOT NULL DEFAULT '',
        reaction_id TEXT NOT NULL DEFAULT '', loading_message_id TEXT NOT NULL DEFAULT '',
        reply_offset INTEGER NOT NULL DEFAULT 0)""")
    # Preserve older queued and running turns across listener upgrades.
    columns = {r[1] for r in store.db.execute("PRAGMA table_info(feishu_jobs)")}
    for name in ("dialog", "reaction_id", "loading_message_id"):
        if name not in columns:
            store.db.execute(f"ALTER TABLE feishu_jobs ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
    if "reply_offset" not in columns:
        store.db.execute("ALTER TABLE feishu_jobs ADD COLUMN reply_offset INTEGER NOT NULL DEFAULT 0")


def pending_job(store: Store, binding: str, message_id: str) -> bool:
    """Only a prompt actually admitted to the queue can have a loading indicator."""
    _ensure_table(store)
    return store.db.execute(
        "SELECT 1 FROM feishu_jobs WHERE binding=? AND message_id=? AND state IN ('queued','running')",
        (binding, message_id)).fetchone() is not None


def remember_loading(store: Store, binding: str, message_id: str, *,
                     reaction_id: str = "", loading_message_id: str = "") -> None:
    # Copilot may finish during the SDK call. Keep the IDs even for a ready job
    # and leave updated_at untouched so the queue and turn deadlines stay fixed.
    with store.transaction():
        store.db.execute(
            "UPDATE feishu_jobs SET reaction_id=?,loading_message_id=? WHERE binding=? AND message_id=?",
            (reaction_id, loading_message_id, binding, message_id))


def advance_reply(store: Store, binding: str, message_id: str, offset: int) -> None:
    """A later chunk may need a retry after the first one replaced a placeholder."""
    with store.transaction():
        store.db.execute(
            "UPDATE feishu_jobs SET reply_offset=? WHERE binding=? AND message_id=? AND state='ready'",
            (offset, binding, message_id))


def list_sessions(store: Store) -> List[Dict[str, Any]]:
    """Keep Codex's native Recents order. Hooks supply liveness, never a second history."""
    from .feishu_codex import list_codex_threads

    cfg = read_config(store.home)
    threads = list_codex_threads()
    result = []
    seen = set()
    for thread in threads or ():
        sid, cwd = thread["id"], Path(thread["cwd"])
        if sid in seen:
            continue
        seen.add(sid)
        # A former pairing's private directory must not become reachable after re-pairing.
        if (store.home / "feishu-chats") in cwd.parents and _DIALOG.fullmatch(cwd.name):
            if cwd.parent != store.home / "feishu-chats" or sid != dialog_thread(store, cfg, cwd.name):
                continue
        hook = store.db.execute("SELECT client,cwd,state FROM live_sessions WHERE session=?", (sid,)).fetchone()
        available = (thread["status"]["type"] != "systemError" and cwd.is_dir() and
                     (not hook or (hook["client"] in ("codex", "codex-hooks") and hook["cwd"] == str(cwd))))
        busy = thread["status"]["type"] == "active" or (hook and hook["state"] != "idle")
        title = (thread.get("name") or "").strip() or (thread.get("preview") or "").strip()
        result.append({"session": sid, "client": "codex", "cwd": str(cwd), "title": title,
                       "state": "active" if busy else "idle", "available": available})
    cutoff = _since(45)
    rows = store.db.execute(
        "SELECT l.* FROM live_sessions l JOIN state s ON s.key=? || l.session "
        "WHERE l.client='copilot' AND l.heartbeat_at>=? AND s.value>=? "
        "ORDER BY l.updated_at DESC,l.session LIMIT 32", (_ADAPTER, cutoff, cutoff))
    for row in rows:
        if row["session"] != DIRECT and row["session"] not in seen:
            result.append(dict(row, available=True))
    return result


def dispatch(store: Store, session_id: str, message_id: str, prompt: str,
             sessions: Optional[List[dict]] = None) -> str:
    require(message_id.startswith("feishu:") and 7 < len(message_id) <= 256, "无效的飞书消息 ID。")
    require(0 < len(prompt.strip()) <= 4000, "请发送 1 到 4000 个字符。")
    cfg = read_config(store.home)
    if session_id == cfg.get("direct_thread"):
        session_id = DIRECT
    if session_id != DIRECT and sessions is None:
        sessions = list_sessions(store)  # Never wait on a subprocess in a write transaction.
    with store.transaction():
        binding = feishu_binding(store)
        require(bool(binding), "飞书未配对或已停用。")
        _ensure_table(store)
        dialog = ""
        if session_id == DIRECT:
            cfg = read_config(store.home)
            require(cfg.get("binding") == binding and bool(cfg.get("dialog")), "飞书配对已变更。")
            dialog = cfg["dialog"]
            project = selected_project(store, dialog, cfg.get("project"))
            cwd = project["root"] if project else str(store.home / "feishu-chats" / dialog)
            item = {"client": "codex", "state": "idle"}
        else:
            item = next((s for s in sessions if s["session"] == session_id), None)
            require(item is not None, "会话已下线，请用 /sessions 重新选择。")
            require(item["available"], "会话目录不可用，请在 Mac 上检查。")
            cwd = item["cwd"]
        count = store.db.execute(
            "SELECT count(*) FROM feishu_jobs WHERE session=? AND cwd=? AND state!='ready'",
            (session_id, cwd)).fetchone()[0]
        require(count < 8, "该会话已有 8 条消息待处理，请稍后再试。")
        inserted = store.db.execute(
            "INSERT OR IGNORE INTO feishu_jobs "
            "(message_id,binding,session,client,cwd,state,text,updated_at,dialog) VALUES (?,?,?,?,?,'queued',?,?,?)",
            (message_id, binding, session_id, item["client"], cwd, prompt, now(), dialog)).rowcount
    if not inserted:
        return "这条消息已收到，无需重复发送。"
    if session_id == DIRECT:
        if count:
            return "Mac 上的 Codex 正在处理上一条消息，随后会继续回复。"
        return "已发往 Mac 上的 Codex。" if not cfg.get("direct_thread") else ""
    client = "VS Code Copilot" if item["client"] == "copilot" else "Codex"
    when = "，等当前任务结束后处理" if count or item["state"] != "idle" else ""
    return f"已排队 → {client} #{session_prefix(store, session_id)}{when}。"


def _claim(store: Store, binding: str, client: str, session: Optional[str] = None) -> Optional[dict]:
    # Called inside BEGIN IMMEDIATE. A restarted worker must never replay a running turn.
    job = store.db.execute(
        "SELECT j.* FROM feishu_jobs j LEFT JOIN live_sessions l ON l.session=j.session "
        "WHERE j.binding=? AND j.state='queued' AND j.client=? AND j.updated_at>=? "
        "AND (? IS NULL OR j.session=?) AND (j.session=? OR (j.client='codex' AND l.session IS NULL) "
        "OR (l.state='idle' AND j.cwd=l.cwd "
        "AND (j.client=l.client OR (j.client='codex' AND l.client='codex-hooks')))) "
        # New and previous dedicated chats may both have @codex jobs. Serialize by
        # their original directory even after an older chat is selected by real ID.
        "AND NOT EXISTS (SELECT 1 FROM feishu_jobs r WHERE r.state='running' AND "
        "((r.session=j.session AND j.session!=?) OR (r.cwd=j.cwd AND ? IN (j.session,r.session)))) "
        "ORDER BY j.rowid LIMIT 1", (binding, client, _since(600), session, session, DIRECT,
                                    DIRECT, DIRECT)).fetchone()
    if job is None:
        return None
    store.db.execute("UPDATE feishu_jobs SET state='running',text='',updated_at=? WHERE message_id=?",
                     (now(), job["message_id"]))
    # The IDE's Stop hook may run before or just after the adapter reports its answer.
    expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    store.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)",
                     ("feishu_turn:" + job["session"], expires))
    return dict(job)


def owns_turn(store: Store, session: str, cwd: Optional[str] = None) -> bool:
    """Do not mirror a Feishu turn to Teams via independent notification hooks."""
    if isinstance(cwd, str) and (store.home / "feishu-chats") in Path(cwd).parents:
        return True
    if cwd and (store.home / "feishu.json").is_file() and store.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='feishu_jobs'").fetchone():
        # A new project chat can fire a Stop hook before Codex reports the thread ID.
        if store.db.execute("SELECT 1 FROM feishu_jobs WHERE session=? AND state='running' AND cwd=?",
                            (DIRECT, cwd)).fetchone():
            return True
    row = store.db.execute("SELECT value FROM state WHERE key=?", ("feishu_turn:" + session,)).fetchone()
    return bool(row and row[0] >= now())


def heartbeat(store: Store, session: str, claim: bool) -> Optional[dict]:
    """Only an adapter explicitly advertising support can claim these turns."""
    if not feishu_binding(store):
        return None
    with store.transaction():
        binding = feishu_binding(store)
        if not binding:
            return None
        store.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (_ADAPTER + session, now()))
        if claim:
            _ensure_table(store)
            job = _claim(store, binding, "copilot", session)
            if job:
                return {"status": "CLAIMED", "source": "feishu", "message_id": job["message_id"],
                        "prompt": job["text"]}
    return None


def reply(store: Store, session: str, message_id: str, text: str, *, thread_id: Optional[str] = None) -> dict:
    """Only accept a completion for the exact turn that was claimed."""
    safe = redact_text(text.strip()[:12000], privacy_key(store)) or "本轮已结束，没有文本回复。"
    with store.transaction():
        _ensure_table(store)
        changed = store.db.execute(
            "UPDATE feishu_jobs SET state='ready',text=?,updated_at=? WHERE session=? "
            "AND message_id=? AND state='running' AND binding=?",
            (safe, now(), session, message_id, feishu_binding(store))).rowcount
        if changed:
            expires = (datetime.now(timezone.utc) + timedelta(seconds=10)).isoformat()
            store.db.execute("UPDATE state SET value=? WHERE key=?", (expires, "feishu_turn:" + session))
            if session == DIRECT and thread_id:
                # Project Stop/notify hooks can arrive after the @codex job leaves running.
                store.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", ("feishu_turn:" + thread_id, expires))
    return {"status": "READY" if changed else "IGNORED"}


def _codex_turn(home: Path, job: dict) -> None:
    from . import feishu_approval
    from .feishu_codex import run_codex
    store = Store(home)
    try:
        cfg = read_config(home)
        if not cfg.get("enabled") or not cfg.get("user") or cfg.get("binding") != job["binding"]:
            return
        cwd = Path(job["cwd"])
        dialog = job.get("dialog") or cwd.name  # Legacy private jobs predate the dialog column.
        is_direct = job["session"] == DIRECT

        project = None
        thread = None

        def approve(request: dict) -> bool:
            if not feishu_approval.ask(store, job, request):
                return False
            # A workspace can be removed or replaced while a phone card is open.
            if project and selected_project(store, dialog, project["id"]) != project:
                return False
            return feishu_binding(store) == job["binding"]

        def started(sid: str) -> None:
            nonlocal thread
            thread = sid
            remember_direct_thread(store, job["binding"], sid, dialog)

        # Only the Mac setting for this pairing selects the reviewer. The DM
        # cannot change it, and one job never switches reviewers mid-turn.
        review = {"auto_review": True} if cfg.get("approval_mode") == "auto_review" else {"on_approval": approve}
        try:
            if is_direct:
                if not _DIALOG.fullmatch(dialog) or cwd.resolve() != cwd:
                    raise ValueError("Unexpected Feishu workspace")
                thread = dialog_thread(store, cfg, dialog)
                if thread is None:
                    raise ValueError("Unknown Feishu dialogue")
                expected = cfg.get("project") if cfg.get("dialog") == dialog else None
                project = selected_project(store, dialog, expected)
                if project:
                    require(str(cwd) == project["root"], "项目目录已变更，请发 /projects 重新选择。")
                else:
                    require(cwd == home / "feishu-chats" / dialog, "无法确认本次会话的工作区。")
                    if not thread:
                        cwd.mkdir(mode=0o700, parents=True, exist_ok=True)
                        require(not any(cwd.iterdir()), "独立工作区非空，请用 /new 另建会话。")
                # Legacy scratch threads may have been created read-only. On resume
                # inherit that limit unless the user chose a writable project.
                text = run_codex(thread or None, str(cwd), job["text"], on_started=started,
                                 workspace_write=not thread or project is not None, **review)
            else:
                text = run_codex(job["session"], str(cwd), job["text"], **review)
        except RuntimeErrorBase as exc:
            text = str(exc)
        except Exception:
            # Never forward a traceback, CLI diagnostics or paths to a chat.
            text = "Codex 无法完成这条消息，请在 Mac 上检查会话。"
        reply(store, job["session"], job["message_id"], text, thread_id=thread)
    finally:
        feishu_approval.cancel_job(store, job["message_id"])
        store.close()


def collect_replies(store: Store) -> List[dict]:
    """Pump Codex turns from the Feishu worker without blocking the SDK event loop."""
    binding = feishu_binding(store)
    if not binding:
        return []
    _ensure_table(store)
    if not store.db.execute("SELECT 1 FROM feishu_jobs LIMIT 1").fetchone():
        return []
    with store.transaction():
        if feishu_binding(store) != binding:
            return []
        store.db.execute("DELETE FROM feishu_jobs WHERE binding!=? OR (state='ready' AND updated_at<?)",
                         (binding, _since(86400)))
        store.db.execute("UPDATE feishu_jobs SET state='ready',text=?,updated_at=? "
                         "WHERE state='queued' AND updated_at<?",
                         ("排队已超时，消息未执行。请检查会话并重新发送。", now(), _since(600)))
        store.db.execute("UPDATE feishu_jobs SET state='ready',text=?,updated_at=? "
                         "WHERE state='running' AND updated_at<?",
                         ("未收到本轮结果，请在 Mac 上检查后再决定是否重发。", now(), _since(3600)))
        running = store.db.execute(
            "SELECT count(*) FROM feishu_jobs WHERE client='codex' AND state='running'").fetchone()[0]
        job = _claim(store, binding, "codex") if running < 3 else None
        replies = [dict(row) for row in store.db.execute(
            "SELECT binding,message_id,session,text,cwd,dialog,reaction_id,loading_message_id,reply_offset "
            "FROM feishu_jobs WHERE state='ready' "
            "AND binding=? ORDER BY updated_at LIMIT 10", (binding,))]
        cfg = read_config(store.home)
        for result in replies:
            cwd = result.pop("cwd")
            folder = result.pop("dialog") or Path(cwd).name
            if result["session"] == DIRECT and folder != cfg.get("dialog"):
                # Label a previous chat's answer if the user started another while it ran.
                result["session"] = dialog_thread(store, cfg, folder) or "上一会话"
    if job:
        threading.Thread(target=_codex_turn, args=(store.home, job), daemon=True).start()
    return replies


def mark_sent(store: Store, message_id: str) -> None:
    with store.transaction():
        store.db.execute("DELETE FROM feishu_jobs WHERE message_id=? AND state='ready'", (message_id,))


def revoke(store: Store) -> None:
    with store.transaction():
        _ensure_table(store)
        store.db.execute("DELETE FROM feishu_jobs")
        store.db.execute("DELETE FROM state WHERE key GLOB 'feishu_adapter:*'")
        if not read_config(store.home).get("user"):
            store.db.execute("DELETE FROM state WHERE key GLOB 'feishu:dialog:*' OR key GLOB 'feishu:project:*'")
