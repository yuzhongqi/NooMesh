"""Bounded lifecycle adapters. No transcript reads, model calls or app actions."""

import json
import re
import subprocess
import sys
import shlex
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, TextIO, Tuple

from .capabilities import (CAPABILITY_CATALOG, enable_capability,
                           get_capability_config, is_capability_enabled,
                           list_capabilities, record_capability_hint)
from .core import Store, RuntimeErrorBase, canonical, digest, now, require
from .discovery import (_git_toplevel, detect_multiplatform_signals, discover,
                        federated_workspaces, infer_platform,
                        infer_repo_platform, suggest_workspace_id)
from .inbox import inbox_status, register_live_session
from .learning import (LOW_SALIENCE_TERMS, begin_task, ingest, load_policy,
                       matching_theme_members, privacy_key, record_tool_trace,
                       relevance_score, search, status, tokenize)
from .notifier import maybe_notify_turn_end, notifier_status
from .porting import (EDIT_TOOLS, READ_TOOLS, build_porting_directive,
                      collect_workspace_precedents, detect_cross_platform_behavior,
                      get_porting_state, infer_porting_intent,
                      is_foreign_reference_source, is_target_production_source,
                      record_viewed_paths, set_porting_state)
from .privacy import sanitize
from .relay import (cancel_interactive_run, maybe_start_codex_relay, relay_status,
                    set_codex_remote_turn, wait_for_interactive_run)
from .structural_gates import audit_diff
from .context import is_workspace_relevant, packet, session_index

REINJECT_TOOL_SEQ_GAP = 40
_GIT_GATE_CMD_RE = re.compile(r"\bgit\s+(?:commit|push)\b")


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


def _session_epoch(store: Store, session: str, pending_prompt: Optional[str] = None,
                   bump_epoch: bool = False, reset_epoch: bool = False,
                   consume_prompt: bool = False,
                   bump_tool_seq: bool = False) -> Tuple[int, str, int]:
    with store.transaction():
        row = store.db.execute(
            "SELECT epoch, pending_prompt, tool_seq, porting_state, porting_refs "
            "FROM session_epoch_state WHERE session=?",
            (session,),
        ).fetchone()
        epoch = int(row["epoch"]) if row is not None else 0
        stored_prompt = str(row["pending_prompt"]) if row is not None else ""
        tool_seq = int(row["tool_seq"]) if row is not None else 0
        porting_state = str(row["porting_state"]) if row is not None else "NONE"
        porting_refs = str(row["porting_refs"]) if row is not None else "[]"
        if reset_epoch:
            epoch = epoch + 1 if row is not None else 0
            stored_prompt = ""
            tool_seq = 0
            porting_state = "NONE"
            porting_refs = "[]"
        elif bump_epoch:
            epoch += 1
            tool_seq = 0
        if bump_tool_seq:
            tool_seq += 1
        if pending_prompt is not None:
            stored_prompt = pending_prompt[:2000]
        returned_prompt = stored_prompt
        if consume_prompt and stored_prompt:
            stored_prompt = ""
        store.db.execute(
            "INSERT INTO session_epoch_state "
            "(session, epoch, pending_prompt, updated_at, tool_seq, porting_state, porting_refs) "
            "VALUES (?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'),?,?,?) ON CONFLICT(session) DO UPDATE SET "
            "epoch=excluded.epoch, pending_prompt=excluded.pending_prompt, updated_at=excluded.updated_at, "
            "tool_seq=excluded.tool_seq, porting_state=excluded.porting_state, porting_refs=excluded.porting_refs",
            (session, epoch, stored_prompt, tool_seq, porting_state, porting_refs),
        )
    return epoch, returned_prompt, tool_seq


def _record_behavior_signal(
    store: Store,
    session: str,
    epoch: int,
    workspace: str,
    signal_name: str,
    detail: str,
) -> None:
    with store.transaction():
        store.db.execute(
            "INSERT OR IGNORE INTO session_behavior_signals VALUES (?,?,?,?,?,?)",
            (session, epoch, workspace, signal_name, detail[:64], now()),
        )


