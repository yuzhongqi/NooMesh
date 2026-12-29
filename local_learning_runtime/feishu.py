"""Local authorization and routing for the opt-in Feishu private-chat bridge."""

import hmac
import json
import os
import re
import secrets
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

from .core import RuntimeErrorBase, Store, canonical, digest, require
from .feishu_sdk import sdk_available
from .learning import privacy_key
from .platform_compat import lock_file_exclusive, unlock_file
from .privacy import redact_text


APP_ID = re.compile(r"cli_[A-Za-z0-9_-]{1,120}")
APP_SECRET = re.compile(r"[!-~]{1,512}")
PAIR_SECONDS = 600
DIRECT = "@codex"
HELP = ("直接发文字继续当前对话。发 /new 开启新会话，也可用 /new 加上第一条消息。\n"
        "发送 /projects 选择项目新建读写会话，或发 /sessions 点编号切换已有会话。\n"
        "发 /status 可查看当前会话和 Codex 审核模式。\n"
        "发 /codex 返回飞书专属对话。")


def read_config(home: Path) -> Dict[str, Any]:
    path = home / "feishu.json"
    try:
        if not path.is_file() or path.stat().st_size > 16_384:
            return {}
        cfg = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(cfg, dict) or cfg.get("schema") != "llr.feishu.v1"
                or not APP_ID.fullmatch(cfg["app_id"]) or not APP_SECRET.fullmatch(cfg["app_secret"])
                or type(cfg["enabled"]) is not bool or type(cfg["since"]) is not int
                or not re.fullmatch(r"[a-f0-9]{32}", cfg["connection"])):
            return {}
        if "approval_mode" in cfg and (not cfg.get("user") or cfg["approval_mode"] not in ("manual", "auto_review")):
            return {}
        if "pending_owner" in cfg or "pending_chat" in cfg:
            if ("user" in cfg or "pair" in cfg or not re.fullmatch(r"ou_[A-Za-z0-9_-]{1,197}", cfg["pending_owner"])
                    or ("pending_chat" in cfg and not re.fullmatch(r"oc_[A-Za-z0-9_-]{1,197}", cfg["pending_chat"]))):
                return {}
        if cfg.keys() & {"user", "chat", "tenant", "binding", "session"}:
            if (not all(isinstance(cfg[key], str) and 0 < len(cfg[key]) <= 200
                        for key in ("user", "chat", "tenant"))
                    or not re.fullmatch(r"[a-f0-9]{32}", cfg["binding"])
                    or not isinstance(cfg.get("session", ""), str) or "pair" in cfg):
                return {}
        if "dialog" in cfg and (not cfg.get("user") or not re.fullmatch(r"[a-f0-9]{32}", cfg["dialog"])):
            return {}
        if "direct_thread" in cfg and ("dialog" not in cfg or not isinstance(cfg["direct_thread"], str)):
            return {}
        if "project" in cfg and (not cfg.get("dialog") or not isinstance(cfg["project"], str) or not cfg["project"]):
            return {}
        if "history_id" in cfg and (not cfg.get("user") or not re.fullmatch(r"[a-f0-9]{32}", cfg["history_id"])):
            return {}
        if "pair" in cfg:
            pair = cfg["pair"]
            if (not re.fullmatch(r"[a-f0-9]{64}", pair["hash"])
                    or type(pair["expires_at"]) is not int or type(pair["remaining"]) is not int
                    or not 1 <= pair["remaining"] <= 5):
                return {}
        return cfg
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return {}


@contextmanager
def _locked(store: Store, timeout: Optional[float] = None):
    # A CLI process may revoke access while the independent WS worker routes a DM.
    with (store.home / "feishu.lock").open("a+b") as lock:
        if not lock_file_exclusive(lock, timeout=timeout):
            raise TimeoutError("Feishu configuration busy")
        try:
            yield read_config(store.home)
        finally:
            unlock_file(lock)


def _save(store: Store, cfg: Dict[str, Any]) -> None:
    # NamedTemporaryFile creates a user-only file before any secret bytes are written.
    with tempfile.NamedTemporaryFile(dir=store.home, prefix="feishu-", delete=False) as tmp:
        path = Path(tmp.name)
        try:
            tmp.write(canonical(cfg).encode())
            tmp.close()
            os.replace(path, store.home / "feishu.json")
        finally:
            path.unlink(missing_ok=True)


