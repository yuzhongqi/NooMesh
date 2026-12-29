"""Click-to-select Feishu cards. No button value is interpreted as a chat command."""

import hmac
import time

from . import feishu_approval
from .core import RuntimeErrorBase, Store, canonical
from .feishu import (DIRECT, _first_delivery, _locked, _new_dialog, _select_session,
                     _session_labels, review_hint, session_prefix)
from .feishu_projects import projects
from .learning import privacy_key
from .privacy import redact_text


PAGE_SIZE = 6


def _choice(cfg: dict, action: str, target: str) -> str:
    # Identify one exact target within the current pairing. A stale button cannot
    # select another session with the same prefix or survive an unpair / pause.
    data = canonical([action, target]).encode()
    return hmac.digest(cfg["binding"].encode(), data, "sha256").hex()[:32]


def _project_choice(cfg: dict, target: str) -> str:
    return "p" + _choice(cfg, "project", target)[:31]


def _project_card(store: Store, cfg: dict, items: list, page: int, *, fresh: bool = False) -> dict:
    def label(content):
        return {"tag": "plain_text", "content": content}

    def button(text, target):
        value = {"noomesh": _project_choice(cfg, target)}
        return {"tag": "button", "type": "primary", "width": "fill", "text": label(text),
                "behaviors": [{"type": "callback", "value": value}]}

    info = "已切到独立工作区，直接发消息即可。也可以选择下方项目。" if fresh else "选择项目后，下一条消息会开启新会话。"
    elements = [{"tag": "div", "text": label(info + "将申请在项目内读写文件。" + review_hint(cfg))}]
    if not items:
        elements.append({"tag": "div", "text": label("请先在 Mac 的 NooMesh 菜单栏添加项目文件夹。")})
    key = privacy_key(store)
    for project in items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
        name = redact_text(project["id"].replace(cfg["app_secret"], "[已隐藏]"), key)
        elements.append(button("新建读写会话 · " + name, project["identity"]))
    if page:
        elements.append(button("上一页", str(page - 1)))
    if len(items) > (page + 1) * PAGE_SIZE:
        elements.append(button("下一页", str(page + 1)))
    elements.append(button("返回最近会话", "back"))
    return {"schema": "2.0", "config": {"update_multi": True, "enable_forward": False},
            "header": {"title": label("新建 Codex 会话 · 选择项目"), "template": "blue"},
            "body": {"elements": elements}}


def project_list(store: Store, cfg: dict, message_id: str, *, fresh: bool = False) -> dict:
    fallback = ("已切到独立工作区的新会话，发送第一条消息即可开始。" if fresh else
                "暂时无法显示项目选择卡片，请检查飞书卡片配置后重发 /projects。")
    return {"binding": cfg["binding"], "message_id": message_id, "text": fallback,
            "card": _project_card(store, cfg, projects(store), 0, fresh=fresh)}


def _project_click(store: Store, cfg: dict, choice: str, eid: str) -> dict:
    if not _first_delivery(store, "card:" + eid):
        return _toast("这次点击已处理。", "info")
    if choice == _project_choice(cfg, "back"):
        return {"card": {"type": "raw", "data": _Menu(store, cfg).card("codex", 0)}}
    items = projects(store)
    for page in range(max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)):
        if choice == _project_choice(cfg, str(page)):
            return {"card": {"type": "raw", "data": _project_card(store, cfg, items, page)}}
    project = next((p for p in items if choice == _project_choice(cfg, p["identity"])), None)
    if project is None:
        return _toast("项目已变更，请重新发送 /projects。")
    try:
        _new_dialog(store, cfg, project=project)
    except RuntimeErrorBase:
        return _toast("项目已变更，请重新发送 /projects。")
    result = _toast("已选项目，发送第一条消息开始。", "success")
    result["card"] = {"type": "raw", "data": _Menu(store, cfg).card("codex", 0)}
    return result


