"""Local-only Feishu device authorization for the menu bar's Scan button."""

import contextlib
import queue
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .core import RuntimeErrorBase, Store, canonical, require
from .feishu import feishu_status, save_registration
from .feishu_sdk import activate_sdk, ensure_sdk, sdk_available
from .host import ensure_host
from .platform_compat import lock_file_exclusive, unlock_file


# Each Mac gets its own bot and long connection. Do not reuse a bot from a
# different machine or switch to the SDK's broader default permission preset.
_ADDONS = {
    "preset": False,
    "scopes": {"tenant": ["im:message.p2p_msg:readonly", "im:message:send_as_bot"]},
    "events": {"items": {"tenant": ["im.message.receive_v1"]}},
    "callbacks": {"items": ["card.action.trigger"]},
}
_EXPIRED = "二维码已过期，请重新扫码。"
_NETWORK = "未能连接飞书，请检查网络后重试。"


def _register(emit) -> dict:
    import lark_oapi as lark

    events = queue.Queue()
    cancel = threading.Event()

    def run():
        try:
            result = lark.register_app(
                on_qr_code=lambda info: events.put(("qr", info)), cancel_event=cancel,
                source="noomesh", create_only=True, addons=_ADDONS,
                app_preset={"name": "NooMesh", "desc": "在飞书私聊中连接自己的 Mac 会话"})
            events.put(("result", result))
        except Exception as exc:
            # SDK errors and network locations can include temporary credentials.
            code = getattr(exc, "code", "")
            events.put(("error", {"access_denied": "已取消授权，可重新扫码。",
                                  "expired_token": _EXPIRED}.get(str(code), _NETWORK)))

    # The SDK makes blocking requests. Enforce separate deadlines for obtaining
    # the URL and waiting for phone confirmation, without locking the shared Host.
    threading.Thread(target=run, daemon=True).start()
    expires = 0
    try:
        while True:
            try:
                kind, value = events.get(timeout=max(0, expires - time.time()) if expires else 45)
            except queue.Empty:
                raise RuntimeErrorBase(_EXPIRED if expires else _NETWORK) from None
            if kind == "error":
                raise RuntimeErrorBase(value)
            if kind == "result":
                require(expires and time.time() < expires, _EXPIRED)
                require(isinstance(value, dict), _NETWORK)
                return value
            url, ttl = value["url"], value["expire_in"]
            parsed = urlsplit(url)
            require(not expires and type(ttl) is int and ttl > 0 and len(url) <= 2200
                    and parsed.scheme == "https" and parsed.netloc in ("open.feishu.cn", "accounts.feishu.cn")
                    and not parsed.fragment and not set(parse_qs(parsed.query)) &
                    {"access_token", "client_secret", "device_code", "refresh_token"}, _NETWORK)
            expires = int(time.time()) + min(ttl, 600)
            emit("waiting", url=url, expires_at=expires)
    finally:
        cancel.set()


def install(home: Path, approve: bool) -> dict:
    require(approve, "需要确认后才能安装飞书组件。")
    with contextlib.closing(Store(home)) as store:
        ensure_sdk(store.home)
        state = feishu_status(store)
        if state["enabled"]:
            ensure_host(store.home)
        return state


def connect(home: Path, approve: bool) -> int:
    """Stream progress to the parent only. No QR URL in snapshot, argv, IPC or files."""
    output = sys.stdout

    def emit(status: str, **values):
        print(canonical(dict(status=status, **values)), file=output, flush=True)

    try:
        require(approve, "请在本机点击扫码连接飞书。")
        emit("preparing")
        with contextlib.closing(Store(home)) as store, (store.home / "feishu-connect.lock").open("a+b") as lock:
            require(lock_file_exclusive(lock, blocking=False), "扫码连接已在进行中，请返回原窗口。")
            try:
                require(not (store.home / "feishu.json").exists(), "这台 Mac 已配置机器人，已保留原有连接。")
                if not sdk_available(store.home):
                    emit("installing")
                ensure_sdk(store.home)
                activate_sdk(store.home)
                emit("preparing")
                # Keep all third-party diagnostics out of the JSON stream.
                with contextlib.redirect_stdout(None), contextlib.redirect_stderr(None):
                    credentials = _register(emit)
                has_owner = save_registration(store, credentials)
                try:
                    ensure_host(store.home)
                except (OSError, RuntimeErrorBase):
                    emit("error", message="应用已保存。请重启 NooMesh 恢复飞书连接。")
                    return 1
                message = ("扫码成功，请用扫码账号私聊新机器人。" if has_owner else
                           "飞书未提供扫码账号，请在本机生成配对码。")
                emit("connected", message=message)
            finally:
                unlock_file(lock)
        return 0
    except RuntimeErrorBase as exc:
        emit("error", message=str(exc))
    except Exception:
        emit("error", message=_NETWORK)
    return 1