def feishu_binding(store: Store) -> str:
    cfg = read_config(store.home)
    return cfg.get("binding", "") if cfg.get("enabled") and cfg.get("user") else ""


def review_hint(cfg: dict) -> str:
    if cfg.get("approval_mode") == "auto_review":
        return "Codex 自动审核，不发送手机审批卡片。"
    return "Codex 额外操作需手机逐次审批。"


def feishu_status(store: Store) -> Dict[str, Any]:
    cfg = read_config(store.home)
    enabled = bool(cfg.get("enabled"))
    available = sdk_available(store.home)
    status, error = "disabled", ""
    if not cfg and (store.home / "feishu.json").exists():
        status, error = "error", "飞书配置损坏，请重新保存。"
    elif enabled and not available:
        status, error = "error", "请点安装按钮准备飞书组件。"
    elif enabled:
        status = "connecting"
        row = store.db.execute("SELECT value FROM state WHERE key='feishu:ws'").fetchone()
        try:
            health = json.loads(row[0]) if row else {}
            if isinstance(health, dict) and health.get("connection") == cfg["connection"]:
                if (time.time() - health["time"] > 90 or not isinstance(health["last_error"], str)
                        or health["status"] not in ("connecting", "connected", "error")):
                    status, error = "error", "飞书服务未响应，请检查 NooMesh 后台服务。"
                else:
                    status, error = health["status"], health["last_error"]
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            status, error = "error", "无法读取飞书连接状态。"
    user = cfg.get("user", "")
    return {"configured": bool(cfg), "enabled": enabled, "sdk_available": available,
            "app_id": cfg.get("app_id", ""), "has_secret": bool(cfg.get("app_secret")),
            "status": status, "last_error": error, "paired": bool(user),
            "approval_mode": cfg.get("approval_mode", "manual"),
            "awaiting_owner": bool(cfg.get("pending_owner")),
            "paired_user": "…" + user[-6:] if user else "", "session_id": cfg.get("session", "")}


def save_registration(store: Store, result: dict) -> bool:
    """Install only a new app. The scanner's app-scoped Open ID is supplied by Feishu."""
    app = result.get("client_id")
    secret = result.get("client_secret")
    info = result.get("user_info") or {}
    require(isinstance(app, str) and APP_ID.fullmatch(app) and
            isinstance(secret, str) and APP_SECRET.fullmatch(secret), "飞书未返回有效的应用凭据。")
    require(isinstance(info, dict) and info.get("tenant_brand") != "lark", "请使用国内飞书账号扫码。")
    owner = info.get("open_id")
    cfg = {"schema": "llr.feishu.v1", "app_id": app, "app_secret": secret, "enabled": True,
           "connection": secrets.token_hex(16), "since": int(time.time() * 1000)}
    if isinstance(owner, str) and re.fullmatch(r"ou_[A-Za-z0-9_-]{1,197}", owner):
        cfg["pending_owner"] = owner
    with _locked(store):
        require(not (store.home / "feishu.json").exists(), "已有飞书配置，已保留原有连接。")
        _save(store, cfg)
    return bool(cfg.get("pending_owner"))


def configure_feishu(store: Store, approve: bool, app_id: Optional[str] = None,
                     app_secret: Optional[str] = None, enabled: Optional[bool] = None,
                     approval_mode: Optional[str] = None) -> Dict[str, Any]:
    require(approve, "Explicit approval required to configure Feishu")
    with _locked(store) as cfg:
        app_id = app_id.strip() if app_id is not None else cfg.get("app_id", "")
        require(bool(APP_ID.fullmatch(app_id)), "请提供以 cli_ 开头的飞书 App ID。")
        if app_secret is None and cfg.get("app_id") == app_id:
            app_secret = cfg.get("app_secret")
        require(isinstance(app_secret, str) and bool(APP_SECRET.fullmatch(app_secret)),
                "请使用 --secret-stdin 提供该应用的 App Secret。")
        changed = cfg.get("app_id") != app_id or cfg.get("app_secret") != app_secret
        if approval_mode is not None:
            require(approval_mode in ("manual", "auto_review"), "未知的 Codex 审核模式。")
            require(not changed and bool(cfg.get("user")), "请先配对当前飞书账号。")
            cfg["approval_mode"] = approval_mode
        active = enabled if enabled is not None else cfg.get("enabled", True)
        if changed or active != cfg.get("enabled"):
            if changed:
                cfg = {"schema": "llr.feishu.v1", "app_id": app_id, "app_secret": app_secret}
            cfg.update(enabled=active, connection=secrets.token_hex(16), since=int(time.time() * 1000))
            cfg.pop("pair", None)
            if cfg.get("user"):
                # Pausing invalidates all outstanding work, including late replies.
                cfg["binding"] = secrets.token_hex(16)
            _save(store, cfg)
            from .feishu_sessions import revoke
            revoke(store)
        elif approval_mode is not None:
            # Mode changes do not rotate credentials, discard queued work or invalidate chat choices.
            _save(store, cfg)
    return feishu_status(store)


