"""Deliver a Feishu request to an exact Codex thread or start a dedicated chat."""

import json
import os
import shutil
import signal
import subprocess
import threading
from pathlib import Path
from typing import Callable, Optional
from uuid import UUID


_TIMEOUT_SECONDS = 1200
_MAX_FRAME = 8 * 1024 * 1024
_FAILED = "Codex 未完成，请在电脑上检查会话状态。"
_NO_THREAD = "Codex 未完成，无法确认原会话、工作目录或权限。"
_TIMED_OUT = "Codex 未完成，等待超时，请在电脑上确认进度后再试。"


def _binary() -> Optional[str]:
    # A GUI-launched host may lack the PATH added by the desktop client.
    for name in (shutil.which("codex"),
                 "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
                 "/Applications/Codex.app/Contents/Resources/codex",
                 "/opt/homebrew/bin/codex", "/usr/local/bin/codex"):
        if name and Path(name).is_absolute() and Path(name).is_file() and os.access(name, os.X_OK):
            return name
    return None


def _empty_directory(cwd: Path) -> bool:
    # An empty subdirectory of a checkout still inherits that project.
    return (cwd != cwd.parent and not any(cwd.iterdir()) and
            not any((parent / ".git").exists() for parent in cwd.parents))


def _sandbox(response: dict, session: str, cwd: Path) -> Optional[dict]:
    thread = response.get("thread")
    if not isinstance(thread, dict) or thread.get("id") != session:
        return None
    for directory in (response.get("cwd"), thread.get("cwd", response.get("cwd"))):
        if not isinstance(directory, str) or not Path(directory).is_absolute() or Path(directory).resolve() != cwd:
            return None
    if thread.get("status") != {"type": "idle"}:
        return None
    policy = response.get("sandbox")
    mode = policy.get("type") if isinstance(policy, dict) else None
    if mode == "readOnly":
        return {"type": "readOnly", "networkAccess": False}
    if mode in ("workspaceWrite", "dangerFullAccess") and cwd != cwd.parent:
        return {"type": "workspaceWrite", "writableRoots": [], "networkAccess": False,
                "excludeSlashTmp": True, "excludeTmpdirEnvVar": True}
    return None


def _deny(request: dict) -> dict:
    method = request["method"]
    if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
        result = {"decision": "decline"}
    elif method in ("applyPatchApproval", "execCommandApproval"):
        result = {"decision": "abort"}
    elif method == "item/permissions/requestApproval":
        result = {"permissions": {}, "scope": "turn"}
    elif method == "mcpServer/elicitation/request":
        result = {"action": "decline", "content": None}
    else:
        return {"id": request["id"], "error": {"code": -32601, "message": "Unsupported request"}}
    return {"id": request["id"], "result": result}


def _final_text(item: dict) -> str:
    if item.get("type") != "agentMessage" or item.get("phase") not in (None, "final_answer") or item.get("delivery"):
        return ""
    moderation = item.get("moderation") or {}
    if moderation.get("moderated") or (moderation.get("display") or {}).get("mode") in ("hide", "block"):
        return ""
    text = item.get("text")
    return text.strip() if isinstance(text, str) else ""


