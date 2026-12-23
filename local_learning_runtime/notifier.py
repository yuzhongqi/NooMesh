"""Privacy-safe Teams Workflows webhook notifier for turn and mission completion."""

import ipaddress
import json
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

from .core import RuntimeErrorBase, Store, canonical, digest, now, require
from .gateway_transport import NoRedirect
from .learning import privacy_key
from .lifecycle import parsed
from .platform_compat import detached_popen_kwargs, reap_detached_process, safe_chmod
from .privacy import sanitize

ALLOWED_WEBHOOK_SUFFIXES = (
    ".logic.azure.com",
    ".api.powerplatform.com",
    ".powerautomate.com",
    ".webhook.office.com",
)


def _detect_windows_presence(away_idle_seconds: int) -> Dict[str, Any]:
    """Check Windows screen-lock state and HID idle seconds via Win32 user32/kernel32."""
    import ctypes

    class _LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    screen_locked = False
    hid_idle_seconds: Optional[float] = None
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if user32.GetLastInputInfo(ctypes.byref(lii)):
            tick = int(kernel32.GetTickCount()) & 0xFFFFFFFF
            elapsed_ms = (tick - (int(lii.dwTime) & 0xFFFFFFFF)) & 0xFFFFFFFF
            hid_idle_seconds = elapsed_ms / 1000.0
        DESKTOP_SWITCHDESKTOP = 0x0100
        hdesk = user32.OpenInputDesktop(0, False, DESKTOP_SWITCHDESKTOP)
        if hdesk:
            try:
                if not user32.SwitchDesktop(hdesk):
                    screen_locked = True
            finally:
                user32.CloseDesktop(hdesk)
        else:
            screen_locked = True
    except (AttributeError, OSError, ValueError):
        return {
            "supported": False,
            "screen_locked": False,
            "hid_idle_seconds": None,
            "away_idle_seconds": away_idle_seconds,
            "user_away": True,
        }
    user_away = bool(screen_locked) or (
        hid_idle_seconds is not None and hid_idle_seconds >= away_idle_seconds
    )
    return {
        "supported": True,
        "screen_locked": screen_locked,
        "hid_idle_seconds": round(hid_idle_seconds, 1) if hid_idle_seconds is not None else None,
        "away_idle_seconds": away_idle_seconds,
        "user_away": user_away,
    }


def detect_user_presence(away_idle_seconds: int = 60) -> Dict[str, Any]:
    """Check macOS (ioreg) or Windows (Win32) screen-lock state and HID idle seconds."""
    if sys.platform == "win32":
        return _detect_windows_presence(away_idle_seconds)
    ioreg = "/usr/sbin/ioreg"
    if sys.platform != "darwin" or not os.path.isfile(ioreg):
        return {
            "supported": False,
            "screen_locked": False,
            "hid_idle_seconds": None,
            "away_idle_seconds": away_idle_seconds,
            "user_away": True,
        }
    screen_locked = False
    hid_idle_seconds: Optional[float] = None
    try:
        root_raw = subprocess.run(
            [ioreg, "-n", "Root", "-d1", "-a"],
            capture_output=True, timeout=3, check=False,
        ).stdout
        if root_raw:
            root_plist = plistlib.loads(root_raw)
            users = root_plist.get("IOConsoleUsers") or []
            screen_locked = bool(root_plist.get("IOConsoleLocked")) or any(
                bool(u.get("CGSSessionScreenIsLocked")) or u.get("kCGSSessionOnConsoleKey") is False
                for u in users if isinstance(u, dict)
            )
    except (OSError, subprocess.SubprocessError, plistlib.InvalidFileException, ValueError):
        pass
    try:
        hid_out = subprocess.run(
            [ioreg, "-c", "IOHIDSystem", "-d", "4"],
            capture_output=True, text=True, timeout=3, check=False,
        ).stdout
        match = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', hid_out)
        if match:
            hid_idle_seconds = int(match.group(1)) / 1_000_000_000.0
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    user_away = bool(screen_locked) or (
        hid_idle_seconds is not None and hid_idle_seconds >= away_idle_seconds
    )
    return {
        "supported": True,
        "screen_locked": screen_locked,
        "hid_idle_seconds": round(hid_idle_seconds, 1) if hid_idle_seconds is not None else None,
        "away_idle_seconds": away_idle_seconds,
        "user_away": user_away,
    }