def pair_feishu(store: Store, approve: bool) -> Dict[str, Any]:
    require(approve, "Explicit approval required to pair Feishu")
    with _locked(store) as cfg:
        require(cfg.get("enabled"), "请先启用飞书。")
        require(not cfg.get("user"), "请先解绑已关联的飞书用户。")
        require(not cfg.get("pending_owner"), "请使用扫码账号给机器人发一条私聊消息。")
        code = f"{secrets.randbelow(100_000_000):08d}"
        expires_at = int(time.time()) + PAIR_SECONDS
        cfg["pair"] = {"hash": digest(code.encode()), "expires_at": expires_at, "remaining": 5}
        _save(store, cfg)
        return {"code": code, "expires_at": expires_at}


def unpair_feishu(store: Store, approve: bool) -> Dict[str, Any]:
    require(approve, "Explicit approval required to unpair Feishu")
    with _locked(store) as cfg:
        if cfg:
            for key in ("pair", "user", "tenant", "chat", "binding", "session", "dialog",
                        "direct_thread", "history_id", "project", "approval_mode", "pending_owner", "pending_chat"):
                cfg.pop(key, None)
            _save(store, cfg)
            from .feishu_sessions import revoke
            revoke(store)
    return feishu_status(store)


def _dialog_key(cfg: dict, dialog: str) -> str:
    return f"feishu:dialog:{cfg['history_id']}:{dialog}"


def dialog_thread(store: Store, cfg: dict, dialog: str) -> Optional[str]:
    """An empty ID is a pending first turn. None means the pairing does not own this chat."""
    if dialog == cfg.get("dialog"):
        return cfg.get("direct_thread", "")
    if not cfg.get("history_id"):
        return None
    row = store.db.execute("SELECT value FROM state WHERE key=?", (_dialog_key(cfg, dialog),)).fetchone()
    return row[0] if row else None


def _new_dialog(store: Store, cfg: dict, project: Optional[dict] = None) -> str:
    """Called under the pairing lock. The first prompt creates the actual Codex thread."""
    from .feishu_sessions import _ensure_table
    from .feishu_projects import bind_project
    _ensure_table(store)
    dialog = secrets.token_hex(16)
    if project is not None:
        bind_project(store, dialog, project)
    previous = cfg.get("dialog")
    if previous:
        # Preserve completed chats and any first turn that is still queued or running.
        cwd = store.home / "feishu-chats" / previous
        if cfg.get("direct_thread") or store.db.execute(
                "SELECT 1 FROM feishu_jobs WHERE session=? AND (dialog=? OR (dialog='' AND cwd=?)) "
                "AND state!='ready' LIMIT 1", (DIRECT, previous, str(cwd))).fetchone():
            cfg.setdefault("history_id", secrets.token_hex(16))
            with store.transaction():
                store.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)",
                                 (_dialog_key(cfg, previous), cfg.get("direct_thread", "")))
    cfg.pop("session", None)
    cfg.pop("direct_thread", None)
    cfg["dialog"] = dialog
    cfg.pop("project", None)
    if project is not None:
        cfg["project"] = project["id"]
    _save(store, cfg)
    return "已切到独立工作区的新会话，发送第一条消息即可开始。发 /projects 可选项目，/sessions 可切回旧会话。"


def remember_direct_thread(store: Store, binding: str, thread: str, dialog: str) -> None:
    with _locked(store) as cfg:
        if not cfg.get("enabled") or cfg.get("binding") != binding:
            return
        if dialog == cfg.get("dialog") and not cfg.get("direct_thread"):
            cfg["direct_thread"] = thread
            _save(store, cfg)
        elif cfg.get("history_id"):
            # A late answer from before /new must never take over the new conversation.
            with store.transaction():
                store.db.execute("UPDATE state SET value=? WHERE key=? AND value=''",
                                 (thread, _dialog_key(cfg, dialog)))


