"""One user-local, headless service. CLI, MCP and hooks are thin IPC clients."""

import hmac
import json
import os
import secrets
import socket
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

from .core import Store, RuntimeErrorBase, canonical, digest, require, require_private_location
from .platform_compat import (IS_POSIX, detached_popen_kwargs, is_lock_held,
                              lock_file_exclusive, reap_detached_process, safe_chmod,
                              terminate_process, unlock_file)
from . import __version__

MAX_FRAME = 256_000
REPO_AGENT_PROTOCOL = 2
_PASSIVE_OPERATIONS = frozenset({
    "health",
    "inbox-heartbeat",
    "inbox-status",
    "inbox-claim",
    "feishu-status",
    "relay-status",
    "notify-status",
})


def endpoint(home: Path) -> Path:
    home = home.expanduser().resolve()
    require_private_location(home)
    base = home / "ipc"
    if IS_POSIX:
        if len(str(base / "agent.sock").encode()) >= 100:
            base = Path(tempfile.gettempdir()) / ("llr-" + str(os.getuid()) + "-" + digest(str(home).encode())[:12])
        require(not base.is_symlink(), "IPC directory cannot be a symlink")
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        require(base.stat().st_uid == os.getuid(), "IPC directory has a different owner")
        safe_chmod(base, 0o700)
        return base / "agent.sock"
    require(not base.is_symlink(), "IPC directory cannot be a symlink")
    base.mkdir(parents=True, exist_ok=True)
    return base / "host.endpoint.json"


