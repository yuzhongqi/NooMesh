"""Deliver a Feishu request to an exact Codex thread or start a dedicated chat."""

import json
import os
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional
from uuid import UUID


_TIMEOUT_SECONDS = 1200
_LIST_TIMEOUT_SECONDS = 1.2
_LIST_LIMIT = 50
_MAX_FRAME = 8 * 1024 * 1024
_FAILED = "Codex 未完成，请在电脑上检查会话状态。"
_NO_THREAD = "Codex 未完成，无法确认原会话、工作目录或权限。"
_TIMED_OUT = "Codex 未完成，等待超时，请在电脑上确认进度后再试。"
_COMMAND = "item/commandExecution/requestApproval"
_FILE_CHANGE = "item/fileChange/requestApproval"
_APPROVAL_FIELDS = {"threadId", "turnId", "itemId", "startedAtMs", "reason"}
_COMMAND_FIELDS = _APPROVAL_FIELDS | {
    "approvalId", "availableDecisions", "command", "commandActions", "cwd", "environmentId", "kind",
    "proposedExecpolicyAmendment", "proposedNetworkPolicyAmendments", "additionalPermissions", "networkApprovalContext"}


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


def _sandbox(response: dict, session: str, cwd: Path, *, workspace_write: bool,
             reviewer: Optional[str]) -> Optional[dict]:
    thread = response.get("thread")
    if not isinstance(thread, dict) or thread.get("id") != session:
        return None
    for directory in (response.get("cwd"), thread.get("cwd", response.get("cwd"))):
        if not isinstance(directory, str) or not Path(directory).is_absolute() or Path(directory).resolve() != cwd:
            return None
    if thread.get("status") != {"type": "idle"}:
        return None
    if reviewer is not None:
        if response.get("approvalPolicy") != "on-request" or response.get("approvalsReviewer") != reviewer:
            return None
        environments = thread.get("environments")
        if environments and (not isinstance(environments, list) or len(environments) != 1 or
                             environments[0].get("environmentId") != "local" or environments[0].get("cwd") != str(cwd)):
            return None
    policy = response.get("sandbox")
    mode = policy.get("type") if isinstance(policy, dict) else None
    if workspace_write:
        if (mode != "workspaceWrite" or policy.get("networkAccess", False) is not False or
                policy.get("writableRoots", []) not in ([], [str(cwd)]) or
                response.get("runtimeWorkspaceRoots", [str(cwd)]) != [str(cwd)]):
            return None
    if mode == "readOnly":
        return {"type": "readOnly", "networkAccess": False}
    if mode in ("workspaceWrite", "dangerFullAccess") and cwd != cwd.parent:
        return {"type": "workspaceWrite", "writableRoots": [], "networkAccess": False,
                "excludeSlashTmp": True, "excludeTmpdirEnvVar": True}
    return None


def _deny(request: dict) -> dict:
    method = request["method"]
    if method in (_COMMAND, _FILE_CHANGE):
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


def _workspace_file(path: str, cwd: Path) -> bool:
    if not isinstance(path, str) or not path.strip():
        return False
    target = cwd / path
    # Do not present a different file than the one Codex would modify.
    return (cwd in target.parents and target.resolve() == target and
            (not target.exists() or (target.is_file() and target.stat().st_nlink == 1)))


def _valid_changes(changes: list, cwd: Path) -> bool:
    if not isinstance(changes, list) or not changes:
        return False
    for change in changes:
        if (not isinstance(change, dict) or set(change) != {"path", "kind", "diff"} or
                not isinstance(change["diff"], str) or not _workspace_file(change["path"], cwd)):
            return False
        kind = change["kind"]
        if (not isinstance(kind, dict) or kind.keys() - {"type", "move_path"} or
                kind.get("type") not in ("add", "update", "delete")):
            return False
        move = kind.get("move_path")
        if move is not None and (kind["type"] != "update" or not _workspace_file(move, cwd)):
            return False
    return True


def _valid_command(params: dict, cwd: Path) -> bool:
    decisions = params.get("availableDecisions")
    command, directory = params.get("command"), params.get("cwd")
    if (params.keys() - _COMMAND_FIELDS or params.get("kind", "command") != "command" or
            params.get("environmentId") not in (None, "local") or params.get("additionalPermissions") is not None or
            params.get("networkApprovalContext") is not None or params.get("proposedNetworkPolicyAmendments") or
            (decisions is not None and (not isinstance(decisions, list) or "accept" not in decisions)) or
            not isinstance(command, str) or not command.strip() or not isinstance(directory, str)):
        return False
    path = Path(directory)
    return path.is_absolute() and path.is_relative_to(cwd) and path.is_dir() and path.resolve() == path