def _maybe_emit_cross_platform_hint(
    store: Store,
    session: str,
    epoch: int,
    workspace: str,
) -> None:
    rows = store.db.execute(
        "SELECT signal, detail FROM session_behavior_signals WHERE session=? AND epoch=? AND workspace=?",
        (session, epoch, workspace),
    ).fetchall()
    signals = {row["signal"]: str(row["detail"]) for row in rows}
    if "foreign_read" not in signals or "target_edit" not in signals:
        return
    foreign_det = signals["foreign_read"]
    target_det = signals["target_edit"]
    reason = (
        f"Observed reading reference-platform source ({foreign_det}) while editing "
        f"target-platform production code ({target_det}) in the same session."
    )
    record_capability_hint(
        store,
        workspace,
        "cross-platform-porting",
        source="behavior",
        reason=reason,
        evidence={"foreign": foreign_det, "target": target_det, "session": session[:32]},
    )


def _extract_tool_paths(payload: Dict[str, Any], result_text: str) -> List[str]:
    raw_args = payload.get("toolArgs") if "toolArgs" in payload else payload.get("tool_input")
    if isinstance(raw_args, str):
        try:
            raw_args = json.loads(raw_args)
        except ValueError:
            raw_args = {}
    found_paths: List[str] = []
    if isinstance(raw_args, dict):
        for key in ("path", "filePath", "uri", "file_path"):
            val = raw_args.get(key)
            if isinstance(val, str) and val.strip():
                found_paths.append(val.strip()[:512])
        paths_val = raw_args.get("paths") or raw_args.get("files") or raw_args.get("filePaths")
        if isinstance(paths_val, list):
            for item in paths_val[:12]:
                if isinstance(item, str) and item.strip():
                    found_paths.append(item.strip()[:512])
        cmd_val = raw_args.get("command")
        if isinstance(cmd_val, str) and cmd_val.strip():
            for match in re.findall(r"(?:[\w.-]+/)+[\w.-]+\.[A-Za-z0-9]{1,8}", cmd_val[:2000]):
                found_paths.append(match[:512])
    if isinstance(result_text, str) and "diff --git " in result_text[:32000]:
        for rel in re.findall(r"^diff --git a/(\S+)\s+b/\S+", result_text[:32000], re.M):
            found_paths.append(rel[:512])
            if len(found_paths) >= 32:
                break
    deduped: List[str] = []
    seen = set()
    for p in found_paths:
        norm = p.replace("\\", "/")
        if norm.startswith("file://"):
            norm = norm[len("file://"):]
        if norm not in seen:
            seen.add(norm)
            deduped.append(norm)
    return deduped[:24]


def _dirty_worktree_paths(cwd: Path) -> List[str]:
    git_root = _git_toplevel(cwd)
    if git_root is None:
        return []
    for args in (
        ["git", "--no-pager", "diff", "--name-only", "HEAD"],
        ["git", "--no-pager", "diff", "--name-only", "HEAD~1..HEAD"],
    ):
        try:
            proc = subprocess.run(
                args, cwd=str(git_root), capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0 and proc.stdout.strip():
            return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()][:24]
    return []