def _exchange(proc: subprocess.Popen, session: Optional[str], cwd: Path, prompt: str,
              on_started: Optional[Callable[[str], None]]) -> str:
    def send(message: dict) -> None:
        proc.stdin.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
        proc.stdin.flush()

    def receive() -> dict:
        while True:
            line = proc.stdout.readline(_MAX_FRAME + 1)
            if len(line) > _MAX_FRAME or not line.endswith(b"\n"):
                raise ValueError("Invalid frame")
            message = json.loads(line)
            if not isinstance(message, dict):
                raise ValueError("Invalid response")
            # Bidirectional RPC allows server requests to reuse our request IDs.
            if "id" in message and "method" in message:
                send(_deny(message))
                continue
            return message

    def request(number: int, method: str, params: dict) -> dict:
        send({"id": number, "method": method, "params": params})
        while True:
            message = receive()
            if "id" not in message:
                continue
            result = message.get("result")
            if message["id"] != number or not isinstance(result, dict) or "error" in message:
                raise ValueError("RPC failed")
            return result

    request(1, "initialize", {"clientInfo": {"name": "noomesh_feishu", "version": "1.0"}})
    send({"method": "initialized", "params": {}})
    creating = session is None
    if creating:
        response = request(2, "thread/start", {
            "cwd": str(cwd), "ephemeral": False, "approvalsReviewer": "user"})
        thread = response["thread"]
        session = thread.get("id")
        if (not isinstance(session, str) or str(UUID(session)) != session or
                thread.get("ephemeral") is not False or thread.get("turns") or
                thread.get("forkedFromId") or thread.get("parentThreadId") or
                thread.get("gitInfo") or not _empty_directory(cwd)):
            return _NO_THREAD
    else:
        response = request(2, "thread/resume", {"threadId": session, "excludeTurns": True})
    sandbox = _sandbox(response, session, cwd)
    if sandbox is None:
        return _NO_THREAD
    # Inherit approvalPolicy. Require manual review so an automatic reviewer
    # cannot grant permissions on behalf of this client.
    turn = request(3, "turn/start", {
        "threadId": session, "input": [{"type": "text", "text": prompt}],
        "approvalsReviewer": "user", "sandboxPolicy": sandbox})["turn"]
    turn_id = turn.get("id")
    if not isinstance(turn_id, str) or not turn_id or turn.get("status") != "inProgress":
        return _FAILED
    answer = None
    last = ""

    def remember(item: dict) -> None:
        nonlocal answer, last
        # A provider may omit phase. Such a message is eligible only if it
        # remains the last item when this exact turn completes successfully.
        last = _final_text(item)
        if item.get("type") == "agentMessage" and item.get("phase") == "final_answer":
            answer = last

    while True:
        message = receive()
        params = message.get("params")
        if not isinstance(params, dict) or params.get("threadId") != session:
            continue
        if params.get("turnId") == turn_id:
            if message.get("method") == "item/started":
                last = ""
            elif message.get("method") == "item/completed":
                remember(params["item"])
        if message.get("method") == "turn/completed" and params["turn"].get("id") == turn_id:
            turn = params["turn"]
            if turn.get("status") != "completed" or turn.get("error"):
                return _FAILED
            # Codex can defer persistence until the first turn. Bind only after
            # that turn succeeds, even if the provider returned no final text.
            if creating and on_started is not None:
                try:
                    on_started(session)
                except Exception:
                    return "Codex 未完成，无法保存新会话的关联，请在电脑上检查。"
            for item in turn.get("items", []):
                remember(item)
            return (last if answer is None else answer) or "Codex 未完成，未收到最终答复，请在电脑上查看会话。"


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass


def run_codex(session: Optional[str], cwd: str, prompt: str, *,
              on_started: Optional[Callable[[str], None]] = None) -> str:
    """Only None starts a dedicated chat. Notify once after its first successful turn."""
    try:
        if session is not None and (not isinstance(session, str) or str(UUID(session)) != session):
            return _NO_THREAD
        if (not isinstance(cwd, str) or not Path(cwd).is_absolute() or not Path(cwd).is_dir() or
                not isinstance(prompt, str) or not prompt.strip()):
            return _NO_THREAD
        directory = Path(cwd).resolve(strict=True)
        if session is None and (Path(cwd).is_symlink() or not _empty_directory(directory)):
            return "Codex 未完成，新对话需要独立的空目录。"
        binary = _binary()
        if not binary:
            return "Codex 未完成，电脑上未找到 Codex 命令行工具。"
        keys = ("HOME", "USER", "PATH", "LANG", "LC_ALL", "CODEX_HOME", "TEMP", "TMP", "TMPDIR",
                "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SystemRoot", "WINDIR")
        env = {key: os.environ[key] for key in keys if key in os.environ}
        with subprocess.Popen([binary, "app-server", "--listen", "stdio://"], cwd=directory, env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              start_new_session=os.name == "posix") as proc:
            # A watchdog also bounds blocked reads and writes on Windows pipes.
            expired = threading.Event()

            def expire() -> None:
                expired.set()
                _stop(proc)

            watchdog = threading.Timer(_TIMEOUT_SECONDS, expire)
            watchdog.start()
            try:
                result = _exchange(proc, session, directory, prompt, on_started)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
                result = _FAILED
            finally:
                watchdog.cancel()
                watchdog.join()
                try:
                    proc.stdin.close()
                    proc.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    _stop(proc)
            return _TIMED_OUT if expired.is_set() else result
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return _FAILED
