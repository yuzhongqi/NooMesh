"""Bounded lifecycle adapters. No transcript reads, model calls or app actions."""

import json
import re
import subprocess
import sys
import shlex
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, TextIO

from .core import Store, canonical, digest, now, require
from .discovery import discover, infer_platform, infer_repo_platform, suggest_workspace_id
from .inbox import inbox_status, register_live_session
from .learning import (begin_task, ingest, load_policy, privacy_key, record_tool_trace,
                       search, status)
from .notifier import maybe_notify_turn_end, notifier_status
from .privacy import sanitize
from .relay import (cancel_interactive_run, maybe_start_codex_relay, relay_status,
                    set_codex_remote_turn, wait_for_interactive_run)
from .context import is_workspace_relevant, packet, session_index


def _record_receipt(store: Store, client: str, session: str, event: str,
                    workspace: Optional[str], payload: Dict[str, Any],
                    context_injected: bool, gated: Optional[str] = None,
                    prompt_summary: str = "") -> Dict[str, Any]:
    safe_receipt: Dict[str, Any] = {
        "state_home": str(store.home), "workspace": workspace,
        "revision": store.revision(), "event": event,
        "host_pid": os.getpid(), "adapter_api": "0.4",
        "context_injected": context_injected,
        "task_state": [item["state"] for item in status(store)["tasks"]
                       if item["session"] == session],
    }
    if gated is not None:
        safe_receipt["gated"] = gated
    if prompt_summary:
        safe_receipt["prompt_summary"] = sanitize(prompt_summary[:90], privacy_key(store))[0]
    with store.transaction():
        receipt_id = digest(canonical([client, session, event, payload.get("timestamp"),
                                       payload.get("turn-id"), safe_receipt]).encode())
        store.db.execute("INSERT OR IGNORE INTO client_receipts VALUES (?,?,?,?,?,?,?)",
                         (receipt_id, client, session, event, workspace, canonical(safe_receipt), now()))
    return safe_receipt


