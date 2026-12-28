"""Supervise a single outbound Feishu connection from the existing NooMesh Host."""

import importlib.util
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

from .core import Store, canonical, digest
from .feishu import DIRECT, handle_event, read_config, session_prefix
from .feishu_sessions import collect_replies, mark_sent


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


def _send(store: Store, client, connection: str, reply: dict) -> bool:
    from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody
    cfg = read_config(store.home)
    if not cfg.get("enabled") or cfg["connection"] != connection:
        return False
    text = reply["text"]
    kind = "ack"
    if reply.get("session"):
        kind = "answer"
        if reply["session"] != DIRECT:
            text = f"#{session_prefix(store, reply['session'])}\n{text}"
    text = text.replace(cfg["app_secret"], "[已隐藏]")
    # Each chunk stays below Feishu's JSON size limit, even with escaped controls.
    for offset in range(0, len(text), 3000):
        cfg = read_config(store.home)
        if (not cfg.get("enabled") or cfg["connection"] != connection
                or not cfg.get("binding") or cfg["binding"] != reply["binding"]):
            return False
        token = digest(f"{kind}:{reply['message_id']}:{offset}".encode())[:32]
        body = (CreateMessageRequestBody.builder().receive_id(cfg["chat"]).msg_type("text")
                .content(canonical({"text": text[offset:offset + 3000]})).uuid(token).build())
        request = CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
        try:
            if not client.im.v1.message.create(request).success():
                return False
        except Exception:
            # Network exceptions in the SDK may contain private request data.
            return False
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
        if ack and ack["text"]:
            error = "" if _send(store, api, connection, ack) else SEND_ERROR


if __name__ == "__main__":
    state = Store(Path(sys.argv[1]))
    try:
        listen(state, int(sys.argv[2]), sys.argv[3])
    finally:
        state.close()
