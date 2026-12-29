"""Supervise a single outbound Feishu connection from the existing NooMesh Host."""

import contextlib
import importlib.util
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from .core import Store, canonical, digest
from .feishu import DIRECT, handle_event, read_config, session_prefix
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
        if not current or importlib.util.find_spec("lark_oapi") is None:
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

    def send(content: dict, key: str, *, placeholder: bool = False) -> bool:
        if not _bound_config(store, connection, binding):
            return False
        token = digest(key.encode())[:32]
        body = (CreateMessageRequestBody.builder().receive_id(cfg["chat"]).msg_type("text")
                .content(canonical(content)).uuid(token).build())
        request = CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
        response = client.im.v1.message.create(request)
        if not response.success():
            return False
        if placeholder:
            if response.data.chat_id != cfg["chat"] or not response.data.message_id:
                return False
            remember_loading(store, binding, message_id, loading_message_id=response.data.message_id)
        return True

    text = reply["text"]
    kind = "ack"
    prefix = ""
    if reply.get("session"):
        kind = "answer"
        if reply["session"] != DIRECT:
            prefix = f"#{session_prefix(store, reply['session'])}\n"
    elif pending_job(store, binding, message_id):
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
    # Count only body characters. Session prefixes can change between retries.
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
            if not edited and not send(content, f"{kind}:{message_id}:{offset}", placeholder=kind == "loading"):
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


def _clients(cfg: dict, events: queue.Queue):
    import lark_oapi as lark

    def receive(data):
        # Return to the SDK quickly. Only the worker thread touches its SQLite connection.
        events.put_nowait(json.loads(lark.JSON.marshal(data)))

    handler = (lark.EventDispatcherHandler.builder("", "")
               .register_p2_im_message_receive_v1(receive).build())
    ws = lark.ws.Client(cfg["app_id"], cfg["app_secret"], event_handler=handler,
                        log_level=lark.LogLevel.CRITICAL, auto_reconnect=True)
    api = (lark.Client.builder().app_id(cfg["app_id"]).app_secret(cfg["app_secret"])
           .timeout(10).log_level(lark.LogLevel.CRITICAL).build())
    return ws, api


def listen(store: Store, parent: int, connection: str) -> None:
    cfg = read_config(store.home)
    if not cfg.get("enabled") or cfg["connection"] != connection:
        return
    events = queue.Queue(maxsize=64)
    ws, api = _clients(cfg, events)
    thread = threading.Thread(target=ws.start, daemon=True)
    thread.start()
    last_health, next_poll = 0.0, 0.0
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