def detect_local_network() -> Dict[str, Any]:
    """Inspect primary outbound IPv4 address locally (zero wire packets) to detect NAT/private LAN."""
    local_ip: Optional[str] = None
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 80))
            local_ip = sock.getsockname()[0]
    except OSError:
        local_ip = None
    has_public_ip = False
    if local_ip:
        try:
            has_public_ip = bool(ipaddress.ip_address(local_ip).is_global)
        except ValueError:
            has_public_ip = False
    return {
        "local_ip": local_ip,
        "has_public_ip": has_public_ip,
        "is_private_lan": not has_public_ip,
    }


def is_loopback_webhook(url: Optional[str]) -> bool:
    if not isinstance(url, str) or not url.strip():
        return False
    host = (urllib.parse.urlparse(url.strip()).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def load_teams_network_override(store: Store) -> bool:
    policy_path = store.home / "automation.json"
    if not policy_path.is_file():
        return False
    try:
        data = json.loads(policy_path.read_text(encoding="utf-8"))
        return bool(isinstance(data, dict) and data.get("teams_allow_private_network", False))
    except (OSError, ValueError):
        return False


def evaluate_teams_network_gate(store: Store, target_url: Optional[str] = None) -> Dict[str, Any]:
    net = detect_local_network()
    allow_private = load_teams_network_override(store)
    if is_loopback_webhook(target_url):
        paused = False
    else:
        paused = (not net["has_public_ip"]) and (not allow_private)
    ip_label = net["local_ip"] or "无直连公网地址"
    reason = (
        f"检测到本机处于家庭/路由器内网（当前 IP: {ip_label}，无公网 IP）："
        "手机在 Teams 发消息时微软云端无法主动推送到本机，只能靠电脑短连接高频反向轮询 "
        "Power Platform（强制走企业 VPN Private 隧道），全天空转新建上万次连接，叠加晚高峰或大流量下载时极易造成隧道拥塞与断连，"
        "因此内网环境下默认自动关闭全部 Teams 消息收发。"
    ) if paused else ""
    return {
        "has_public_ip": net["has_public_ip"],
        "local_ip": net["local_ip"],
        "allow_private_network": allow_private,
        "paused_private_network": paused,
        "reason": reason,
    }


def configure_teams_network(store: Store, allow_private_network: Optional[bool],
                            approve: bool) -> Dict[str, Any]:
    if allow_private_network is None:
        return evaluate_teams_network_gate(store)
    require(approve, "Explicit approval required to update Teams private-network policy")
    policy_path = store.home / "automation.json"
    data = json.loads(policy_path.read_text(encoding="utf-8")) if policy_path.is_file() else {}
    if not isinstance(data, dict):
        data = {}
    data["teams_allow_private_network"] = bool(allow_private_network)
    policy_path.write_text(canonical(data), encoding="utf-8")
    safe_chmod(policy_path, 0o600)
    return evaluate_teams_network_gate(store)


def validate_webhook_url(url: str) -> Dict[str, str]:
    require(isinstance(url, str) and 16 <= len(url.strip()) <= 4000,
            "Webhook URL must be a bounded string")
    cleaned = url.strip()
    parsed_url = urllib.parse.urlparse(cleaned)
    host = (parsed_url.hostname or "").lower()
    require(bool(host) and not parsed_url.username and not parsed_url.password,
            "Webhook URL cannot embed credentials")
    if parsed_url.scheme == "http":
        require(host in ("127.0.0.1", "localhost"),
                "Plain HTTP webhook is restricted to localhost/127.0.0.1 testing")
    else:
        require(parsed_url.scheme == "https", "Teams Workflows webhook must use HTTPS")
        require(any(host.endswith(suffix) for suffix in ALLOWED_WEBHOOK_SUFFIXES),
                "Webhook host must be an official Microsoft Workflows/PowerPlatform/Office domain")
    masked = f"{parsed_url.scheme}://{host}{parsed_url.path[:32]}...[REDACTED]"
    return {"url": cleaned, "host": host, "masked_url": masked}


def config_path(store: Store) -> Path:
    return store.home / "notifier.json"


def load_notifier_config(store: Store) -> Optional[Dict[str, Any]]:
    path = config_path(store)
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data.get("webhook_url"):
        return None
    return data


def default_machine_name() -> str:
    try:
        host = socket.gethostname().split(".")[0].strip()
    except OSError:
        host = ""
    return (host or "mac")[:32]


def configure_notifier(store: Store, approve: bool,
                       webhook_url: Optional[str] = None,
                       min_duration_seconds: Optional[int] = None,
                       enabled: Optional[bool] = None,
                       include_unregistered: Optional[bool] = None,
                       away_only: Optional[bool] = None,
                       away_idle_seconds: Optional[int] = None,
                       machine_name: Optional[str] = None) -> Dict[str, Any]:
    require(approve, "Explicit approval required to configure external webhook notifications")
    existing = load_notifier_config(store) or {}
    final_url = webhook_url.strip() if isinstance(webhook_url, str) and webhook_url.strip() else existing.get("webhook_url")
    require(bool(final_url), "Supply a Teams Workflows webhook URL (--webhook-file, --webhook-stdin, or LLR_TEAMS_WEBHOOK_URL)")
    checked = validate_webhook_url(final_url)
    duration = (min_duration_seconds if min_duration_seconds is not None
                else existing.get("min_duration_seconds", 30))
    require(type(duration) is int and 0 <= duration <= 86400,
            "min_duration_seconds must be 0-86400")
    idle_sec = (away_idle_seconds if away_idle_seconds is not None
                else existing.get("away_idle_seconds", 60))
    require(type(idle_sec) is int and 5 <= idle_sec <= 86400,
            "away_idle_seconds must be 5-86400")
    raw_machine = (machine_name.strip() if isinstance(machine_name, str) and machine_name.strip()
                   else existing.get("machine_name") or default_machine_name())
    safe_machine = sanitize(raw_machine[:32], privacy_key(store))[0]
    require(bool(safe_machine), "machine_name must be nonempty")
    is_enabled = enabled if enabled is not None else existing.get("enabled", True)
    unregistered = (include_unregistered if include_unregistered is not None
                    else existing.get("include_unregistered", True))
    is_away_only = away_only if away_only is not None else existing.get("away_only", False)
    record = {
        "schema": "llr.notifier.v1",
        "kind": "teams_workflows",
        "enabled": bool(is_enabled),
        "machine_name": safe_machine,
        "webhook_url": checked["url"],
        "host": checked["host"],
        "masked_url": checked["masked_url"],
        "min_duration_seconds": duration,
        "include_unregistered": bool(unregistered),
        "away_only": bool(is_away_only),
        "away_idle_seconds": idle_sec,
        "updated_at": now(),
    }
    target = config_path(store)
    target.write_text(canonical(record), encoding="utf-8")
    safe_chmod(target, 0o600)
    return notifier_status(store)


def notifier_status(store: Store) -> Dict[str, Any]:
    cfg = load_notifier_config(store)
    last = store.db.execute(
        "SELECT event,body,created_at FROM client_receipts WHERE client='teams-webhook' "
        "ORDER BY created_at DESC LIMIT 1").fetchone()
    last_delivery = None
    if last is not None:
        parsed_body = json.loads(last["body"])
        last_delivery = {
            "event": last["event"],
            "created_at": last["created_at"],
            "http_status": parsed_body.get("http_status"),
            "workspace": parsed_body.get("workspace"),
        }
    if not cfg:
        gate = evaluate_teams_network_gate(store)
        return {"configured": False, "enabled": False,
                "paused_private_network": False,
                "allow_private_network": gate["allow_private_network"],
                "local_ip": gate["local_ip"],
                "machine_name": default_machine_name(), "last_delivery": last_delivery}
    cfg_enabled = bool(cfg.get("enabled", False))
    gate = evaluate_teams_network_gate(store, cfg.get("webhook_url"))
    paused = bool(cfg_enabled and gate["paused_private_network"])
    return {
        "configured": True,
        "kind": cfg.get("kind", "teams_workflows"),
        "enabled": bool(cfg_enabled and not paused),
        "configured_enabled": cfg_enabled,
        "paused_private_network": paused,
        "allow_private_network": gate["allow_private_network"],
        "local_ip": gate["local_ip"],
        "pause_reason": gate["reason"] if paused else "",
        "machine_name": cfg.get("machine_name") or default_machine_name(),
        "host": cfg.get("host"),
        "masked_url": cfg.get("masked_url"),
        "min_duration_seconds": cfg.get("min_duration_seconds", 30),
        "include_unregistered": bool(cfg.get("include_unregistered", True)),
        "away_only": bool(cfg.get("away_only", False)),
        "away_idle_seconds": int(cfg.get("away_idle_seconds", 60)),
        "updated_at": cfg.get("updated_at"),
        "last_delivery": last_delivery,
    }


def format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    if total < 60:
        return f"{total}s"
    minutes, rem = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {rem}s"
    hours, mins = divmod(minutes, 60)
    return f"{hours}h {mins}m"


def build_teams_payload(store: Store, client: str, workspace: Optional[str],
                        duration_seconds: float, task_state: str,
                        title: str, event_kind: str = "turn_completed") -> Dict[str, Any]:
    key = privacy_key(store)
    safe_ws = sanitize((workspace or "unregistered-cwd")[:80], key)[0]
    safe_title = sanitize((title or "Coding session task")[:90], key)[0]
    safe_state = sanitize(str(task_state)[:40], key)[0]
    client_label = {
        "copilot": "VS Code Copilot",
        "vscode-local": "VS Code",
        "codex": "Codex",
        "codex-hooks": "Codex",
        "mission": "LLR Mission",
        "manual-test": "LLR Notify Test",
    }.get(client, str(client)[:32])
    cfg = load_notifier_config(store) or {}
    machine_label = sanitize((cfg.get("machine_name") or default_machine_name())[:32], key)[0]
    duration_text = format_duration(duration_seconds)
    heading = f"[{machine_label} · {client_label}] Task finished ({duration_text}) · {safe_ws}"
    facts = [
        {"title": "Machine", "value": machine_label},
        {"title": "Client", "value": client_label},
        {"title": "Workspace", "value": safe_ws},
        {"title": "Duration", "value": duration_text},
        {"title": "State", "value": safe_state},
    ]
    card = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": [
            {"type": "TextBlock", "text": heading, "weight": "Bolder",
             "size": "Medium", "wrap": True},
            {"type": "FactSet", "facts": facts},
            {"type": "TextBlock", "text": safe_title, "wrap": True, "isSubtle": True},
        ],
    }
    return {
        "type": "message",
        "text": f"{heading} — {safe_title}",
        "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "contentUrl": None,
            "content": card,
        }],
        "llr": {
            "schema": "llr.notification.v1",
            "event": event_kind,
            "machine": machine_label,
            "client": client_label,
            "workspace": safe_ws,
            "duration_seconds": round(duration_seconds, 1),
            "duration_text": duration_text,
            "state": safe_state,
            "summary": safe_title,
        },
    }


