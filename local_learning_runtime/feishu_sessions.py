"""Route paired Feishu requests to an exact, existing NooMesh session."""

import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .core import Store, now, require
from .feishu import DIRECT, feishu_binding, read_config, remember_direct_thread, session_prefix
from .learning import privacy_key
from .privacy import redact_text

_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_ADAPTER = "feishu_adapter:"


def _since(seconds: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _ensure_table(store: Store) -> None:
    # Legacy Teams adapters cannot return Feishu replies. Keep the queues separate.
    store.db.execute("""CREATE TABLE IF NOT EXISTS feishu_jobs (
        message_id TEXT PRIMARY KEY, binding TEXT NOT NULL, session TEXT NOT NULL,
        client TEXT NOT NULL, cwd TEXT NOT NULL, state TEXT NOT NULL,
        text TEXT NOT NULL, updated_at TEXT NOT NULL,
        reaction_id TEXT NOT NULL DEFAULT '', loading_message_id TEXT NOT NULL DEFAULT '',
        reply_offset INTEGER NOT NULL DEFAULT 0)""")
    # Preserve older queued and running turns across listener upgrades.
    columns = {r[1] for r in store.db.execute("PRAGMA table_info(feishu_jobs)")}
    for name in ("reaction_id", "loading_message_id"):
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
    # Codex emits turn events, not periodic heartbeats. Include recent resumable threads
    # after the user has left their desk. Copilot needs a running, capable adapter.
    rows = store.db.execute(
        "SELECT l.* FROM live_sessions l LEFT JOIN state s ON s.key=? || l.session "
        "WHERE (l.client IN ('codex','codex-hooks') AND l.heartbeat_at>=?) "
        "OR (l.client='copilot' AND l.heartbeat_at>=? AND s.value>=?) "
        # A live VS Code session can have an older title than dozens of saved Codex threads.
        "ORDER BY (l.client='copilot') DESC, l.updated_at DESC, l.session LIMIT 64",
        (_ADAPTER, _since(7 * 86400), _since(45), _since(45)))
    result = []
    for row in rows:
        item = dict(row)
        cwd = item.pop("cwd")
        if (store.home / "feishu-chats") in Path(cwd).parents or item["session"] == DIRECT:
            continue  # Dedicated chats are private to their pairing, including after re-pairing.
        if item["client"] != "copilot":
            if not _UUID.fullmatch(item["session"]) or not Path(cwd).is_absolute():
                continue
            item["client"] = "codex"
        result.append(item)
        if len(result) == 32:
            break
    return result


def dispatch(store: Store, session_id: str, message_id: str, prompt: str) -> str:
    require(message_id.startswith("feishu:") and 7 < len(message_id) <= 256, "无效的飞书消息 ID。")
    require(0 < len(prompt.strip()) <= 4000, "请发送 1 到 4000 个字符。")
    with store.transaction():
        binding = feishu_binding(store)
        require(bool(binding), "飞书未配对或已停用。")
        _ensure_table(store)
        if session_id == DIRECT:
            cfg = read_config(store.home)
            require(cfg.get("binding") == binding and bool(cfg.get("dialog")), "飞书配对已变更。")
            cwd = str(store.home / "feishu-chats" / cfg["dialog"])
            item = {"client": "codex", "state": "idle"}
        else:
            item = next((s for s in list_sessions(store) if s["session"] == session_id), None)
            require(item is not None, "会话已下线，请用 /sessions 重新选择。")
            cwd = store.db.execute("SELECT cwd FROM live_sessions WHERE session=?", (session_id,)).fetchone()[0]
        count = store.db.execute("SELECT count(*) FROM feishu_jobs WHERE session=? AND state!='ready'",
                                 (session_id,)).fetchone()[0]
        require(count < 8, "该会话已有 8 条消息待处理，请稍后再试。")
        inserted = store.db.execute(
            "INSERT OR IGNORE INTO feishu_jobs "
            "(message_id,binding,session,client,cwd,state,text,updated_at) VALUES (?,?,?,?,?,'queued',?,?)",
            (message_id, binding, session_id, item["client"], cwd, prompt, now())).rowcount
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
        "AND (? IS NULL OR j.session=?) AND (j.session=? OR (l.state='idle' AND j.cwd=l.cwd "
        "AND (j.client=l.client OR (j.client='codex' AND l.client='codex-hooks')))) "
        "AND NOT EXISTS (SELECT 1 FROM feishu_jobs r WHERE r.session=j.session AND r.state='running') "
        "ORDER BY j.rowid LIMIT 1", (binding, client, _since(600), session, session, DIRECT)).fetchone()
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


def reply(store: Store, session: str, message_id: str, text: str) -> dict:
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
    return {"status": "READY" if changed else "IGNORED"}


def _codex_turn(home: Path, job: dict) -> None:
    from .feishu_codex import run_codex
    store = Store(home)
    try:
        if feishu_binding(store) != job["binding"]:
            return
        try:
            if job["session"] == DIRECT:
                cfg = read_config(home)
                cwd = Path(job["cwd"])
                if (cfg.get("binding") != job["binding"] or not cfg.get("enabled") or
                        cwd != home / "feishu-chats" / cfg["dialog"] or cwd.resolve() != cwd):
                    raise ValueError("Unexpected Feishu workspace")
                if not cfg.get("direct_thread"):
                    cwd.mkdir(mode=0o700, parents=True, exist_ok=True)
                text = run_codex(cfg.get("direct_thread"), str(cwd), job["text"],
                                 on_started=lambda sid: remember_direct_thread(store, job["binding"], sid))
            else:
                text = run_codex(job["session"], job["cwd"], job["text"])
        except Exception:
            # Never forward a traceback, CLI diagnostics or paths to a chat.
            text = "Codex 无法完成这条消息，请在 Mac 上检查会话。"
        reply(store, job["session"], job["message_id"], text)
    finally:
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
            "SELECT binding,message_id,session,text,reaction_id,loading_message_id,reply_offset "
            "FROM feishu_jobs WHERE state='ready' "
            "AND binding=? ORDER BY updated_at LIMIT 10", (binding,))]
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