def hook(store: Store, client: str, event: str, payload: Dict[str, Any],
         defer_codex_wait: bool = False) -> Dict[str, Any]:
    require(len(canonical(payload).encode()) <= 256_000, "Hook input exceeds 256000 bytes")
    session = payload.get("sessionId") or payload.get("session_id") or payload.get("thread-id")
    cwd = payload.get("cwd")
    require(isinstance(session, str) and isinstance(cwd, str),
            "Client did not supply stable session ID/cwd; event not recorded")
    prompt = payload.get("prompt") or payload.get("initialPrompt") or payload.get("initial_prompt")
    prompt_text = prompt[:2000] if isinstance(prompt, str) else ""
    if event in ("sessionStart", "userPromptSubmitted", "postToolUse", "agentStop"):
        register_live_session(
            store, session, client=client, cwd=cwd,
            title=prompt_text if event == "userPromptSubmitted" else "",
            state="idle" if event in ("sessionStart", "agentStop") else "active",
            touch_activity=(event == "userPromptSubmitted"),
        )
    if event == "userPromptSubmitted" and client in ("codex", "codex-hooks"):
        set_codex_remote_turn(store, session, False)
        cancel_interactive_run(store, session=session)
    context = None
    inferred = infer_platform(prompt_text) if (
        prompt_text.strip() and event in ("sessionStart", "userPromptSubmitted")) else None
    found = discover(store, Path(cwd), session, inferred)
    if found["status"] != "DISCOVERED" and event not in ("sessionStart", "userPromptSubmitted"):
        # Turn-ending hooks use the authenticated session's last discovery, not a guessed platform.
        previous = store.db.execute("SELECT workspace FROM task_runs WHERE session=? "
                                    "ORDER BY updated_at DESC LIMIT 1", (session,)).fetchone()
        if previous and previous[0]:
            found = discover(store, Path(cwd), session, store.workspace(previous[0])["platform"])
    if found["status"] != "DISCOVERED":
        if found["status"] == "AMBIGUOUS" and event in ("sessionStart", "userPromptSubmitted"):
            candidates = found.get("candidates", [])
            if not any(is_workspace_relevant(store, item["workspace"], item["platform"], prompt_text)
                       for item in candidates):
                _record_receipt(store, client, session, event, None, payload, False,
                                "alias_irrelevant", prompt_text)
                return {}
        if event == "userPromptSubmitted":
            _record_receipt(store, client, session, event, None, payload, False,
                            found["status"].lower(), prompt_text)
        if event in ("agentStop", "notify"):
            codex_wait = (maybe_start_codex_relay(store, session, None, payload)
                          if client == "codex-hooks" and event == "agentStop" else None)
            maybe_notify_turn_end(store, client, session, None)
            _record_receipt(store, client, session, event, None, payload, False)
            if codex_wait and codex_wait.get("run_id"):
                if defer_codex_wait:
                    return {"_await_relay": codex_wait}
                polled = wait_for_interactive_run(store, codex_wait["run_id"],
                                                  codex_wait["timeout_seconds"], poll_interval=0.2)
                if polled.get("status") == "REPLIED" and polled.get("should_continue") and polled.get("prompt"):
                    set_codex_remote_turn(store, session, True)
                    return {"decision": "block", "reason": polled["prompt"],
                            "systemMessage": "📱 Continuing Codex session from Teams reply"}
                set_codex_remote_turn(store, session, False)
                return {}
        if client == "codex-hooks" and event in ("sessionStart", "userPromptSubmitted"):
            return {"hookSpecificOutput": {
                "hookEventName": "SessionStart" if event == "sessionStart" else "UserPromptSubmit",
                "additionalContext": canonical(found)}}
        return {"additionalContext": canonical(found)} if event == "sessionStart" else {}
    workspace = found["workspace"]
    load_policy(store, workspace)
    if (event in ("sessionStart", "userPromptSubmitted") and found.get("via_alias")
            and not is_workspace_relevant(store, workspace, found["platform"], prompt_text)):
        _record_receipt(store, client, session, event, workspace, payload, False,
                        "alias_irrelevant", prompt_text)
        return {}
    if event == "sessionStart":
        context = session_index(store, Path(cwd), prompt_text, session, budget=1024)
    if event == "userPromptSubmitted" and isinstance(prompt, str):
        title, _ = sanitize(prompt[:2000], privacy_key(store))
        task = "turn-" + digest(canonical([session, payload.get("turn_id"),
                                           payload.get("timestamp"), prompt]).encode())[:24]
        begin_task(store, workspace, session, task, title)
        policy = load_policy(store, workspace)
        if client == "codex-hooks" and policy.get("local_first_readonly") is True:
            from .solutions import route, execute_solution, get_solution, all_steps
            decision = route(store, Path(cwd), prompt.strip(), session)
            if decision["status"] == "LOCAL_READY":
                record = get_solution(store, workspace, decision["solution"])
                if all(step["op"] in ("inspect_file", "select", "branch") for step in all_steps(record["spec"])):
                    result = execute_solution(store, workspace, decision["solution"], session,
                                              task, decision["parameters"], {})
                    if result["status"] == "LOCAL_SOLVED":
                        with store.transaction():
                            body = {"solution": decision["solution"], "result": result,
                                    "model_request_blocked": True, "host_pid": os.getpid(),
                                    "adapter_api": "0.4"}
                            store.db.execute("INSERT OR IGNORE INTO client_receipts VALUES (?,?,?,?,?,?,?)",
                                             (digest(canonical([session, task, body]).encode()),
                                              client, session, "localSolved", workspace, canonical(body), now()))
                        from .investigation import sync_hook_investigation_time
                        sync_hook_investigation_time(store, session=session, workspace=workspace)
                        readable = "\n".join(str(key) + ": " + (str(value) if type(value) in
                            (str, int, bool) else canonical(value)) for key, value in result["result"].items())
                        return {"decision": "block", "reason": "Solved locally · 已在本地完成\n" + readable,
                                "systemMessage": "Local solution completed; no model request required."}
        if client == "codex-hooks":
            context = packet(store, Path(cwd), prompt_text, session, level=2, budget=2000)
        else:
            context = None
    if event == "postToolUse":
        # Persist only a minimal diagnostic; raw tool responses and user content are not logged.
        task_row = store.db.execute("SELECT * FROM task_runs WHERE session=? AND workspace=? "
                                   "ORDER BY updated_at DESC LIMIT 1", (session, workspace)).fetchone()
        tool_name = payload.get("toolName", payload.get("tool_name", "unknown"))
        if task_row is not None and "local_learning_validate" not in tool_name:
            result = payload.get("toolResult", payload.get("tool_response", {}))
            if not isinstance(result, dict):
                result = {"resultType": "unknown"}
            result_type = result.get("resultType", "unknown")
            text = result.get("textResultForLlm", "")
            assignments = []
            if isinstance(text, str) and len(text.encode()) <= 64_000:
                from .privacy import SENSITIVE_KEY, marker
                for number, line in enumerate(text.splitlines(), 1):
                    match = re.search(r"\b[\w.-]+\[\d+\]\s+(.{1,200}?)\s+=\s+(.{1,1000})$", line)
                    if match:
                        expression, value = match.groups()
                        if SENSITIVE_KEY.search(expression):
                            value = marker(value, privacy_key(store))
                        assignments.append({"line": number, "expression": expression, "value": value})
                        if len(assignments) == 16:
                            break
            if assignments:
                event_body = {"schema": "llr.milestone.v1", "workspace": workspace, "session": session,
                              "task": task_row["task"],
                              "milestone": "tool-" + digest(canonical(
                                  [payload.get("timestamp"), payload.get("toolName"),
                                   payload.get("tool_name"), result_type]).encode())[:24],
                              "title": task_row["title"],
                              "kind": "runtime_observation",
                              "outcome": "FAIL" if result_type == "failure" else "INCONCLUSIVE", "conditions": {},
                              "operations": [{"tool": tool_name}],
                              "observation": {"tool_transport_result": result_type,
                                              "runtime_assertions_supplied": False,
                                              "debugger_assignments": assignments},
                              "checks": [], "anchors": [],
                              "uncertainties": ["A successful tool transport is not an app verification."]}
                ingest(store, event_body)
            else:
                failure_detail = ""
                if result_type == "failure" and isinstance(text, str):
                    lines = [ln.strip() for ln in text[:16_000].splitlines() if ln.strip()]
                    diag = next((ln for ln in lines if re.search(
                        r"error[:\s]|exception|failed|fatal|unresolved reference|assertionerror",
                        ln, re.I)), lines[0] if lines else "")
                    failure_detail = diag[:200]
                record_tool_trace(store, workspace, task_row["id"], str(tool_name),
                                  str(result_type), payload.get("timestamp"),
                                  detail=failure_detail)
    codex_wait = None
    if event in ("agentStop", "sessionEnd", "notify"):
        # End-of-turn is not proof of task success. Preserve completed milestones separately.
        with store.transaction():
            store.db.execute("UPDATE task_runs SET state='AWAITING_EVIDENCE',updated_at=? "
                             "WHERE session=? AND state='in_progress'", (now(), session))
        if client == "codex-hooks" and event == "agentStop":
            codex_wait = maybe_start_codex_relay(store, session, workspace, payload)
        if event in ("agentStop", "notify"):
            maybe_notify_turn_end(store, client, session, workspace)
    safe_receipt = _record_receipt(
        store, client, session, event, workspace, payload, context is not None,
        prompt_summary=prompt_text if event == "userPromptSubmitted" else "")
    if event in ("agentStop", "sessionEnd", "notify"):
        from .investigation import sync_hook_investigation_time
        sync_hook_investigation_time(store, session=session, workspace=workspace)
    if client == "codex-hooks" and context is not None:
        return {"hookSpecificOutput": {"hookEventName":
                "SessionStart" if event == "sessionStart" else "UserPromptSubmit",
                "additionalContext": canonical(context)}}
    if client == "codex-hooks" and event == "agentStop":
        base_stop = {"systemMessage": "Local learning task status: " + canonical(safe_receipt["task_state"])}
        if codex_wait and codex_wait.get("run_id"):
            if defer_codex_wait:
                base_stop["_await_relay"] = codex_wait
                return base_stop
            polled = wait_for_interactive_run(store, codex_wait["run_id"],
                                              codex_wait["timeout_seconds"], poll_interval=0.2)
            if polled.get("status") == "REPLIED" and polled.get("should_continue") and polled.get("prompt"):
                set_codex_remote_turn(store, session, True)
                return {"decision": "block", "reason": polled["prompt"],
                        "systemMessage": "📱 Continuing Codex session from Teams reply"}
            set_codex_remote_turn(store, session, False)
        return base_stop
    return {"additionalContext": canonical(context)} if context is not None else {}