def session_prefix(store: Store, session_id: str, visible: Iterable[str] = ()) -> str:
    """Compare neighboring IDs so UUIDs remain distinct even when one session goes idle."""
    size = 13
    for sid in visible:
        if sid != session_id and sid.startswith(session_id[:size]):
            size = 1 + len(os.path.commonprefix([session_id, sid]))
    for query in ("SELECT session FROM live_sessions WHERE session<? ORDER BY session DESC LIMIT 1",
                  "SELECT session FROM live_sessions WHERE session>? ORDER BY session ASC LIMIT 1"):
        other = store.db.execute(query, (session_id,)).fetchone()
        if other:
            size = max(size, 1 + len(os.path.commonprefix([session_id, other[0]])))
    return session_id[:size]


def _session_labels(store: Store, sessions: list) -> Dict[str, str]:
    visible = [item["session"] for item in sessions]
    labels = {}
    for item in sessions:
        sid = item["session"]
        title = item.get("display_title") or item.get("title") or item.get("workspace") or "未命名"
        client = "VS Code" if item["client"] == "copilot" else "Codex"
        state = "（忙碌）" if item["state"] != "idle" else ""
        if not item["available"]:
            state = "（不可用）"
        labels[sid] = f"#{session_prefix(store, sid, visible)} {client}{state} · {' '.join(title.split())[:256]}"
    return labels


def _select_session(store: Store, cfg: dict, target: str, labels: Dict[str, str]) -> str:
    if target == DIRECT or target == cfg.get("direct_thread"):
        cfg.pop("session", None)
        where = " · " + cfg["project"] if cfg.get("project") else ""
        answer = f"已切回 Mac 上的 Codex 专属对话{where}，直接发消息即可。"
    else:
        cfg["session"] = target
        answer = "已选择 " + labels[target] + "。直接发送文字即可继续对话。"
    _save(store, cfg)
    return answer


def _route(store: Store, cfg: dict, message_id: str, text: str) -> str:
    from .feishu_sessions import dispatch, list_sessions
    if text == "/help":
        return HELP
    # A repeated pairing code must never become a prompt for a selected session.
    if re.fullmatch(r"[0-9]{8}", text) or re.match(r"/pair(?:\s|$)", text):
        return "已配对。" + HELP
    if len(text) > 4096:
        return "请将指令控制在 4000 个字符以内。"
    new = re.fullmatch(r"/new(?:\s+(.+))?", text, re.S)
    if new:
        prompt = (new[1] or "").strip()
        if len(prompt) > 4000:
            return "请将指令控制在 4000 个字符以内。"
        notice = _new_dialog(store, cfg)
        if not prompt:
            return notice
        try:
            dispatch(store, DIRECT, message_id, prompt)
            return "已将第一条消息发往 Mac 上的新 Codex 会话。"
        except RuntimeErrorBase as exc:
            return str(exc)
    if text == "/codex":
        return _select_session(store, cfg, DIRECT, {})
    selected = cfg.get("session")
    if not selected and text == "/status":
        where = cfg.get("project") or "独立工作区"
        phase = "新会话" if cfg.get("dialog") and not cfg.get("direct_thread") else ""
        return (f"当前会话 · Mac Codex（飞书专属{phase}）\n工作区 · {where}\n"
                "请求工作区读写，受 Mac 本机策略限制。" + review_hint(cfg))
    if not selected and not text.startswith(("/", "#")):
        if not cfg.get("dialog"):
            cfg["dialog"] = secrets.token_hex(16)
            _save(store, cfg)
        try:
            return dispatch(store, DIRECT, message_id, text)
        except RuntimeErrorBase as exc:
            return str(exc)
    sessions = list_sessions(store)
    labels = _session_labels(store, sessions)

    if text == "/status":
        if selected not in labels:
            return "已选的项目会话已离线。发送 /codex 回到飞书专属对话。"
        client = next(s["client"] for s in sessions if s["session"] == selected)
        hint = review_hint(cfg) if client == "codex" else "权限由 VS Code Copilot 管理。"
        return "当前会话 " + labels[selected] + "\n" + hint
    if text.startswith(("/", "#")):
        use = re.fullmatch(r"/use\s+#?(\S+)", text)
        once = re.fullmatch(r"#(\S+)\s+(.+)", text, re.S)
        match = use or once
        if not match:
            return HELP
        prefix = match[1]
        if len(prefix) < 4:
            return "会话编号至少需要 4 个字符。请发送 /sessions 查看列表。"
        matches = [sid for sid in labels if sid.startswith(prefix)]
        if len(matches) != 1:
            return "编号不唯一或会话已下线。请发送 /sessions 查看列表。"
        selected = matches[0]
        if not any(item["session"] == selected and item["available"] for item in sessions):
            return "这条会话的工作目录或状态不可用，请在 Mac 上检查。"
        if use:
            return _select_session(store, cfg, selected, labels)
        text = match[2].strip()
    if selected not in labels:
        return "请先确认目标。已选的会话离线了，发 /codex 可切回飞书专属对话。"
    try:
        return dispatch(store, selected, message_id, text, sessions)
    except RuntimeErrorBase as exc:
        return str(exc)