def _acquire_flow_bearer_token() -> str:
    az_bin = shutil.which("az")
    if not az_bin:
        for candidate in ("/opt/homebrew/bin/az", "/usr/local/bin/az"):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                az_bin = candidate
                break
    require(bool(az_bin), "Azure CLI ('az') required for tenant-authenticated Teams Workflows webhook")
    completed = subprocess.run(
        [az_bin, "account", "get-access-token",
         "--resource", "https://service.flow.microsoft.com/",
         "--query", "accessToken", "-o", "tsv"],
        capture_output=True, text=True, timeout=8,
    )
    token = completed.stdout.strip()
    require(completed.returncode == 0 and bool(token) and " " not in token,
            "Failed to acquire Power Automate Entra ID token via 'az account get-access-token'")
    return token


def _deliver_sync(store: Store, payload: Dict[str, Any], timeout: float = 5.0) -> Dict[str, Any]:
    cfg = load_notifier_config(store)
    require(cfg is not None and cfg.get("enabled") is True, "Teams notifier is not enabled")
    checked = validate_webhook_url(cfg["webhook_url"])
    raw = canonical(payload).encode("utf-8")
    require(len(raw) <= 16_000, "Notification payload exceeds 16000 bytes")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    parsed_url = urllib.parse.urlparse(checked["url"])
    if parsed_url.scheme == "https" and "sig=" not in parsed_url.query:
        headers["Authorization"] = "Bearer " + _acquire_flow_bearer_token()
    req = urllib.request.Request(
        checked["url"], data=raw,
        headers=headers,
        method="POST",
    )
    http_status = 0
    ok = False
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=timeout) as resp:
            http_status = int(getattr(resp, "status", None) or resp.getcode())
            resp.read(4096)
        ok = 200 <= http_status < 300
    except urllib.error.HTTPError as exc:
        http_status = int(exc.code)
        ok = False
    except (OSError, RuntimeErrorBase, ValueError):
        http_status = 0
        ok = False
    ws = payload.get("llr", {}).get("workspace")
    ws_ref = ws if ws and store.db.execute("SELECT 1 FROM workspaces WHERE id=?", (ws,)).fetchone() else None
    receipt = {
        "event": "notificationSent" if ok else "notificationFailed",
        "http_status": http_status,
        "workspace": ws_ref,
        "duration_seconds": payload.get("llr", {}).get("duration_seconds"),
    }
    ts = now()
    with store.transaction():
        store.db.execute(
            "INSERT OR IGNORE INTO client_receipts VALUES (?,?,?,?,?,?,?)",
            (digest(canonical(["teams-webhook", ts, receipt]).encode()),
             "teams-webhook", "teams-webhook", receipt["event"], ws_ref,
             canonical(receipt), ts))
    require(ok, f"Teams webhook delivery failed (HTTP {http_status})")
    return {"status": "SENT", "http_status": http_status, "masked_url": checked["masked_url"]}