def _is_llr_command(text: str) -> bool:
    return ("local_learning_runtime" in text or "tools/llr.py" in text)


def _is_llr_codex_hooks(existing: Dict[str, Any]) -> bool:
    hooks = existing.get("hooks")
    if not isinstance(hooks, dict) or not hooks:
        return True
    for entries in hooks.values():
        if not isinstance(entries, list):
            return False
        for group in entries:
            subhooks = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(subhooks, list):
                return False
            for item in subhooks:
                cmd = item.get("command") if isinstance(item, dict) else None
                if not isinstance(cmd, str) or not _is_llr_command(cmd):
                    return False
    return True


def _is_llr_notify_argv(argv: List[Any]) -> bool:
    if not argv or not all(isinstance(arg, str) for arg in argv):
        return False
    return any(_is_llr_command(arg) for arg in argv) and "notify" in argv


def install_codex_hooks(store: Store, root: Path, profile: Path, approve: bool,
                        replace_existing: bool = False) -> Dict[str, Any]:
    require(approve, "Explicit permission needed to install trusted-review Codex hooks")
    command = " ".join(shlex.quote(arg) for arg in (
        sys.executable, str(launcher_at(root)), "--home", str(store.home),
        "hook", "--client", "codex-hooks"))
    events = {"SessionStart": "sessionStart", "UserPromptSubmit": "userPromptSubmitted",
              "PostToolUse": "postToolUse", "Stop": "agentStop"}
    config = {"description": "Local knowledge: bounded recall, task receipts and status. "
                             "No transcript upload, model call or automatic App action.",
              "hooks": {name: [{"hooks": [{"type": "command", "command": command + " --event " + event,
                                          "timeout": 10, "additionalContextLimit": 2000}
                                         if name in ("SessionStart", "UserPromptSubmit") else {
                                          "type": "command", "command": command + " --event " + event,
                                          "timeout": 1800 if name == "Stop" else 10}]}] for name, event in events.items()}}
    target = profile.expanduser() / "hooks.json"
    if target.exists():
        existing = json.loads(target.read_text())
        if existing != config:
            can_replace = replace_existing and _is_llr_codex_hooks(existing)
            require(not existing.get("hooks") or can_replace,
                    "Existing hook handlers require a reviewed merge")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(config, indent=2))
    return {"status": "INSTALLED_REQUIRES_CLIENT_TRUST", "path": str(target),
            "notice": "Review and trust via Codex hook UI. No trust bypass flag or database edit is used."}