class _Menu:
    """One snapshot per event, including the IDs behind the titles on every page."""

    def __init__(self, store: Store, cfg: dict):
        from .feishu_sessions import list_sessions
        sessions = list_sessions(store)
        key = privacy_key(store)
        self.cfg = cfg
        self.labels = {sid: redact_text(label.replace(cfg["app_secret"], "[已隐藏]"), key)
                       for sid, label in _session_labels(store, sessions).items()}
        self.groups = {"codex": [], "copilot": []}
        self.unavailable = set()
        for item in sessions:
            sid = item["session"]
            self.groups[item["client"]].append(sid)
            if not item["available"]:
                self.unavailable.add(sid)

    def pages(self, client: str) -> int:
        return max(1, (len(self.groups[client]) + PAGE_SIZE - 1) // PAGE_SIZE)

    def page_choice(self, client: str, page: int) -> str:
        return _choice(self.cfg, "page", f"{client}:{page}")

    def card(self, client: str, page: int) -> dict:
        def plain(text):
            return {"tag": "plain_text", "content": text}

        def button(label, choice, selected=False):
            value = {"noomesh": choice}
            return {"tag": "button", "width": "fill", "type": "primary_filled" if selected else "primary",
                    "text": plain(("✓ " if selected else "") + label),
                    "behaviors": [{"type": "callback", "value": value}]}

        current = self.cfg.get("session") or self.cfg.get("direct_thread") or DIRECT
        total = self.pages(client)
        start = page * PAGE_SIZE
        visible = self.groups[client][start:start + PAGE_SIZE]
        elements = []
        for sid in visible:
            identifier, _, title = self.labels[sid].partition(" · ")
            elements.append({"tag": "div", "text": plain(title or "未命名")})
            select = button(identifier, _choice(self.cfg, "use", sid), current == sid)
            if sid in self.unavailable:
                select["disabled"] = True
            elements.append(select)
        if not visible:
            elements.append({"tag": "div", "text": plain("暂时没有可显示的会话，请刷新 /sessions。")})
        elements.append({"tag": "hr"})
        elements.append(button("＋ 新建 Codex 会话", _choice(self.cfg, "new", DIRECT)))
        elements.append(button("选择项目新建", _project_choice(self.cfg, "0")))
        if page:
            elements.append(button("上一页", self.page_choice(client, page - 1)))
        if page + 1 < total:
            elements.append(button("下一页", self.page_choice(client, page + 1)))
        if client == "copilot":
            elements.append(button("返回 Mac Codex 最近会话", self.page_choice("codex", 0)))
        elif self.groups["copilot"]:
            elements.append(button(f"VS Code · {len(self.groups['copilot'])} 个在线会话",
                                   self.page_choice("copilot", 0)))
        if self.cfg.get("direct_thread") not in visible:
            name = self.cfg.get("project") or "飞书专属"
            elements.append(button("Mac Codex · " + name.replace(self.cfg["app_secret"], "[已隐藏]"),
                                   _choice(self.cfg, "use", DIRECT),
                                   not self.cfg.get("session")))
        elements.append({"tag": "div", "text": plain("点击编号切换。也可以发送 /use 编号。")})
        heading = "Mac Codex · 最近会话" if client == "codex" else "VS Code · 在线会话"
        return {"schema": "2.0", "config": {"update_multi": True, "enable_forward": False},
                "header": {"title": plain(f"{heading}  ·  {page + 1}/{total}"), "template": "blue"},
                "body": {"elements": elements}}


def session_list(store: Store, cfg: dict, message_id: str) -> dict:
    menu = _Menu(store, cfg)
    fallback = ("发送 /new 新建会话，或用 /use 会话编号 切换。\n" + "\n".join(menu.labels.values()) if menu.labels else
                "暂无在线项目会话。发送 /new 新建，或发送 /codex 继续飞书专属对话。")
    return {"binding": cfg["binding"], "message_id": message_id,
            "text": fallback, "card": menu.card("codex", 0)}


def _toast(text: str, kind: str = "warning") -> dict:
    return {"toast": {"type": kind, "content": text}}


def handle_click(store: Store, envelope: dict, connection: str) -> dict:
    """Handle only short, local selection operations in the SDK callback deadline."""
    invalid = _toast("这张卡片不可用，请重新发送 /sessions。")
    try:
        header, event = envelope["header"], envelope["event"]
        operator, context, action = event["operator"], event["context"], event["action"]
        choice, eid = action["value"]["noomesh"], header["event_id"]
        created = int(header["create_time"])
        # Feishu callback timestamps can be microseconds or milliseconds.
        if created >= 10 ** 15:
            created //= 1000
        if (header["event_type"] != "card.action.trigger" or event["host"] != "im_message"
                or action["tag"] != "button" or not context.get("open_message_id")
                or not isinstance(eid, str) or not 0 < len(eid) <= 200
                or not isinstance(choice, str) or len(choice) != 32
                or not -60000 <= time.time() * 1000 - created <= 600000):
            return invalid
        with _locked(store, timeout=0.5) as cfg:
            if (not cfg.get("enabled") or not cfg.get("user") or cfg["connection"] != connection
                    or header["app_id"] != cfg["app_id"] or created < cfg["since"]
                    or header["tenant_key"] != cfg["tenant"] or operator["tenant_key"] != cfg["tenant"]
                    or operator["open_id"] != cfg["user"] or context["open_chat_id"] != cfg["chat"]):
                return invalid
            decision = feishu_approval.decide(store, cfg, choice, context["open_message_id"])
            if decision is not None:
                return decision
            if choice.startswith("p"):
                return _project_click(store, cfg, choice, eid)
            if choice == _choice(cfg, "new", DIRECT):
                if not _first_delivery(store, "card:" + eid):
                    return _toast("这次点击已处理。", "info")
                _new_dialog(store, cfg)
                response = _toast("已切到新会话，请发送第一条消息。", "success")
                response["card"] = {"type": "raw", "data": _project_card(store, cfg, projects(store), 0, fresh=True)}
                return response
            menu = _Menu(store, cfg)
            target = next((sid for sid in [DIRECT, *menu.labels] if choice == _choice(cfg, "use", sid)), None)
            if target is None:
                destination = next(((client, p) for client in menu.groups for p in range(menu.pages(client))
                                    if choice == menu.page_choice(client, p)), None)
                if destination is None:
                    return invalid
                client, page = destination
            elif target in menu.unavailable:
                return _toast("会话目录或状态不可用，请在 Mac 上检查。")
            if not _first_delivery(store, "card:" + eid):
                return _toast("这次点击已处理。", "info")
            if target is None:
                response = {}
            else:
                _select_session(store, cfg, target, menu.labels)
                client = "copilot" if target in menu.groups["copilot"] else "codex"
                page = 0 if target == DIRECT else menu.groups[client].index(target) // PAGE_SIZE
                name = "Mac Codex 专属对话" if not cfg.get("session") else "#" + session_prefix(store, target, menu.labels)
                response = _toast("已切换到 " + name, "success")
            response["card"] = {"type": "raw", "data": menu.card(client, page)}
            return response
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return invalid
