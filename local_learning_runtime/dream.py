"""Deterministic offline consolidation ('dream-pass'): anchor repair, theme hygiene, and turnaround digests."""

import copy
import json
import os
import sqlite3
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from .context import DERIVED_THEME_IDS, _theme_anchor_bytes, build_view
from .core import (MAX_PACKET_BYTES, RuntimeErrorBase, Store, canonical, digest,
                   file_digest, identifier, now, require, require_private_location, workspace_file)
from .history import dream_history
from .learning import HISTORY, load_policy, privacy_key
from .lifecycle import SOURCE_PROVENANCE_KINDS, assess, parsed, record as record_usage
from .memos import verify_memo_spec
from .reflection import reflection_groups
from .platform_compat import safe_chmod
from .privacy import sanitize


def _collectors_path(store: Store) -> Path:
    path = store.home / "dream-collectors.json"
    require_private_location(path)
    return path


def _load_collectors_map(store: Store) -> Dict[str, List[Dict[str, Any]]]:
    path = _collectors_path(store)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_collectors_map(store: Store, mapping: Dict[str, List[Dict[str, Any]]]) -> None:
    path = _collectors_path(store)
    clean = {ws: items for ws, items in sorted(mapping.items()) if items}
    if not clean:
        if path.is_file():
            path.unlink()
        return
    path.write_text(canonical(clean), encoding="utf-8")
    safe_chmod(path, 0o600)


def register_dream_collector(store: Store, workspace: str, name: str,
                             argv: List[str], timeout_seconds: int = 60,
                             approve: bool = False) -> Dict[str, Any]:
    require(approve, "Explicit approval required to register a workspace dream collector")
    store.workspace(workspace)
    load_policy(store, workspace)
    identifier(name, "Dream collector")
    require(isinstance(argv, list) and 1 <= len(argv) <= 24
            and all(isinstance(x, str) and 0 < len(x) <= 512 for x in argv),
            "Collector argv must be 1-24 non-empty bounded strings")
    exe = Path(argv[0])
    require(exe.is_absolute() and exe.is_file(), "Collector executable must be an existing absolute file path")
    require(type(timeout_seconds) is int and 5 <= timeout_seconds <= 90,
            "Collector timeout_seconds must be an integer between 5 and 90")
    safe_argv, redactions = sanitize(argv, privacy_key(store))
    require(not redactions, "Collector argv cannot embed secrets or private literals")
    mapping = _load_collectors_map(store)
    entries = [item for item in mapping.get(workspace, []) if item.get("name") != name]
    require(len(entries) < 8, "At most 8 dream collectors per workspace")
    record = {
        "name": name,
        "argv": safe_argv,
        "timeout_seconds": timeout_seconds,
        "updated_at": now(),
    }
    entries.append(record)
    mapping[workspace] = entries
    _save_collectors_map(store, mapping)
    return {"status": "COLLECTOR_REGISTERED", "workspace": workspace, "collector": record}


def remove_dream_collector(store: Store, workspace: str, name: str,
                           approve: bool = False) -> Dict[str, Any]:
    require(approve, "Explicit approval required to remove a workspace dream collector")
    identifier(name, "Dream collector")
    mapping = _load_collectors_map(store)
    before = list(mapping.get(workspace, []))
    after = [item for item in before if item.get("name") != name]
    mapping[workspace] = after
    _save_collectors_map(store, mapping)
    return {"status": "COLLECTOR_REMOVED" if len(after) < len(before) else "NOT_FOUND",
            "workspace": workspace, "name": name}


def purge_workspace_dream_collectors(store: Store, workspace: str) -> None:
    mapping = _load_collectors_map(store)
    if workspace in mapping:
        mapping.pop(workspace, None)
        _save_collectors_map(store, mapping)


