"""Manual, single-use Codex approvals shared only by one Feishu listener's threads."""

import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .core import RuntimeErrorBase, Store, canonical
from .feishu import DIRECT, read_config
from .learning import privacy_key
from .privacy import redact_text


_TIMEOUT_SECONDS = 180
_DELIVERY_SECONDS = 30
_MAX_PENDING = 8
_MAX_CARD_BYTES = 16_000
_UNSAFE = re.compile(
    r"(?i)\[private:|\[已隐藏\]|[<\[](?:redacted|truncated)[>\]]|-----BEGIN [^\n]*PRIVATE KEY-----|"
    r"\bsk-[a-z0-9_-]{16,}|://[^\s/]+:[^\s/]+@|"
    r"\b(?:token|secret|password|api[-_]?key|authorization|cookie)\b(?:['\"]?\s*[:=]|\s+\S)")


def _plain(text: str) -> dict:
    return {"tag": "plain_text", "content": text}


def _card(store: Store, cfg: dict, session: str, request: dict, yes: str, no: str) -> dict:
    """The RPC layer validates the turn and action. Never authorize a partial preview."""
    params = request["params"]
    thread = params["threadId"]
    if session != DIRECT and thread != session:
        raise ValueError("Unexpected thread")
    if any(params.get(k) is not None for k in ("additionalPermissions", "networkApprovalContext", "grantRoot")):
        raise ValueError("Unsupported permission request")
    key = privacy_key(store)
    elements = []

    def detail(label: str, text: str, *, single_line: bool = False) -> None:
        if (not isinstance(text, str) or len(text) > 1900 or not text.strip()
                or single_line and ("\n" in text or text != text.strip())
                or not text.replace("\n", "").isprintable() or _UNSAFE.search(text)
                or any(cfg[name] in text for name in ("app_secret", "binding", "connection"))
                or redact_text(text, key) != text):
            raise ValueError("Cannot display the entire request safely")
        elements.append({"tag": "div", "text": _plain(label + "\n" + text)})

    detail("Codex 会话", thread, single_line=True)
    detail("工作目录", params["cwd"], single_line=True)
    reason = params.get("reason")
    detail("请求原因", "未提供" if reason in (None, "") else reason)
    if request["method"] == "item/commandExecution/requestApproval":
        title = "Codex · 执行命令"
        detail("完整命令", params["command"])
        scope = "这条命令可能在沙箱外运行，访问网络或读写工作目录以外的文件。"
    elif request["method"] == "item/fileChange/requestApproval":
        title = "Codex · 文件变更"
        changes = params["changes"]
        if not isinstance(changes, list) or not 1 <= len(changes) <= 10:
            raise ValueError("Cannot display all changes")
        for change in changes:
            kind = change["kind"]
            label = {"add": "新增", "delete": "删除", "update": "修改"}[kind["type"]]
            detail(label, change["path"], single_line=True)
            if kind.get("move_path") is not None:
                detail("移至", kind["move_path"], single_line=True)
            detail("文件内容或差异", change["diff"])
        scope = "批准后，Codex 可以应用上面列出的全部变更。"
    else:
        raise ValueError("Unsupported action")
    elements.append({"tag": "hr"})
    notice = scope + "\n仅限本次操作。3 分钟内未确认将自动拒绝。"
    elements.append({"tag": "div", "text": _plain(notice)})
    for label, value, style in (("仅允许本次", yes, "primary"), ("拒绝", no, "default")):
        elements.append({"tag": "button", "text": _plain(label), "width": "fill", "type": style,
                         "behaviors": [{"type": "callback", "value": {"noomesh": value}}]})
    card = {"schema": "2.0", "config": {"update_multi": True, "enable_forward": False},
            "header": {"title": _plain(title), "template": "orange"}, "body": {"elements": elements}}
    if len(canonical(card).encode()) > _MAX_CARD_BYTES:
        raise ValueError("Approval card too large")
    return card


def _owner(cfg: dict) -> tuple:
    if not cfg.get("enabled") or not cfg.get("user") or cfg.get("approval_mode") == "auto_review":
        return ()
    return tuple(cfg[k] for k in ("binding", "connection", "app_id", "tenant", "user", "chat"))


@dataclass
class _Pending:
    home: Path
    owner: tuple
    job: tuple
    deadline: float
    delivery_deadline: float
    expires_at: float
    yes: str
    no: str
    card: Optional[dict]
    sent_id: str = ""
    allowed: bool = False
    done: threading.Event = field(default_factory=threading.Event)

    def remaining(self) -> float:
        # Some monotonic clocks stop during sleep. A sleeping Mac must still time out.
        due = self.deadline if self.sent_id else min(self.deadline, self.delivery_deadline)
        return min(due - time.monotonic(), self.expires_at - time.time())

    def active(self, store: Store, cfg: dict) -> bool:
        if self.home != store.home or self.owner != _owner(cfg) or self.remaining() <= 0:
            return False
        try:
            row = store.db.execute(
                "SELECT 1 FROM feishu_jobs WHERE message_id=? AND binding=? AND session=? AND cwd=? "
                "AND dialog=? AND client='codex' AND state='running'", self.job).fetchone()
            return row is not None and self.remaining() > 0
        except sqlite3.Error:
            return False