def dispatch_background(home: Path, payload: Dict[str, Any]) -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1]) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.Popen(
        [sys.executable, "-m", "local_learning_runtime.notifier", str(home)],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=env, **detached_popen_kwargs(),
    )
    if proc.stdin is not None:
        try:
            proc.stdin.write(canonical(payload).encode("utf-8"))
            proc.stdin.close()
        except OSError:
            pass
    reap_detached_process(proc)


def maybe_notify_turn_end(store: Store, client: str, session: str,
                          workspace: Optional[str], sync: bool = False) -> Dict[str, Any]:
    if client in ("copilot", "codex", "codex-hooks"):
        from .relay import load_relay_config
        relay_cfg = load_relay_config(store)
        if relay_cfg and relay_cfg.get("enabled", True) and relay_cfg.get("auto_on_stop", True):
            relay_gate = evaluate_teams_network_gate(store, relay_cfg.get("webhook_url"))
            if (not relay_gate["paused_private_network"]
                    and store.db.execute("SELECT 1 FROM state WHERE key=?",
                                         ("relay_session:" + session[:64],)).fetchone()):
                return {"status": "DELEGATED_TO_INTERACTIVE_RELAY"}
    cfg = load_notifier_config(store)
    if not cfg or not cfg.get("enabled", False):
        return {"status": "DISABLED"}
    gate = evaluate_teams_network_gate(store, cfg.get("webhook_url"))
    if gate["paused_private_network"]:
        return {"status": "PAUSED_PRIVATE_NETWORK", "local_ip": gate["local_ip"], "reason": gate["reason"]}
    presence = None
    if cfg.get("away_only", False):
        presence = detect_user_presence(int(cfg.get("away_idle_seconds", 60)))
        if not presence["user_away"]:
            return {"status": "SKIPPED_USER_AT_COMPUTER", "presence": presence}
    if not workspace and not cfg.get("include_unregistered", True):
        return {"status": "SKIPPED_UNREGISTERED"}
    start_row = store.db.execute(
        "SELECT id,body,created_at FROM client_receipts WHERE session=? "
        "AND event IN ('userPromptSubmitted','sessionStart') "
        "ORDER BY created_at DESC LIMIT 1", (session,)).fetchone()
    clock = parsed(now())
    started_at = parsed(start_row["created_at"]) if start_row else None
    duration = max(0.0, (clock - started_at).total_seconds()) if (clock and started_at) else 0.0
    start_meta = json.loads(start_row["body"]) if start_row else {}
    if start_meta.get("gated") in ("alias_irrelevant", "unknown_workspace", "ambiguous"):
        workspace = None
        if not cfg.get("include_unregistered", True):
            return {"status": "SKIPPED_UNREGISTERED"}
    task_row = store.db.execute(
        "SELECT title,state,updated_at FROM task_runs WHERE session=? ORDER BY updated_at DESC LIMIT 1",
        (session,)).fetchone()
    task_updated = parsed(task_row["updated_at"]) if task_row else None
    current_task = task_row if (task_row and (not started_at or (task_updated and task_updated >= started_at))) else None
    title = (current_task["title"] if current_task
             else start_meta.get("prompt_summary") or f"Session {session[:12]}")
    state = current_task["state"] if current_task else "COMPLETED"
    min_dur = int(cfg.get("min_duration_seconds", 30))
    screen_locked = bool(presence and presence.get("screen_locked"))
    if duration < min_dur and state != "FAIL" and not screen_locked:
        return {"status": "SKIPPED_SHORT_TURN", "duration_seconds": round(duration, 1)}
    dedup_key = "notified:" + (start_row["id"] if start_row else digest(
        canonical([session, now()[:16]]).encode()))
    with store.transaction():
        if store.db.execute("SELECT 1 FROM state WHERE key=?", (dedup_key,)).fetchone():
            return {"status": "ALREADY_NOTIFIED"}
        store.db.execute("INSERT INTO state VALUES (?,?)", (dedup_key, now()))
        store.db.execute(
            "DELETE FROM state WHERE key LIKE 'notified:%' AND key NOT IN "
            "(SELECT key FROM state WHERE key LIKE 'notified:%' ORDER BY value DESC LIMIT 256)")
    payload = build_teams_payload(store, client, workspace, duration, state, title, "turn_completed")
    if sync:
        return _deliver_sync(store, payload)
    dispatch_background(store.home, payload)
    return {"status": "DISPATCHED", "duration_seconds": round(duration, 1)}