def _select_hook_guardrails(
    store: Store,
    session: str,
    epoch: int,
    primary_workspace: str,
    query_text: str,
    touched_paths: List[str],
    trigger: str,
    record_session_dedup: bool = True,
    budget: int = 6000,
    current_tool_seq: int = 0,
    force_reinject_anchored: bool = False,
) -> Optional[Dict[str, Any]]:
    from .memos import verify_memo_live
    from .lifecycle import record as record_usage

    scope_workspaces = federated_workspaces(store, primary_workspace)
    scope_set = set(scope_workspaces)
    injected_seq_by_key: Dict[Tuple[str, str], int] = {}
    if record_session_dedup:
        injected_seq_by_key = {
            (row["workspace"], row["memo_id"]): int(row["tool_seq"] or 0)
            for row in store.db.execute(
                "SELECT workspace, memo_id, tool_seq FROM session_injected_memos WHERE session=? AND epoch=?",
                (session, epoch),
            )
        }
    path_tokens: set = set()
    touched_basenames: set = set()
    for p in touched_paths:
        rel_p = p
        if "/src/" in rel_p:
            rel_p = rel_p.split("/src/", 1)[1]
        parts = [
            seg for seg in rel_p.split("/")
            if seg and seg not in ("src", "main", "test", "java", "kotlin", "com", "org", "net", "io")
        ]
        if parts:
            leaf = parts[-1]
            touched_basenames.add(leaf.lower())
            stem, dot, ext = leaf.rpartition(".")
            if dot and ext:
                path_tokens.add(ext.lower())
                path_tokens.update(tokenize(stem))
        for seg in parts[:16]:
            path_tokens.update(tokenize(seg))
    prompt_terms = tokenize(query_text) if query_text.strip() else set()
    combined_terms = prompt_terms | (path_tokens - LOW_SALIENCE_TERMS)
    if not combined_terms and not touched_paths:
        return None
    theme_members = matching_theme_members(store, scope_set, combined_terms)
    path_theme_members = matching_theme_members(store, scope_set, path_tokens) if path_tokens else set()

    scored = []
    seen_ids = set()
    for ws_id in scope_workspaces:
        for row in store.db.execute(
            "SELECT * FROM memos WHERE workspace=? AND lifecycle='active' ORDER BY id",
            (ws_id,),
        ):
            memo_id = row["id"]
            if memo_id in seen_ids:
                continue
            spec = json.loads(row["body"])
            anchors = spec["verification"]["anchors"] + [
                {k: v for k, v in p.items() if k != "role"}
                for p in spec.get("precedents", [])
            ]
            anchor_hit = False
            symbol_hit = False
            for a in anchors:
                apath = a["path"].replace("\\", "/").strip("/")
                abase = apath.rsplit("/", 1)[-1].lower()
                if any(tp.endswith("/" + apath) or tp == apath for tp in touched_paths):
                    anchor_hit = True
                elif abase in touched_basenames:
                    symbol_hit = True
                for sym in a.get("symbols", []):
                    for tok in re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", sym):
                        if tok.lower() + ".kt" in touched_basenames or tok.lower() + ".swift" in touched_basenames:
                            symbol_hit = True
            prev_seq = injected_seq_by_key.get((ws_id, memo_id))
            if prev_seq is not None:
                seq_gap = current_tool_seq - prev_seq
                can_reinject = (anchor_hit or symbol_hit) and (
                    force_reinject_anchored or seq_gap >= REINJECT_TOOL_SEQ_GAP
                )
                if not can_reinject:
                    continue
            symbol_text = " ".join(sym for a in anchors for sym in a.get("symbols", []))
            tag_text = " ".join(spec.get("tags", []))
            header_str = " ".join((memo_id, spec["title"], tag_text, symbol_text))
            doc_tokens = tokenize(" ".join((header_str, spec["when"], spec["rule"], spec["trap"])))
            header_tokens = tokenize(header_str)
            p_score = relevance_score(prompt_terms, doc_tokens, header_tokens) if prompt_terms else 0
            node_key = f"memo:{ws_id}:{memo_id}"
            in_prompt_theme = node_key in theme_members
            in_path_theme = node_key in path_theme_members
            total = p_score
            if anchor_hit:
                total += 12
            elif symbol_hit:
                total += 8
            if in_path_theme:
                total += 6
            elif in_prompt_theme:
                total += 4
            has_structural_hit = anchor_hit or symbol_hit or in_path_theme or in_prompt_theme
            if total < 3 or (not has_structural_hit and total < 4):
                continue
            try:
                ver = verify_memo_live(store, ws_id, memo_id)
                reuse = "SOFT_DRIFT" if ver["anchor_drift"] else "APPLICABLE"
            except (RuntimeErrorBase, OSError, ValueError):
                continue
            seen_ids.add(memo_id)
            card_obj: Dict[str, Any] = {
                "id": memo_id,
                "kind": spec["kind"],
                "title": spec["title"],
                "rule": spec["rule"],
                "trap": spec["trap"],
                "reuse": reuse,
            }
            if spec.get("precedents"):
                card_obj["precedents"] = [
                    {"role": p["role"], "path": p["path"]}
                    for p in spec["precedents"][:4]
                ]
            scored.append((
                -total,
                memo_id,
                ws_id,
                row["version"],
                card_obj,
            ))
    if not scored:
        return None
    scored.sort(key=lambda item: (item[0], item[1]))
    chosen = []
    chosen_meta = []
    envelope: Dict[str, Any] = {
        "schema": "llr.guardrails.v1",
        "trigger": trigger,
        "workspace": primary_workspace,
        "epoch": epoch,
        "memos": chosen,
        "notice": "Verified local workspace guardrails. Follow rule/trap strictly; do not violate trap conditions.",
    }
    for _, memo_id, ws_id, ver_num, card in scored[:5]:
        chosen.append(card)
        if len(canonical(envelope).encode()) > budget:
            chosen.pop()
            break
        chosen_meta.append((ws_id, memo_id, ver_num))
    if not chosen:
        return None
    from .core import now as core_now
    ts = core_now()
    with store.transaction():
        for ws_id, memo_id, ver_num in chosen_meta:
            if record_session_dedup:
                store.db.execute(
                    "INSERT INTO session_injected_memos "
                    "(session, epoch, workspace, memo_id, injected_at, tool_seq) "
                    "VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(session,epoch,workspace,memo_id) DO UPDATE SET "
                    "injected_at=excluded.injected_at, tool_seq=excluded.tool_seq",
                    (session, epoch, ws_id, memo_id, ts, current_tool_seq),
                )
            record_usage(
                store, ws_id, "memo", memo_id, ver_num, "retrieved", session,
                "hook_inject:" + digest(canonical([trigger, session, epoch, ws_id, memo_id, current_tool_seq]).encode())[:24],
                occurred_at=ts,
            )
    return envelope


