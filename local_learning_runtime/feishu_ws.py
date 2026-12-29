"""Supervise a single outbound Feishu connection from the existing NooMesh Host."""

import contextlib
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import feishu_approval
from .core import Store, canonical, digest
from .feishu import DIRECT, _locked, _save, handle_event, read_config, session_prefix
from .feishu_sdk import activate_sdk, sdk_available
from .feishu_sessions import advance_reply, collect_replies, mark_sent, pending_job, remember_loading


CONNECT_ERROR = "暂时无法连接飞书，正在重试。请检查网络、应用凭据和长连接设置。"
SEND_ERROR = "飞书消息发送失败，请检查机器人发送权限和网络。"


def _health(store: Store, connection: str, status: str, error: str = "") -> None:
    value = {"time": time.time(), "connection": connection, "status": status,
             "last_error": error}
    with store.transaction():
        store.db.execute("INSERT OR REPLACE INTO state VALUES ('feishu:ws', ?)", (canonical(value),))


class FeishuListener:
    """The SDK owns a blocking asyncio loop. Isolate it from Host IPC and learning."""

    def __init__(self):
        self.process = None
        self.connection = ""
        self.retry_at = 0.0

    def tick(self, store: Store) -> bool:
        cfg = read_config(store.home)
        current = cfg.get("connection") if cfg.get("enabled") else ""
        if current != self.connection:
            self.stop()
            self.connection = current
            self.retry_at = 0.0
        if not current or not sdk_available(store.home):
            return False
        if self.process is not None and self.process.poll() is not None:
            self.process = None
            _health(store, current, "error", CONNECT_ERROR)
            self.retry_at = time.monotonic() + 30
        if self.process is None and time.monotonic() >= self.retry_at:
            _health(store, current, "connecting")
            # Do not copy SDK diagnostics (including endpoint query strings) into host.log.
            self.process = subprocess.Popen(
                [sys.executable, "-m", "local_learning_runtime.feishu_ws", str(store.home),
                 str(os.getpid()), current], stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True

    def stop(self) -> None:
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.process = None


def _bound_config(store: Store, connection: str, binding: str) -> dict:
    cfg = read_config(store.home)
    if cfg.get("enabled") and cfg["connection"] == connection and binding and cfg.get("binding") == binding:
        return cfg
    return {}


def _start_typing(client, message_id: str) -> str:
    """Prefer Feishu's native indicator when the bot can manage reactions."""
    original = message_id.removeprefix("feishu:")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", original):
        return ""
    try:
        from lark_oapi.api.im.v1 import CreateMessageReactionRequest, CreateMessageReactionRequestBody, Emoji
        emoji = Emoji.builder().emoji_type("Typing").build()
        body = CreateMessageReactionRequestBody.builder().reaction_type(emoji).build()
        request = CreateMessageReactionRequest.builder().message_id(original).request_body(body).build()
        response = client.im.v1.message_reaction.create(request)
        if response.success() and isinstance(response.data.reaction_id, str):
            return response.data.reaction_id
    except Exception:
        pass  # The basic two-permission setup still supports text messages.
    return ""


def _stop_typing(client, message_id: str, reaction_id: str) -> None:
    # A cleanup error must never requeue an answer that was already delivered.
    with contextlib.suppress(Exception):
        from lark_oapi.api.im.v1 import DeleteMessageReactionRequest
        request = (DeleteMessageReactionRequest.builder().message_id(message_id.removeprefix("feishu:"))
                   .reaction_id(reaction_id).build())
        client.im.v1.message_reaction.delete(request)


def _update_text(client, message_id: str, content: dict) -> bool:
    try:
        from lark_oapi.api.im.v1 import UpdateMessageRequest, UpdateMessageRequestBody
        update = client.im.v1.message.update
    except (ImportError, AttributeError):
        return False
    body = UpdateMessageRequestBody.builder().msg_type("text").content(canonical(content)).build()
    request = UpdateMessageRequest.builder().message_id(message_id).request_body(body).build()
    return update(request).success()


def _send(store: Store, client, connection: str, reply: dict) -> bool:
    from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody
    binding, message_id = reply["binding"], reply["message_id"]
    cfg = _bound_config(store, connection, binding)
    if not cfg:
        return False

    def send(msg_type: str, content: dict, key: str, *, placeholder: bool = False) -> bool:
        if not _bound_config(store, connection, binding):
            return False
        token = digest(key.encode())[:32]
        body = (CreateMessageRequestBody.builder().receive_id(cfg["chat"]).msg_type(msg_type)
                .content(canonical(content)).uuid(token).build())
        request = CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
        response = client.im.v1.message.create(request)
        if not response.success():
            return False
        if "approval_id" in reply:
            if response.data.chat_id != cfg["chat"]:
                return False
            return feishu_approval.delivered(reply["approval_id"], response.data.message_id)
        if placeholder:
            if response.data.chat_id != cfg["chat"] or not response.data.message_id:
                return False
            remember_loading(store, binding, message_id, loading_message_id=response.data.message_id)
        return True

    if "card" in reply:
        try:
            if send("interactive", reply["card"], "card:" + message_id):
                return True
        except Exception:
            return False  # An uncertain network outcome must not cause a second send.
        if "approval_id" in reply:
            return False  # Never relay a failed approval as a text prompt.
        # If Feishu rejects the card, retain the text list and manual /use fallback.
    text = reply["text"]
    kind = "ack"
    prefix = ""
    if reply.get("session"):
        kind = "answer"
        if reply["session"] != DIRECT:
            prefix = f"#{session_prefix(store, reply['session'])}\n"
    elif "card" not in reply and pending_job(store, binding, message_id):
        if not _bound_config(store, connection, binding):
            return False
        reaction_id = _start_typing(client, message_id)
        if reaction_id:
            # Retain queue and routing notices. A silent follow-up needs no extra text.
            remember_loading(store, binding, message_id, reaction_id=reaction_id)
        else:
            kind = "loading"
            text = "⏳ " + (text or "Mac 上的 Codex 正在处理…")
    text = text.replace(cfg["app_secret"], "[已隐藏]")
    # Count only body characters. A switch to /new can change the prefix on retry.
    offset = reply.get("reply_offset", 0)
    while offset < len(text):
        label = prefix.replace(cfg["app_secret"], "[已隐藏]") if offset == 0 else ""
        end = min(len(text), offset + 3000 - len(label))
        content = {"text": label + text[offset:end]}
        try:
            # Replace the placeholder with the first chunk. If editing is explicitly
            # rejected (e.g. expired), deliver that chunk as a normal message.
            edited = False
            if offset == 0 and reply.get("loading_message_id"):
                if not _bound_config(store, connection, binding):
                    return False
                edited = _update_text(client, reply["loading_message_id"], content)
                if not edited:
                    remember_loading(store, binding, message_id)
            if not edited and not send("text", content, f"{kind}:{message_id}:{offset}", placeholder=kind == "loading"):
                return False
            offset = end
            if kind == "answer" and offset < len(text):
                advance_reply(store, binding, message_id, offset)
        except Exception:
            # An uncertain edit must retry the same ID, never create a duplicate.
            return False
    if reply.get("reaction_id") and _bound_config(store, connection, binding):
        _stop_typing(client, message_id, reply["reaction_id"])
    return True


def _welcome(store: Store, client, connection: str) -> bool:
    """Open the bot DM only for the verified scanner once the listener is ready."""
    from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody
    cfg = read_config(store.home)
    owner = cfg.get("pending_owner")
    if not owner or cfg.get("pending_chat") or not cfg.get("enabled") or cfg["connection"] != connection:
        return True
    try:
        text = "NooMesh 已连接这台 Mac。直接回复第一条消息即可开始，也可以发 /sessions 选择会话。"
        body = (CreateMessageRequestBody.builder().receive_id(owner).msg_type("text")
                .content(canonical({"text": text})).uuid(digest(("welcome:" + cfg["app_id"]).encode())[:32]).build())
        request = CreateMessageRequest.builder().receive_id_type("open_id").request_body(body).build()
        response = client.im.v1.message.create(request)
        if not response.success() or not re.fullmatch(r"oc_[A-Za-z0-9_-]{1,197}", response.data.chat_id):
            return False
        with _locked(store) as latest:
            if (latest.get("enabled") and latest.get("connection") == connection
                    and latest.get("pending_owner") == owner):
                latest["pending_chat"] = response.data.chat_id
                _save(store, latest)
        return True
    except Exception:
        return False


def _clients(cfg: dict, events: queue.Queue, home: Path):
    activate_sdk(home)
    import lark_oapi as lark
    from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse
    from .feishu_cards import handle_click

    def receive(data):
        # Defer ordinary messages and network calls to the worker.
        events.put_nowait(json.loads(lark.JSON.marshal(data)))

    def click(data):
        # Card callbacks require a synchronous response within three seconds. Use a
        # separate connection on this SDK thread and never wait for the network.
        try:
            with contextlib.closing(Store(home)) as state:
                state.db.execute("PRAGMA busy_timeout=400")
                result = handle_click(state, json.loads(lark.JSON.marshal(data)), cfg["connection"])
        except Exception:
            result = {"toast": {"type": "error", "content": "暂时无法切换，请稍后再试。"}}
        return P2CardActionTriggerResponse(result)

    handler = (lark.EventDispatcherHandler.builder("", "")
               .register_p2_im_message_receive_v1(receive)
               .register_p2_card_action_trigger(click).build())
    ws = lark.ws.Client(cfg["app_id"], cfg["app_secret"], event_handler=handler,
                        log_level=lark.LogLevel.CRITICAL, auto_reconnect=True)
    api = (lark.Client.builder().app_id(cfg["app_id"]).app_secret(cfg["app_secret"])
           .timeout(10).log_level(lark.LogLevel.CRITICAL).build())
    return ws, api


def _deliver_approvals(store: Store, api, connection: str) -> bool:
    ok = True
    for item in feishu_approval.pending_cards(store):
        if not _send(store, api, connection, item):
            feishu_approval.delivery_failed(item["approval_id"])
            ok = False
    return ok


def listen(store: Store, parent: int, connection: str) -> None:
    try:
        _listen(store, parent, connection)
    finally:
        feishu_approval.cancel_all(store)


def _listen(store: Store, parent: int, connection: str) -> None:
    cfg = read_config(store.home)
    if not cfg.get("enabled") or cfg["connection"] != connection:
        return
    events = queue.Queue(maxsize=64)
    ws, api = _clients(cfg, events, store.home)
    thread = threading.Thread(target=ws.start, daemon=True)
    thread.start()
    last_health, next_poll, next_welcome = 0.0, 0.0, 0.0
    offline_since = time.monotonic()
    health, error = None, ""
    while thread.is_alive() and os.getppid() == parent:
        current = read_config(store.home)
        if not current.get("enabled") or current["connection"] != connection:
            return
        clock = time.monotonic()
        # The SDK exposes no public initial connection signal. Its connection
        # handle is used only for diagnostics, never to authenticate a message.
        if getattr(ws, "_conn", None) is not None:
            offline_since = clock
            status = ("connected", error)
        elif clock - offline_since > 240:
            return  # Recover even from a stalled SDK endpoint lookup.
        elif clock - offline_since > 30:
            status = ("error", CONNECT_ERROR)
        else:
            status = ("connecting", "")
        if status[0] == "connected":
            if current.get("pending_owner") and not current.get("pending_chat") and clock >= next_welcome:
                next_welcome = clock + 60
                error = "" if _welcome(store, api, connection) else "欢迎消息未送达，可主动私聊机器人或检查应用发布状态。"
            if not _deliver_approvals(store, api, connection):
                error = SEND_ERROR
        else:
            feishu_approval.cancel_all(store)
        if health != status or clock - last_health >= 15:
            _health(store, connection, *status)
            last_health, health = clock, status
        if clock >= next_poll:
            next_poll = clock + 1
            for reply in collect_replies(store):
                if not _send(store, api, connection, reply):
                    error, next_poll = SEND_ERROR, clock + 15
                    break
                error = ""
                mark_sent(store, reply["message_id"])
        try:
            event = events.get(timeout=1)
        except queue.Empty:
            continue
        ack = handle_event(store, event, connection)
        if ack:
            error = "" if _send(store, api, connection, ack) else SEND_ERROR


if __name__ == "__main__":
    state = Store(Path(sys.argv[1]))
    try:
        listen(state, int(sys.argv[2]), sys.argv[3])
    finally:
        state.close()