def install_copilot(store: Store, root: Path, profile: Path, approve: bool,
                    replace_existing: bool = False) -> Dict[str, Any]:
    require(approve, "Explicit permission needed to install local client hooks")
    launcher = launcher_at(root)
    directory = profile.expanduser() / "hooks"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "local-learning-runtime.json"
    events = ("sessionStart", "userPromptSubmitted", "postToolUse", "agentStop", "sessionEnd")
    config = {"version": 1, "hooks": {
        event: [{"type": "command", "exec": sys.executable,
                 "args": [str(launcher), "--home", str(store.home), "hook",
                          "--client", "copilot", "--event", event], "timeoutSec": 15}]
        for event in events}}
    if target.exists():
        if not replace_existing:
            require(json.loads(target.read_text()) == config,
                    "Existing hook config differs; review before replacing")
        else:
            target.write_text(json.dumps(config, indent=2), encoding="utf-8")
    else:
        target.write_text(json.dumps(config, indent=2), encoding="utf-8")
    mcp_path = profile.expanduser() / "mcp-config.json"
    mcp_config = json.loads(mcp_path.read_text()) if mcp_path.exists() else {"mcpServers": {}}
    entry = {"type": "local", "command": sys.executable,
             "args": [str(launcher), "--home", str(store.home), "mcp"], "tools": ["*"]}
    previous_mcp = mcp_config.setdefault("mcpServers", {}).get("local_learning")
    if not replace_existing:
        require(previous_mcp is None or previous_mcp == entry, "Existing MCP adapter differs")
    mcp_config["mcpServers"]["local_learning"] = entry
    mcp_path.write_text(json.dumps(mcp_config, indent=2), encoding="utf-8")
    mcp_path.chmod(0o600)
    ext_template = root.resolve() / "adapters" / "teams-remote-extension.mjs"
    ext_target = profile.expanduser() / "extensions" / "teams-remote" / "extension.mjs"
    if ext_template.is_file():
        ext_target.parent.mkdir(parents=True, exist_ok=True)
        ext_target.write_text(ext_template.read_text(encoding="utf-8"), encoding="utf-8")
    return {"status": "INSTALLED_NOT_YET_ATTESTED", "path": str(target),
            "events": list(events), "mcp_config": str(mcp_path),
            "teams_remote_extension": str(ext_target) if ext_template.is_file() else None,
            "notice": "Actual harness must load and invoke these hooks."}