class _TurnApprovals:
    """Match requests only within one live turn. Never cache a positive decision."""

    def __init__(self, session: str, turn_id: str, cwd: Path, review: Optional[Callable[[dict], bool]]):
        self.session = session
        self.turn_id = turn_id
        self.cwd = cwd
        self.review = review
        self.patches = {}
        self.reviewed = set()

    def observe(self, method: str, params: dict) -> None:
        # Called only for notifications from this thread and turn. A file
        # approval carries the item id, but the actual patch arrives separately.
        item = params.get("item")
        if method == "item/started" and isinstance(item, dict) and item.get("type") == "fileChange":
            if item.get("status") == "inProgress" and isinstance(item.get("id"), str):
                self.patches[item["id"]] = item.get("changes")
        elif method == "item/fileChange/patchUpdated" and params.get("itemId") in self.patches:
            self.patches[params["itemId"]] = params.get("changes")
        elif method == "item/completed":
            self.patches.pop(item.get("id"), None)

    def reply(self, request: dict) -> dict:
        denied = _deny(request)
        method, params, key = request["method"], request.get("params"), request["id"]
        if (self.review is None or method not in (_COMMAND, _FILE_CHANGE) or
                type(key) not in (str, int) or key == "" or key in self.reviewed or
                not isinstance(params, dict) or params.get("threadId") != self.session or
                params.get("turnId") != self.turn_id or not isinstance(params.get("itemId"), str) or
                not params["itemId"].strip() or type(params.get("startedAtMs")) is not int or
                (params.get("reason") is not None and not isinstance(params["reason"], str))):
            return denied
        self.reviewed.add(key)
        try:
            if method == _FILE_CHANGE:
                changes = self.patches.pop(params["itemId"], None)
                if (params.keys() - (_APPROVAL_FIELDS | {"grantRoot"}) or params.get("grantRoot") is not None or
                        not _valid_changes(changes, self.cwd)):
                    return denied
                request = dict(request, params=dict(params, cwd=str(self.cwd), changes=changes))
            elif not _valid_command(params, self.cwd):
                return denied
            if self.review(request) is not True:
                return denied
            # Recheck paths after waiting for the user's decision.
            valid = _valid_changes(changes, self.cwd) if method == _FILE_CHANGE else _valid_command(params, self.cwd)
            return {"id": key, "result": {"decision": "accept"}} if valid else denied
        except Exception:
            # Transport failures or an unavailable reviewer never authorize an action.
            return denied


def _final_text(item: dict) -> str:
    if item.get("type") != "agentMessage" or item.get("phase") not in (None, "final_answer") or item.get("delivery"):
        return ""
    moderation = item.get("moderation") or {}
    if moderation.get("moderated") or (moderation.get("display") or {}).get("mode") in ("hide", "block"):
        return ""
    text = item.get("text")
    return text.strip() if isinstance(text, str) else ""


class _Rpc:
    def __init__(self, proc: subprocess.Popen, *, review_enabled: bool = False):
        self.proc = proc
        params = {"clientInfo": {"name": "noomesh_feishu", "version": "1.0"}}
        if review_enabled:
            # The stable projection omits additionalPermissions and availableDecisions.
            params["capabilities"] = {"experimentalApi": True}
        self.request(1, "initialize", params)
        self.send({"method": "initialized", "params": {}})

    def send(self, message: dict) -> None:
        self.proc.stdin.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
        self.proc.stdin.flush()

    def receive(self, handle_request: Callable[[dict], dict] = _deny) -> dict:
        while True:
            line = self.proc.stdout.readline(_MAX_FRAME + 1)
            if len(line) > _MAX_FRAME or not line.endswith(b"\n"):
                raise ValueError("Invalid frame")
            message = json.loads(line)
            if not isinstance(message, dict):
                raise ValueError("Invalid response")
            # Bidirectional RPC allows server requests to reuse our request IDs.
            if "id" in message and "method" in message:
                reply = handle_request(message)
                if self.proc.poll() is not None:
                    raise ValueError("App server exited")
                self.send(reply)
                continue
            return message

    def request(self, number: int, method: str, params: dict) -> dict:
        self.send({"id": number, "method": method, "params": params})
        while True:
            message = self.receive()
            if "id" not in message:
                continue
            result = message.get("result")
            if message["id"] != number or not isinstance(result, dict) or "error" in message:
                raise ValueError("RPC failed")
            return result