def _first_delivery(store: Store, message_id: str) -> bool:
    # Persist only IDs, never unpaired prompts or pairing codes. The freshness
    # check rejects old messages even after this deduplication window expires.
    with store.transaction():
        store.db.execute("DELETE FROM state WHERE key GLOB 'feishu:seen:*' AND value < ?",
                         (str(int(time.time()) - 86400),))
        return bool(store.db.execute("INSERT OR IGNORE INTO state VALUES (?,?)",
                                     ("feishu:seen:" + message_id, str(int(time.time())))).rowcount)


def handle_event(store: Store, envelope: dict, connection: str) -> Optional[dict]:
    """Handle a verified SDK event. No CLI or public HTTP input can inject events."""
    try:
        header, event = envelope["header"], envelope["event"]
        sender, message = event["sender"], event["message"]
        if (header["event_type"] != "im.message.receive_v1" or sender["sender_type"] != "user"
                or message["chat_type"] != "p2p" or message["message_type"] != "text"):
            return None
        user, chat, tenant = sender["sender_id"]["open_id"], message["chat_id"], header["tenant_key"]
        mid, created = message["message_id"], int(message["create_time"])
        if (not all(isinstance(x, str) and 0 < len(x) <= 200 for x in (user, chat, tenant, mid))
                or sender.get("tenant_key", tenant) != tenant
                or not -60_000 <= time.time() * 1000 - created <= 600_000):
            return None
        text = json.loads(message["content"])["text"]
        if not isinstance(text, str) or not text.strip():
            return None
        text = text.strip()
    except (ValueError, TypeError, KeyError, OverflowError, AttributeError, RecursionError):
        return None
    with _locked(store) as cfg:
        if (not cfg.get("enabled") or cfg["connection"] != connection
                or header.get("app_id") != cfg["app_id"] or created < cfg["since"]):
            return None
        message_id = "feishu:" + mid
        # A QR registration claims exactly the verified scanner. Only the SDK's
        # first matching DM supplies the tenant/chat IDs. Route that message too.
        if cfg.get("pending_owner"):
            if user != cfg["pending_owner"] or cfg.get("pending_chat", chat) != chat:
                return None
            del cfg["pending_owner"]
            cfg.pop("pending_chat", None)
            cfg.update(user=user, chat=chat, tenant=tenant, since=created, binding=secrets.token_hex(16))
            _save(store, cfg)
        if not cfg.get("user"):
            match = re.fullmatch(r"(?:/pair\s+)?([0-9]{8})", text)
            pair = cfg.get("pair")
            if (not match or not pair or pair["expires_at"] <= time.time()
                    or not _first_delivery(store, message_id)):
                return None
            if not hmac.compare_digest(digest(match[1].encode()), pair["hash"]):
                pair["remaining"] -= 1
                if not pair["remaining"]:
                    del cfg["pair"]
                _save(store, cfg)
                return None
            del cfg["pair"]
            cfg.update(user=user, chat=chat, tenant=tenant, since=created, binding=secrets.token_hex(16))
            _save(store, cfg)
            answer = "配对成功。" + HELP
        elif ((user, chat, tenant) == (cfg["user"], cfg["chat"], cfg["tenant"])
              and _first_delivery(store, message_id)):
            if text in ("/projects", "/project", "/new"):
                from .feishu_cards import project_list
                if text == "/new":
                    _new_dialog(store, cfg)
                return project_list(store, cfg, message_id, fresh=text == "/new")
            if text in ("/sessions", "/list"):
                from .feishu_cards import session_list
                return session_list(store, cfg, message_id)
            answer = _route(store, cfg, message_id, text)
        else:
            return None
        return {"binding": cfg["binding"], "message_id": message_id,
                "text": redact_text(answer, privacy_key(store))}