def install_codex(store: Store, root: Path, profile: Path, approve: bool,
                  replace_existing: bool = False) -> Dict[str, Any]:
    require(approve, "Explicit permission needed to install Codex adapters")
    profile = profile.expanduser().resolve()
    config = profile / "config.toml"
    profile.mkdir(parents=True, exist_ok=True, mode=0o700)
    launcher = launcher_at(root)
    text = config.read_text() if config.exists() else ""
    marker = "[mcp_servers.local_learning]"
    block = (marker + "\ncommand = " + json.dumps(sys.executable) + "\nargs = "
             + json.dumps([str(launcher), "--home", str(store.home), "mcp"]) + "\n")
    notify = re.search(r"(?m)^notify\s*=\s*(\[[^\n]*\])\s*$", text)
    previous = json.loads(notify.group(1)) if notify else []
    chain_file = store.home / "codex-notify-chain.json"
    new_notify = [sys.executable, str(launcher), "--home", str(store.home), "notify"]
    backup = store.home / "client-backups"
    backup.mkdir(exist_ok=True, mode=0o700)
    original_path = backup / ("codex-" + digest(text.encode()) + ".toml")
    if not original_path.exists():
        original_path.write_text(text)
        original_path.chmod(0o600)
    if previous != new_notify:
        require(all(isinstance(arg, str) for arg in previous), "Unsupported existing notify format")
        if not _is_llr_notify_argv(previous):
            chain_file.write_text(canonical(previous), encoding="utf-8")
            chain_file.chmod(0o600)
        line = "notify = " + json.dumps(new_notify)
        if notify:
            text = text[:notify.start()] + line + text[notify.end():]
        else:
            text = line + "\n" + text
    if marker not in text:
        text += "\n" + block
    elif block.strip() not in text:
        require(replace_existing, "Existing local_learning MCP differs; manual merge needed")
        section_re = re.compile(r"(?ms)^\[mcp_servers\.local_learning\]\s*\n.*?(?=^\[|\Z)")
        text = section_re.sub(block + "\n", text, count=1)
    config.write_text(text)
    return {"status": "INSTALLED_NOT_YET_ATTESTED", "profile": str(profile),
            "backup": str(original_path),
            "capabilities": ["MCP task search", "chained end-of-turn notification"],
            "limits": "Codex 0.85 has no validated tool lifecycle hook; controlled runners publish "
                      "automatically, other tool outputs are not captured by notify."}


def codex_notify(store: Store, payload: Dict[str, Any]) -> Dict[str, Any]:
    result = hook(store, "codex", "notify", payload)
    chain = store.home / "codex-notify-chain.json"
    if chain.exists():
        argv = json.loads(chain.read_text())
        if argv:
            # Existing caller-owned notification behavior is preserved, not intercepted silently.
            completed = subprocess.run(argv + [canonical(payload)], timeout=15, capture_output=True)
            require(completed.returncode == 0, "Existing Codex notify chain failed")
    return result


def launcher_at(root: Path) -> Path:
    source = root.resolve() / "tools" / "llr.py"
    if source.is_file():
        return source
    installed = Path(__file__).resolve().parent / "entry.py"
    require(installed.is_file(), "Runtime entry point missing")
    return installed