def raw_call(home: Path, request: Dict[str, Any], timeout: float = 120) -> Dict[str, Any]:
    if IS_POSIX:
        message = canonical(request).encode() + b"\n"
        require(len(message) <= MAX_FRAME, "IPC request exceeds 256000 bytes")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(timeout)
            connection.connect(str(endpoint(home)))
            connection.sendall(message)
            with connection.makefile("rb") as stream:
                response = stream.readline(8 * 1024 * 1024 + 1)
    else:
        ep = endpoint(home)
        if not ep.is_file():
            raise FileNotFoundError(str(ep))
        try:
            info = json.loads(ep.read_text(encoding="utf-8"))
            host = str(info["host"])
            port = int(info["port"])
            token = str(info["token"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ConnectionRefusedError("Invalid Windows IPC endpoint descriptor") from exc
        require(host == "127.0.0.1" and 0 < port < 65536 and len(token) >= 32,
                "Invalid Windows IPC endpoint descriptor")
        framed = dict(request)
        framed["auth_token"] = token
        message = canonical(framed).encode() + b"\n"
        require(len(message) <= MAX_FRAME, "IPC request exceeds 256000 bytes")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
            connection.settimeout(timeout)
            connection.connect((host, port))
            connection.sendall(message)
            with connection.makefile("rb") as stream:
                response = stream.readline(8 * 1024 * 1024 + 1)
    require(len(response) <= 8 * 1024 * 1024 and response.endswith(b"\n"), "Invalid/oversized IPC response")
    body = json.loads(response)
    if body.get("error"):
        raise RuntimeErrorBase(body["error"])
    return body["result"]


def _operation(method: str, payload: Dict[str, Any]) -> str:
    if method == "command":
        argv = payload.get("argv", [])
        # The bridge prepends its own home, even if the CLI also supplied one.
        index = 0
        while index < len(argv):
            arg = argv[index]
            if arg == "--home":
                index += 2
            elif isinstance(arg, str) and arg.startswith("--home="):
                index += 1
            else:
                return arg if isinstance(arg, str) else ""
    elif method == "mcp":
        if payload.get("method") == "tools/list":
            return "tools/list"
        params = payload.get("params")
        if payload.get("method") == "tools/call" and isinstance(params, dict):
            name = params.get("name")
            if isinstance(name, str) and name.startswith("local_repo_"):
                return name
    return ""


def _existing_host(home: Path, owner_lock: Path) -> Optional[Dict[str, Any]]:
    deadline = time.monotonic() + 8
    timeout = 2.0
    while True:
        try:
            return raw_call(home, {"method": "health"}, timeout=timeout)
        except OSError:
            # A transient health timeout is not permission to unlink a live socket.
            if not is_lock_held(owner_lock):
                return None
            if time.monotonic() >= deadline:
                raise RuntimeErrorBase(
                    "Existing Host still holds host-owner.lock but did not respond to health; "
                    "run 'llr host-stop' to recover"
                )
            timeout = 1.5
            time.sleep(0.1)


def ensure_host(home: Path, *, repo_agent: bool = False) -> Dict[str, Any]:
    home = home.expanduser().resolve()
    require_private_location(home)
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    owner_lock = home / "host-owner.lock"
    with (home / "host-start.lock").open("a+b") as lock:
        lock_file_exclusive(lock, blocking=True)
        try:
            health = _existing_host(home, owner_lock)
            if health is not None:
                if not repo_agent or health.get("repo_agent_protocol", 0) >= REPO_AGENT_PROTOCOL:
                    return health
                # Old hosts may have the same package version but lack the repo tools.
                # Graceful shutdown checks active clients too. Never force an upgrade.
                require(not health.get("mission_active"), "Wait for active learning before refreshing Host")
                stopped = raw_call(home, {"method": "shutdown"}, timeout=5)
                require(stopped.get("status") == "STOPPING", "Host declined protocol upgrade")
                deadline = time.monotonic() + 5
                while is_lock_held(owner_lock):
                    require(time.monotonic() < deadline, "Host is still shutting down. Retry later")
                    time.sleep(0.05)
            sock = endpoint(home)
            if sock.exists():
                try:
                    sock.unlink()
                except OSError:
                    pass
            env = dict(os.environ)
            root = str(Path(__file__).resolve().parents[1])
            env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
            with (home / "host.log").open("ab") as log:
                process = subprocess.Popen(
                    [sys.executable, "-m", "local_learning_runtime", "--home", str(home), "host-serve"],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env,
                    **detached_popen_kwargs())
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeErrorBase("Shared Host failed to start; inspect private host.log")
                try:
                    health = raw_call(home, {"method": "health"}, timeout=1)
                    reap_detached_process(process)
                    require(not repo_agent or health.get("repo_agent_protocol", 0) >= REPO_AGENT_PROTOCOL,
                            "Started Host lacks repository learning support. Check the runtime installation")
                    return health
                except (FileNotFoundError, ConnectionRefusedError, socket.timeout, OSError):
                    time.sleep(0.05)
            process.terminate()
            process.wait(timeout=5)
            raise RuntimeErrorBase("Shared Host did not become responsive within 10 seconds")
        finally:
            unlock_file(lock)


def call(home: Path, method: str, payload: Optional[Dict[str, Any]] = None) -> Any:
    operation = _operation(method, payload or {})
    ensure_host(home, repo_agent=operation == "tools/list" or operation.startswith(("repo-", "local_repo_")))
    return raw_call(home, {"method": method, "payload": payload or {}})


def dispatch_request(home: Path, request: Dict[str, Any]) -> Any:
    store = Store(home)
    try:
        payload = request.get("payload", {})
        if request["method"] == "command":
            from .cli import parser, dispatch
            try:
                args = parser().parse_args(payload["argv"])
            except SystemExit as exc:
                raise RuntimeErrorBase("Invalid proxied command arguments") from exc
            require(args.home.expanduser().resolve() == home.expanduser().resolve(), "IPC home mismatch")
            require(args.command not in ("host-serve", "host-stop", "host-status", "mcp"),
                    "Invalid proxied lifecycle command")
            if args.command == "hook":
                from .clients import hook
                return hook(store, args.client, args.event, payload["hook_input"],
                            defer_codex_wait=True)
            if args.command == "notify-config" and "webhook_stdin" in payload:
                args.webhook_value = payload["webhook_stdin"]
            if args.command == "relay-config" and "webhook_stdin" in payload:
                args.webhook_value = payload["webhook_stdin"]
            if args.command == "inbox-config" and "reader_stdin" in payload:
                args.reader_value = payload["reader_stdin"]
            if args.command == "feishu-config" and args.secret_stdin:
                args.secret = payload["feishu_secret"]
            if args.command == "feishu-reply":
                args.reply_payload = payload["feishu_reply"]
            if args.command == "relay-send" and "relay_input" in payload:
                args.relay_payload = payload["relay_input"]
            if args.command == "repo-submit" and "repo_input" in payload:
                args.repo_input = payload["repo_input"]
            if args.command == "notify":
                from .clients import codex_notify
                return codex_notify(store, json.loads(args.payload))
            return dispatch(store, args)
        if request["method"] == "mcp":
            from .mcp import respond
            return respond(store, payload)
        raise RuntimeErrorBase("Unknown Host method")
    finally:
        store.close()


_BaseAgentServer = (
    socketserver.ThreadingUnixStreamServer if IS_POSIX else socketserver.ThreadingTCPServer
)


class AgentServer(_BaseAgentServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, home: Path, idle_seconds: float = 600):
        self.home = home.expanduser().resolve()
        self.idle_seconds = idle_seconds
        self.last_used = time.monotonic()
        self.last_work_used = self.last_used
        self.last_dream_check = 0.0
        self.last_inbox_poll = 0.0
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.working = threading.Event()
        self.worker_iterations = 0
        self.mission_lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(16)
        self.active_lock = threading.Lock()
        self.active_requests = 0
        self.socket_path = endpoint(home)
        self.auth_token: Optional[str] = None
        if IS_POSIX:
            super().__init__(str(self.socket_path), AgentHandler)
            safe_chmod(self.socket_path, 0o600)
        else:
            self.auth_token = secrets.token_hex(32)
            super().__init__(("127.0.0.1", 0), AgentHandler)
            port = int(self.server_address[1])
            tmp_ep = self.socket_path.with_suffix(".tmp")
            tmp_ep.write_text(
                canonical({"host": "127.0.0.1", "port": port, "token": self.auth_token, "pid": os.getpid()}),
                encoding="utf-8",
            )
            os.replace(str(tmp_ep), str(self.socket_path))
        self.worker = threading.Thread(target=self.learning_worker, daemon=True)
        self.worker.start()

    def _file_sig(self, path: Path) -> Optional[tuple]:
        try:
            st = path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def learning_worker(self) -> None:
        from .feishu_ws import FeishuListener
        from .inbox import inbox_config_path, load_inbox_config, poll_proactive_inbox
        from .missions import expire_waiting, interrupt, tick
        from .notifier import evaluate_teams_network_gate

        db_path = self.home / "runtime.sqlite"
        inbox_path = self.home / "inbox.json"
        policy_path = self.home / "automation.json"
        store: Optional[Store] = None
        cached_inbox_sig: Optional[tuple] = None
        cached_inbox_cfg: Optional[Dict[str, Any]] = None
        cached_gate_sig: Optional[tuple] = None
        cached_gate_at = 0.0
        cached_gate: Dict[str, Any] = {"paused_private_network": False}
        wait_sec = min(0.5, max(0.05, self.idle_seconds))
        feishu = FeishuListener()

        try:
            while True:
                if self.stopping.is_set():
                    return
                self.wake.wait(wait_sec)
                woke_explicitly = self.wake.is_set()
                self.wake.clear()
                if self.stopping.is_set():
                    return
                if not db_path.exists():
                    self.stopping.set()
                    self.shutdown()
                    return
                self.worker_iterations += 1
                row = None
                try:
                    if store is None:
                        store = Store(self.home)
                    feishu_enabled = feishu.tick(store)
                    inbox_sig = self._file_sig(inbox_path)
                    if inbox_sig != cached_inbox_sig or woke_explicitly:
                        cached_inbox_sig = inbox_sig
                        cached_inbox_cfg = load_inbox_config(store) if inbox_sig is not None else None
                    inbox_cfg = cached_inbox_cfg
                    inbox_enabled = False
                    poll_every = 8
                    if inbox_cfg and inbox_cfg.get("enabled", True):
                        now_mono = time.monotonic()
                        policy_sig = self._file_sig(policy_path)
                        if (woke_explicitly or policy_sig != cached_gate_sig
                                or (now_mono - cached_gate_at) >= 15.0):
                            cached_gate_sig = policy_sig
                            cached_gate_at = now_mono
                            cached_gate = evaluate_teams_network_gate(store, inbox_cfg.get("reader_url"))
                        inbox_enabled = not cached_gate.get("paused_private_network", False)
                        if inbox_enabled:
                            poll_every = max(3, int(inbox_cfg.get("poll_seconds", 8)))
                            if now_mono - self.last_inbox_poll >= poll_every:
                                self.last_inbox_poll = now_mono
                                try:
                                    poll_proactive_inbox(store)
                                except (RuntimeErrorBase, OSError, ValueError):
                                    pass
                    expire_waiting(store)
                    row = store.db.execute("SELECT id FROM missions WHERE state='RUNNING' "
                                           "ORDER BY json_extract(body, '$.goal') = '', updated_at LIMIT 1").fetchone()
                    if row is not None:
                        self.working.set()
                        with self.mission_lock:
                            # A host agent may have just prepared the same checkpoint.
                            if not store.db.execute("SELECT 1 FROM missions WHERE id=? AND state='RUNNING'",
                                                    (row["id"],)).fetchone():
                                wait_sec = 0.05
                                continue
                            tick(store, row["id"])
                            from .notifier import maybe_notify_mission
                            maybe_notify_mission(store, row["id"])
                        now_mono = time.monotonic()
                        self.last_used = now_mono
                        self.last_work_used = now_mono
                        wait_sec = 0.05
                    else:
                        now_mono = time.monotonic()
                        work_idle = (now_mono - self.last_work_used) > self.idle_seconds
                        fully_idle = (now_mono - self.last_used) > self.idle_seconds
                        dream_cooldown = max(min(self.idle_seconds, 60.0), 0.1)
                        dream_due = work_idle and (
                            self.last_dream_check == 0.0
                            or (now_mono - self.last_dream_check) >= dream_cooldown
                        )
                        if fully_idle or dream_due:
                            with self.active_lock:
                                if self.active_requests > 0:
                                    wait_sec = 0.5
                                    continue
                            if dream_due:
                                self.working.set()
                                try:
                                    with self.mission_lock:
                                        from .dream import run_idle_dreams
                                        run_idle_dreams(store)
                                finally:
                                    self.last_dream_check = time.monotonic()
                                    self.working.clear()
                            if fully_idle:
                                if inbox_enabled or feishu_enabled:
                                    self.last_used = time.monotonic()
                                    wait_sec = min(2.0, float(poll_every))
                                    continue
                                with self.active_lock:
                                    if self.active_requests > 0 or (time.monotonic() - self.last_used) <= self.idle_seconds:
                                        wait_sec = 0.5
                                        continue
                                self.stopping.set()
                                self.shutdown()
                                return
                            wait_sec = min(5.0, dream_cooldown)
                        else:
                            remaining_dream = (
                                max(0.05, dream_cooldown - (now_mono - self.last_dream_check))
                                if work_idle
                                else max(0.05, self.idle_seconds - (now_mono - self.last_work_used))
                            )
                            remaining_shutdown = max(0.05, self.idle_seconds - (now_mono - self.last_used))
                            remaining_idle = min(remaining_dream, remaining_shutdown)
                            if inbox_enabled:
                                poll_rem = max(0.2, poll_every - (now_mono - self.last_inbox_poll))
                                wait_sec = min(2.0, poll_rem, remaining_idle)
                            else:
                                wait_sec = min(5.0, remaining_idle)
                except (RuntimeErrorBase, OSError, ValueError, sqlite3.Error) as exc:
                    # Only the exception type is logged; private content is kept in task records.
                    print("Learning worker blocked: " + type(exc).__name__, file=sys.stderr, flush=True)
                    if row is not None and store is not None:
                        try:
                            interrupt(store, row["id"])
                        except sqlite3.Error:
                            pass
                    if store is not None:
                        try:
                            store.close()
                        except sqlite3.Error:
                            pass
                        store = None
                    wait_sec = 1.0
                finally:
                    self.working.clear()
        finally:
            feishu.stop()
            if store is not None:
                try:
                    store.close()
                except sqlite3.Error:
                    pass

    def server_close(self) -> None:
        self.stopping.set()
        self.wake.set()
        if hasattr(self, "worker") and self.worker.is_alive() and threading.current_thread() is not self.worker:
            self.worker.join(timeout=3)
        super().server_close()
        path = self.socket_path
        if path.exists():
            try:
                path.unlink()
            except OSError:
                pass


class AgentHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        server = self.server
        shutdown_after_response = False
        if not server.slots.acquire(blocking=False):
            self.wfile.write(canonical({"error": "Host busy; retry a non-side-effect read later"}).encode() + b"\n")
            return
        with server.active_lock:
            server.active_requests += 1
        try:
            self.connection.settimeout(120)
            raw = self.rfile.readline(MAX_FRAME + 1)
            require(len(raw) <= MAX_FRAME and raw.endswith(b"\n"), "Malformed/oversized IPC request")
            request = json.loads(raw)
            if server.auth_token is not None:
                provided = request.get("auth_token")
                require(isinstance(provided, str) and hmac.compare_digest(provided, server.auth_token),
                        "Unauthorized IPC request")
            now_mono = time.monotonic()
            server.last_used = now_mono
            if request.get("method") == "health":
                result = {"status": "READY", "pid": os.getpid(), "state_home": str(server.home),
                          "version": __version__, "mission_active": server.working.is_set(),
                          "repo_agent_protocol": REPO_AGENT_PROTOCOL,
                          "worker_alive": server.worker.is_alive(),
                          "model_calls_by_health": 0}
            elif request.get("method") == "shutdown":
                require(not server.working.is_set(), "Pause active learning before stopping Host")
                with server.active_lock:
                    require(server.active_requests == 1, "Wait for active client operations before stopping Host")
                result = {"status": "STOPPING", "pid": os.getpid()}
                shutdown_after_response = True
            else:
                operation = _operation(request["method"], request.get("payload", {}))
                if operation not in _PASSIVE_OPERATIONS:
                    server.last_work_used = now_mono
                if operation in ("mission-tick", "repo-claim", "repo-submit", "local_repo_claim", "local_repo_submit"):
                    with server.mission_lock:
                        result = dispatch_request(server.home, request)
                else:
                    result = dispatch_request(server.home, request)
                if hasattr(server, "wake") and operation in (
                        "mission-control", "repo-learn", "repo-submit", "local_repo_submit",
                        "inbox-config", "teams-network", "feishu-config"):
                    server.wake.set()
            response = {"result": result}
        except (RuntimeErrorBase, OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
            response = {"error": str(exc)}
        finally:
            with server.active_lock:
                server.active_requests -= 1
            server.slots.release()
        raw_response = canonical(response).encode() + b"\n"
        if len(raw_response) > 8 * 1024 * 1024:
            raw_response = canonical({"error": "Host response too large; request paged memory"}).encode() + b"\n"
        self.wfile.write(raw_response)
        self.wfile.flush()
        if shutdown_after_response:
            threading.Thread(target=server.shutdown, daemon=True).start()


def serve_host(home: Path) -> None:
    home = home.expanduser().resolve()
    require_private_location(home)
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (home / "host-owner.lock").open("a+b") as owner:
        if not lock_file_exclusive(owner, blocking=False):
            raise RuntimeErrorBase("A Host already owns this state directory")
        try:
            store = Store(home)
            store.close()
            path = endpoint(home)
            if path.exists():
                try:
                    path.unlink()
                except OSError:
                    pass
            pid_file = home / "host.pid"
            pid_file.write_text(str(os.getpid()), encoding="utf-8")
            from .menubar import ensure_menubar_if_enabled
            ensure_menubar_if_enabled(home)
            server = AgentServer(home)
            try:
                server.serve_forever(poll_interval=0.1)
            finally:
                if pid_file.exists():
                    try:
                        pid_file.unlink()
                    except OSError:
                        pass
                server.server_close()
        finally:
            unlock_file(owner)


def _wait_process_exit(pid: Optional[int], timeout_ms: int = 3000) -> None:
    if not pid or pid <= 1 or IS_POSIX:
        return
    try:
        import ctypes
        SYNCHRONIZE = 0x00100000
        handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, int(pid))
        if handle:
            try:
                ctypes.windll.kernel32.WaitForSingleObject(handle, int(timeout_ms))
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
    except (AttributeError, OSError):
        pass


def _pid_looks_like_host(pid: int) -> bool:
    if pid <= 1 or pid == os.getpid():
        return False
    if not IS_POSIX:
        return True
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True, text=True, timeout=3, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    cmdline = proc.stdout.strip()
    return "local_learning_runtime" in cmdline and "host-serve" in cmdline


def stop_host(home: Path) -> Dict[str, Any]:
    resolved = home.expanduser().resolve()
    pid_file = resolved / "host.pid"
    owner_lock = resolved / "host-owner.lock"
    pid: Optional[int] = None
    if pid_file.is_file():
        try:
            pid = int(pid_file.read_text(encoding="utf-8-sig").strip())
        except (OSError, ValueError):
            pid = None
    try:
        result = raw_call(resolved, {"method": "shutdown"})
    except (FileNotFoundError, ConnectionRefusedError, OSError):
        if not is_lock_held(owner_lock):
            raise
        require(
            pid is not None and _pid_looks_like_host(pid),
            "Orphan Host holds host-owner.lock without a verifiable host-serve PID; stop it manually",
        )
        terminate_process(pid)
        result = {"status": "TERMINATED_ORPHAN", "pid": pid}
    deadline = time.monotonic() + 5
    with owner_lock.open("a+b") as owner:
        while time.monotonic() < deadline:
            if lock_file_exclusive(owner, blocking=False):
                unlock_file(owner)
                _wait_process_exit(pid, timeout_ms=2500)
                if result.get("status") == "TERMINATED_ORPHAN":
                    for stale in (endpoint(resolved), pid_file):
                        if stale.exists():
                            try:
                                stale.unlink()
                            except OSError:
                                pass
                return result
            time.sleep(0.02)
    raise RuntimeErrorBase("Host shutdown did not complete within 5 seconds")