def maybe_notify_mission(store: Store, mission_id: str, sync: bool = False) -> Dict[str, Any]:
    cfg = load_notifier_config(store)
    if not cfg or not cfg.get("enabled", False):
        return {"status": "DISABLED"}
    gate = evaluate_teams_network_gate(store, cfg.get("webhook_url"))
    if gate["paused_private_network"]:
        return {"status": "PAUSED_PRIVATE_NETWORK", "local_ip": gate["local_ip"], "reason": gate["reason"]}
    row = store.db.execute("SELECT workspace,state,body FROM missions WHERE id=?",
                           (mission_id,)).fetchone()
    if row is None or row["state"] not in ("COMPLETED", "PARTIAL", "BUDGET_EXHAUSTED", "WAITING_USER"):
        return {"status": "NOT_TERMINAL"}
    spec = json.loads(row["body"])
    dedup_key = "notified:mission:" + digest(canonical([mission_id, row["state"]]).encode())
    with store.transaction():
        if store.db.execute("SELECT 1 FROM state WHERE key=?", (dedup_key,)).fetchone():
            return {"status": "ALREADY_NOTIFIED"}
        store.db.execute("INSERT INTO state VALUES (?,?)", (dedup_key, now()))
    payload = build_teams_payload(
        store, "mission", row["workspace"], float(spec.get("active_seconds", 0.0)),
        row["state"], spec.get("goal", mission_id), "mission_" + row["state"].lower())
    if sync:
        return _deliver_sync(store, payload)
    dispatch_background(store.home, payload)
    return {"status": "DISPATCHED", "state": row["state"]}


def send_test_notification(store: Store, approve: bool) -> Dict[str, Any]:
    require(approve, "Explicit approval required to send a live test notification")
    payload = build_teams_payload(
        store, "manual-test", None, 42.0, "READY",
        "NooMesh Teams Workflows notification is connected.", "test_ping")
    return _deliver_sync(store, payload, timeout=8.0)


def main() -> None:
    require(len(sys.argv) == 2, "Expected state home path")
    home = Path(sys.argv[1]).expanduser().resolve()
    raw = sys.stdin.buffer.read(32_001)
    require(len(raw) <= 32_000, "Oversized notification payload")
    payload = json.loads(raw)
    store = Store(home)
    try:
        _deliver_sync(store, payload, timeout=5.0)
    finally:
        store.close()


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        raise SystemExit(1)