def _peek_cwd_porting_context(store: Store, cwd: Path) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Peek direct checkout platform & workspace porting config before platform-qualified discovery."""
    resolved = cwd.expanduser().resolve()
    direct_matches: List[Tuple[int, str, str]] = []
    for row in store.db.execute("SELECT id, root, platform FROM workspaces"):
        root_p = Path(row["root"]).expanduser().resolve()
        try:
            resolved.relative_to(root_p)
            direct_matches.append((len(root_p.parts), row["id"], row["platform"]))
        except ValueError:
            continue
    if direct_matches:
        direct_matches.sort(key=lambda item: (-item[0], item[1]))
        top_depth = direct_matches[0][0]
        top_rows = [m for m in direct_matches if m[0] == top_depth]
        if len(top_rows) == 1:
            _, ws_id, plat = top_rows[0]
            cfg = get_capability_config(store, ws_id, "cross-platform-porting", check_federated=True)
            return (plat if plat in ("android", "ios") else None), cfg

    alias_matches: List[Tuple[int, str]] = []
    for row in store.db.execute("SELECT workspace, root FROM workspace_aliases"):
        root_p = Path(row["root"]).expanduser().resolve()
        try:
            resolved.relative_to(root_p)
            alias_matches.append((len(root_p.parts), row["workspace"]))
        except ValueError:
            continue
    if alias_matches:
        alias_matches.sort(key=lambda item: (-item[0], item[1]))
        top_depth = alias_matches[0][0]
        top_ws = [m[1] for m in alias_matches if m[0] == top_depth]
        for ws_id in top_ws:
            cfg = get_capability_config(store, ws_id, "cross-platform-porting", check_federated=True)
            if cfg is not None:
                return None, cfg
    return None, None


def hook(store: Store, client: str, event: str, payload: Dict[str, Any],
         defer_codex_wait: bool = False) -> Dict[str, Any]:
    require(len(canonical(payload).encode()) <= 256_000, "Hook input exceeds 256000 bytes")
    session = payload.get("sessionId") or payload.get("session_id") or payload.get("thread-id")
    cwd = payload.get("cwd")
    require(isinstance(session, str) and isinstance(cwd, str),
            "Client did not supply stable session ID/cwd; event not recorded")
    if event == "preCompact":
        new_epoch, _, _ = _session_epoch(store, session, bump_epoch=True)
        _record_receipt(store, client, session, event, None, payload, False,
                        gated=f"epoch:{new_epoch}")
        return {}
    prompt = payload.get("prompt") or payload.get("initialPrompt") or payload.get("initial_prompt")
    if event == "subagentStart" and not prompt:
        agent_parts = [
            str(payload.get(k) or "")
            for k in ("agentName", "agent_name", "agentDisplayName", "agent_display_name",
                      "agentDescription", "agent_description")
        ]
        parent_task = store.db.execute(
            "SELECT title FROM task_runs WHERE session=? ORDER BY updated_at DESC LIMIT 1",
            (session,),
        ).fetchone()
        if parent_task and parent_task["title"]:
            agent_parts.append(str(parent_task["title"]))
        prompt = " ".join(p for p in agent_parts if p.strip())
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
    previous_ws_row = store.db.execute(
        "SELECT workspace FROM task_runs WHERE session=? ORDER BY updated_at DESC LIMIT 1",
        (session,),
    ).fetchone()
    sticky_ws = previous_ws_row[0] if previous_ws_row and previous_ws_row[0] else None
    sticky_plat = None
    if sticky_ws:
        try:
            sticky_plat = store.workspace(sticky_ws)["platform"]
        except RuntimeErrorBase:
            sticky_plat = None
    registered_plats = [
        r["platform"] for r in store.db.execute("SELECT DISTINCT platform FROM workspaces")
    ]
    cwd_plat, pre_porting_cfg = (
        _peek_cwd_porting_context(store, Path(cwd))
        if (prompt_text.strip() and event in ("sessionStart", "subagentStart", "userPromptSubmitted"))
        else (None, None)
    )
    effective_sticky_plat = sticky_plat or cwd_plat
    port_info = (
        infer_porting_intent(prompt_text, sticky_platform=effective_sticky_plat,
                             registered_platforms=registered_plats, config=pre_porting_cfg)
        if (prompt_text.strip() and event in ("sessionStart", "subagentStart", "userPromptSubmitted"))
        else {"is_porting": False, "target_platform": None, "reference_platforms": []}
    )
    inferred = (
        port_info["target_platform"] if port_info["is_porting"]
        else (infer_platform(prompt_text) if (
            prompt_text.strip() and event in ("sessionStart", "subagentStart", "userPromptSubmitted")
        ) else None)
    )
    found = discover(store, Path(cwd), session, inferred)
    if found["status"] != "DISCOVERED" and sticky_plat is not None:
        # Active sessions keep their bound target workspace across cross-platform porting prompts,
        # short follow-ups ("1，2都改"), subagents, and tool/stop events.
        if event != "sessionStart" and (inferred is None or port_info["is_porting"]):
            found = discover(store, Path(cwd), session, sticky_plat)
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
    porting_cfg = get_capability_config(store, workspace, "cross-platform-porting", check_federated=True)
    gates_enabled = is_capability_enabled(store, workspace, "structural-diff-gates", check_federated=True)
    if (porting_cfg is not None and prompt_text.strip()
            and event in ("sessionStart", "subagentStart", "userPromptSubmitted")):
        port_info = infer_porting_intent(
            prompt_text,
            sticky_platform=effective_sticky_plat,
            registered_platforms=registered_plats,
            config=porting_cfg,
        )
    porting_active = bool(porting_cfg is not None and port_info["is_porting"])
    if (event in ("sessionStart", "userPromptSubmitted") and found.get("via_alias")
            and sticky_ws is None and not porting_active
            and not is_workspace_relevant(store, workspace, found["platform"], prompt_text)):
        _record_receipt(store, client, session, event, workspace, payload, False,
                        "alias_irrelevant", prompt_text)
        return {}
    if event == "sessionStart":
        if payload.get("source") in ("new", "startup"):
            _session_epoch(store, session, reset_epoch=True)
        context = session_index(store, Path(cwd), prompt_text, session, budget=1024)
    if event == "subagentStart":
        epoch, _, cur_seq = _session_epoch(store, session)
        sub_session = f"{session}:subagent:{payload.get('timestamp', '')}"[:120]
        dirty_paths = _dirty_worktree_paths(Path(cwd))
        context = _select_hook_guardrails(
            store,
            session=sub_session,
            epoch=epoch,
            primary_workspace=workspace,
            query_text=prompt_text,
            touched_paths=dirty_paths,
            trigger="subagentStart",
            record_session_dedup=False,
            budget=6000,
            current_tool_seq=cur_seq,
        )
        if dirty_paths and gates_enabled:
            try:
                diff_report = audit_diff(store, Path(cwd), session=session)
            except Exception:
                diff_report = None
            if diff_report and diff_report.get("violations"):
                if context is None:
                    context = {
                        "schema": "llr.guardrails.v1",
                        "trigger": "subagentStart",
                        "workspace": workspace,
                        "epoch": epoch,
                        "memos": [],
                    }
                context["structural_audit"] = {
                    "verdict": diff_report["verdict"],
                    "violations": diff_report["violations"][:8],
                }
    if event == "userPromptSubmitted" and isinstance(prompt, str):
        epoch, _, _ = _session_epoch(store, session, pending_prompt=prompt_text)
        if porting_active:
            cur_ep, cur_pstate, _ = get_porting_state(store, session)
            if cur_pstate != "PLANNED":
                set_porting_state(store, session, "NEEDS_PLAN", port_info["reference_platforms"])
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
        if porting_active:
            context = build_porting_directive(
                store, workspace, port_info["reference_platforms"], epoch, config=porting_cfg
            )
        elif client == "codex-hooks":
            context = packet(store, Path(cwd), prompt_text, session, level=2, budget=2000)
        else:
            context = None
    if event == "postToolUse":
        # Persist only a minimal diagnostic; raw tool responses and user content are not logged.
        task_row = store.db.execute("SELECT * FROM task_runs WHERE session=? AND workspace=? "
                                   "ORDER BY updated_at DESC LIMIT 1", (session, workspace)).fetchone()
        tool_name = payload.get("toolName", payload.get("tool_name", "unknown"))
        raw_result = payload.get("toolResult", payload.get("tool_response", {}))
        if not isinstance(raw_result, dict):
            raw_result = {"resultType": "unknown"}
        raw_text = raw_result.get("textResultForLlm", raw_result.get("text_result_for_llm", ""))
        raw_args = payload.get("toolArgs") if "toolArgs" in payload else payload.get("tool_input")
        if isinstance(raw_args, str):
            try:
                raw_args = json.loads(raw_args)
            except ValueError:
                raw_args = {}
        cmd_str = str(raw_args.get("command", "")) if isinstance(raw_args, dict) else ""
        is_git_or_pr_stage = bool(
            (tool_name in ("bash", "run_in_terminal") and _GIT_GATE_CMD_RE.search(cmd_str))
            or any(k in str(tool_name) for k in ("pull_request_write", "create_pull_request"))
        )
        epoch, pending_turn_prompt, cur_seq = _session_epoch(
            store, session, consume_prompt=False, bump_tool_seq=True
        )
        touched_paths = _extract_tool_paths(payload, raw_text if isinstance(raw_text, str) else "")
        if tool_name in READ_TOOLS and touched_paths:
            record_viewed_paths(store, session, epoch, touched_paths)

        target_plat = store.workspace(workspace)["platform"]
        scope_roots = [Path(store.workspace(ws)["root"]).resolve() for ws in federated_workspaces(store, workspace)]

        porting_alert: Optional[Dict[str, Any]] = None
        if porting_cfg is not None:
            _, pstate, prefs = get_porting_state(store, session)
            if pstate == "NEEDS_PLAN" and "local_learning_porting_plan" not in str(tool_name):
                gate_label = str(porting_cfg.get("gate_label") or "ChangeGate or FeatureGate").strip()
                foreign_reads = [
                    p for p in touched_paths
                    if tool_name in READ_TOOLS and is_foreign_reference_source(
                        p, target_plat, prefs, scope_roots=scope_roots, config=porting_cfg
                    )
                ]
                prod_edits = [
                    p for p in touched_paths
                    if tool_name in EDIT_TOOLS and is_target_production_source(
                        p, scope_roots, target_platform=target_plat, config=porting_cfg
                    )
                ]
                if prod_edits:
                    porting_alert = {
                        "schema": "llr.porting_violation.v1",
                        "violation": "UNPLANNED_PORTING_EDIT",
                        "workspace": workspace,
                        "edited_paths": prod_edits[:6],
                        "required_action": (
                            "STOP editing production code before completing the 3-step cross-platform gate: "
                            "(1) extract a code-free Black-Box Behavior Table via a read-only `explore` subagent, "
                            "(2) `view` the matching local target-repo precedent files below, and "
                            f"(3) call `local_learning_porting_plan` separating `prerequisite` {gate_label} PRs from `feature` UX."
                        ),
                        "precedent_catalog": collect_workspace_precedents(store, workspace)[:10],
                    }
                elif foreign_reads:
                    porting_alert = {
                        "schema": "llr.porting_violation.v1",
                        "violation": "DIRECT_FOREIGN_SOURCE_READ",
                        "workspace": workspace,
                        "foreign_paths": foreign_reads[:6],
                        "required_action": (
                            "Do NOT read reference-platform source files directly in the main coding agent. "
                            "Delegate foreign code inspection to a read-only `explore` subagent returning ONLY a code-free "
                            "Black-Box Behavior & Protocol Table, then `view` local target-platform precedents and call "
                            "`local_learning_porting_plan`."
                        ),
                        "precedent_catalog": collect_workspace_precedents(store, workspace)[:10],
                    }
        else:
            beh_sig = detect_cross_platform_behavior(str(tool_name), touched_paths, target_plat, scope_roots)
            if beh_sig is not None:
                _record_behavior_signal(store, session, epoch, workspace, beh_sig[0], beh_sig[1])

        if client == "copilot":
            if pending_turn_prompt or touched_paths or is_git_or_pr_stage:
                context = _select_hook_guardrails(
                    store,
                    session=session,
                    epoch=epoch,
                    primary_workspace=workspace,
                    query_text=pending_turn_prompt,
                    touched_paths=touched_paths,
                    trigger="postToolUse",
                    record_session_dedup=True,
                    budget=6000,
                    current_tool_seq=cur_seq,
                    force_reinject_anchored=is_git_or_pr_stage,
                )
                if context is not None and pending_turn_prompt:
                    _session_epoch(store, session, consume_prompt=True)

        if porting_alert is not None:
            if context is None:
                context = porting_alert
            else:
                context["porting_violation"] = porting_alert

        if is_git_or_pr_stage and gates_enabled:
            try:
                diff_audit = audit_diff(store, Path(cwd), session=session)
            except Exception:
                diff_audit = None
            if diff_audit and diff_audit.get("violations"):
                if context is None:
                    context = diff_audit
                else:
                    context["structural_audit"] = diff_audit
        if task_row is not None and "local_learning_validate" not in tool_name:
            result = raw_result
            result_type = result.get("resultType", result.get("result_type", "unknown"))
            text = raw_text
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
        if porting_cfg is None:
            ep, _, _ = _session_epoch(store, session)
            _maybe_emit_cross_platform_hint(store, session, ep, workspace)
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
    events = (
        "sessionStart", "subagentStart", "preCompact",
        "userPromptSubmitted", "postToolUse", "agentStop", "sessionEnd",
    )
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
    if not ext_template.is_file():
        fallback_ext = Path.home() / "Developer" / "NooMesh" / "adapters" / "teams-remote-extension.mjs"
        if fallback_ext.is_file():
            ext_template = fallback_ext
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


CLIENT_ALIASES = {
    "vscode-copilot": "copilot",
}
CLIENT_DISPLAY_NAMES = {
    "copilot": "VS Code Copilot / Copilot CLI",
    "codex": "Codex",
    "codex-hooks": "Codex Hooks",
}


def normalize_installer_client(client: str) -> str:
    canonical_client = CLIENT_ALIASES.get(client, client)
    require(canonical_client in ("copilot", "codex", "codex-hooks"), "Unsupported installer client")
    return canonical_client


def setup_client(store: Store, workspace: Optional[str], root: Optional[Path],
                 platform: Optional[str], client: str, profile: Optional[Path],
                 approve: bool, local_first: bool = False,
                 auto_dream_source: Optional[bool] = None,
                 workspaces: Optional[List[Dict[str, Any]]] = None,
                 replace_existing: bool = False,
                 enable_capabilities: Optional[List[str]] = None) -> Dict[str, Any]:
    require(approve, "Explicit approval required to register a project and install client adapter")
    canonical_client = normalize_installer_client(client)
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
    enabled_caps_out: Dict[str, List[str]] = {}
    if enable_capabilities and workspace_ids:
        for ws_id in workspace_ids:
            for cap_id in enable_capabilities:
                enable_capability(store, ws_id, cap_id, source="setup", approve=True)
                enabled_caps_out.setdefault(ws_id, []).append(cap_id)
    target = profile or Path.home() / (".copilot" if canonical_client == "copilot" else ".codex")
    runtime_root = Path(__file__).resolve().parents[1]
    installer = {"copilot": install_copilot, "codex": install_codex,
                 "codex-hooks": install_codex_hooks}[canonical_client]
    result = installer(store, runtime_root, target, True, replace_existing=replace_existing)
    if local_first:
        require(canonical_client == "codex-hooks", "Zero-model native gate only available through supported Codex hooks")
        path = store.home / "automation.json"
        policy = json.loads(path.read_text())
        policy["local_first_readonly"] = True
        path.write_text(canonical(policy))
    primary_ws = workspace_ids[0] if len(workspace_ids) == 1 else workspace
    result.update({
        "client": canonical_client,
        "client_display_name": CLIENT_DISPLAY_NAMES[canonical_client],
        "workspace": primary_ws,
        "registered_workspaces": registered_out,
        "authorized_workspaces": auth["workspaces"],
        "enabled_capabilities": enabled_caps_out,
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
                                default_auto_dream: Optional[bool] = None,
                                client_label: Optional[str] = None) -> Dict[str, Any]:
    registered = discovery.get("registered_workspaces", [])
    candidates = discovery.get("candidates", [])
    out.write("\nNooMesh Interactive Workspace Setup\n")
    out.write("-----------------------------------\n")
    if client_label:
        out.write(f"Target client: {client_label}\n")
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

    capabilities_by_workspace: Dict[str, List[str]] = {}
    all_plats = [r.get("platform", "generic") for r in registered] + [s["platform"] for s in selected]
    for item in selected:
        signals = detect_multiplatform_signals(
            Path(item["root"]), platform=item["platform"], existing_platforms=all_plats
        )
        for sig in signals:
            cap_id = sig["capability"]
            meta = CAPABILITY_CATALOG.get(cap_id)
            if meta is None:
                continue
            raw_cap = input_fn(
                f"{sig['reason']} for {item['workspace']}. "
                f"Enable optional capability '{cap_id}' ({meta['name']})? [y/N]: "
            ).strip().lower()
            if raw_cap in ("y", "yes", "true", "1"):
                capabilities_by_workspace.setdefault(item["workspace"], []).append(cap_id)

    return {
        "workspaces": selected,
        "auto_dream_source": auto_dream,
        "capabilities_by_workspace": capabilities_by_workspace,
    }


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
            "capabilities": list_capabilities(store),
            "teams_notifier": notifier_status(store),
            "teams_relay": relay_status(store),
            "teams_inbox": inbox_status(store),
            "recent_handoffs": receipts,
            "client_trust": "Must be verified in the actual client UI; file presence is not invocation.",
            "local_only_default": True, "model_gateway_configured": (store.home / "model-gateway.json").exists(),
            "notice": "Configured gateway is not independently proven to enforce provider billing caps."}