def list_dream_collectors(store: Store, workspace: Optional[str] = None) -> Dict[str, Any]:
    mapping = _load_collectors_map(store)
    if workspace is not None:
        return {"workspace": workspace, "collectors": list(mapping.get(workspace, []))}
    return {"collectors_by_workspace": mapping}


def _run_dream_collectors(store: Store, workspace: str, root: Path,
                          apply: bool) -> List[Dict[str, Any]]:
    entries = _load_collectors_map(store).get(workspace, [])
    if not entries:
        return []
    if not apply:
        return [{"name": str(item.get("name", "")), "status": "DRY_RUN_SKIPPED"} for item in entries]
    if not root.is_dir():
        return [{"name": str(item.get("name", "")), "status": "SKIPPED_MISSING_WORKSPACE_ROOT"}
                for item in entries]

    key = privacy_key(store)
    outcomes: List[Dict[str, Any]] = []
    for item in entries[:8]:
        name = str(item.get("name", "collector"))[:64]
        argv = item.get("argv")
        timeout_sec = int(item.get("timeout_seconds", 60) or 60)
        timeout_sec = max(5, min(90, timeout_sec))
        if not isinstance(argv, list) or not argv or not os.path.isfile(str(argv[0])):
            outcomes.append({"name": name, "status": "SKIPPED_MISSING_EXECUTABLE"})
            continue
        env = dict(os.environ)
        env.update({
            "LLR_WORKSPACE": workspace,
            "LLR_WORKSPACE_ROOT": str(root),
            "LLR_STATE_HOME": str(store.home),
        })
        try:
            completed = subprocess.run(
                [str(x) for x in argv],
                cwd=str(root),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
        except subprocess.TimeoutExpired:
            outcomes.append({"name": name, "status": "TIMEOUT", "timeout_seconds": timeout_sec})
            continue
        except OSError as exc:
            outcomes.append({"name": name, "status": "EXEC_ERROR",
                             "reason": sanitize(str(exc)[:180], key)[0]})
            continue

        raw_out = (completed.stdout or "").strip()
        if completed.returncode != 0:
            err_txt = (completed.stderr or raw_out or f"exit {completed.returncode}").strip()
            outcomes.append({
                "name": name,
                "status": "FAILED",
                "exit_code": completed.returncode,
                "reason": sanitize(err_txt[:200], key)[0],
            })
            continue

        summary: Dict[str, Any] = {"name": name, "status": "OK", "model_calls": 0}
        if raw_out and len(raw_out.encode("utf-8")) <= 64_000:
            try:
                parsed_json = json.loads(raw_out)
                if isinstance(parsed_json, dict):
                    for k in ("scanned_prs", "scanned_items", "new_findings_count",
                              "anchor_backed_drafts_count", "hotspots_count",
                              "distilled_pairs", "with_code_contrast"):
                        val = parsed_json.get(k)
                        if type(val) is int:
                            summary[k] = val
                    sub_status = parsed_json.get("status")
                    if isinstance(sub_status, str) and sub_status.startswith("SKIPPED_"):
                        summary["status"] = sub_status
            except ValueError:
                pass
        outcomes.append(summary)
    return outcomes


_TOOL_SIGNAL_NOTICE = "仅反映工具返回状态，任务是否完成和原因均待核实。"
# Only these fixed descriptions can appear in a reader-facing title. Tool names
# may be custom strings, so never interpolate names, arguments or diagnostics.
_TOOL_TITLES = {
    "bash": "终端命令", "run_in_terminal": "终端命令", "exec_command": "终端命令",
    "read": "文件读取", "read_file": "文件读取", "view": "文件读取",
    "edit": "文件编辑", "apply_patch": "文件编辑", "write_file": "文件编辑",
    "test": "测试工具", "run_tests": "测试工具", "build": "构建工具",
    "search": "搜索工具", "grep": "搜索工具",
}


def _tool_recoveries(rows):
    """Read newest first. A later failure cancels an older recovery for that pair."""
    latest = {}
    for row in rows:
        tool = row["tool"]
        if not tool.strip() or tool.strip().casefold() == "unknown":
            continue
        key = (row["task_run"], tool)
        if key not in latest:
            latest[key] = row["result_type"]
        elif latest[key] == "success" and row["result_type"] == "failure":
            latest[key] = "counted"
            yield row


def _collect_turnarounds(store: Store, workspace: str, limit: int = 8) -> List[Dict[str, Any]]:
    episodes: List[Dict[str, Any]] = []
    tasks = store.db.execute(
        "SELECT id,title FROM task_runs WHERE workspace=? AND state<>? ORDER BY updated_at DESC,id LIMIT 64",
        (workspace, HISTORY))
    for task in tasks:
        traces = store.db.execute(
            "SELECT task_run,tool,result_type,detail FROM tool_traces WHERE task_run=? "
            "AND result_type IN ('failure','success') ORDER BY created_at DESC,rowid DESC LIMIT 256",
            (task["id"],))
        failure = next(_tool_recoveries(traces), None)
        if failure is None:
            continue
        episodes.append({
            "task_run": task["id"], "title": task["title"][:120],
            "failed_tool": failure["tool"], "error_signature": failure["detail"][:200],
            "recovered_via": [failure["tool"]], "basis": "tool_signal", "notice": _TOOL_SIGNAL_NOTICE,
        })
        if len(episodes) >= limit:
            break
    return episodes


def recovery_candidates(store: Store, workspace: str, since: str, until: str) -> List[Dict[str, Any]]:
    """Bounded, workspace-local signals for human review. Never publish or infer a fix."""
    store.workspace(workspace)
    start, end = parsed(since), parsed(until)
    require(start is not None and end is not None and start <= end, "Invalid recovery interval")
    rows = store.db.execute(
        "SELECT r.task_run,r.tool,r.result_type FROM tool_traces r JOIN task_runs t ON t.id=r.task_run "
        "WHERE t.workspace=? AND r.created_at>=? AND r.created_at<=? "
        "AND r.result_type IN ('failure','success') ORDER BY r.created_at DESC,r.rowid DESC LIMIT 4096",
        (workspace, start.isoformat(), end.isoformat()))
    tasks = {}
    for row in _tool_recoveries(rows):
        tasks.setdefault(row["tool"], set()).add(row["task_run"])
    # Count by exact tool identity first. Two unrelated custom tools must never
    # make one recurring signal merely because their public labels coincide.
    results = []
    seen = set()
    for tool in sorted(tasks, key=lambda name: (-len(tasks[name]), name)):
        label = _TOOL_TITLES.get(tool, "同一工具")
        if len(tasks[tool]) < 2 or label in seen:
            continue
        seen.add(label)
        results.append({"title": label + "先报错后返回成功，复核两次调用的输入和条件",
                        "task_count": len(tasks[tool]), "status": "FOR_REVIEW",
                        "basis": "tool_signal", "notice": _TOOL_SIGNAL_NOTICE})
        if len(results) >= 3:
            break
    return results


def dream_pass(store: Store, workspace: str, apply: bool = False,
               approve: bool = False) -> Dict[str, Any]:
    require(not apply or approve,
            "Explicit approval required to apply offline dream consolidation")
    scope = store.workspace(workspace)
    root = Path(scope["root"])
    history = dream_history(store, workspace, apply)
    collector_runs = _run_dream_collectors(store, workspace, root, apply=apply)
    reanchorable: List[Dict[str, Any]] = []
    reanchored: List[Dict[str, Any]] = []
    broken_anchors: List[Dict[str, Any]] = []
    held_memos = set()

    for row in store.db.execute(
            "SELECT * FROM memos WHERE workspace=? AND lifecycle='active' ORDER BY id",
            (workspace,)).fetchall():
        spec = json.loads(row["body"])
        try:
            ver = verify_memo_spec(store, spec, require_exact=False)
        except (RuntimeErrorBase, OSError, ValueError) as exc:
            broken_anchors.append({"kind": "memo", "id": row["id"], "reason": str(exc)})
            continue
        health = assess(store, workspace, "memo", row["id"])
        if health["status"] in ("REVIEW_REQUIRED", "BLOCKED"):
            held_memos.add(row["id"])
            continue
        needs_refresh = bool(ver["anchor_drift"]) or health["review_due"] or health["status"] == "EXPIRED"
        if not needs_refresh:
            continue
        reanchorable.append({"kind": "memo", "id": row["id"],
                             "drifted_files": ver["anchor_drift"],
                             "memory_status": health["status"]})
        if apply:
            updated_spec = copy.deepcopy(spec)
            # Use only digests from the checked snapshot. A racing edit must pass
            # the next Dream scan before we can adopt its content.
            anchors = updated_spec["verification"]["anchors"] + updated_spec.get("precedents", [])
            for anchor, checked in zip(anchors, ver["anchors"] + ver["precedents"]):
                anchor["sha256"] = checked["current_sha256"]
            try:
                verify_memo_spec(store, updated_spec, require_exact=True)
            except (RuntimeErrorBase, OSError, ValueError) as exc:
                broken_anchors.append({"kind": "memo", "id": row["id"], "reason": str(exc)})
                continue
            body = canonical(updated_spec)
            fingerprint = digest(body.encode())
            ts = now()
            version = row["version"] + 1
            with store.transaction():
                current = store.db.execute(
                    "SELECT version FROM memos WHERE workspace=? AND id=?",
                    (workspace, row["id"])).fetchone()
                require(current is not None and current["version"] == row["version"],
                        "Concurrent memo update during dream-pass")
                # New feedback can arrive without changing the memo's version.
                if assess(store, workspace, "memo", row["id"])["status"] in ("REVIEW_REQUIRED", "BLOCKED"):
                    held_memos.add(row["id"])
                    reanchorable.pop()
                    continue
                store.db.execute(
                    "UPDATE memos SET version=?,body=?,fingerprint=?,updated_at=? "
                    "WHERE workspace=? AND id=?",
                    (version, body, fingerprint, ts, workspace, row["id"]))
                store.db.execute("INSERT INTO memo_versions VALUES (?,?,?,?,?)",
                                 (workspace, row["id"], version, body, fingerprint))
                record_usage(store, workspace, "memo", row["id"], version,
                             "anchor_refreshed", "dream-pass",
                             "dream-memo:" + fingerprint[:24], occurred_at=ts)
            reanchored.append({"kind": "memo", "id": row["id"], "version": version})

    for claim_id, claim in sorted(store.snapshot().items()):
        if claim["spec"]["workspace"] != workspace or claim.get("lifecycle") != "active":
            continue
        spec = claim["spec"]
        prov_kind = spec.get("provenance", {}).get("kind")
        has_symbols = any("symbols" in a for a in spec["anchors"])
        if prov_kind not in SOURCE_PROVENANCE_KINDS and not has_symbols:
            continue
        conflict = store.db.execute(
            "SELECT 1 FROM knowledge_relations r JOIN milestones m ON m.id=r.target "
            "WHERE m.claim_id=? AND r.relation IN ('contradicts','supersedes') LIMIT 1",
            (claim_id,)).fetchone()
        if conflict:
            broken_anchors.append({"kind": "claim", "id": claim_id,
                                   "reason": "Conflicting/superseding candidate requires reconciliation"})
            continue
        try:
            ver = store.verify(spec, require_exact_anchors=False)
        except (RuntimeErrorBase, OSError, ValueError) as exc:
            broken_anchors.append({"kind": "claim", "id": claim_id, "reason": str(exc)})
            continue
        if ver["verdict"] != "PASS":
            broken_anchors.append({"kind": "claim", "id": claim_id, "reason": "Evidence check failed"})
            continue
        health = assess(store, workspace, "claim", claim_id)
        needs_refresh = bool(ver["anchor_drift"]) or (
            prov_kind in SOURCE_PROVENANCE_KINDS
            and (health["review_due"] or health["status"] == "EXPIRED"))
        if not needs_refresh:
            continue
        reanchorable.append({"kind": "claim", "id": claim_id,
                             "drifted_files": ver["anchor_drift"],
                             "memory_status": health["status"]})
        if apply:
            updated_spec = copy.deepcopy(spec)
            for anchor in updated_spec["anchors"]:
                anchor["sha256"] = file_digest(workspace_file(root, anchor["path"]))
            ts = now()
            if isinstance(updated_spec.get("provenance"), dict):
                updated_spec["provenance"] = dict(updated_spec["provenance"], validated_at=ts)
            cand = store.propose(updated_spec)
            current = store.snapshot().get(claim_id)
            require(current is not None and current["version"] == claim["version"],
                    "Concurrent claim update during dream-pass")
            published = store.accept(cand["candidate_id"], current["version"], store.revision(), True)
            record_usage(store, workspace, "claim", claim_id, published["version"],
                         "verified_success", "dream-pass",
                         "dream-claim:" + published["revision"][:24], occurred_at=ts)
            reanchored.append({"kind": "claim", "id": claim_id, "version": published["version"]})

    view = build_view(store)
    active_nodes = {k for k, v in view["nodes"].items()
                    if v["workspace"] == workspace
                    and v["status"] in ("active", "verified", "UNVERIFIED_LEGACY")}
    theme_repairs: List[Dict[str, Any]] = []
    bloat_warnings: List[Dict[str, Any]] = []
    covered_nodes = set()

    for row in store.db.execute("SELECT id,body FROM themes WHERE workspace=? ORDER BY id",
                                (workspace,)).fetchall():
        if row["id"] in DERIVED_THEME_IDS:
            continue
        theme = json.loads(row["body"])
        new_members: List[str] = []
        dangling: List[str] = []
        remapped: List[Dict[str, str]] = []
        for member in theme["members"]:
            if member in active_nodes:
                new_members.append(member)
            elif member.startswith("claim:"):
                replacement = "memo:" + workspace + ":" + member.split(":", 1)[1]
                if replacement in active_nodes:
                    new_members.append(replacement)
                    remapped.append({"from": member, "to": replacement})
                else:
                    dangling.append(member)
            else:
                dangling.append(member)
        new_members = list(dict.fromkeys(new_members))
        if new_members != theme["members"]:
            repair = {"theme": row["id"], "dangling": dangling,
                      "remapped": remapped, "applied": apply}
            theme_repairs.append(repair)
            if apply:
                updated_theme = dict(theme, members=new_members,
                                     version=theme.get("version", 1) + 1)
                with store.transaction():
                    store.db.execute("UPDATE themes SET body=? WHERE workspace=? AND id=?",
                                     (canonical(updated_theme), workspace, row["id"]))
                theme = updated_theme
        covered_nodes.update(new_members)
        source_bytes = _theme_anchor_bytes(store, workspace, new_members)
        theme_bytes = len(canonical(theme).encode())
        if source_bytes > 0 and theme_bytes > source_bytes:
            bloat_warnings.append({"theme": row["id"], "theme_bytes": theme_bytes,
                                   "anchored_source_bytes": source_bytes})

    if apply and (reanchored or theme_repairs):
        view = build_view(store)
    excluded = held_memos | {entry["id"] for entry in broken_anchors if entry["kind"] == "memo"}
    unmapped = sorted(
        k for k, v in view["nodes"].items()
        if v["workspace"] == workspace and v["kind"] in ("solution", "memo", "claim")
        and v["status"] in ("active", "verified") and k not in covered_nodes
        and (v["kind"] != "memo" or v["detail"]["spec"]["id"] not in excluded)
    )
    turnarounds = _collect_turnarounds(store, workspace)
    end = parsed(now())
    signals = recovery_candidates(store, workspace, (end - timedelta(days=7)).isoformat(), end.isoformat())
    comparisons = reflection_groups(node["detail"]["spec"] for node in view["nodes"].values()
                                    if node["workspace"] == workspace and node["kind"] == "memo"
                                    and node["status"] == "active"
                                    and node["detail"]["spec"]["id"] not in excluded)
    if apply:
        from .investigation import sync_hook_investigation_time
        sync_hook_investigation_time(store, workspace=workspace)

    # Incrementally refresh materialized 5-layer repo graph, norms, and module priors during dream-pass.
    repo_graph_refresh: Dict[str, Any] = {"status": "NO_MATERIALIZED_GRAPH"}
    from .repo_full_graph import has_materialized_graph, sync_repo
    if has_materialized_graph(store, workspace):
        priors_cnt = store.db.execute(
            "SELECT count(*) FROM repo_module_priors WHERE workspace=?", (workspace,),
        ).fetchone()[0]
        if not apply:
            repo_graph_refresh = {"status": "DRY_RUN_READY", "total_priors": priors_cnt}
        elif not root.is_dir():
            repo_graph_refresh = {"status": "SKIPPED_MISSING_WORKSPACE_ROOT", "total_priors": priors_cnt}
        else:
            try:
                sync_res = sync_repo(store, workspace, max_seconds=30)
                repo_graph_refresh = {
                    "status": "SYNCED",
                    "parsed_new": sync_res.get("parsed_new", 0),
                    "reused": sync_res.get("reused", 0),
                    "removed": sync_res.get("removed", 0),
                    "norms": sync_res.get("norms", 0),
                    "priors_synthesized": sync_res.get("priors_synthesized", 0),
                    "total_priors": sync_res.get("total_priors", priors_cnt),
                }
            except (RuntimeErrorBase, OSError, ValueError) as exc:
                repo_graph_refresh = {"status": "SYNC_ERROR", "reason": str(exc)[:160]}

    # Reconcile DPO preference-pair lifecycle (stale/superseded/evicted) and scan for rulepack promotion candidates.
    from .dpo_metabolism import reconcile_dpo_lifecycle, synthesize_rulepack_candidates
    dpo_meta = reconcile_dpo_lifecycle(store, workspace, apply=apply)
    rp_promo = synthesize_rulepack_candidates(store, workspace, apply=apply)
    dpo_metabolism_summary = {
        "status": dpo_meta["status"],
        "checked": dpo_meta["checked"],
        "active": dpo_meta["active"],
        "stale": dpo_meta["stale"],
        "superseded": dpo_meta["superseded"],
        "evicted": dpo_meta["evicted"],
        "reactivated": dpo_meta["reactivated"],
        "pending_rulepack_candidates": rp_promo["pending_total"],
        "newly_proposed_candidates": rp_promo["proposed_count"],
    }

    # Refresh the workspace's Periodic Table ('Repo Atlas') slots when materialized or already initialized.
    repo_atlas_summary: Dict[str, Any] = {"status": "SKIPPED"}
    from .repo_atlas import show_repo_atlas, sync_repo_atlas
    has_slots = store.db.execute(
        "SELECT 1 FROM repo_knowledge_slots WHERE workspace=? LIMIT 1", (workspace,),
    ).fetchone() is not None
    if has_materialized_graph(store, workspace) or has_slots:
        if apply:
            atlas_res = sync_repo_atlas(store, workspace)
            repo_atlas_summary = {
                "status": "SYNCED",
                "archetype": atlas_res["archetype"],
                "total_slots": atlas_res["total_slots"],
                "completeness_pct": atlas_res["completeness_pct"],
                "drifted": atlas_res["maturity_counts"].get("DRIFTED", 0),
            }
        else:
            atlas_res = show_repo_atlas(store, workspace)
            repo_atlas_summary = {
                "status": "DRY_RUN_READY",
                "archetype": atlas_res["archetype"],
                "total_slots": atlas_res["total_slots"],
                "completeness_pct": atlas_res["completeness_pct"],
                "drifted": atlas_res["maturity_counts"].get("DRIFTED", 0),
            }

    from .episodes import patterns
    groups = patterns(store, workspace)
    result: Dict[str, Any] = {
        "schema": "llr.dream.v1",
        "task_history": history,
        "episode_patterns": groups,
        "workspace": workspace,
        "mode": "APPLIED" if apply else "DRY_RUN",
        "revision": view["revision"],
        "reanchorable": reanchorable[:24],
        "reanchored": reanchored[:24],
        "broken_anchors": broken_anchors[:24],
        "held_memo_count": len(held_memos),
        "theme_repairs": theme_repairs[:16],
        "bloat_warnings": bloat_warnings[:16],
        "unmapped_verified_count": len(unmapped),
        "unmapped_verified_sample": unmapped[:12],
        "turnaround_episodes": turnarounds,
        "recovery_candidates": signals,
        "compare_lessons": comparisons,
        "collector_runs": collector_runs,
        "repo_graph_refresh": repo_graph_refresh,
        "dpo_metabolism": dpo_metabolism_summary,
        "repo_atlas": repo_atlas_summary,
        "model_calls": 0,
        "notice": "Deterministic offline consolidation only; runtime claims without symbol anchors "
                  "still require approved App revalidation.",
    }
    while len(canonical(result).encode()) > MAX_PACKET_BYTES and groups:
        groups.pop()
    while len(canonical(result).encode()) > MAX_PACKET_BYTES and comparisons:
        comparisons.pop()
    while len(canonical(result).encode()) > MAX_PACKET_BYTES and result["turnaround_episodes"]:
        result["turnaround_episodes"].pop()
    while len(canonical(result).encode()) > MAX_PACKET_BYTES and signals:
        signals.pop()
    while len(canonical(result).encode()) > MAX_PACKET_BYTES and result["broken_anchors"]:
        result["broken_anchors"].pop()
    return result


def run_idle_dreams(store: Store) -> List[Dict[str, Any]]:
    policy_path = store.home / "automation.json"
    if not policy_path.is_file():
        return []
    try:
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if policy.get("local_only") is not True or policy.get("auto_dream_source") is not True:
        return []
    interval = policy.get("dream_interval_seconds", 43200)
    if type(interval) is not int or interval < 60:
        interval = 43200
    clock = parsed(now())
    completed: List[Dict[str, Any]] = []
    for workspace in policy.get("workspaces", []):
        row = store.db.execute("SELECT root FROM workspaces WHERE id=?", (workspace,)).fetchone()
        if row is None or not Path(row["root"]).is_dir():
            continue
        if store.db.execute("SELECT 1 FROM missions WHERE workspace=? AND state IN ('RUNNING','WAITING_AGENT') LIMIT 1",
                            (workspace,)).fetchone():
            continue
        if store.db.execute("SELECT 1 FROM solution_runs WHERE workspace=? AND state='RUNNING' LIMIT 1",
                            (workspace,)).fetchone():
            continue
        state_key = "last_dream:" + workspace
        last_row = store.db.execute("SELECT value FROM state WHERE key=?", (state_key,)).fetchone()
        last_ts = parsed(last_row["value"]) if last_row else None
        if last_ts and clock and (clock - last_ts).total_seconds() < interval:
            continue
        try:
            report = dream_pass(store, workspace, apply=True, approve=True)
            # Only idle Dream consults explicit, per-workspace local teaching consent.
            # A dry run or an ordinary source refresh never initiates inference.
            from .teaching import idle_teaching
            from .growth import idle_host
            from .repo_atlas_learner import idle_atlas_learn
            from .repo_consolidate import auto_consolidate_next_facet, run_incremental_evolution_tick
            host_job = idle_host(store, workspace)
            teaching = (idle_teaching(store, workspace) if host_job == "DISABLED"
                        else {"status": "HOST_SELECTED", "attempts": 0})
            atlas_learn = idle_atlas_learn(store, workspace)
            reinforce_tick: Dict[str, Any] = {"status": "DISABLED", "studies_completed": 0}
            auto_cons: Dict[str, Any] = {"status": "SKIPPED"}
            if atlas_learn.get("status") != "DISABLED":
                try:
                    evo = run_incremental_evolution_tick(
                        store, workspace, max_studies=2, approve=True,
                    )
                    reinforce_tick = {
                        "status": "EVOLVED" if evo.get("studies_completed") or evo.get("fp_patterns_stripped") else "STEADY",
                        "studies_completed": int(evo.get("studies_completed", 0)),
                        "fp_patterns_stripped": int(evo.get("fp_patterns_stripped", 0)),
                        "noisy_laws_retired": int(evo.get("noisy_laws_retired", 0)),
                        "benchmark": evo.get("benchmark") or {},
                        "next_consolidation_facet": ((evo.get("next_consolidation_facet") or {}).get("facet_id") or ""),
                    }
                    auto_cons = auto_consolidate_next_facet(
                        store, workspace, min_raw_laws=5, approve=True,
                    )
                except (RuntimeErrorBase, ValueError, OSError):
                    reinforce_tick = {"status": "SKIPPED_ERROR", "studies_completed": 0}
            ts = now()
            receipt_body = {
                "state_home": str(store.home),
                "workspace": workspace,
                "event": "autoDreamPass",
                "host_pid": os.getpid(),
                "task_history": report["task_history"],
                "reanchored": len(report["reanchored"]),
                "theme_repairs": len(report["theme_repairs"]),
                "broken_anchors": len(report["broken_anchors"]),
                "collector_runs": len(report.get("collector_runs", [])),
                "teaching": teaching,
                "atlas_learn": atlas_learn,
                "reinforce_loop": {
                    "status": reinforce_tick.get("status", "SKIPPED"),
                    "studies_completed": int(reinforce_tick.get("studies_completed", 0)),
                    "fp_patterns_stripped": int(reinforce_tick.get("fp_patterns_stripped", 0)),
                    "noisy_laws_retired": int(reinforce_tick.get("noisy_laws_retired", 0)),
                    "next_consolidation_facet": reinforce_tick.get("next_consolidation_facet", ""),
                    "auto_consolidation_status": auto_cons.get("status", "SKIPPED"),
                    "convergence_score": ((reinforce_tick.get("benchmark") or {}).get("convergence_score")),
                },
                "host_job": host_job,
                "model_calls": ((1 if teaching["status"] == "GENERATED" else
                                 None if teaching["attempts"] else 0)
                                if not atlas_learn.get("attempts")
                                else (int(atlas_learn.get("attempts", 0))
                                      + (1 if teaching["status"] == "GENERATED" else 0))),
            }
            receipt_id = digest(canonical(["host-idle", workspace, ts, receipt_body]).encode())
            with store.transaction():
                store.db.execute("INSERT INTO state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                 (state_key, ts))
                store.db.execute("INSERT OR IGNORE INTO client_receipts VALUES (?,?,?,?,?,?,?)",
                                 (receipt_id, "host-idle", "host-idle", "autoDreamPass",
                                  workspace, canonical(receipt_body), ts))
            completed.append(receipt_body)
        except (RuntimeErrorBase, OSError, ValueError, sqlite3.Error) as exc:
            print(f"Idle dream skipped workspace {workspace}: {type(exc).__name__}",
                  file=sys.stderr, flush=True)
    return completed