def setup_client(store: Store, workspace: Optional[str], root: Optional[Path],
                 platform: Optional[str], client: str, profile: Optional[Path],
                 approve: bool, local_first: bool = False,
                 auto_dream_source: Optional[bool] = None,
                 workspaces: Optional[List[Dict[str, Any]]] = None,
                 replace_existing: bool = False) -> Dict[str, Any]:
    require(approve, "Explicit approval required to register a project and install client adapter")
    require(client in ("copilot", "codex", "codex-hooks"), "Unsupported installer client")
    has_any_single = any(value is not None for value in (workspace, root, platform))
    has_all_single = all(value is not None for value in (workspace, root, platform))
    require(not has_any_single or has_all_single,
            "Provide workspace, --root, and --platform together, or omit all three for workspace-free setup")
    from .learning import authorize
    entries: List[Dict[str, Any]] = []
    if has_all_single:
        entries.append({"workspace": workspace, "root": root, "platform": platform})
    if workspaces:
        for item in workspaces:
            require(isinstance(item, dict) and {"workspace", "root", "platform"} <= item.keys(),
                    "Each workspace entry requires workspace, root, and platform")
            entries.append(item)
    registered_out: List[Dict[str, Any]] = []
    workspace_ids: List[str] = []
    for item in entries:
        reg = store.register(item["workspace"], Path(item["root"]), item["platform"])
        registered_out.append(reg)
        workspace_ids.append(reg["workspace"])
    auth = authorize(store, workspace_ids, True, auto_dream_source=auto_dream_source)
    target = profile or Path.home() / (".copilot" if client == "copilot" else ".codex")
    runtime_root = Path(__file__).resolve().parents[1]
    installer = {"copilot": install_copilot, "codex": install_codex,
                 "codex-hooks": install_codex_hooks}[client]
    result = installer(store, runtime_root, target, True, replace_existing=replace_existing)
    if local_first:
        require(client == "codex-hooks", "Zero-model native gate only available through supported Codex hooks")
        path = store.home / "automation.json"
        policy = json.loads(path.read_text())
        policy["local_first_readonly"] = True
        path.write_text(canonical(policy))
    primary_ws = workspace_ids[0] if len(workspace_ids) == 1 else workspace
    result.update({
        "workspace": primary_ws,
        "registered_workspaces": registered_out,
        "authorized_workspaces": auth["workspaces"],
        "auto_dream_source": auth["auto_dream_source"],
        "state_home": str(store.home),
        "host": "on-demand shared service",
        "app_scope_expanded": False,
        "local_first_readonly": local_first,
    })
    return result