def _exchange(proc: subprocess.Popen, session: Optional[str], cwd: Path, prompt: str,
              on_started: Optional[Callable[[str], None]], workspace_write: bool,
              on_approval: Optional[Callable[[dict], bool]], auto_review: bool) -> str:
    reviewer = "auto_review" if auto_review else "user"
    review_enabled = workspace_write or on_approval is not None or auto_review
    rpc = _Rpc(proc, review_enabled=review_enabled)
    creating = session is None
    review = {"approvalPolicy": "on-request", "approvalsReviewer": reviewer} if review_enabled else {}
    options = dict(review)
    if workspace_write:
        options.update(sandbox="workspace-write", runtimeWorkspaceRoots=[str(cwd)], config={
            "sandbox_workspace_write": {"writable_roots": [], "network_access": False,
                                        "exclude_slash_tmp": True, "exclude_tmpdir_env_var": True}})
    if creating:
        response = rpc.request(2, "thread/start", {
            "cwd": str(cwd), "ephemeral": False, "approvalsReviewer": reviewer, **options})
        thread = response["thread"]
        session = thread.get("id")
        if (not isinstance(session, str) or str(UUID(session)) != session or
                thread.get("ephemeral") is not False or thread.get("turns") or
                thread.get("forkedFromId") or thread.get("parentThreadId") or
                (not workspace_write and (thread.get("gitInfo") or not _empty_directory(cwd)))):
            return _NO_THREAD
    else:
        response = rpc.request(2, "thread/resume", {"threadId": session, "excludeTurns": True, **options})
    if auto_review and response.get("approvalsReviewer") != reviewer:
        return "当前 Codex 未启用自动审核，消息未执行。请检查 Mac 的 Codex 审核策略。"
    sandbox = _sandbox(response, session, cwd, workspace_write=workspace_write,
                       reviewer=reviewer if review_enabled else None)
    if sandbox is None:
        return _NO_THREAD
    turn_options = {
        "threadId": session, "input": [{"type": "text", "text": prompt}],
        "approvalsReviewer": reviewer, "sandboxPolicy": sandbox}
    if review_enabled:
        turn_options.update(review, runtimeWorkspaceRoots=[str(cwd)])
    turn = rpc.request(3, "turn/start", turn_options)["turn"]
    turn_id = turn.get("id")
    if not isinstance(turn_id, str) or not turn_id or turn.get("status") != "inProgress":
        return _FAILED
    answer = None
    last = ""
    # Auto-review happens inside Codex. Never turn a residual human-only request
    # into an acceptance or a Feishu prompt.
    approvals = _TurnApprovals(session, turn_id, cwd, on_approval)

    def remember(item: dict) -> None:
        nonlocal answer, last
        # A provider may omit phase. Such a message is eligible only if it
        # remains the last item when this exact turn completes successfully.
        last = _final_text(item)
        if item.get("type") == "agentMessage" and item.get("phase") == "final_answer":
            answer = last

    while True:
        message = rpc.receive(approvals.reply)
        params = message.get("params")
        if not isinstance(params, dict) or params.get("threadId") != session:
            continue
        if params.get("turnId") == turn_id:
            method = message.get("method")
            if on_approval is not None:
                approvals.observe(method, params)
            if method == "item/started":
                last = ""
            elif method == "item/completed":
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


def _app_server(binary: str, directory: Path) -> subprocess.Popen:
    keys = ("HOME", "USER", "PATH", "LANG", "LC_ALL", "CODEX_HOME", "TEMP", "TMP", "TMPDIR",
            "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SystemRoot", "WINDIR")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    return subprocess.Popen([binary, "app-server", "--listen", "stdio://"], cwd=directory, env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            start_new_session=os.name == "posix")


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass


def _close(proc: subprocess.Popen, grace: float) -> None:
    try:
        proc.stdin.close()
        proc.wait(timeout=grace)
    except (OSError, subprocess.TimeoutExpired):
        _stop(proc)