_lock = threading.Lock()
_pending = {}


def _snapshot(store: Store) -> list:
    # Never hold the registry lock across SQLite calls on the listener or callback threads.
    with _lock:
        return [(key, item) for key, item in _pending.items() if item.home == store.home]


def _finish(identifier: str, allowed: bool = False) -> None:
    # Call under _lock. Removing the entry consumes both button values atomically.
    item = _pending.pop(identifier, None)
    if item is not None:
        item.allowed = allowed
        item.done.set()


def ask(store: Store, job: dict, request: dict) -> bool:
    """Block only this Codex turn. No prompt, operation or callback token goes to SQLite."""
    cfg = read_config(store.home)
    owner = _owner(cfg)
    if not owner or owner[0] != job.get("binding"):
        return False
    identifier = secrets.token_hex(16)
    yes, no = "y" + secrets.token_hex(16)[:31], "n" + secrets.token_hex(16)[:31]
    start, expires_at = time.monotonic(), time.time() + _TIMEOUT_SECONDS
    try:
        target = (job["message_id"], job["binding"], job["session"], job["cwd"], job.get("dialog", ""))
        card = _card(store, cfg, job["session"], request, yes, no)
    except (KeyError, TypeError, ValueError, AttributeError, RuntimeErrorBase, OSError):
        return False
    item = _Pending(store.home, owner, target, deadline=start + _TIMEOUT_SECONDS,
                    delivery_deadline=start + _DELIVERY_SECONDS, expires_at=expires_at,
                    yes=yes, no=no, card=card)
    if not item.active(store, cfg):
        return False
    with _lock:
        if len(_pending) >= _MAX_PENDING or identifier in _pending:
            return False
        _pending[identifier] = item
    try:
        while not item.done.wait(min(1, max(0, item.remaining()))):
            if not item.active(store, read_config(store.home)):
                return False
        return item.allowed and item.active(store, read_config(store.home))
    finally:
        with _lock:
            _pending.pop(identifier, None)


def pending_cards(store: Store) -> list:
    """Claim each card once. Never retry an ambiguous send or fall back to chat text."""
    result = []
    cfg = read_config(store.home)
    for identifier, item in _snapshot(store):
        active = item.active(store, cfg)
        with _lock:
            if _pending.get(identifier) is not item:
                continue
            if not active:
                _finish(identifier)
            elif item.card is not None:
                result.append({"binding": item.owner[0], "message_id": "approval:" + identifier,
                               "approval_id": identifier, "card": item.card, "text": ""})
                item.card = None
    return result


def delivered(approval_id: str, open_message_id: str) -> bool:
    with _lock:
        item = _pending.get(approval_id)
        if not item or item.card is not None or item.sent_id:
            return False
        if (item.remaining() <= 0 or not isinstance(open_message_id, str)
                or not open_message_id.strip() or len(open_message_id) > 200):
            _finish(approval_id)
            return False
        item.sent_id = open_message_id
        return True


def delivery_failed(approval_id: str) -> None:
    with _lock:
        _finish(approval_id)


def cancel_job(store: Store, message_id: str) -> None:
    with _lock:
        for identifier, item in list(_pending.items()):
            if item.home == store.home and item.job[0] == message_id:
                _finish(identifier)


def cancel_all(store: Store) -> None:
    with _lock:
        for identifier, item in list(_pending.items()):
            if item.home == store.home:
                _finish(identifier)


def decide(store: Store, cfg: dict, choice: str, open_message_id: str) -> Optional[dict]:
    """Called under the pairing lock after the SDK callback's sender has been verified."""
    if not choice.startswith(("y", "n")):
        return None
    invalid = {"toast": {"type": "warning", "content": "此审批已失效或已处理。"}}
    for identifier, item in _snapshot(store):
        if choice not in (item.yes, item.no):
            continue
        active = item.active(store, cfg)
        with _lock:
            if _pending.get(identifier) is not item:
                return invalid
            if not active or item.remaining() <= 0:
                _finish(identifier)
                return invalid
            if not item.sent_id or open_message_id != item.sent_id:
                return invalid
            allowed = choice == item.yes
            _finish(identifier, allowed)
            status = "已选择仅允许本次。" if allowed else "已拒绝本次操作。"
            return {"toast": {"type": "success", "content": status},
                    "card": {"type": "raw", "data": {"schema": "2.0", "config": {"enable_forward": False},
                             "body": {"elements": [{"tag": "div", "text": _plain(status)}]}}}}
    return invalid