def prompt_workspace_selections(discovery: Dict[str, Any],
                                input_fn: Callable[[str], str] = input,
                                out: TextIO = sys.stderr,
                                default_auto_dream: Optional[bool] = None) -> Dict[str, Any]:
    registered = discovery.get("registered_workspaces", [])
    candidates = discovery.get("candidates", [])
    out.write("\nNooMesh Interactive Workspace Setup\n")
    out.write("-----------------------------------\n")
    if registered:
        out.write("Already registered workspaces:\n")
        for item in registered:
            missing = "" if item.get("exists", True) else " [missing]"
            out.write(f"  - {item['id']} ({item['platform']}) -> {item['root']}{missing}\n")
    else:
        out.write("No workspaces registered yet.\n")

    if candidates:
        out.write("\nDetected candidate repositories:\n")
        for idx, cand in enumerate(candidates, start=1):
            tags = []
            if cand.get("is_current_cwd"):
                tags.append("current dir")
            if cand.get("already_registered"):
                tags.append("registered: " + str(cand.get("registered_workspace")))
            if cand.get("is_noomesh_self"):
                tags.append("NooMesh repo")
            tag_text = f" [{', '.join(tags)}]" if tags else ""
            out.write(f"  [{idx}] {cand['suggested_workspace']} -> {cand['root']}{tag_text}\n")
    else:
        out.write("\nNo local repositories auto-detected under default directories.\n")

    out.write(
        "\nChoose workspaces to register:\n"
        "  - Enter number(s) separated by commas (e.g. 1,2), 'all', or custom path(s)\n"
        "  - Press Enter or type 'skip' to install client adapters without adding a workspace now\n"
    )
    out.flush()
    raw_choice = input_fn("Selection [skip]: ").strip()

    chosen_roots: List[Path] = []
    seen_roots: set = set()
    if raw_choice and raw_choice.lower() not in ("skip", "none", "0"):
        tokens = [part.strip() for part in raw_choice.split(",") if part.strip()]
        for token in tokens:
            if token.lower() == "all":
                for cand in candidates:
                    if cand.get("is_noomesh_self"):
                        continue
                    resolved = Path(cand["root"]).expanduser().resolve()
                    if str(resolved) not in seen_roots:
                        seen_roots.add(str(resolved))
                        chosen_roots.append(resolved)
                continue
            if token.isdigit():
                index = int(token)
                require(1 <= index <= len(candidates), f"Selection out of range: {token}")
                resolved = Path(candidates[index - 1]["root"]).expanduser().resolve()
            else:
                resolved = Path(token).expanduser().resolve()
                require(resolved.is_dir(), f"Workspace path does not exist: {token}")
            if str(resolved) not in seen_roots:
                seen_roots.add(str(resolved))
                chosen_roots.append(resolved)

    cand_by_root = {str(Path(c["root"]).expanduser().resolve()): c for c in candidates}
    reg_by_root = {str(Path(r["root"]).expanduser().resolve()): r for r in registered}

    selected: List[Dict[str, str]] = []
    for chosen_root in chosen_roots:
        key = str(chosen_root)
        existing_reg = reg_by_root.get(key)
        cand = cand_by_root.get(key)
        default_platform = (
            existing_reg["platform"] if existing_reg
            else cand["platform"] if cand
            else infer_repo_platform(chosen_root)[0]
        )
        raw_platform = input_fn(
            f"Platform for {chosen_root} [android/ios/generic] (default: {default_platform}): "
        ).strip().lower()
        platform = raw_platform or default_platform
        require(platform in ("android", "ios", "generic"),
                "Platform must be android, ios or generic")

        default_ws = (
            existing_reg["id"] if existing_reg and existing_reg["platform"] == platform
            else suggest_workspace_id(chosen_root, platform)
        )
        raw_ws = input_fn(
            f"Workspace ID for {chosen_root} (default: {default_ws}): "
        ).strip()
        ws_id = raw_ws or default_ws
        selected.append({"workspace": ws_id, "root": str(chosen_root), "platform": platform})

    auto_dream = default_auto_dream
    if auto_dream is None:
        raw_dream = input_fn(
            "Enable offline idle auto-consolidation (auto_dream_source)? [Y/n]: "
        ).strip().lower()
        auto_dream = raw_dream not in ("n", "no", "false", "0")

    return {"workspaces": selected, "auto_dream_source": auto_dream}


def doctor(store: Store) -> Dict[str, Any]:
    receipts = []
    for row in store.db.execute(
            "SELECT client,event,session,workspace,body,created_at FROM client_receipts "
            "ORDER BY created_at DESC LIMIT 12"):
        item = {k: row[k] for k in ("client", "event", "session", "workspace", "created_at")}
        try:
            parsed = json.loads(row["body"])
        except ValueError:
            parsed = {}
        if isinstance(parsed, dict):
            if "context_injected" in parsed:
                item["context_injected"] = parsed["context_injected"]
            if "gated" in parsed:
                item["gated"] = parsed["gated"]
            if "reanchored" in parsed:
                item["reanchored"] = parsed["reanchored"]
                item["theme_repairs"] = parsed.get("theme_repairs", 0)
        receipts.append(item)
    policy_path = store.home / "automation.json"
    policy = json.loads(policy_path.read_text()) if policy_path.is_file() else {}
    return {"status": "OK", "state_home": str(store.home), "host_pid": os.getpid(),
            "registered_workspaces": [dict(row) for row in store.db.execute("SELECT * FROM workspaces")],
            "auto_dream_source": bool(policy.get("auto_dream_source", False)),
            "dream_interval_seconds": policy.get("dream_interval_seconds", 43200),
            "teams_notifier": notifier_status(store),
            "teams_relay": relay_status(store),
            "teams_inbox": inbox_status(store),
            "recent_handoffs": receipts,
            "client_trust": "Must be verified in the actual client UI; file presence is not invocation.",
            "local_only_default": True, "model_gateway_configured": (store.home / "model-gateway.json").exists(),
            "notice": "Configured gateway is not independently proven to enforce provider billing caps."}