def _thread_records(data: list) -> List[dict]:
    if not isinstance(data, list):
        raise ValueError("Invalid thread list")
    records = []
    for row in data[:_LIST_LIMIT]:
        if (not isinstance(row, dict) or row.get("source") not in ("cli", "vscode", "appServer") or
                row.get("parentThreadId") is not None or row.get("ephemeral") is not False or row.get("archived")):
            continue
        sid, cwd, status = row.get("id"), row.get("cwd"), row.get("status")
        if (not isinstance(sid, str) or not isinstance(cwd, str) or not Path(cwd).is_absolute() or
                not isinstance(status, dict) or status.get("type") not in ("idle", "notLoaded", "active", "systemError") or
                any(row.get(key) is not None and not isinstance(row[key], str) for key in ("name", "preview"))):
            continue
        try:
            if str(UUID(sid)) != sid:
                continue
        except ValueError:
            continue
        state = {"type": status["type"]}
        if state["type"] == "active" and isinstance(status.get("activeFlags"), list):
            state["activeFlags"] = [flag for flag in status["activeFlags"]
                                    if flag in ("waitingOnApproval", "waitingOnUserInput")]
        records.append({"id": sid, "cwd": cwd, "name": row.get("name"), "preview": row.get("preview"),
                        "status": state, "source": row["source"], "parentThreadId": None, "ephemeral": False})
    return records


def list_codex_threads() -> Optional[List[dict]]:
    """Return one current-account page in desktop order, or None if unavailable."""
    deadline = time.monotonic() + _LIST_TIMEOUT_SECONDS
    proc = None
    result = None

    def read_page() -> None:
        nonlocal proc, result
        try:
            binary = _binary()
            home = Path.home()
            if not binary or not home.is_absolute():
                return
            home = home.resolve(strict=True)
            if time.monotonic() >= deadline:
                return
            with _app_server(binary, home) as child:
                proc = child
                try:
                    if time.monotonic() >= deadline:
                        return
                    response = _Rpc(child).request(2, "thread/list", {
                        "archived": False, "currentAccountOnly": True, "modelProviders": [],
                        "useStateDbOnly": True, "sortKey": "recency_at", "sortDirection": "desc",
                        "limit": _LIST_LIMIT})
                    result = _thread_records(response["data"])
                finally:
                    _close(child, min(0.1, max(0.0, deadline - time.monotonic())))
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError):
            result = None

    # The Feishu callback budget includes executable discovery and process startup.
    worker = threading.Thread(target=read_page, daemon=True)
    try:
        worker.start()
        worker.join(max(0.0, deadline - time.monotonic()))
        if worker.is_alive():
            if proc is not None:
                _stop(proc)
            return None
    except (OSError, RuntimeError):
        return None
    return result


def run_codex(session: Optional[str], cwd: str, prompt: str, *,
              on_started: Optional[Callable[[str], None]] = None, workspace_write: bool = False,
              on_approval: Optional[Callable[[dict], bool]] = None, auto_review: bool = False) -> str:
    """Only None starts a chat. The caller must verify any opted-in writable directory.

    An approval callback gets one request for this turn. File requests include the
    matching changes and working directory in params. Only literal True accepts.
    Native auto-review and manual callbacks are mutually exclusive.
    """
    if type(auto_review) is not bool or (auto_review and on_approval is not None):
        return _NO_THREAD
    try:
        if session is not None and (not isinstance(session, str) or str(UUID(session)) != session):
            return _NO_THREAD
        if (not isinstance(cwd, str) or not Path(cwd).is_absolute() or not Path(cwd).is_dir() or
                not isinstance(prompt, str) or not prompt.strip()):
            return _NO_THREAD
        directory = Path(cwd).resolve(strict=True)
        if type(workspace_write) is not bool or (workspace_write and Path(cwd) != directory):
            return _NO_THREAD
        if (workspace_write or auto_review or on_approval is not None) and directory == directory.parent:
            return _NO_THREAD
        if session is None and not workspace_write and (Path(cwd).is_symlink() or not _empty_directory(directory)):
            return "Codex 未完成，新对话需要独立的空目录。"
        binary = _binary()
        if not binary:
            return "Codex 未完成，电脑上未找到 Codex 命令行工具。"
        with _app_server(binary, directory) as proc:
            # A watchdog also bounds blocked reads and writes on Windows pipes.
            expired = threading.Event()

            def expire() -> None:
                expired.set()
                _stop(proc)

            watchdog = threading.Timer(_TIMEOUT_SECONDS, expire)
            watchdog.start()
            try:
                result = _exchange(proc, session, directory, prompt, on_started, workspace_write,
                                   on_approval, auto_review)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
                result = _FAILED
            finally:
                watchdog.cancel()
                watchdog.join()
                _close(proc, 2)
            return _TIMED_OUT if expired.is_set() else result
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return _FAILED
