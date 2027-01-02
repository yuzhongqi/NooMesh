"""macOS Menu Bar status item & live local-knowledge dashboard manager."""

import json
import hashlib
import os
import plistlib
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .core import (RuntimeErrorBase, Store, canonical, digest, file_digest, identifier, now,
                   require, require_private_location, verify_anchor, workspace_file)
from .inbox import load_inbox_config
from .investigation import time_gauge_summary, time_report, time_summary
from .knowledge import export_portal
from .learning import HISTORY
from .lifecycle import event_kind, parsed
from .notifier import default_machine_name, evaluate_teams_network_gate, load_notifier_config
from .platform_compat import (detached_popen_kwargs, is_lock_held, open_path_in_os,
                              reap_detached_process, safe_chmod, terminate_process)
from .relay import load_relay_config
from .tokens import build_token_profiles, evaluate_hit_events, fallback_profile, format_tokens

LAUNCH_AGENT_LABEL = "com.noomesh.menubar"
LEGACY_LAUNCH_AGENT_LABEL = "com.cloneyourself.menubar"
WINDOWS_STARTUP_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
WINDOWS_STARTUP_VALUE_NAME = "NooMeshTray"


def _lock_held(lock_file: Path) -> bool:
    return is_lock_held(lock_file)


def _windows_startup_command() -> Optional[str]:
    if sys.platform != "win32":
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WINDOWS_STARTUP_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _kind = winreg.QueryValueEx(key, WINDOWS_STARTUP_VALUE_NAME)
            return str(val) if val else None
    except OSError:
        return None


def _read_pid(pid_file: Path) -> Optional[int]:
    if not pid_file.is_file():
        return None
    try:
        val = int(pid_file.read_text(encoding="utf-8-sig").strip())
        return val if val > 1 else None
    except (OSError, ValueError):
        return None


def probe_host_running(home: Path) -> Dict[str, Any]:
    home = home.expanduser().resolve()
    online = _lock_held(home / "host-owner.lock")
    pid = _read_pid(home / "host.pid") if online else None
    return {"online": online, "pid": pid}


def probe_menubar_running(home: Path) -> Dict[str, Any]:
    home = home.expanduser().resolve()
    running = _lock_held(home / "menubar.lock")
    pid = _read_pid(home / "menubar.pid") if running else None
    if sys.platform == "win32":
        startup_cmd = _windows_startup_command()
        return {
            "running": running,
            "pid": pid,
            "login_agent_installed": bool(startup_cmd),
            "login_agent_path": (
                f"HKCU\\{WINDOWS_STARTUP_REG_PATH}\\{WINDOWS_STARTUP_VALUE_NAME}"
                if startup_cmd else None
            ),
        }
    plist_path = Path.home() / "Library" / "LaunchAgents" / (LAUNCH_AGENT_LABEL + ".plist")
    return {
        "running": running,
        "pid": pid,
        "login_agent_installed": plist_path.is_file(),
        "login_agent_path": str(plist_path) if plist_path.is_file() else None,
    }


def relative_time_zh(iso_value: Optional[str], clock: datetime) -> str:
    ts = parsed(iso_value)
    if ts is None:
        return ""
    sec = max(0.0, (clock - ts).total_seconds())
    if sec < 45:
        return "刚刚"
    if sec < 3600:
        return f"{int(sec // 60)}分钟前"
    if sec < 86400:
        return f"{int(sec // 3600)}小时前"
    days = int(sec // 86400)
    if days == 1:
        return "昨天"
    return f"{days}天前"


_FOLLOWUP_PREFIXES = (
    "为什么", "那你", "你可以", "你在", "目前进度", "如果", "请继续", "继续", "需要", "好的", "ok",
)


def _clean_task_title(raw_title: str) -> str:
    if not raw_title:
        return ""
    text = str(raw_title).strip()
    if text.startswith("<system_notification>"):
        return ""
    # Unwrap Codex attachment preamble to extract the user's actual request
    marker = re.search(r"(?m)^## My request(?: for Codex)?:", text)
    if marker:
        text = text[marker.end():].strip()
    elif text.startswith("# Files mentioned by the user"):
        lines_after = [
            ln for ln in text.splitlines()[1:]
            if ln.strip() and not ln.lstrip().startswith(("-", "*"))
        ]
        text = "\n".join(lines_after).strip()

    # Strip local file:// markdown links (e.g. pasted Screenshot attachments) before extracting human request
    had_file_attachment = bool(re.search(r"file://", text, flags=re.I))
    text = re.sub(r"\[[^\]]*\]\(file://[^)\s]+\)", " ", text, flags=re.I)
    text = re.sub(r"file://\S+", " ", text, flags=re.I)
    # Convert markdown links [label](url) -> label
    text = re.sub(r"\[([^\]]+)\]\(https?://[^)\s]+\)", r"\1", text)
    # Compact Azure DevOps / GitHub PR, WorkItem, and Incident URLs into crisp human badges
    text = re.sub(r"https?://[^\s)>]+/pullrequest/(\d+)[^\s)>]*", r"PR #\1 ", text, flags=re.I)
    text = re.sub(r"https?://github\.com/[^/\s]+/[^/\s]+/pull/(\d+)[^\s)>]*", r"PR #\1 ", text, flags=re.I)
    text = re.sub(r"https?://[^\s)>]+/_workitems/edit/(\d+)[^\s)>]*", r"Bug #\1 ", text, flags=re.I)
    text = re.sub(r"https?://[^\s)>]+/incidents/details/(\d+)[^\s)>]*", r"IcM #\1 ", text, flags=re.I)
    # Strip remaining bare URLs so long URLs never swallow the human summary
    text = re.sub(r"https?://\S+", " ", text)
    # Strip markdown emphasis/code/heading noise
    text = re.sub(r"[*_`]+", "", text)

    chosen = ""
    for raw_ln in text.splitlines():
        ln = re.sub(r"^(?:#{1,6}\s+|>\s+|[-•]\s+)", "", raw_ln.strip())
        ln = re.sub(r"###\s*", " ", ln)
        ln = re.sub(r"\s+", " ", ln).strip(" ，,。:：|-")
        if len(ln) >= 2:
            chosen = ln
            break
    if not chosen and had_file_attachment:
        return "附截图对话"
    return chosen[:96]


def humanize_knowledge_title(raw_title: Optional[str], statement: str = "",
                             fallback_id: str = "") -> str:
    candidate = str(raw_title or "").strip()
    stmt = str(statement or "").strip()
    probe = candidate or stmt
    ui_match = re.search(
        r"unique enabled UI node\s+(?:[A-Za-z0-9_.]+:id/)?([A-Za-z0-9_.-]+)",
        probe,
        re.I,
    )
    if ui_match and (not candidate or candidate.lower().startswith("in this recorded run")):
        view_id = ui_match.group(1)
        return f"UI 节点实测校验：{view_id} 启动前后唯一且可用"
    if not candidate and stmt.lower().startswith("recorded runtime predicates"):
        return f"运行时断言实测：{fallback_id[:28]}"
    if candidate.lower().startswith("user-authorized "):
        candidate = candidate[len("User-authorized "):].strip()
    return re.sub(r"\s+", " ", candidate or stmt or fallback_id)[:240]


def _ide_session_titles(session_ids: Iterable[str]) -> Dict[str, str]:
    sids = [s for s in session_ids if s]
    if not sids:
        return {}
    resolved: Dict[str, str] = {}
    copilot_base = Path.home() / ".copilot" / "session-state"
    if copilot_base.is_dir():
        for sid in sids:
            sdir = copilot_base / sid
            if not sdir.is_dir():
                continue
            ws_yaml = sdir / "workspace.yaml"
            yaml_title = ""
            if ws_yaml.is_file():
                try:
                    lines = ws_yaml.read_text(encoding="utf-8", errors="ignore").splitlines()
                    for idx, ln in enumerate(lines):
                        if ln.startswith("name:"):
                            rest = ln[5:].strip().strip("'\"")
                            if rest in ("|-", "|", ">-", ">", ""):
                                block = []
                                for sub in lines[idx + 1:]:
                                    if sub.startswith("  "):
                                        block.append(sub.strip())
                                    else:
                                        break
                                yaml_title = _clean_task_title("\n".join(block))
                            else:
                                yaml_title = _clean_task_title(rest)
                            break
                except OSError:
                    pass
            cp_index = sdir / "checkpoints" / "index.md"
            cp_title = ""
            if cp_index.is_file():
                try:
                    rows = [
                        ln.strip() for ln in cp_index.read_text(encoding="utf-8", errors="ignore").splitlines()
                        if ln.strip().startswith("|") and not ln.strip().startswith("|---")
                    ]
                    if len(rows) >= 2:
                        cols = [c.strip() for c in rows[-1].strip("|").split("|")]
                        if len(cols) >= 2 and cols[1].lower() != "title":
                            cp_title = _clean_task_title(cols[1])
                except OSError:
                    pass
            if yaml_title:
                resolved[sid] = yaml_title
            elif cp_title:
                resolved[sid] = cp_title

    codex_db = Path.home() / ".codex" / "state_5.sqlite"
    missing = [s for s in sids if s not in resolved]
    if missing and codex_db.is_file():
        try:
            conn = sqlite3.connect(f"file:{codex_db}?mode=ro", uri=True, timeout=0.5)
            try:
                placeholders = ",".join("?" for _ in missing)
                for row in conn.execute(
                    f"SELECT id, coalesce(nullif(name,''), title, first_user_message) "
                    f"FROM threads WHERE id IN ({placeholders})",
                    missing,
                ):
                    cleaned = _clean_task_title(row[1] or "")
                    if cleaned:
                        resolved[row[0]] = cleaned
            finally:
                conn.close()
        except sqlite3.Error:
            pass
    return resolved


def _is_context_free_followup(title: str) -> bool:
    if not title:
        return True
    low = title.strip().lower()
    if len(low) <= 10:
        return True
    return any(low.startswith(p) for p in _FOLLOWUP_PREFIXES)


_CARD_LIFECYCLE = {"memo": "active", "claim": "active", "solution": "verified"}
_TitleCatalog = Dict[Tuple[str, str, str], Dict[str, str]]
_HOME_DAYS = 30
_HOME_MIN_SESSIONS = 3
_HOME_LIMIT = 3


def _baseline_file(spec: Dict[str, Any]) -> Optional[str]:
    steps, checks = spec.get("steps", []), spec.get("postconditions", [])
    if len(steps) == len(checks) == 1:
        step, check = steps[0], checks[0]
        if (step.get("op") == "inspect_file" and isinstance(step.get("path"), str)
                and check.get("step") == step["id"] and check.get("pointer") == "/sha256"
                and isinstance(check.get("expected"), str) and re.fullmatch(r"[a-f0-9]{64}", check["expected"])):
            return step["path"]
    return None


def _task_title(spec: Dict[str, Any], subject: str) -> str:
    path = _baseline_file(spec)
    if path:
        return f"检查 {Path(path).name} 是否与已确认的版本一致"
    return humanize_knowledge_title(spec.get("problem", {}).get("goal"), "", subject)


def _readable_home_title(title: str, subject: str) -> bool:
    if not 6 <= len(title) <= 120 or title.casefold() == subject.casefold():
        return False
    if re.search(r"[/\\{}<>\[\]`=]|::|--\w|\w_\w|\b[0-9a-f]{12,}\b", title, re.I):
        return False
    if re.fullmatch(r"(?:修复|处理|更新|解决)(?:了)?[^，。！？：,!?]{0,20}(?:问题|故障|缺陷|bug)"
                    r"|(?:检查|确认|验证|排查|修复|处理|解决)(?:当前|这个|已知)?(?:问题|状态|任务|结果)"
                    r"|(?:check|verify|fix|resolve)\s+(?:the |this |current )?(?:problem|issue|status|task|result)",
                    title.rstrip("。.!！"), re.I):
        return False

    def phrase(text: str) -> bool:
        return (len(re.findall(r"[\u3400-\u9fff]", text)) >= 3
                or len(re.findall(r"\b[A-Za-z]{2,}\b", text)) >= 2)

    parts = re.split(r"[:：]|\s[—–-]\s", title, maxsplit=1)
    if len(parts) == 2:
        return all(phrase(part) for part in parts)
    if re.search(r"(?:应当|需要|可能|导致|避免|才能|必须|应先)|\b(?:can|must|should|prevents?|causes?|requires?)\b",
                 title, re.I):
        return phrase(title)
    return phrase(title) and bool(re.match(
        r"^(?:检查|确认|验证|排查|修复|清理|恢复|避免|更新|重置|切换|重新|比较|对比|使用|关闭|打开|"
        r"(?:check|verify|compare|fix|restore|reset|refresh|clear|avoid|use|switch|update|recover|when|if)\s)",
        title, re.I))


def _knowledge_title_catalog(store: Store, only_kind: Optional[str] = None) -> _TitleCatalog:
    lookup: _TitleCatalog = {}
    for kind, query in (
        ("claim", "SELECT id,body FROM claims"),
        ("memo", "SELECT workspace,id,lifecycle,body FROM memos"),
        ("solution", "SELECT workspace,id,lifecycle,body FROM solutions"),
    ):
        if only_kind is not None and kind != only_kind:
            continue
        for row in store.db.execute(query):
            try:
                body = json.loads(row["body"])
                if kind == "claim":
                    spec = body["spec"]
                    workspace = spec["workspace"]
                    lifecycle = body.get("lifecycle", "active")
                    prov = spec.get("provenance", {})
                    title = humanize_knowledge_title(
                        prov.get("title"), spec["statement"], row["id"]
                    )
                else:
                    workspace = row["workspace"]
                    lifecycle = row["lifecycle"]
                    raw = body.get("title") if kind == "memo" else body.get("problem", {}).get("goal")
                    title = humanize_knowledge_title(raw, "", row["id"])
                meta = {"title": title, "lifecycle": lifecycle}
                if kind == "solution":
                    meta["display_title"] = _task_title(body, row["id"])
                if only_kind is not None:
                    if kind == "solution":
                        preview = "可以这样说：" + body["problem"]["patterns"][0]
                    elif kind == "memo":
                        preview = body.get("lesson", {}).get("transfer", body["when"])
                        if body.get("lesson", {}).get("basis") == "inferred":
                            preview = "推断待验证 · " + preview
                    else:
                        preview = prov.get("task") or spec["statement"]
                    meta["preview"] = " ".join(str(preview).split())[:240]
                lookup[(kind, workspace, row["id"])] = meta
            except (KeyError, ValueError):
                continue
    return lookup


def _card_entries(lookup: _TitleCatalog, kind: str) -> Iterable[Tuple[str, str, Dict[str, str]]]:
    for (item_kind, workspace, subject), meta in lookup.items():
        if item_kind == kind and meta["lifecycle"] == _CARD_LIFECYCLE[kind]:
            yield workspace, subject, meta


def menubar_list(store: Store, kind: str, days: Optional[int] = None) -> Dict[str, Any]:
    require(kind in _CARD_LIFECYCLE, "Unknown knowledge item kind")
    if days is not None:
        from .reflection import learning_digest
        require(kind == "memo", "Reading lists contain memos only")
        items = []
        for item in learning_digest(store, None, days)["items"]:
            prefix = {"new": "新经验", "revised": "已修订", "observation": "实测记录"}[item["change"]]
            if item.get("needs_correction"):
                prefix += " · 已暂停，待纠正"
            if item["basis"] == "inferred":
                prefix += " · 推断待验证"
            items.append({"workspace": item["workspace"], "subject": item["subject"], "kind": item["kind"],
                          "title": item["title"], "display_title": item["title"],
                          "preview": prefix + " · " + " ".join(item["takeaway"].split())[:240]})
        return {"schema": "llr.menubar_list.v1", "kind": kind, "items": items}
    entries = _card_entries(_knowledge_title_catalog(store, only_kind=kind), kind)
    items = [{"workspace": ws, "subject": subject, "title": meta["title"],
              "display_title": meta.get("display_title", meta["title"]), "preview": meta["preview"]}
             for ws, subject, meta in entries]
    items.sort(key=lambda item: (item["display_title"].casefold(), item["workspace"], item["subject"]))
    return {"schema": "llr.menubar_list.v1", "kind": kind, "items": items}


def _frequent_knowledge(store: Store, lookup: _TitleCatalog, clock: datetime) -> List[Dict[str, Any]]:
    # Join the current version before counting: a popular retired version cannot promote its replacement.
    rows = store.db.execute("""
        WITH current_items(kind,workspace,subject,version) AS (
            SELECT 'memo',workspace,id,version FROM memos m WHERE lifecycle=? AND NOT EXISTS (
                SELECT 1 FROM memory_events f WHERE f.workspace=m.workspace AND f.subject=m.id
                AND f.kind='memo' AND f.version=m.version AND f.event='reader_feedback'
                AND f.source='local-reader' AND f.reason='needs_correction')
            UNION ALL
            SELECT 'solution',workspace,id,version FROM solutions WHERE lifecycle=?
        )
        SELECT e.workspace,e.kind,e.subject,e.session,r.body AS run_body
        FROM current_items i JOIN memory_events e USING (workspace,kind,subject,version)
        LEFT JOIN solution_runs r ON e.event='executed' AND e.kind='solution' AND r.id=e.source
            AND r.workspace=e.workspace AND r.solution=e.subject AND r.version=e.version AND r.session=e.session
        WHERE julianday(e.occurred_at) BETWEEN julianday(?) AND julianday(?)
          AND e.session NOT IN ('','bundle-import','dream-pass','author','training','ab-seed-train')
          AND ((e.event='retrieved' AND (e.source LIKE 'search:%' OR e.source LIKE 'recall:%'))
            OR (e.event='expanded' AND e.source LIKE 'context:%')
            OR (e.event='executed' AND r.state IN ('LOCAL_SOLVED','FAILED')))
    """, (_CARD_LIFECYCLE["memo"], _CARD_LIFECYCLE["solution"],
          (clock - timedelta(days=_HOME_DAYS)).isoformat(), clock.isoformat()))
    sessions: Dict[Tuple[str, str, str], set] = {}
    for row in rows:
        if row["run_body"] is not None and json.loads(row["run_body"]).get("verification_trial") is not False:
            continue
        key = (row["kind"], row["workspace"], row["subject"])
        sessions.setdefault(key, set()).add(row["session"])

    items = []
    for key, used_in in sessions.items():
        if len(used_in) < _HOME_MIN_SESSIONS or key not in lookup:
            continue
        kind, workspace, subject = key
        meta = lookup[key]
        title = meta.get("display_title", meta["title"])
        if _readable_home_title(title, subject):
            items.append({"kind": kind, "workspace": workspace, "subject": subject,
                          "title": title, "sessions_count": len(used_in)})
    items.sort(key=lambda i: (-i["sessions_count"], i["title"].casefold(), i["workspace"], i["kind"], i["subject"]))
    return items[:_HOME_LIMIT]


def _select_primary_workspace(store: Store) -> Optional[str]:
    live = store.db.execute(
        "SELECT workspace FROM live_sessions WHERE workspace IS NOT NULL "
        "ORDER BY heartbeat_at DESC LIMIT 1"
    ).fetchone()
    if live and live["workspace"]:
        return live["workspace"]
    recent_ev = store.db.execute(
        "SELECT workspace FROM memory_events ORDER BY occurred_at DESC LIMIT 1"
    ).fetchone()
    if recent_ev and recent_ev["workspace"]:
        return recent_ev["workspace"]
    for row in store.db.execute("SELECT id,root FROM workspaces ORDER BY id"):
        if Path(row["root"]).is_dir():
            return row["id"]
    first = store.db.execute("SELECT id FROM workspaces ORDER BY id LIMIT 1").fetchone()
    return first["id"] if first else None


def _userbot_view(revision: str, views: Dict[str, Any]) -> Dict[str, Any]:
    require(isinstance(revision, str) and re.fullmatch(r"[a-f0-9]{24}", revision) is not None,
            "Invalid Userbot read revision")
    if revision not in views:
        path = Path.home() / ".userbot" / "views" / revision / "view.json"
        require(path.is_file(), "Userbot read revision is unavailable: " + revision)
        views[revision] = json.loads(path.read_text(encoding="utf-8"))
    return views[revision]


def _recalled_session_knowledge(store: Store, session: str, workspace: str,
                                clock: datetime, userbot_views: Dict[str, Any]) -> List[Dict[str, Any]]:
    items = {}
    for row in store.db.execute(
        "SELECT body,created_at FROM client_receipts WHERE client='retrieval' AND session=? AND workspace=? "
        "ORDER BY created_at DESC", (session, workspace),
    ):
        receipt = json.loads(row["body"])
        for subject in receipt.get("knowledge_ids", []):
            if ("candidate", subject) in items:
                continue
            candidate = store.db.execute(
                "SELECT m.body,m.state,m.reason FROM milestones m JOIN task_runs t ON t.id=m.task_run "
                "WHERE m.id=? AND t.workspace=?", (subject, workspace),
            ).fetchone()
            if candidate is None:
                continue
            body = json.loads(candidate["body"])
            items[("candidate", subject)] = {
                "kind": "candidate", "subject": subject, "workspace": workspace,
                "title": humanize_knowledge_title(body["title"]),
                "event": "retrieved", "time_ago": relative_time_zh(row["created_at"], clock),
                "source": "NooMesh · 待验证",
            }

    session_key = hashlib.sha256(json.dumps(session, ensure_ascii=False).encode()).hexdigest()[:24]
    state_path = Path.home() / ".userbot" / "sessions" / (session_key + ".json")
    if state_path.is_file():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if state.get("workspace_id") == workspace and state.get("read"):
            revision = state["revision"]
            view = _userbot_view(revision, userbot_views)
            for node_id in state["read"]:
                node = view["nodes"].get(node_id)
                require(node is not None, "Userbot read node is unavailable: " + node_id)
                require(node["workspace_id"] == workspace, "Userbot read node belongs to another workspace")
                subject = revision + ":" + node_id
                items[("legacy", subject)] = {
                    "kind": "legacy", "subject": subject, "workspace": workspace,
                    "title": humanize_knowledge_title(node["title"]),
                    "event": "retrieved", "time_ago": "",
                    "source": "Userbot · 历史经验",
                }
    return list(items.values())


def _feishu_snapshot(store: Store) -> Dict[str, Any]:
    from .feishu import feishu_status

    # The dashboard refreshes even when hidden. Keep credentials and one-time codes out of its payload.
    status = feishu_status(store)
    fields = ("configured", "enabled", "paired", "sdk_available", "status", "app_id",
              "paired_user", "session_id", "last_error", "approval_mode", "awaiting_owner")
    return {key: status[key] for key in fields if key in status}


def _autonomous_learning_snapshot(store: Store, clock: datetime) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """Pure SQLite + local-JSON autonomous learning snapshot (zero subprocesses, <5ms)."""
    from .dream import list_dream_collectors

    by_ws: Dict[str, Dict[str, Any]] = {}

    def ws_bucket(ws_id: str) -> Dict[str, Any]:
        return by_ws.setdefault(ws_id, {
            "dpo_active": 0,
            "dpo_stale": 0,
            "dpo_self_rework": 0,
            "pending_rulepack_candidates": 0,
            "pr_collector_enabled": False,
            "pr_collector_provider": "",
            "open_watched_prs": 0,
            "atlas_auto_learn_enabled": False,
        })

    dpo_active_total = 0
    dpo_stale_total = 0
    dpo_self_rework_total = 0
    for r in store.db.execute(
        "SELECT workspace, lifecycle, origin, count(*) AS c "
        "FROM repo_preference_pairs GROUP BY workspace, lifecycle, origin"
    ):
        b = ws_bucket(r["workspace"])
        cnt = int(r["c"])
        life = r["lifecycle"] or "active"
        if life == "active":
            b["dpo_active"] += cnt
            dpo_active_total += cnt
            if r["origin"] == "self_pr_rework":
                b["dpo_self_rework"] += cnt
                dpo_self_rework_total += cnt
        elif life == "stale":
            b["dpo_stale"] += cnt
            dpo_stale_total += cnt

    pending_candidates: List[Dict[str, Any]] = []
    pending_total = 0
    for r in store.db.execute(
        "SELECT workspace, candidate_id, category, cluster_key, support_pr_count, precision_score, spec_json "
        "FROM repo_rulepack_candidates WHERE status='pending' "
        "ORDER BY support_pr_count DESC, updated_at DESC"
    ):
        ws_bucket(r["workspace"])["pending_rulepack_candidates"] += 1
        pending_total += 1
        if len(pending_candidates) < 8:
            try:
                spec_obj = json.loads(r["spec_json"])
            except ValueError:
                spec_obj = {}
            rules_list = spec_obj.get("rules") or []
            first_rule = rules_list[0] if rules_list and isinstance(rules_list[0], dict) else {}
            rule_kind = str(first_rule.get("kind") or "")
            rule_pattern = str(
                first_rule.get("forbidden_regex")
                or first_rule.get("reset_method_regex")
                or first_rule.get("symbol_regex")
                or ""
            )[:140]
            layers_list = spec_obj.get("layers") or []
            layer_paths: List[str] = []
            for lay in layers_list:
                if isinstance(lay, dict):
                    layer_paths.extend(str(p) for p in (lay.get("path_any_contains") or ())[:4])
            pending_candidates.append({
                "workspace": r["workspace"],
                "candidate_id": r["candidate_id"],
                "category": r["category"],
                "cluster_key": r["cluster_key"],
                "support_pr_count": int(r["support_pr_count"]),
                "precision_score": float(r["precision_score"]),
                "title": str(spec_obj.get("title") or r["cluster_key"])[:120],
                "rule_kind": rule_kind,
                "rule_pattern": rule_pattern,
                "layer_paths": layer_paths[:4],
                "spec_sha256": digest(canonical(spec_obj).encode()),
            })

    collectors_map = list_dream_collectors(store).get("collectors_by_workspace") or {}
    enabled_collectors_count = 0
    for ws_id, entries in collectors_map.items():
        for entry in entries or ():
            cname = str(entry.get("name") or "")
            if cname.startswith("pr-dpo-"):
                b = ws_bucket(ws_id)
                b["pr_collector_enabled"] = True
                b["pr_collector_provider"] = cname[len("pr-dpo-"):]
                enabled_collectors_count += 1
                break

    watched_prs: List[Dict[str, Any]] = []
    open_watched_total = 0
    for r in store.db.execute(
        "SELECT workspace, repository, pr_number, distilled_count, updated_at "
        "FROM self_pr_watchlist WHERE status='OPEN_WATCHING' ORDER BY updated_at DESC"
    ):
        ws_bucket(r["workspace"])["open_watched_prs"] += 1
        open_watched_total += 1
        if len(watched_prs) < 8:
            watched_prs.append({
                "workspace": r["workspace"],
                "repository": r["repository"],
                "pr_number": int(r["pr_number"]),
                "distilled_count": int(r["distilled_count"] or 0),
                "updated_ago": relative_time_zh(r["updated_at"], clock),
            })

    seven_days_ago = (clock - timedelta(days=7)).isoformat()
    one_day_ago = (clock - timedelta(hours=24)).isoformat()
    retrospected_7d = 0
    rework_7d = 0
    repeat_7d = 0
    for r in store.db.execute(
        "SELECT distilled_count, body, updated_at FROM self_pr_watchlist WHERE status='MERGED_DISTILLED'"
    ):
        try:
            body = json.loads(r["body"]) if r["body"] else {}
        except ValueError:
            body = {}
        ts = str(body.get("completed_at") or r["updated_at"] or "")
        if ts >= seven_days_ago:
            retrospected_7d += 1
            rework_7d += int(r["distilled_count"] or 0)
            repeat_7d += int(body.get("repeat_category_hits") or 0)
    avg_rework_7d = round(rework_7d / float(retrospected_7d), 2) if retrospected_7d > 0 else 0.0

    indexed_files_total = int(store.db.execute("SELECT count(*) FROM repo_files").fetchone()[0])
    module_priors_total = int(store.db.execute("SELECT count(*) FROM repo_module_priors").fetchone()[0])
    atlas_slots_total = int(store.db.execute("SELECT count(*) FROM repo_knowledge_slots").fetchone()[0])
    atlas_slots_filled = int(store.db.execute(
        "SELECT count(*) FROM repo_knowledge_slots WHERE maturity IN ('EXPLORED','PR_CORROBORATED','RUNTIME_VERIFIED')"
    ).fetchone()[0])
    atlas_slots_drifted = int(store.db.execute(
        "SELECT count(*) FROM repo_knowledge_slots WHERE maturity='DRIFTED'"
    ).fetchone()[0])
    registered_ws_ids = {r["id"] for r in store.db.execute("SELECT id FROM workspaces").fetchall()}
    auto_learn_enabled_count = 0
    for r in store.db.execute("SELECT key, value FROM state WHERE key LIKE 'atlas_auto_learn:%'"):
        ws_id = r["key"][len("atlas_auto_learn:"):]
        if ws_id not in registered_ws_ids:
            continue
        try:
            al_obj = json.loads(r["value"]) if r["value"] else {}
        except ValueError:
            al_obj = {}
        if isinstance(al_obj, dict) and al_obj.get("enabled") is True:
            ws_bucket(ws_id)["atlas_auto_learn_enabled"] = True
            auto_learn_enabled_count += 1
    recent_pairs_24h = int(store.db.execute(
        "SELECT count(*) FROM repo_preference_pairs WHERE lifecycle='active' AND created_at>=?",
        (one_day_ago,),
    ).fetchone()[0])

    from .repo_post_training import CATEGORY_LABELS_ZH, summarize_review_critique
    recent_pairs_preview: List[Dict[str, Any]] = []
    for r in store.db.execute(
        "SELECT workspace, pair_id, source_review_id, module_key, category, origin, created_at, body "
        "FROM repo_preference_pairs WHERE lifecycle='active' "
        "ORDER BY created_at DESC, pair_id ASC LIMIT 5"
    ):
        try:
            pb = json.loads(r["body"]) if r["body"] else {}
        except ValueError:
            pb = {}
        cat = str(r["category"] or "general")
        raw_crit = str(pb.get("critique") or pb.get("principle") or "")
        recent_pairs_preview.append({
            "workspace": r["workspace"],
            "pair_id": r["pair_id"],
            "source_review_id": r["source_review_id"],
            "module_key": r["module_key"] or "",
            "category_label": CATEGORY_LABELS_ZH.get(cat, cat),
            "origin": str(r["origin"] or "team_pr"),
            "summary": summarize_review_critique(raw_crit, max_chars=90),
            "has_code_contrast": bool(pb.get("rejected_snippet") and pb.get("chosen_snippet")),
            "created_ago": relative_time_zh(r["created_at"], clock),
        })

    # Per-workspace V6 Atlas + Abstractive Consolidation + Held-Out Convergence summaries (pure SQLite).
    maturity_weights = {
        "RUNTIME_VERIFIED": 1.0,
        "PR_CORROBORATED": 0.85,
        "EXPLORED": 0.65,
        "STATIC_MAPPED": 0.35,
        "DRIFTED": 0.25,
    }
    slots_by_ws: Dict[str, List[str]] = {}
    for r in store.db.execute("SELECT workspace, maturity FROM repo_knowledge_slots"):
        if r["workspace"] in registered_ws_ids:
            slots_by_ws.setdefault(r["workspace"], []).append(str(r["maturity"] or ""))

    laws_stats_by_ws: Dict[str, Dict[str, int]] = {}
    principles_total = 0
    runtime_principles_total = 0
    consolidated_fragments_total = 0
    for r in store.db.execute("SELECT workspace, lifecycle, body FROM repo_laws"):
        ws_id = r["workspace"]
        if ws_id not in registered_ws_ids:
            continue
        st = laws_stats_by_ws.setdefault(ws_id, {
            "principles": 0, "runtime_principles": 0, "consolidated": 0, "active": 0,
        })
        lc = str(r["lifecycle"] or "")
        if lc == "CONSOLIDATED":
            st["consolidated"] += 1
            consolidated_fragments_total += 1
            continue
        if lc == "FALSIFIED":
            continue
        st["active"] += 1
        try:
            lb = json.loads(r["body"]) if r["body"] else {}
        except ValueError:
            lb = {}
        if lb.get("is_abstracted_principle"):
            st["principles"] += 1
            principles_total += 1
            if lc == "RUNTIME_VERIFIED":
                st["runtime_principles"] += 1
                runtime_principles_total += 1

    latest_bm_by_ws: Dict[str, Dict[str, Any]] = {}
    for r in store.db.execute(
        "SELECT workspace, convergence_score, seam_hit_pct, rejected_catch_pct, merged_clean_pct, created_at "
        "FROM repo_benchmark_runs ORDER BY created_at ASC, id ASC"
    ):
        if r["workspace"] in registered_ws_ids:
            latest_bm_by_ws[r["workspace"]] = {
                "convergence_score": float(r["convergence_score"] or 0.0),
                "seam_hit_pct": float(r["seam_hit_pct"] or 0.0),
                "rejected_catch_pct": float(r["rejected_catch_pct"] or 0.0),
                "merged_clean_pct": float(r["merged_clean_pct"] or 0.0),
                "created_at": str(r["created_at"] or ""),
            }

    evo_ws_ids = sorted(
        (set(slots_by_ws) | set(laws_stats_by_ws) | set(latest_bm_by_ws)) & registered_ws_ids
    )
    workspace_evolutions: List[Dict[str, Any]] = []
    for ws_id in evo_ws_ids:
        ms = slots_by_ws.get(ws_id) or []
        comp_pct = round((sum(maturity_weights.get(m, 0.0) for m in ms) / float(len(ms))) * 100.0, 1) if ms else 0.0
        ls = laws_stats_by_ws.get(ws_id) or {}
        bm = latest_bm_by_ws.get(ws_id) or {}
        b_ws = by_ws.get(ws_id) or {}
        workspace_evolutions.append({
            "workspace": ws_id,
            "atlas_synced": len(ms) > 0,
            "atlas_slots_total": len(ms),
            "atlas_completeness_pct": comp_pct,
            "principles_count": int(ls.get("principles", 0)),
            "runtime_principles_count": int(ls.get("runtime_principles", 0)),
            "consolidated_fragments_count": int(ls.get("consolidated", 0)),
            "convergence_score": bm.get("convergence_score"),
            "seam_hit_pct": bm.get("seam_hit_pct"),
            "rejected_catch_pct": bm.get("rejected_catch_pct"),
            "merged_clean_pct": bm.get("merged_clean_pct"),
            "active_pairs": int(b_ws.get("dpo_active", 0)),
            "last_evolved_ago": relative_time_zh(bm.get("created_at"), clock) if bm.get("created_at") else "尚未评测",
        })
    workspace_evolutions.sort(
        key=lambda x: (-(x["convergence_score"] or -1.0), -x["active_pairs"], x["workspace"].casefold())
    )

    summary = {
        "dpo_active_total": dpo_active_total,
        "dpo_stale_total": dpo_stale_total,
        "dpo_self_rework_total": dpo_self_rework_total,
        "pending_candidates_total": pending_total,
        "pending_candidates": pending_candidates,
        "open_watched_prs_total": open_watched_total,
        "watched_prs": watched_prs,
        "retrospected_prs_7d": retrospected_7d,
        "total_rework_7d": rework_7d,
        "avg_rework_per_pr_7d": avg_rework_7d,
        "repeat_category_hits_7d": repeat_7d,
        "enabled_collectors_count": enabled_collectors_count,
        "indexed_files_total": indexed_files_total,
        "module_priors_total": module_priors_total,
        "atlas_slots_total": atlas_slots_total,
        "atlas_slots_filled": atlas_slots_filled,
        "atlas_slots_drifted": atlas_slots_drifted,
        "auto_learn_enabled": auto_learn_enabled_count > 0,
        "auto_learn_enabled_count": auto_learn_enabled_count,
        "auto_learn_total_workspaces": len(registered_ws_ids),
        "recent_pairs_24h": recent_pairs_24h,
        "recent_pairs_preview": recent_pairs_preview,
        "principles_total": principles_total,
        "runtime_principles_total": runtime_principles_total,
        "consolidated_fragments_total": consolidated_fragments_total,
        "workspace_evolutions": workspace_evolutions,
    }
    return by_ws, summary


def menubar_snapshot(store: Store) -> Dict[str, Any]:
    clock = datetime.now(timezone.utc)
    day_ago = (clock - timedelta(hours=24)).isoformat()
    host_info = probe_host_running(store.home)
    policy_path = store.home / "automation.json"
    policy = json.loads(policy_path.read_text(encoding="utf-8")) if policy_path.is_file() else {}
    relay_cfg = load_relay_config(store) or {}
    notif_cfg = load_notifier_config(store) or {}
    inbox_cfg = load_inbox_config(store) or {}
    machine_name = (
        relay_cfg.get("machine_name")
        or inbox_cfg.get("machine_name")
        or notif_cfg.get("machine_name")
        or default_machine_name()
    )
    from .teaching import today_summary
    primary_ws = _select_primary_workspace(store)
    lookup = _knowledge_title_catalog(store)
    tok_profiles = build_token_profiles(store)
    tok_eval = evaluate_hit_events(store, tok_profiles, day_ago)
    ev_savings = tok_eval["event_savings"]
    sess_saved_map = tok_eval["session_saved_totals"]
    sess_item_saved = tok_eval["session_item_saved"]

    card_counts = {kind: sum(1 for _ in _card_entries(lookup, kind)) for kind in _CARD_LIFECYCLE}
    custom_themes = store.db.execute("SELECT count(*) FROM themes").fetchone()[0]
    hit_events = ("retrieved", "expanded", "selected", "executed")
    today_hits = store.db.execute(
        "SELECT count(*) FROM memory_events WHERE event IN ('retrieved','expanded','selected','executed') "
        "AND session != 'bundle-import' AND occurred_at >= ?",
        (day_ago,),
    ).fetchone()[0]
    total_hits = store.db.execute(
        "SELECT count(*) FROM memory_events WHERE event IN ('retrieved','expanded','selected','executed') "
        "AND session != 'bundle-import'"
    ).fetchone()[0]

    # Map session -> latest human task title (prefer descriptive titles over 1-word replies)
    session_titles: Dict[str, str] = {}
    fallback_short_titles: Dict[str, str] = {}
    for row in store.db.execute(
        "SELECT session,title FROM task_runs WHERE state<>? ORDER BY updated_at DESC LIMIT 200", (HISTORY,)
    ):
        sid = row["session"]
        cleaned = _clean_task_title(row["title"])
        if not cleaned:
            continue
        if sid not in fallback_short_titles:
            fallback_short_titles[sid] = cleaned
        if sid not in session_titles and len(cleaned) > 6:
            session_titles[sid] = cleaned
    for sid, short_val in fallback_short_titles.items():
        session_titles.setdefault(sid, short_val)

    # Map session -> latest retrieval query
    session_queries: Dict[str, str] = {}
    for row in store.db.execute(
        "SELECT session,body FROM client_receipts WHERE client='retrieval' "
        "ORDER BY created_at DESC LIMIT 60"
    ):
        sid = row["session"]
        if sid and sid not in session_queries:
            try:
                q = str(json.loads(row["body"]).get("query", "")).strip()
                if q:
                    session_queries[sid] = q[:80]
            except ValueError:
                pass

    # VS Code sessions emit a 30s background heartbeat (90s cutoff); Codex sessions only
    # touch live_sessions on turn hooks/notify, so keep recent Codex sessions visible for 4h.
    hb_cutoff_iso = (clock - timedelta(seconds=90)).isoformat()
    codex_hb_cutoff_iso = (clock - timedelta(seconds=14400)).isoformat()
    live_rows = store.db.execute(
        "SELECT * FROM live_sessions "
        "WHERE (client IN ('codex', 'codex-hooks') AND heartbeat_at >= ?) "
        "   OR (client NOT IN ('codex', 'codex-hooks') AND heartbeat_at >= ?) "
        "ORDER BY CASE WHEN state='active' THEN 0 ELSE 1 END, updated_at DESC, session ASC LIMIT 20",
        (codex_hb_cutoff_iso, hb_cutoff_iso),
    ).fetchall()
    live_ids = [row["session"] for row in live_rows]

    # Map session -> distinct used knowledge items (merge paired Memo + Claim of the same rule)
    session_knowledge: Dict[str, List[Dict[str, Any]]] = {}
    seen_session_pairs: Dict[str, set] = {}
    for row in store.db.execute(
        "SELECT id,session,workspace,kind,subject,event,occurred_at FROM memory_events "
        "WHERE event IN ('retrieved','expanded','selected','executed') "
        "AND session IN (" + ",".join("?" for _ in live_ids) + ") "
        "ORDER BY occurred_at DESC, id ASC", live_ids,
    ):
        sid = row["session"]
        pair_Set = seen_session_pairs.setdefault(sid, set())
        exact_pair = (row["kind"], row["workspace"], row["subject"])
        if exact_pair in pair_Set:
            continue
        pair_Set.add(exact_pair)

        items = session_knowledge.setdefault(sid, [])
        meta = lookup.get((row["kind"], row["workspace"], row["subject"]), {})
        item_title = meta.get("title", row["subject"])[:160]
        prof = tok_profiles.get((row["kind"], row["subject"])) or fallback_profile(
            row["kind"], row["subject"], row["workspace"]
        )
        ev_tok = ev_savings.get(row["id"], {})
        saved_val = int(sess_item_saved.get(
            (sid, row["kind"], row["subject"]),
            ev_tok.get("saved_tokens", prof["saved_per_hit"]),
        ))
        acq_val = int(prof["acquisition_tokens"])
        stem = row["subject"][:-6] if row["subject"].endswith("-claim") else row["subject"]

        existing_match = next(
            (
                x for x in items
                if x["workspace"] == row["workspace"] and (
                    (x["subject"][:-6] if x["subject"].endswith("-claim") else x["subject"]) == stem
                    or x["title"] == item_title)
            ),
            None,
        )
        if existing_match is not None:
            combined_saved = int(existing_match["saved_tokens"]) + saved_val
            existing_match["saved_tokens"] = combined_saved
            existing_match["saved_formatted"] = format_tokens(combined_saved)
            if row["kind"] == "memo" and existing_match["kind"] != "memo":
                existing_match["kind"] = "memo"
                existing_match["subject"] = row["subject"]
                existing_match["title"] = item_title
            continue

        items.append({
            "kind": row["kind"],
            "subject": row["subject"],
            "workspace": row["workspace"],
            "title": item_title,
            "event": row["event"],
            "time_ago": relative_time_zh(row["occurred_at"], clock),
            "saved_tokens": saved_val,
            "saved_formatted": format_tokens(saved_val),
            "acquisition_tokens": acq_val,
            "acquisition_formatted": format_tokens(acq_val),
        })

    # Live open sessions: filter heartbeat freshness BEFORE sorting/limiting, and sort deterministically
    # by active state -> last real interaction (updated_at) -> session ID (never by jittery heartbeat_at!).
    ide_titles = _ide_session_titles([r["session"] for r in live_rows])
    from .chat_scope import active_topics, session_links
    topics = active_topics(store, live_ids)
    links = session_links(store, live_ids)

    sessions_out: List[Dict[str, Any]] = []
    seen_sessions = set()
    userbot_views: Dict[str, Any] = {}
    for row in live_rows:
        hb = parsed(row["heartbeat_at"])
        max_hb_age = 14400 if row["client"] in ("codex", "codex-hooks") else 90
        if not hb or (clock - hb).total_seconds() > max_hb_age:
            continue
        sid = row["session"]
        seen_sessions.add(sid)
        curated_display = str(row["display_title"] or "").strip() if "display_title" in row.keys() else ""
        raw_live_title = _clean_task_title(row["title"])
        ide_topic = ide_titles.get(sid, "")
        topic, topic_title = topics.get(sid, (None, None))
        projects = links.get(sid, {})
        single = next(iter(projects)) if len(projects) == 1 else None
        display_ws = topic or single
        detail = None
        if len(projects) > 1:
            detail = "已关联 · " + "、".join(list(projects)[:3])
            if len(projects) > 3:
                detail += f" 等 {len(projects)} 个工作区"
        elif single and (not topic or single == topic):
            prs = projects[single]["prs"]
            detail = (f"已关联 {len(prs)} 个 PR · 最近关联 #{prs[0]}" if prs else "已关联 · 实际工作路径")
        elif topic:
            detail = "已识别当前工作区"
        previous = projects.get(display_ws, {}).get("title")
        if curated_display:
            title = curated_display
        elif topic_title:
            title = topic_title
        elif previous and _is_context_free_followup(raw_live_title):
            title = previous
        elif _is_context_free_followup(raw_live_title) and ide_topic:
            title = ide_topic
        else:
            title = (
                raw_live_title if len(raw_live_title) > 6
                else ide_topic or session_titles.get(sid) or session_queries.get(sid) or raw_live_title or "等待新任务输入..."
            )
        session_titles[sid] = title
        client_raw = row["client"]
        client_label = "Codex" if "codex" in client_raw else "VS Code"
        ws_label = row["workspace"] or ("/".join(Path(row["cwd"]).parts[-2:]) if row["cwd"] else "未绑定目录")
        sess_saved = int(sess_saved_map.get(sid, 0))
        knowledge_used = list(session_knowledge.get(sid, []))
        if row["workspace"]:
            knowledge_used.extend(_recalled_session_knowledge(
                store, sid, row["workspace"], clock, userbot_views))
        # Keep the original workspace for knowledge actions and the launcher path for diagnostics.
        display = title
        if topic and topic != row["workspace"] and not projects and not curated_display:
            display = f"[{topic}] {display}"
        updated_ts = parsed(row["updated_at"])
        stale_active = bool(
            row["state"] == "active"
            and updated_ts is not None
            and (clock - updated_ts).total_seconds() > 1800
        )
        effective_state = "active" if (row["state"] == "active" and not stale_active) else "idle"
        sessions_out.append({
            "session": sid,
            "session_short": "#" + sid[:8],
            "client": client_label,
            "workspace": ws_label,
            "display_workspace": display_ws or (f"{len(projects)} 个关联工作区" if projects else None),
            "linked_workspaces": list(projects),
            "association_detail": detail,
            "directory_workspace": row["workspace"],
            "chat_workspace": topic,
            "title": display,
            "state": effective_state,
            "last_query": session_queries.get(sid, ""),
            "knowledge_used": knowledge_used,
            "saved_tokens": sess_saved,
            "saved_formatted": format_tokens(sess_saved),
            "updated_ago": relative_time_zh(row["updated_at"], clock),
        })
        if len(sessions_out) >= 20:
            break

    active_running_count = sum(1 for s in sessions_out if s["state"] == "active")

    # Recent knowledge hits & learning timeline (folded per session+subject burst)
    event_labels = {
        "retrieved": ("命中召回", "hit"),
        "expanded": ("展开详情", "hit"),
        "selected": ("路由匹配", "hit"),
        "executed": ("零模型执行", "hit"),
        "verified_success": ("验证沉淀", "learned"),
        "memo_published": ("记录经验", "learned"),
    }
    reuse_priority = {
        "memo_published": 1,
        "executed": 5,
        "selected": 4,
        "expanded": 3,
        "retrieved": 2,
        "verified_success": 1,
    }
    author_priority = {
        "memo_published": 5,
        "verified_success": 5,
        "executed": 4,
        "selected": 3,
        "expanded": 2,
        "retrieved": 1,
    }
    author_sessions = {"author", "training", "ab-seed-train"}
    fold_window_seconds = 300.0
    kind_badges = {
        "memo": "避坑 Memo",
        "claim": "实证 Claim",
        "solution": "P/R/Q 契约",
    }
    folded_groups: List[Dict[str, Any]] = []
    latest_group_by_key: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for row in store.db.execute(
        "SELECT id,workspace,kind,subject,version,event,source,session,occurred_at FROM memory_events "
        "WHERE event IN ('retrieved','expanded','selected','executed','verified_success','memo_published') "
        "ORDER BY occurred_at DESC LIMIT 120"
    ):
        normalized = event_kind(row["kind"], row["event"], row["source"])
        if normalized not in event_labels:
            continue
        if normalized != row["event"]:
            row = dict(row, event=normalized)
        group_key = (row["session"], row["workspace"], row["subject"])
        row_ts = parsed(row["occurred_at"])
        minute_bucket = str(row["occurred_at"])[:16]
        existing_grp = latest_group_by_key.get(group_key)
        can_fold = False
        if existing_grp is not None:
            if existing_grp["oldest_ts"] is not None and row_ts is not None:
                delta = (existing_grp["oldest_ts"] - row_ts).total_seconds()
                can_fold = 0 <= delta <= fold_window_seconds
            else:
                can_fold = minute_bucket == existing_grp["minute_bucket"]
        if can_fold and existing_grp is not None:
            if row_ts is not None:
                existing_grp["oldest_ts"] = row_ts
            existing_grp["merged_count"] += 1
            prio_map = author_priority if row["session"] in author_sessions else reuse_priority
            if prio_map.get(row["event"], 0) > prio_map.get(existing_grp["rep"]["event"], 0):
                existing_grp["rep"] = row
            continue
        if len(folded_groups) >= 12:
            continue
        grp = {
            "rep": row,
            "latest_occurred_at": row["occurred_at"],
            "oldest_ts": row_ts,
            "minute_bucket": minute_bucket,
            "merged_count": 1,
        }
        folded_groups.append(grp)
        latest_group_by_key[group_key] = grp

    activity_feed: List[Dict[str, Any]] = []
    for grp in folded_groups:
        row = grp["rep"]
        meta = lookup.get((row["kind"], row["workspace"], row["subject"]), {})
        action_zh, ev_type = event_labels.get(row["event"], (row["event"], "hit"))
        sid = row["session"]
        task_label = (
            "离线自动整理守护" if sid == "dream-pass"
            else "规则发布校验" if sid in author_sessions
            else (session_titles.get(sid) or session_queries.get(sid, ""))
        )
        prof = tok_profiles.get((row["kind"], row["subject"])) or fallback_profile(
            row["kind"], row["subject"], row["workspace"]
        )
        ev_tok = ev_savings.get(row["id"], {})
        saved_val = int(ev_tok.get("saved_tokens", prof["saved_per_hit"])) if ev_type == "hit" else 0
        acq_val = int(prof["acquisition_tokens"])
        token_badge = (
            f"沉淀耗 ~{format_tokens(acq_val)}"
            if ev_type == "learned"
            else f"省 ~{format_tokens(saved_val)}"
        )
        activity_feed.append({
            "id": row["id"],
            "event_type": ev_type,
            "kind": row["kind"],
            "badge": kind_badges.get(row["kind"], row["kind"]),
            "action": action_zh,
            "title": meta.get("title", row["subject"])[:180],
            "subject": row["subject"],
            "workspace": row["workspace"],
            "session_short": "#" + sid[:8] if len(sid) >= 8 and sid not in ("dream-pass", "author") else sid,
            "task_title": task_label[:120],
            "occurred_at": grp["latest_occurred_at"],
            "time_ago": relative_time_zh(grp["latest_occurred_at"], clock),
            "saved_tokens": saved_val,
            "acquisition_tokens": acq_val,
            "token_badge": token_badge,
            "merged_count": grp["merged_count"],
        })

    latest_event_row = store.db.execute(
        "SELECT max(occurred_at) FROM memory_events WHERE event IN ('retrieved','expanded','selected','executed')"
    ).fetchone()
    last_hit_at = latest_event_row[0] if latest_event_row else None
    last_hit_ts = parsed(last_hit_at)
    just_hit = bool(last_hit_ts and (clock - last_hit_ts).total_seconds() <= 20)

    relay_configured = bool(relay_cfg.get("webhook_url") and relay_cfg.get("enabled", True))
    inbox_configured = bool(inbox_cfg.get("reader_url") and inbox_cfg.get("enabled", True))
    notify_configured = bool(notif_cfg.get("webhook_url") and notif_cfg.get("enabled", True))
    any_teams_configured = bool(relay_configured or inbox_configured or notify_configured)

    sample_teams_url = (
        (relay_cfg.get("webhook_url") if relay_configured else None)
        or (inbox_cfg.get("reader_url") if inbox_configured else None)
        or (notif_cfg.get("webhook_url") if notify_configured else None)
    )
    teams_gate = evaluate_teams_network_gate(store, sample_teams_url)
    teams_paused_private_ip = bool(any_teams_configured and teams_gate["paused_private_network"])

    relay_enabled = bool(relay_configured and not teams_paused_private_ip)
    inbox_enabled = bool(inbox_configured and not teams_paused_private_ip)
    notify_enabled = bool(notify_configured and not teams_paused_private_ip)

    dream_receipt = store.db.execute(
        "SELECT max(created_at) FROM client_receipts WHERE event IN ('autoDreamPass', 'autoDream')"
    ).fetchone()
    dream_event = store.db.execute(
        "SELECT max(occurred_at) FROM memory_events WHERE session='dream-pass'"
    ).fetchone()
    dream_candidates = [ts for ts in (
        dream_receipt[0] if dream_receipt else None,
        dream_event[0] if dream_event else None,
    ) if ts]
    last_dream_at = max(dream_candidates) if dream_candidates else None

    authorized_list = list(policy.get("workspaces", []))
    authorized_set = set(authorized_list)
    ws_item_counts: Dict[str, Dict[str, int]] = {}
    for kind in _CARD_LIFECYCLE:
        for ws_id, _subj, _meta in _card_entries(lookup, kind):
            bucket = ws_item_counts.setdefault(ws_id, {"memo": 0, "claim": 0, "solution": 0})
            bucket[kind] += 1
    ws_live_counts: Dict[str, int] = {}
    # Use the same live sessions and freshness rules as the overview. A topic
    # changes which folder gets the badge, never the checkout used for actions.
    for session in sessions_out:
        linked = session["linked_workspaces"]
        owner = session["chat_workspace"] or (linked[0] if len(linked) == 1 else session["directory_workspace"])
        if owner:
            ws_live_counts[owner] = ws_live_counts.get(owner, 0) + 1

    from .discovery import detect_project_stack
    auto_by_ws, auto_summary = _autonomous_learning_snapshot(store, clock)
    auto_discovered_set = set(policy.get("auto_discovered_workspaces") or [])
    workspaces_out: List[Dict[str, Any]] = []
    for row in store.db.execute("SELECT id, root, platform FROM workspaces ORDER BY id"):
        ws_id = row["id"]
        root_str = row["root"]
        counts = ws_item_counts.get(ws_id, {"memo": 0, "claim": 0, "solution": 0})
        total_k = counts["memo"] + counts["claim"] + counts["solution"]
        auto_ws = auto_by_ws.get(ws_id, {})
        workspaces_out.append({
            "id": ws_id,
            "root": root_str,
            "platform": row["platform"],
            "stack_label": detect_project_stack(Path(root_str), row["platform"]),
            "auto_discovered": ws_id in auto_discovered_set,
            "exists": Path(root_str).is_dir(),
            "authorized": ws_id in authorized_set,
            "is_primary": ws_id == primary_ws,
            "memos": counts["memo"],
            "claims": counts["claim"],
            "solutions": counts["solution"],
            "total_knowledge": total_k,
            "open_sessions": ws_live_counts.get(ws_id, 0),
            "dpo_active": int(auto_ws.get("dpo_active", 0)),
            "dpo_stale": int(auto_ws.get("dpo_stale", 0)),
            "dpo_self_rework": int(auto_ws.get("dpo_self_rework", 0)),
            "pending_rulepack_candidates": int(auto_ws.get("pending_rulepack_candidates", 0)),
            "pr_collector_enabled": bool(auto_ws.get("pr_collector_enabled", False)),
            "pr_collector_provider": str(auto_ws.get("pr_collector_provider", "")),
            "open_watched_prs": int(auto_ws.get("open_watched_prs", 0)),
            "atlas_auto_learn_enabled": bool(auto_ws.get("atlas_auto_learn_enabled", False)),
        })
    workspaces_out.sort(key=lambda w: (
        0 if w["is_primary"] else 1,
        -w["open_sessions"],
        0 if w["exists"] else 1,
        w["id"].casefold(),
    ))

    return {
        "schema": "llr.menubar.v1",
        "updated_at": clock.isoformat(),
        "machine_name": machine_name,
        "primary_workspace": primary_ws,
        "learning_today": today_summary(store, primary_ws),
        "just_hit_knowledge": just_hit,
        "last_hit_ago": relative_time_zh(last_hit_at, clock) if last_hit_at else "尚无记录",
        "host": {
            "online": host_info["online"],
            "pid": host_info["pid"],
            "auto_dream": bool(policy.get("auto_dream_source", False)),
            "dream_interval_seconds": int(policy.get("dream_interval_seconds", 43200)),
            "last_dream_at": last_dream_at,
            "last_dream_ago": relative_time_zh(last_dream_at, clock) if last_dream_at else "尚无记录",
            "authorized_workspaces": authorized_list,
            "feishu": _feishu_snapshot(store),
            "teams_away_only": bool(relay_configured and relay_cfg.get("away_only")),
            "teams_inbox": inbox_enabled,
            "teams_relay": relay_enabled,
            "teams_notify": notify_enabled,
            "teams_inbox_configured": inbox_configured,
            "teams_relay_configured": relay_configured,
            "teams_notify_configured": notify_configured,
            "teams_configured": any_teams_configured,
            "teams_connected": bool(relay_enabled or inbox_enabled or notify_enabled),
            "teams_paused_private_ip": teams_paused_private_ip,
            "teams_allow_private_network": bool(teams_gate["allow_private_network"]),
            "teams_has_public_ip": bool(teams_gate["has_public_ip"]),
            "teams_local_ip": teams_gate["local_ip"],
            "teams_pause_reason": teams_gate["reason"] if teams_paused_private_ip else "",
            "teams_away_idle_seconds": int(relay_cfg.get("away_idle_seconds", 60)),
            "teams_poll_seconds": int(inbox_cfg.get("poll_seconds", 8)),
        },
        "totals": {
            "today_hits": today_hits,
            "total_hits": total_hits,
            "memos": card_counts["memo"],
            "claims": card_counts["claim"],
            "solutions": card_counts["solution"],
            "themes": custom_themes,
            "workspaces": len(workspaces_out),
            "open_sessions": len(sessions_out),
            "active_sessions": active_running_count,
        },
        "workspaces": workspaces_out,
        "autonomous_learning": auto_summary,
        "gas_gauge": tok_eval["gas_gauge"],
        "time_gauge": time_gauge_summary(store, (clock - timedelta(hours=24)).isoformat()),
        "investigation_time": time_summary(store),
        "frequent_knowledge": _frequent_knowledge(store, lookup, clock),
        "live_sessions": sessions_out,
        "recent_activity": activity_feed,
    }


def _resolve_anchor_details(store: Store, workspace: str,
                            anchors: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    try:
        ws_root = Path(store.workspace(workspace)["root"]).resolve()
    except (RuntimeErrorBase, OSError):
        ws_root = None
    resolved_list: List[Dict[str, Any]] = []
    for anchor in anchors:
        rel_path = str(anchor.get("path", ""))
        sha_val = str(anchor.get("sha256", ""))
        symbols = [str(s) for s in anchor.get("symbols", [])]
        full_path: Optional[str] = None
        anchor_status = "UNKNOWN"
        status_label = "未校验"
        if ws_root is not None:
            try:
                candidate = workspace_file(ws_root, rel_path)
                if candidate.is_file():
                    full_path = str(candidate)
            except (RuntimeErrorBase, OSError):
                full_path = None
            try:
                ver = verify_anchor(ws_root, anchor, require_exact=False)
                anchor_status = ver.get("status", "PASS")
                status_label = "符号仍在 (局部改动)" if anchor_status == "SOFT_DRIFT" else "源码一致"
            except (RuntimeErrorBase, OSError, ValueError):
                anchor_status = "BLOCKED"
                status_label = "已变更 / 缺失"
        resolved_list.append({
            "path": rel_path,
            "full_path": full_path,
            "sha256_short": sha_val[:12],
            "symbols": symbols,
            "status": anchor_status,
            "status_label": status_label,
        })
    return resolved_list


def _format_kv_lines(mapping: Dict[str, Any]) -> str:
    if not mapping:
        return "（无特定限制）"
    lines = []
    for k, v in sorted(mapping.items()):
        val_str = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
        lines.append(f"• {k}: {val_str}")
    return "\n".join(lines)


def _same_source_claims(store: Store, workspace: str, anchors: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    # A shared filename or title is not evidence. These records are for comparison, not proof of the memo.
    def locations(source_anchors):
        return {(a["path"], a["sha256"], symbol) for a in source_anchors for symbol in a.get("symbols", [])}

    locations_used = locations(anchors)
    if not locations_used:
        return []
    related = []
    for row in store.db.execute("SELECT id,body FROM claims"):
        claim = json.loads(row["body"])
        spec = claim["spec"]
        if (spec["workspace"] == workspace and claim.get("lifecycle") == "active"
                and locations_used.intersection(locations(spec.get("anchors", [])))):
            related.append({"subject": row["id"], "workspace": workspace, "title": humanize_knowledge_title(
                spec.get("provenance", {}).get("title"), spec["statement"], row["id"])})
    return sorted(related, key=lambda item: (item["title"].casefold(), item["subject"]))


def _numbered_steps(rule: str) -> List[str]:
    # Only split an explicitly numbered sequence. Ordinary prose and command arguments stay intact.
    parts = re.split(r"(?:^|[；;\n]\s*)([1-9]\d?)[)）.]\s+", rule.strip())
    steps = [text.strip() for text in parts[2::2]]
    if (parts[0] or len(steps) < 2 or not all(steps)
            or [int(number) for number in parts[1::2]] != list(range(1, len(steps) + 1))):
        return []
    return steps


def _task_guide(spec: Dict[str, Any]) -> List[Dict[str, str]]:
    from .solutions import all_steps
    steps = all_steps(spec)
    file = _baseline_file(spec)
    ops = {step["op"] for step in steps}
    if file:
        action = f"读取 {file}，将当前文件内容与已确认的版本比对。"
        outcome = "内容一致才算通过。文件缺失或内容不同，不会报告成功。"
    else:
        def explain(step):
            op = step["op"]
            if op == "inspect_file":
                path = step["path"]
                target = path if isinstance(path, str) else f"参数 {path['input']} 指定的文件"
                return "读取并核对 " + target
            if op == "run_validator":
                return f"调用本机验证器 {step['runner']}"
            return {"select": "从前一步提取结果", "branch": "按检查结果选择后续步骤"}[op]

        action = "；".join(explain(step) for step in spec["steps"]) + "。"
        checks = spec["postconditions"]
        first = checks[0]
        expected = json.dumps(first["expected"], ensure_ascii=False)
        if isinstance(first["expected"], str) and re.fullmatch(r"[a-f0-9]{64}", first["expected"]):
            expected = "登记的内容指纹"
        if len(expected) > 80:
            expected = "流程中登记的值"
        field = {"/sha256": "文件内容指纹", "/bytes": "文件字节数", "/verdict": "验证结果",
                 "": "完整结果"}.get(first["pointer"], first["pointer"])
        outcome = f"「{first['step']}」返回的{field}必须等于 {expected}。"
        if len(checks) > 1:
            outcome += f" 共 {len(checks)} 项检查，必须全部通过。"
    effects = ("只读取工作区数据，不修改工作区文件。" if ops <= {"inspect_file", "select", "branch"}
               else "此流程可能调用外部验证器，不能保证不改动文件或设备。")
    return [
        {"label": "机器会做什么", "icon": "gearshape", "body": action},
        {"label": "会不会改文件", "icon": "doc", "body": effects},
        {"label": "怎样算完成", "icon": "checkmark.seal", "body": outcome},
        {"label": "不保证什么", "icon": "scope", "body": "\n".join(map(str, spec["boundaries"]))},
    ]


def menubar_item_detail(store: Store, kind: str, subject: str,
                        workspace: Optional[str] = None) -> Dict[str, Any]:
    require(kind in ("memo", "claim", "solution", "candidate", "legacy"), "Unknown knowledge item kind")
    require(isinstance(subject, str) and 0 < len(subject.strip()) <= 200, "Invalid knowledge subject")
    clock = datetime.now(timezone.utc)
    kind_badges = {
        "memo": "避坑 Memo",
        "claim": "实证 Claim",
        "solution": "P/R/Q 契约",
        "candidate": "待验证经验",
        "legacy": "历史经验",
    }

    sections: List[Dict[str, str]] = []
    anchors_out: List[Dict[str, Any]] = []
    tags: List[str] = []
    integrity_status = "PASS"
    integrity_label = "校验通过"
    version = 1
    lifecycle = "active"
    updated_at_iso = ""
    title = subject
    resolved_ws = workspace or ""
    ask = None
    steps: List[str] = []
    related_claims: List[Dict[str, str]] = []
    feedback = None

    if kind == "memo":
        from .memos import lesson_sections, verify_memo_live
        if workspace:
            row = store.db.execute(
                "SELECT * FROM memos WHERE workspace=? AND id=?", (workspace, subject)
            ).fetchone()
        else:
            row = store.db.execute(
                "SELECT * FROM memos WHERE id=? ORDER BY updated_at DESC LIMIT 1", (subject,)
            ).fetchone()
        require(row is not None, f"Memo not found: {subject}")
        resolved_ws = row["workspace"]
        version = int(row["version"])
        lifecycle = str(row["lifecycle"])
        updated_at_iso = str(row["updated_at"] or "")
        spec = json.loads(row["body"])
        title = str(spec.get("title", subject))
        memo_subkind = "避坑警示 (Trap)" if spec.get("kind") == "trap" else "架构规则 (Rule)"
        tags = [memo_subkind] + [f"#{t}" for t in spec.get("tags", [])]
        try:
            ver = verify_memo_live(store, resolved_ws, subject)
            if ver.get("anchor_drift"):
                integrity_status = "SOFT_DRIFT"
                integrity_label = "软漂移可用 · 关键符号仍在"
            else:
                integrity_status = "PASS"
                integrity_label = "校验通过 · 锚点一致"
        except (RuntimeErrorBase, OSError, ValueError) as exc:
            integrity_status = "BLOCKED"
            integrity_label = "已阻断 · " + str(exc)[:72]

        if lifecycle == "active":
            from .feedback import rating_for
            feedback = rating_for(store, resolved_ws, subject, version)
            if feedback == "needs_correction":
                integrity_label = "已暂停复用 · 等待纠正这条经验"
        ver_obj = spec["verification"]
        method_label = {"source_symbol_contract": "源码核对", "test_case": "测试记录",
                        "incident_fix": "问题修复记录"}.get(ver_obj["method"], ver_obj["method"])
        sections = [
            {"label": "什么时候用", "icon": "scope", "body": str(spec["when"])},
            {"label": "下一步怎么做", "icon": "checkmark.shield", "body": str(spec["rule"])},
            {"label": "要避免什么", "icon": "exclamationmark.triangle", "body": str(spec["trap"])},
            {
                "label": method_label,
                "icon": "checkmark.seal",
                "body": str(ver_obj.get("summary", "")),
            },
        ]
        anchors_out = _resolve_anchor_details(store, resolved_ws, ver_obj.get("anchors", []))
        related_claims = _same_source_claims(store, resolved_ws, ver_obj.get("anchors", []))
        guide, supporting = sections[:3], sections[3:]
        steps = _numbered_steps(spec["rule"])
        if steps:
            guide[1] = dict(guide[1], label="先做哪一步", body=steps[0])
        note = "仅提供指引，不会自动执行或修复。"
        if lifecycle == "active":
            ask = (f"请复核 NooMesh 工作区 {resolved_ws} 的经验 {subject}（版本 {version}）。"
                   "请用一句话概括值得记住的结论，解释原因和适用范围，标出仍待验证的推断。"
                   "先展示建议修订的内容，等我确认后再用 memo-revise 保存。")
        if "lesson" in spec:
            from .reflection import lesson_changes, same_source_lessons
            guide[1:1] = lesson_sections(spec)
            supporting.extend(lesson_changes(store, spec, version))
            if integrity_status == "PASS":
                supporting.extend(same_source_lessons(store, spec))
            sections = guide + supporting
            note = "源码锚点只核对出处。请结合当前情境判断这条经验是否适用。"
        display_title = title

    elif kind == "claim":
        row = store.db.execute("SELECT id,body FROM claims WHERE id=?", (subject,)).fetchone()
        require(row is not None, f"Claim not found: {subject}")
        claim_obj = json.loads(row["body"])
        spec = claim_obj["spec"]
        resolved_ws = str(spec["workspace"])
        require(not workspace or workspace == resolved_ws, "Claim does not belong to this workspace")
        version = int(claim_obj.get("version", 1))
        lifecycle = str(claim_obj.get("lifecycle", "active"))
        prov = spec.get("provenance", {})
        updated_at_iso = str(prov.get("validated_at", ""))
        title = humanize_knowledge_title(prov.get("title"), spec["statement"], subject)
        tags = [f"类型: {spec.get('task_type', 'general')}"]
        if prov.get("kind"):
            tags.append(f"来源: {prov['kind']}")

        snapshot = store.snapshot()
        try:
            store.current_valid(claim_obj, snapshot, spec["conditions"])
            drift = store.verify(spec).get("anchor_drift", [])
            if drift:
                integrity_status = "SOFT_DRIFT"
                integrity_label = "软漂移可用 · 关键符号仍在"
            else:
                integrity_status = "PASS"
                integrity_label = "校验通过 · 证据与锚点有效"
        except (RuntimeErrorBase, OSError, ValueError) as exc:
            integrity_status = "BLOCKED"
            integrity_label = "已阻断 · " + str(exc)[:72]

        check_lines: List[str] = []
        seen_evidence = set()
        for idx, chk in enumerate(spec.get("checks", []), 1):
            c_kind = chk.get("kind", "predicate")
            eid = str(chk.get("evidence_id", ""))
            if c_kind == "json_equals":
                exp = json.dumps(chk.get("expected"), ensure_ascii=False)
                check_lines.append(f"{idx}. [JSON 断言] {chk.get('pointer')} == {exp}")
            else:
                sel = json.dumps(chk.get("selector", chk), ensure_ascii=False)
                check_lines.append(f"{idx}. [{c_kind}] {sel}")
            if eid and eid not in seen_evidence:
                seen_evidence.add(eid)
                try:
                    ev_row, raw_bytes = store.evidence(eid)
                    mtype = ev_row["media_type"]
                    if mtype == "application/json":
                        pretty = json.dumps(json.loads(raw_bytes), ensure_ascii=False, indent=2)
                        if len(pretty) > 700:
                            pretty = pretty[:700] + "\n  … (证据已截断展示)"
                        check_lines.append(f"   证据摘录 ({eid[:12]}):\n{pretty}")
                    else:
                        check_lines.append(
                            f"   二进制/结构化证据 ({mtype}, {len(raw_bytes)} bytes, sha256: {ev_row['sha256'][:12]})"
                        )
                except (RuntimeErrorBase, OSError, ValueError):
                    check_lines.append(f"   证据引用: {eid[:16]} (本地文件未命中)")

        prov_lines = []
        if prov.get("task"):
            prov_lines.append(f"• 沉淀任务: {prov['task']}")
        if prov.get("kind"):
            prov_lines.append(f"• 验证方式: {prov['kind']}")
        if prov.get("session"):
            prov_lines.append(f"• 来源会话: #{str(prov['session'])[:8]}")
        if prov.get("validated_at"):
            prov_lines.append(f"• 验证时间: {str(prov['validated_at'])[:19].replace('T', ' ')} UTC")
        ver_meaning = claim_obj.get("verification", {}).get("meaning")
        if ver_meaning:
            prov_lines.append(f"• 边界说明: {ver_meaning}")

        sections = [
            {"label": "当时验证了什么", "icon": "doc.text", "body": str(spec["statement"])},
            {"label": "适用条件边界 (Conditions)", "icon": "slider.horizontal.3",
             "body": _format_kv_lines(spec.get("conditions", {}))},
            {"label": "本地断言与证据 (Predicates & Evidence)", "icon": "checkmark.rectangle.stack",
             "body": "\n".join(check_lines) if check_lines else "（无断言明细）"},
        ]
        if prov_lines:
            sections.append({
                "label": "验证溯源 (Provenance)",
                "icon": "clock.arrow.circlepath",
                "body": "\n".join(prov_lines),
            })
        anchors_out = _resolve_anchor_details(store, resolved_ws, spec.get("anchors", []))
        guide, supporting = sections[:1], sections[1:]
        note = "这是在记录条件下得到的结论；在其他版本或环境使用前，需要重新核对。"
        if prov.get("kind") == "runtime_observation" and integrity_status == "PASS":
            ask = (f"请用 local_learning_draft 复核 NooMesh 工作区 {resolved_ws} 的验证记录 {subject}（版本 {version}）。"
                   "用一句话说明当时验证了什么。若能从工作经历中提炼出可复用做法，"
                   "请给出标题、适用范围、依据和下次可尝试的步骤，标明原因是否为推断。"
                   "缺少证据时保留为观察，先给我看草稿，确认后才发布 Memo。")
        display_title = title

    elif kind in ("candidate", "legacy"):
        if kind == "candidate":
            row = store.db.execute(
                "SELECT m.body,m.state,m.reason,m.updated_at,t.workspace FROM milestones m "
                "JOIN task_runs t ON t.id=m.task_run WHERE m.id=?", (subject,),
            ).fetchone()
            require(row is not None, "Recalled candidate not found: " + subject)
            resolved_ws = row["workspace"]
            body = json.loads(row["body"])
            title = humanize_knowledge_title(body["title"])
            updated_at_iso = row["updated_at"]
            text = json.dumps(body["observation"], ensure_ascii=False, indent=2)
            supporting = [
                {"label": "验证状态", "icon": "exclamationmark.triangle", "body": row["reason"]},
                {"label": "记录条件", "icon": "slider.horizontal.3",
                 "body": _format_kv_lines(body["conditions"])},
            ]
            lifecycle = row["state"]
        else:
            revision, separator, node_id = subject.partition(":")
            require(bool(separator), "Invalid historical knowledge subject")
            node = _userbot_view(revision, {})["nodes"].get(node_id)
            require(node is not None, "Userbot read node is unavailable: " + node_id)
            resolved_ws = node["workspace_id"]
            title = humanize_knowledge_title(node["title"])
            text = node.get("body") or node.get("summary", "")
            supporting = [{"label": "历史来源", "icon": "clock.arrow.circlepath",
                           "body": str(node.get("source", ""))}]
            lifecycle = "UNVERIFIED_LEGACY"
        require(not workspace or workspace == resolved_ws, "Recalled knowledge belongs to another workspace")
        integrity_status = "UNVERIFIED"
        integrity_label = "已召回 · 尚未验证当前适用性"
        note = "本会话已召回这条历史经验；召回不代表当前环境验证通过，也不计作已证实的节省。"
        display_title = title
        guide = [{"label": "召回的经验", "icon": "book", "body": text}]
        sections = guide + supporting

    else:  # solution
        from .solutions import check_preconditions, get_solution
        if workspace:
            row = store.db.execute(
                "SELECT workspace,id FROM solutions WHERE workspace=? AND id=?", (workspace, subject)
            ).fetchone()
        else:
            row = store.db.execute(
                "SELECT workspace,id FROM solutions WHERE id=? ORDER BY updated_at DESC LIMIT 1", (subject,)
            ).fetchone()
        require(row is not None, f"Solution not found: {subject}")
        resolved_ws = row["workspace"]
        record = get_solution(store, resolved_ws, subject)
        spec = record["spec"]
        version = int(record["version"])
        lifecycle = str(record["lifecycle"])
        updated_at_iso = str(record.get("updated_at") or "")
        prob = spec.get("problem", {})
        title = str(prob.get("goal", subject))
        tags = [f"状态: {lifecycle}"]
        if prob.get("intent"):
            tags.append(f"意图: {prob['intent']}")

        if lifecycle != "verified":
            integrity_status = "BLOCKED"
            integrity_label = f"尚未完全验证 ({lifecycle})"
        elif not spec.get("parameters"):
            pre_res = check_preconditions(store, record, {}, {})
            if any(r["verdict"] == "FAIL" for r in pre_res):
                integrity_status = "BLOCKED"
                integrity_label = "前置条件或基线指纹不匹配"
            elif any(r["verdict"] == "UNKNOWN" for r in pre_res):
                integrity_status = "NEEDS_INPUT"
                integrity_label = "需先确认运行条件"
            else:
                integrity_label = "已验证流程 · 执行前仍会复核"
        else:
            integrity_status = "NEEDS_INPUT"
            integrity_label = "需先选择已验证的参数组合"

        pattern_lines = [f"目标: {prob.get('goal', '')}"]
        if prob.get("patterns"):
            pattern_lines.append("匹配指令模板:")
            for pat in prob["patterns"]:
                pattern_lines.append(f"  • {pat}")
        if spec.get("parameters"):
            pattern_lines.append("枚举参数边界:")
            for pname, pdef in spec["parameters"].items():
                enums = ", ".join(json.dumps(x, ensure_ascii=False) for x in pdef.get("enum", []))
                pattern_lines.append(f"  • {pname} ({pdef.get('type')}): [{enums}]")

        pre_lines = []
        sol_anchors = []
        for idx, pre in enumerate(spec.get("preconditions", []), 1):
            pkind = pre.get("kind")
            if pkind == "file_sha256" and isinstance(pre.get("path"), str) and isinstance(pre.get("expected"), str):
                pre_lines.append(f"{idx}. [文件指纹] {pre['path']} == {pre['expected'][:16]}…")
                sol_anchors.append({"path": pre["path"], "sha256": pre["expected"], "symbols": []})
            else:
                pre_lines.append(f"{idx}. {json.dumps(pre, ensure_ascii=False)}")

        step_lines = []
        for idx, st in enumerate(spec.get("steps", []), 1):
            op = st.get("op", "step")
            sid = st.get("id", str(idx))
            detail = st.get("path") or st.get("runner") or ""
            step_lines.append(f"{idx}. [{op}] ({sid}) {detail}".strip())

        post_lines = []
        for idx, post in enumerate(spec.get("postconditions", []), 1):
            exp = json.dumps(post.get("expected"), ensure_ascii=False)
            post_lines.append(f"{idx}. 步骤 {post.get('step')}{post.get('pointer')} == {exp}")
        if spec.get("boundaries"):
            post_lines.append("明确不承诺边界:")
            for b in spec["boundaries"]:
                post_lines.append(f"  • {b}")

        sections = [
            {"label": "解决目标与触发模板 (Goal & Patterns)", "icon": "bolt.horizontal",
             "body": "\n".join(pattern_lines)},
            {"label": "前置条件 P (Preconditions)", "icon": "lock.shield",
             "body": "\n".join(pre_lines) if pre_lines else "（无额外前置条件）"},
            {"label": "确定性执行步骤 R (Steps)", "icon": "list.number",
             "body": "\n".join(step_lines) if step_lines else "（无步骤）"},
            {"label": "结果断言 Q 与边界 (Postconditions & Boundaries)", "icon": "checkmark.seal",
             "body": "\n".join(post_lines) if post_lines else "（无后置断言）"},
        ]
        anchors_out = _resolve_anchor_details(store, resolved_ws, sol_anchors)
        guide, supporting = _task_guide(spec), sections
        ask = prob["patterns"][0]
        note = "这里只预览，不会执行。交给 Agent 后仍会检查当前条件。"
        if spec["parameters"]:
            note += "指令里的 {参数} 需要换成已验证的实际值。"
        display_title = _task_title(spec, subject)

    # Usage statistics & Token Economics from memory_events (pure read)
    hit_row = store.db.execute(
        "SELECT count(*), max(occurred_at) FROM memory_events "
        "WHERE workspace=? AND kind=? AND subject=? AND event IN ('retrieved','expanded','selected','executed')",
        (resolved_ws, kind, subject),
    ).fetchone()
    hit_count = int(hit_row[0] or 0)
    last_hit_at = hit_row[1]

    tok_profiles = build_token_profiles(store, workspace=resolved_ws)
    day_ago_iso = (clock - timedelta(hours=24)).isoformat()
    tok_eval = evaluate_hit_events(store, tok_profiles, day_ago_iso, workspace=resolved_ws)
    prof = tok_profiles.get((kind, subject)) or fallback_profile(kind, subject, resolved_ws)
    cum_saved = int(tok_eval["item_saved_totals"].get((kind, subject), 0))
    tokens_summary = {
        "acquisition_tokens": int(prof["acquisition_tokens"]),
        "acquisition_formatted": format_tokens(prof["acquisition_tokens"]),
        "injected_tokens": int(prof["injected_tokens"]),
        "saved_per_hit": int(prof["saved_per_hit"]),
        "saved_per_hit_formatted": format_tokens(prof["saved_per_hit"]),
        "cumulative_saved_tokens": cum_saved,
        "cumulative_saved_formatted": format_tokens(cum_saved),
        "basis": str(prof["basis"]),
        "basis_label": str(prof["basis_label"]),
    }

    if kind in ("candidate", "legacy"):
        tokens_summary = {key: 0 if isinstance(value, int) else "0"
                          for key, value in tokens_summary.items()}
        tokens_summary.update(basis="unverified", basis_label="历史召回 · 未计节省")
    time_ledger = time_report(store, (resolved_ws, kind, subject))
    reader_badge = {"memo": "经验", "solution": "机器任务", "claim": "验证记录",
                    "candidate": "待验证经验", "legacy": "历史经验"}[kind]
    md_parts = [f"# [{reader_badge}] {display_title}", note, f"当前状态：{integrity_label}"]
    for sec in guide:
        md_parts.append(f"\n## {sec['label']}\n{sec['body']}")
    if steps:
        md_parts.append("\n## 完整做法\n" + "\n".join(f"{i}. {text}" for i, text in enumerate(steps, 1)))
    if ask:
        md_parts.append(f"\n## 怎样交给 Agent\n{ask}")
    for sec in supporting:
        md_parts.append(f"\n## {sec['label']}\n{sec['body']}")
    if anchors_out:
        md_parts.append("\n## 验证依据 · 源码位置")
        for a in anchors_out:
            sym_txt = f" (symbols: {', '.join(a['symbols'])})" if a["symbols"] else ""
            md_parts.append(f"- `{a['path']}` [{a['status_label']}]{sym_txt}")
    if related_claims:
        md_parts.append("\n## 同源实证（供对照，不代表验证了本条规则）")
        md_parts.extend(f"- {item['title']} (`{item['subject']}`)" for item in related_claims)
    md_parts.extend([
        f"\n## 记录信息\n- ID: `{subject}`",
        f"- Workspace: `{resolved_ws}` · Version: `v{version}`",
        (
            f"- Token 账本 ({tokens_summary['basis_label']}): "
            f"首次获取耗 `~{tokens_summary['acquisition_formatted']}` · "
            f"注入开销 `{tokens_summary['injected_tokens']}` · "
            f"单次净省 `~{tokens_summary['saved_per_hit_formatted']}` · "
            f"累计复用已省 `~{tokens_summary['cumulative_saved_formatted']}`"
        ),
    ])
    md_parts.append("\n## 排查时间")
    if not any(row["role"] == "baseline" for row in time_ledger["records"]):
        md_parts.append("- 首次耗时未知")
    for row in time_ledger["records"]:
        elapsed = f"{row['active_ms'] / 1000:g} 秒" if row["active_ms"] is not None else "未知"
        basis = {"timed": "计时", "estimated": "估算", "unknown": "未知"}[row["basis"]]
        if row["role"] == "baseline":
            proof_val = str(row["proof"])
            if proof_val == "bundle":
                source = "导入基线"
            elif proof_val == "auto:session":
                source = "首次排障会话自动计时"
            elif proof_val.startswith("auto:"):
                source = "源码锚点估算基线"
            else:
                source = str(row["episode"])
            md_parts.append(f"- 首次：{elapsed}（{basis}）· {row['endpoint']} · {source}")
        else:
            net = f"{row['net_ms'] / 1000:+g} 秒" if row["net_ms"] is not None else "暂不可比"
            label = f"会话 {row['proof'][5:]}" if str(row["proof"]).startswith("hook:") else str(row["episode"])
            md_parts.append(f"- {label}：本次 {elapsed}（{basis}），预计净节省 {net}")
    return {
        "schema": "llr.menubar_item.v1",
        "kind": kind,
        "badge": kind_badges.get(kind, kind),
        "id": subject,
        "workspace": resolved_ws,
        "title": title,
        "reading": {"title": display_title, "note": note, "steps": steps, "guide": guide, "supporting": supporting,
                    "ask": ask, "related_claims": related_claims,
                    **({"feedback": feedback} if feedback else {})},
        "version": version,
        "lifecycle": lifecycle,
        "integrity_status": integrity_status,
        "integrity_label": integrity_label,
        "tags": tags,
        "tokens": tokens_summary,
        "investigation_time": time_ledger,
        "sections": sections,
        "anchors": anchors_out,
        "usage": {
            "hit_count": hit_count,
            "last_hit_ago": relative_time_zh(last_hit_at, clock) if last_hit_at else "尚无调用",
            "updated_ago": relative_time_zh(updated_at_iso, clock) if updated_at_iso else "",
        },
        "copy_markdown": "\n".join(md_parts),
    }


def _channel_meta(event_name: str, source_raw: str) -> Tuple[str, str]:
    prefix = str(source_raw or "").split(":", 1)[0].strip().lower()
    if event_name == "executed" or prefix == "execute":
        return ("execute", "零模型执行")
    if event_name == "selected" or prefix == "route":
        return ("route", "契约路由匹配")
    if event_name == "expanded" or prefix == "expand":
        return ("context", "L3 展开详情")
    if prefix == "session_index":
        return ("session_index", "L0 开场自动注入")
    if prefix == "context":
        return ("context", "L1/L2 分层上下文")
    if prefix == "search":
        return ("search", "MCP 主动检索")
    if prefix == "recall":
        return ("recall", "精确条件召回")
    return ("other", "本地记忆调用")


def _local_clock_hm(iso_value: Optional[str]) -> str:
    ts = parsed(iso_value)
    if ts is None:
        return ""
    return ts.astimezone().strftime("%H:%M:%S")


def menubar_hits_detail(store: Store, hours: int = 24) -> Dict[str, Any]:
    require(isinstance(hours, int) and 1 <= hours <= 720, "Hours window must be between 1 and 720")
    clock = datetime.now(timezone.utc)
    cutoff_iso = (clock - timedelta(hours=hours)).isoformat()
    lookup = _knowledge_title_catalog(store)
    tok_profiles = build_token_profiles(store)
    tok_eval = evaluate_hit_events(store, tok_profiles, cutoff_iso)
    ev_savings = tok_eval["event_savings"]
    gas = tok_eval["gas_gauge"]

    total_hits = int(store.db.execute(
        "SELECT count(*) FROM memory_events WHERE event IN ('retrieved','expanded','selected','executed') "
        "AND session != 'bundle-import'"
    ).fetchone()[0] or 0)
    window_hits = int(store.db.execute(
        "SELECT count(*) FROM memory_events WHERE event IN ('retrieved','expanded','selected','executed') "
        "AND session != 'bundle-import' AND occurred_at >= ?",
        (cutoff_iso,),
    ).fetchone()[0] or 0)

    # Session -> descriptive task title
    session_titles: Dict[str, str] = {}
    fallback_short_titles: Dict[str, str] = {}
    for row in store.db.execute(
        "SELECT session,title FROM task_runs WHERE state<>? ORDER BY updated_at DESC LIMIT 250", (HISTORY,)
    ):
        sid = row["session"]
        cleaned = _clean_task_title(row["title"])
        if not cleaned:
            continue
        if sid not in fallback_short_titles:
            fallback_short_titles[sid] = cleaned
        if sid not in session_titles and len(cleaned) > 6:
            session_titles[sid] = cleaned
    for row in store.db.execute("SELECT session,title,display_title FROM live_sessions"):
        sid = row["session"]
        curated = str(row["display_title"] or "").strip()
        if curated:
            session_titles[sid] = curated
            continue
        cleaned = _clean_task_title(row["title"])
        if cleaned and len(cleaned) > 6 and sid not in session_titles:
            session_titles[sid] = cleaned
    for sid, short_val in fallback_short_titles.items():
        session_titles.setdefault(sid, short_val)
    ide_for_hits = _ide_session_titles(list(session_titles.keys()))
    for sid, ide_val in ide_for_hits.items():
        if sid not in session_titles or _is_context_free_followup(session_titles[sid]):
            session_titles[sid] = ide_val

    # Session retrieval receipts for matching search queries near event timestamp
    session_receipts: Dict[str, List[Tuple[datetime, str]]] = {}
    for row in store.db.execute(
        "SELECT session,created_at,body FROM client_receipts WHERE client='retrieval' "
        "ORDER BY created_at DESC LIMIT 150"
    ):
        sid = row["session"]
        ts = parsed(row["created_at"])
        if not sid or ts is None:
            continue
        try:
            q = str(json.loads(row["body"]).get("query", "")).strip()
        except ValueError:
            q = ""
        if q:
            session_receipts.setdefault(sid, []).append((ts, q[:96]))

    def _match_query(sid: str, occurred_iso: str, channel_key: str) -> str:
        if channel_key not in ("search", "context", "route"):
            return ""
        ev_ts = parsed(occurred_iso)
        if ev_ts is None:
            return ""
        candidates = session_receipts.get(sid, [])
        best_q = ""
        best_delta = 5.0
        for r_ts, q_text in candidates:
            delta = abs((ev_ts - r_ts).total_seconds())
            if delta <= best_delta:
                best_delta = delta
                best_q = q_text
        return best_q

    kind_badges = {
        "memo": "避坑 Memo",
        "claim": "实证 Claim",
        "solution": "P/R/Q 契约",
    }

    raw_rows = store.db.execute(
        "SELECT id,workspace,kind,subject,version,event,session,source,occurred_at "
        "FROM memory_events WHERE event IN ('retrieved','expanded','selected','executed') "
        "AND occurred_at >= ? ORDER BY occurred_at DESC LIMIT 120",
        (cutoff_iso,),
    ).fetchall()

    by_kind: Dict[str, int] = {"memo": 0, "claim": 0, "solution": 0}
    channel_counts: Dict[str, Dict[str, Any]] = {}
    top_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    distinct_sessions = set()
    events_out: List[Dict[str, Any]] = []

    for row in raw_rows:
        kind = row["kind"]
        subj = row["subject"]
        sid = row["session"]
        resolved_ws = row["workspace"]
        occ = row["occurred_at"]
        by_kind[kind] = by_kind.get(kind, 0) + 1
        if sid:
            distinct_sessions.add(sid)

        ch_key, ch_label = _channel_meta(row["event"], row["source"])
        ch_entry = channel_counts.setdefault(ch_key, {"key": ch_key, "label": ch_label, "count": 0})
        ch_entry["count"] += 1

        meta = lookup.get((kind, resolved_ws, subj), {})
        resolved_title = meta.get("title", subj)[:200]
        prof = tok_profiles.get((kind, subj)) or fallback_profile(kind, subj, resolved_ws)
        ev_tok = ev_savings.get(row["id"], {})
        saved_val = int(ev_tok.get("saved_tokens", prof["saved_per_hit"]))
        acq_val = int(prof["acquisition_tokens"])

        t_key = (kind, subj)
        if t_key not in top_map:
            top_map[t_key] = {
                "kind": kind,
                "badge": kind_badges.get(kind, kind),
                "subject": subj,
                "workspace": resolved_ws,
                "title": resolved_title,
                "hit_count": 0,
                "window_saved_tokens": 0,
                "acquisition_tokens": acq_val,
                "sessions": set(),
                "last_occurred_at": occ,
                "last_hit_ago": relative_time_zh(occ, clock),
            }
        top_map[t_key]["hit_count"] += 1
        top_map[t_key]["window_saved_tokens"] += saved_val
        if sid:
            top_map[t_key]["sessions"].add(sid)

        matched_q = _match_query(sid, occ, ch_key)
        events_out.append({
            "id": row["id"],
            "kind": kind,
            "badge": kind_badges.get(kind, kind),
            "subject": subj,
            "workspace": resolved_ws,
            "title": resolved_title,
            "version": int(row["version"] or 1),
            "channel_key": ch_key,
            "channel_label": ch_label,
            "session_short": "#" + sid[:8] if len(sid) >= 8 else sid,
            "task_title": session_titles.get(sid, "")[:76],
            "query": matched_q,
            "local_time": _local_clock_hm(occ),
            "time_ago": relative_time_zh(occ, clock),
            "occurred_at": occ,
            "saved_tokens": saved_val,
            "saved_formatted": format_tokens(saved_val),
            "acquisition_formatted": format_tokens(acq_val),
        })

    top_items = sorted(
        top_map.values(),
        key=lambda item: (-item["window_saved_tokens"], -item["hit_count"], item["last_occurred_at"]),
    )
    top_items_clean = [
        {
            "kind": item["kind"],
            "badge": item["badge"],
            "subject": item["subject"],
            "workspace": item["workspace"],
            "title": item["title"],
            "hit_count": item["hit_count"],
            "sessions_count": len(item["sessions"]),
            "last_hit_ago": item["last_hit_ago"],
            "acquisition_tokens": item["acquisition_tokens"],
            "acquisition_formatted": format_tokens(item["acquisition_tokens"]),
            "window_saved_tokens": item["window_saved_tokens"],
            "window_saved_formatted": format_tokens(item["window_saved_tokens"]),
        }
        for item in top_items
    ]
    channels_sorted = sorted(channel_counts.values(), key=lambda c: -c["count"])

    # If 24h has 0 hits, include up to 8 most recent historical hits for context
    fallback_events: List[Dict[str, Any]] = []
    if not events_out:
        hist_rows = store.db.execute(
            "SELECT id,workspace,kind,subject,version,event,session,source,occurred_at "
            "FROM memory_events WHERE event IN ('retrieved','expanded','selected','executed') "
            "ORDER BY occurred_at DESC LIMIT 8"
        ).fetchall()
        for row in hist_rows:
            kind = row["kind"]
            subj = row["subject"]
            sid = row["session"]
            occ = row["occurred_at"]
            ch_key, ch_label = _channel_meta(row["event"], row["source"])
            resolved_ws = row["workspace"]
            meta = lookup.get((kind, resolved_ws, subj), {})
            prof = tok_profiles.get((kind, subj)) or fallback_profile(kind, subj, resolved_ws)
            ev_tok = ev_savings.get(row["id"], {})
            saved_val = int(ev_tok.get("saved_tokens", prof["saved_per_hit"]))
            fallback_events.append({
                "id": row["id"],
                "kind": kind,
                "badge": kind_badges.get(kind, kind),
                "subject": subj,
                "workspace": resolved_ws,
                "title": meta.get("title", subj)[:200],
                "version": int(row["version"] or 1),
                "channel_key": ch_key,
                "channel_label": ch_label,
                "session_short": "#" + sid[:8] if len(sid) >= 8 else sid,
                "task_title": session_titles.get(sid, "")[:76],
                "query": _match_query(sid, occ, ch_key),
                "local_time": _local_clock_hm(occ),
                "time_ago": relative_time_zh(occ, clock),
                "occurred_at": occ,
                "saved_tokens": saved_val,
                "saved_formatted": format_tokens(saved_val),
                "acquisition_formatted": format_tokens(prof["acquisition_tokens"]),
            })

    md_lines = [
        f"# 近 {hours} 小时本地知识命中与 Token 节省报告",
        f"- 24h 净节省 Token: **~{gas['today_saved_formatted']}**（历史累计节省 **~{gas['total_saved_formatted']}**，投资回报比 **{gas['roi_multiple']}x**）",
        f"- 24h 命中总计: **{window_hits}** 次（历史累计复用 **{total_hits}** 次）",
        f"- 涉及知识条目: **{len(top_items_clean)}** 条 · 赋能会话: **{len(distinct_sessions)}** 个",
        f"- 类型分布: Memo ×{by_kind.get('memo', 0)} · Claim ×{by_kind.get('claim', 0)} · P/R/Q 契约 ×{by_kind.get('solution', 0)}",
    ]
    if channels_sorted:
        ch_summary = " · ".join(f"{c['label']} ×{c['count']}" for c in channels_sorted)
        md_lines.append(f"- 触发渠道: {ch_summary}")
    if top_items_clean:
        md_lines.append("\n## 高频命中与节省排行")
        for idx, t in enumerate(top_items_clean, 1):
            md_lines.append(
                f"{idx}. **[{t['badge']}] {t['title']}** — 命中 {t['hit_count']} 次 · "
                f"本窗口省 `~{t['window_saved_formatted']}`（首次获取耗 `~{t['acquisition_formatted']}`）"
            )
    if events_out:
        md_lines.append("\n## 逐条命中明细")
        for ev in events_out:
            q_part = f" · 检索词: `{ev['query']}`" if ev["query"] else ""
            md_lines.append(
                f"- `{ev['local_time']}` ({ev['time_ago']}) [{ev['channel_label']}] "
                f"**{ev['title']}** — 省 `~{ev['saved_formatted']}` (`{ev['session_short']}`){q_part}"
            )

    return {
        "schema": "llr.menubar_hits.v1",
        "window_hours": hours,
        "window_hits": window_hits,
        "total_hits": total_hits,
        "window_saved_tokens": gas["today_saved_tokens"],
        "window_saved_formatted": gas["today_saved_formatted"],
        "total_saved_tokens": gas["total_saved_tokens"],
        "total_saved_formatted": gas["total_saved_formatted"],
        "window_injected_tokens": gas["today_injected_tokens"],
        "roi_multiple": gas["roi_multiple"],
        "distinct_items": len(top_items_clean),
        "distinct_sessions": len(distinct_sessions),
        "by_kind": {
            "memo": by_kind.get("memo", 0),
            "claim": by_kind.get("claim", 0),
            "solution": by_kind.get("solution", 0),
        },
        "channels": channels_sorted,
        "top_items": top_items_clean,
        "events": events_out,
        "recent_fallback_events": fallback_events,
        "copy_markdown": "\n".join(md_lines),
    }


def open_live_portal(store: Store, workspace: Optional[str] = None,
                     open_browser: bool = True) -> Dict[str, Any]:
    target_ws = workspace or _select_primary_workspace(store)
    require(bool(target_ws), "No registered workspace available to export portal")
    from .context import knowledge_revision
    from .reflection import learning_digest
    # Expiration from the seven-day reading list also invalidates the cached page.
    recent = learning_digest(store, target_ws, 7)
    # Include stable feedback state even for an older lesson outside the digest window.
    ratings = list(store.db.execute(
        "SELECT subject,version,reason FROM memory_events WHERE workspace=? AND kind='memo' "
        "AND event='reader_feedback' ORDER BY subject,version", (target_ws,)))
    snapshot = [knowledge_revision(store), recent["items"], recent["review"], [list(row) for row in ratings]]
    rev = digest(canonical(snapshot).encode())[:12]
    base_dir = store.home / "portal-live"
    base_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    out_dir = base_dir / f"{target_ws.replace('/', '_')}-{rev}"
    index_html = out_dir / "index.html"
    if not index_html.is_file():
        if out_dir.exists():
            shutil.rmtree(out_dir)
        export_portal(store, target_ws, out_dir)
    if open_browser:
        open_path_in_os(index_html)
    return {"status": "PORTAL_READY", "workspace": target_ws, "html": str(index_html)}


def _unique_workspace_id(store: Store, root: Path, platform: str) -> str:
    from .discovery import unique_workspace_id
    return unique_workspace_id(store, root, platform)


def menubar_add_workspaces(store: Store, roots: Sequence[Path],
                           approve: bool) -> Dict[str, Any]:
    require(approve, "Explicit approval required to register workspace")
    from .discovery import (_is_non_project_dir, _load_automation_data,
                            _save_automation_data, infer_repo_platform)
    from .learning import authorize

    total_before = store.db.execute("SELECT count(*) FROM workspaces").fetchone()[0]
    if not roots:
        return {
            "schema": "llr.menubar_workspace_add.v1",
            "status": "FAILED",
            "added": [],
            "already_registered": [],
            "authorized_workspaces": [],
            "total_workspaces": total_before,
            "message": "未收到要添加的目录路径",
        }

    resolved_roots: List[Path] = []
    seen_paths = set()
    for raw in roots:
        resolved = Path(raw).expanduser().resolve()
        if not resolved.exists():
            return {
                "schema": "llr.menubar_workspace_add.v1",
                "status": "FAILED",
                "added": [],
                "already_registered": [],
                "authorized_workspaces": [],
                "total_workspaces": total_before,
                "message": f"目录不存在：{resolved.name or str(resolved)}",
            }
        if not resolved.is_dir():
            return {
                "schema": "llr.menubar_workspace_add.v1",
                "status": "FAILED",
                "added": [],
                "already_registered": [],
                "authorized_workspaces": [],
                "total_workspaces": total_before,
                "message": f"请拖入项目文件夹（不支持单个文件：{resolved.name}）",
            }
        if _is_non_project_dir(resolved):
            return {
                "schema": "llr.menubar_workspace_add.v1",
                "status": "FAILED",
                "added": [],
                "already_registered": [],
                "authorized_workspaces": [],
                "total_workspaces": total_before,
                "message": "不能将系统根目录、主目录或 NooMesh 私有目录设为工作区",
            }
        key = str(resolved)
        if key not in seen_paths:
            seen_paths.add(key)
            resolved_roots.append(resolved)

    existing_by_root = {
        str(Path(row["root"]).expanduser().resolve()): dict(row)
        for row in store.db.execute("SELECT id, root, platform FROM workspaces")
    }
    added_out: List[Dict[str, Any]] = []
    already_out: List[Dict[str, Any]] = []
    ws_ids_to_auth: List[str] = []

    for resolved in resolved_roots:
        key = str(resolved)
        if key in existing_by_root:
            row = existing_by_root[key]
            ws_ids_to_auth.append(row["id"])
            already_out.append({
                "workspace": row["id"],
                "root": key,
                "platform": row["platform"],
            })
        else:
            platform, _ = infer_repo_platform(resolved)
            ws_id = _unique_workspace_id(store, resolved, platform)
            reg = store.register(ws_id, resolved, platform)
            existing_by_root[key] = {"id": ws_id, "root": key, "platform": platform}
            ws_ids_to_auth.append(ws_id)
            added_out.append(reg)

    auth = authorize(store, ws_ids_to_auth, True)
    # Manually re-adding a workspace removes its root from ignored_workspace_roots.
    policy_data = _load_automation_data(store)
    old_ignored = list(policy_data.get("ignored_workspace_roots") or [])
    if old_ignored:
        added_keys = {str(r) for r in resolved_roots}
        new_ignored = [p for p in old_ignored if str(Path(p).expanduser().resolve()) not in added_keys]
        if new_ignored != old_ignored:
            policy_data["ignored_workspace_roots"] = new_ignored
            _save_automation_data(store, policy_data)
    total_after = store.db.execute("SELECT count(*) FROM workspaces").fetchone()[0]

    if len(added_out) == 1 and total_before == 0:
        message = f"已点亮工作区：{added_out[0]['workspace']}"
    elif len(added_out) == 1:
        message = f"已添加工作区：{added_out[0]['workspace']}"
    elif len(added_out) > 1:
        message = f"已添加 {len(added_out)} 个工作区（当前共 {total_after} 个）"
    elif len(already_out) == 1:
        message = f"工作区已就绪：{already_out[0]['workspace']}"
    else:
        message = f"所选 {len(already_out)} 个工作区均已就绪"

    return {
        "schema": "llr.menubar_workspace_add.v1",
        "status": "ADDED" if added_out else "ALREADY_REGISTERED",
        "added": added_out,
        "already_registered": already_out,
        "authorized_workspaces": auth["workspaces"],
        "total_workspaces": total_after,
        "message": message,
    }


def menubar_remove_workspace(store: Store, workspace: str, approve: bool,
                             ignore_auto: bool = True) -> Dict[str, Any]:
    require(approve, "Explicit approval required to remove a workspace")
    from .discovery import _load_automation_data, _save_automation_data
    from .learning import forget_workspace

    row = store.db.execute("SELECT id, root, platform FROM workspaces WHERE id=?", (workspace,)).fetchone()
    if row is None:
        total_now = store.db.execute("SELECT count(*) FROM workspaces").fetchone()[0]
        return {
            "schema": "llr.menubar_workspace_remove.v1",
            "status": "NOT_FOUND",
            "workspace": workspace,
            "total_workspaces": total_now,
            "message": f"未找到工作区：{workspace}",
        }
    root_resolved = str(Path(row["root"]).expanduser().resolve())
    # Single atomic transaction deletes all knowledge + workspace row without exclusive VACUUM lock.
    forget_workspace(store, workspace, approve=True, vacuum=False, delete_workspace_row=True)

    policy_data = _load_automation_data(store)
    if policy_data:
        ws_list = [w for w in (policy_data.get("workspaces") or []) if w != workspace]
        policy_data["workspaces"] = ws_list
        auto_list = [w for w in (policy_data.get("auto_discovered_workspaces") or []) if w != workspace]
        policy_data["auto_discovered_workspaces"] = auto_list
    if ignore_auto:
        ignored = list(policy_data.get("ignored_workspace_roots") or [])
        if root_resolved not in ignored:
            ignored.append(root_resolved)
        policy_data["ignored_workspace_roots"] = sorted(set(ignored))
    if policy_data:
        _save_automation_data(store, policy_data)

    total_after = store.db.execute("SELECT count(*) FROM workspaces").fetchone()[0]
    suffix = "（不会再自动加入）" if ignore_auto else ""
    return {
        "schema": "llr.menubar_workspace_remove.v1",
        "status": "REMOVED",
        "workspace": workspace,
        "root": root_resolved,
        "ignored_for_auto_discovery": bool(ignore_auto),
        "total_workspaces": total_after,
        "message": f"已移除工作区：{workspace}{suffix}",
    }


def swift_source_path(runtime_root: Optional[Path] = None) -> Path:
    base = (runtime_root or Path(__file__).resolve().parents[1]).resolve()
    src = base / "adapters" / "macos_menubar" / "NooMeshMenuBar.swift"
    if not src.is_file() and runtime_root is None:
        fallback = Path.home() / "Developer" / "NooMesh" / "adapters" / "macos_menubar" / "NooMeshMenuBar.swift"
        if fallback.is_file():
            return fallback
    require(src.is_file(), f"Menu bar Swift source missing: {src}")
    return src


def build_macos_menubar_app(home: Path, runtime_root: Optional[Path] = None) -> Path:
    require(sys.platform == "darwin", "Native menu bar icon is supported on macOS only")
    home = home.expanduser().resolve()
    require_private_location(home)
    src = swift_source_path(runtime_root)
    src_sha = file_digest(src)
    app_dir = home / "app" / "NooMeshMenuBar.app" / "Contents"
    macos_dir = app_dir / "MacOS"
    macos_dir.mkdir(parents=True, exist_ok=True)
    binary = macos_dir / "NooMeshMenuBar"
    stamp_file = app_dir / "build.sha256"
    info_plist = app_dir / "Info.plist"
    plist_data = {
        "CFBundleExecutable": "NooMeshMenuBar",
        "CFBundleIdentifier": LAUNCH_AGENT_LABEL,
        "CFBundleName": "NooMesh",
        "CFBundleDisplayName": "NooMesh",
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "0.4.1",
        "CFBundleVersion": "1",
        "LSMinimumSystemVersion": "13.0",
        "LSUIElement": True,
        "NSHighResolutionCapable": True,
        "CFBundleDocumentTypes": [{
            "CFBundleTypeName": "NooMesh Portable Doctrine Bundle",
            "CFBundleTypeRole": "Viewer",
            "LSHandlerRank": "Owner",
            "CFBundleTypeExtensions": ["noomesh"],
        }],
    }
    info_plist.write_bytes(plistlib.dumps(plist_data))
    if binary.is_file() and os.access(binary, os.X_OK) and stamp_file.is_file():
        if stamp_file.read_text(encoding="utf-8").strip() == src_sha:
            return binary
    if Path("/usr/bin/xcrun").is_file():
        cmd = ["/usr/bin/xcrun", "--sdk", "macosx", "swiftc"]
    else:
        swiftc = shutil.which("swiftc")
        require(swiftc is not None, "swiftc compiler not found")
        cmd = [swiftc]
    tmp_binary = macos_dir / f"NooMeshMenuBar.tmp.{os.getpid()}"
    try:
        completed = subprocess.run(
            cmd + ["-O", "-parse-as-library", str(src), "-o", str(tmp_binary)],
            capture_output=True, text=True, timeout=240,
        )
        require(completed.returncode == 0,
                "Failed to compile macOS menu bar app: " + (completed.stderr or completed.stdout)[:500])
        tmp_binary.chmod(0o755)
        # Atomic rename avoids modifying a running Mach-O binary in place on macOS.
        os.replace(str(tmp_binary), str(binary))
    finally:
        if tmp_binary.exists():
            try:
                tmp_binary.unlink()
            except OSError:
                pass
    stamp_file.write_text(src_sha, encoding="utf-8")
    return binary


def windows_tray_source_path(runtime_root: Optional[Path] = None) -> Path:
    base = (runtime_root or Path(__file__).resolve().parents[1]).resolve()
    src = base / "adapters" / "windows_tray" / "NooMeshTray.cs"
    if not src.is_file() and runtime_root is None:
        fallback = Path.home() / "Developer" / "NooMesh" / "adapters" / "windows_tray" / "NooMeshTray.cs"
        if fallback.is_file():
            return fallback
    require(src.is_file(), f"Windows tray C# source missing: {src}")
    return src


def _find_windows_csc() -> Path:
    windir = Path(os.environ.get("WINDIR") or r"C:\Windows")
    candidates = [
        windir / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe",
        windir / "Microsoft.NET" / "Framework" / "v4.0.30319" / "csc.exe",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    found = shutil.which("csc")
    if found:
        return Path(found)
    raise RuntimeErrorBase(
        "Windows C# compiler (csc.exe) not found; ensure .NET Framework 4.x is available under %WINDIR%\\Microsoft.NET"
    )


def _windows_csc_reference_args(csc_path: Path) -> List[str]:
    fx_dir = csc_path.parent
    wpf_dir = fx_dir / "WPF"
    args: List[str] = []
    if wpf_dir.is_dir():
        args.append(f"/lib:{wpf_dir}")
    args.append(f"/lib:{fx_dir}")
    refs = (
        ("PresentationFramework.dll", wpf_dir),
        ("PresentationCore.dll", wpf_dir),
        ("WindowsBase.dll", wpf_dir),
        ("System.Xaml.dll", fx_dir),
        ("System.Windows.Forms.dll", fx_dir),
        ("System.Drawing.dll", fx_dir),
        ("System.Web.Extensions.dll", fx_dir),
        ("System.Core.dll", fx_dir),
        ("System.dll", fx_dir),
    )
    for dll_name, preferred_dir in refs:
        preferred = preferred_dir / dll_name
        fallback = fx_dir / dll_name
        if preferred.is_file():
            args.append(f"/r:{preferred}")
        elif fallback.is_file():
            args.append(f"/r:{fallback}")
        else:
            args.append(f"/r:{dll_name}")
    return args


def build_windows_tray_app(home: Path, runtime_root: Optional[Path] = None) -> Path:
    require(sys.platform == "win32", "Native Windows tray HUD is supported on Windows only")
    home = home.expanduser().resolve()
    require_private_location(home)
    src = windows_tray_source_path(runtime_root)
    src_sha = file_digest(src)
    app_dir = home / "app" / "NooMeshTray"
    app_dir.mkdir(parents=True, exist_ok=True)
    # Version the compiled .exe by source hash so rebuilding while an older tray
    # process is running never hits Windows executable file-locking conflicts.
    binary = app_dir / f"NooMeshTray-{src_sha[:12]}.exe"
    stamp_file = app_dir / "build.sha256"
    current_file = app_dir / "current_binary.txt"
    if binary.is_file() and stamp_file.is_file():
        if stamp_file.read_text(encoding="utf-8").strip() == src_sha:
            current_file.write_text(str(binary), encoding="utf-8")
            return binary
    csc = _find_windows_csc()
    tmp_binary = app_dir / f"NooMeshTray.tmp.{os.getpid()}.exe"
    try:
        cmd = [
            str(csc),
            "/nologo",
            "/optimize+",
            "/target:winexe",
            "/codepage:65001",
            "/utf8output",
            f"/out:{tmp_binary}",
            *_windows_csc_reference_args(csc),
            str(src),
        ]
        completed = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        require(
            completed.returncode == 0,
            "Failed to compile Windows tray app: " + (completed.stderr or completed.stdout)[:800],
        )
        os.replace(str(tmp_binary), str(binary))
    finally:
        if tmp_binary.exists():
            try:
                tmp_binary.unlink()
            except OSError:
                pass
    stamp_file.write_text(src_sha, encoding="utf-8")
    current_file.write_text(str(binary), encoding="utf-8")
    for stale in app_dir.glob("NooMeshTray-*.exe"):
        if stale.resolve() != binary.resolve():
            try:
                stale.unlink()
            except OSError:
                pass
    return binary


def install_windows_startup(home: Path, binary: Path,
                            runtime_root: Optional[Path] = None) -> str:
    require(sys.platform == "win32", "Windows startup registration is supported on Windows only")
    import winreg
    argv = _launcher_command_args(home, binary, runtime_root)
    cmd_line = subprocess.list2cmdline(argv)
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, WINDOWS_STARTUP_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, WINDOWS_STARTUP_VALUE_NAME, 0, winreg.REG_SZ, cmd_line)
    return f"HKCU\\{WINDOWS_STARTUP_REG_PATH}\\{WINDOWS_STARTUP_VALUE_NAME}"


def uninstall_windows_startup() -> bool:
    if sys.platform != "win32":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WINDOWS_STARTUP_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, WINDOWS_STARTUP_VALUE_NAME)
            return True
    except OSError:
        return False


def _current_windows_tray_binary(home: Path) -> Optional[Path]:
    app_dir = home / "app" / "NooMeshTray"
    current_file = app_dir / "current_binary.txt"
    if current_file.is_file():
        cand = Path(current_file.read_text(encoding="utf-8").strip())
        if cand.is_file():
            return cand
    matches = sorted(app_dir.glob("NooMeshTray-*.exe"), key=lambda p: p.stat().st_mtime, reverse=True)
    return matches[0] if matches else None


def _launcher_command_args(home: Path, binary: Path,
                           runtime_root: Optional[Path] = None) -> List[str]:
    from .clients import launcher_at
    root = (runtime_root or Path(__file__).resolve().parents[1]).resolve()
    launcher = launcher_at(root)
    return [
        str(binary),
        "--home", str(home.expanduser().resolve()),
        "--python", sys.executable,
        "--llr", str(launcher),
    ]


def install_launch_agent(home: Path, binary: Path,
                         runtime_root: Optional[Path] = None) -> Path:
    agents_dir = Path.home() / "Library" / "LaunchAgents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    legacy_plist = agents_dir / (LEGACY_LAUNCH_AGENT_LABEL + ".plist")
    if legacy_plist.is_file():
        legacy_plist.unlink()
    plist_path = agents_dir / (LAUNCH_AGENT_LABEL + ".plist")
    argv = _launcher_command_args(home, binary, runtime_root)
    plist_body = {
        "Label": LAUNCH_AGENT_LABEL,
        "ProgramArguments": argv,
        "RunAtLoad": True,
        "KeepAlive": False,
        "ProcessType": "Interactive",
        "StandardOutPath": str(home.expanduser().resolve() / "menubar.log"),
        "StandardErrorPath": str(home.expanduser().resolve() / "menubar.log"),
    }
    plist_path.write_bytes(plistlib.dumps(plist_body))
    return plist_path


def uninstall_launch_agent() -> bool:
    if sys.platform == "win32":
        return uninstall_windows_startup()
    removed = False
    for label in (LAUNCH_AGENT_LABEL, LEGACY_LAUNCH_AGENT_LABEL):
        plist_path = Path.home() / "Library" / "LaunchAgents" / (label + ".plist")
        if plist_path.is_file():
            plist_path.unlink()
            removed = True
    return removed


def _set_menubar_policy_flag(home: Path, enabled: bool) -> None:
    policy_path = home.expanduser().resolve() / "automation.json"
    data = json.loads(policy_path.read_text(encoding="utf-8")) if policy_path.is_file() else {}
    data["menubar_enabled"] = bool(enabled)
    policy_path.write_text(canonical(data), encoding="utf-8")
    safe_chmod(policy_path, 0o600)


def start_menubar(home: Path, approve: bool, install_login: bool = False,
                  runtime_root: Optional[Path] = None) -> Dict[str, Any]:
    require(approve, "Explicit approval required to build/start the desktop menu bar / tray app")
    require(sys.platform in ("darwin", "win32"),
            "Native desktop status item is supported on macOS and Windows")
    home = home.expanduser().resolve()
    require_private_location(home)
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    if sys.platform == "win32":
        binary = build_windows_tray_app(home, runtime_root)
    else:
        binary = build_macos_menubar_app(home, runtime_root)
    _set_menubar_policy_flag(home, True)
    login_agent_path: Optional[str] = None
    if install_login:
        if sys.platform == "win32":
            login_agent_path = install_windows_startup(home, binary, runtime_root)
        else:
            login_agent_path = str(install_launch_agent(home, binary, runtime_root))
    current = probe_menubar_running(home)
    if current["running"]:
        return {
            "status": "ALREADY_RUNNING",
            "pid": current["pid"],
            "binary": str(binary),
            "login_agent_installed": current["login_agent_installed"],
        }
    argv = _launcher_command_args(home, binary, runtime_root)
    with (home / "menubar.log").open("ab") as log_stream:
        proc = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=log_stream, stderr=log_stream,
            **detached_popen_kwargs(hide_window=True),
        )
    reap_detached_process(proc)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        probed = probe_menubar_running(home)
        if probed["running"]:
            return {
                "status": "STARTED",
                "pid": probed["pid"],
                "binary": str(binary),
                "login_agent_installed": probed["login_agent_installed"],
                "login_agent_path": login_agent_path or probed["login_agent_path"],
            }
        time.sleep(0.08)
    raise RuntimeErrorBase("Desktop HUD app did not acquire lock within 5s; inspect private menubar.log")


def ensure_menubar_if_enabled(home: Path) -> None:
    if sys.platform not in ("darwin", "win32"):
        return
    home = home.expanduser().resolve()
    policy_path = home / "automation.json"
    if not policy_path.is_file():
        return
    try:
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
        if policy.get("menubar_enabled") is not True:
            return
        if probe_menubar_running(home)["running"]:
            return
        if sys.platform == "win32":
            binary = _current_windows_tray_binary(home)
            if binary is None or not binary.is_file():
                return
        else:
            binary = home / "app" / "NooMeshMenuBar.app" / "Contents" / "MacOS" / "NooMeshMenuBar"
            if not binary.is_file() or not os.access(binary, os.X_OK):
                return
        argv = _launcher_command_args(home, binary)
        with (home / "menubar.log").open("ab") as log_stream:
            proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=log_stream, stderr=log_stream,
                **detached_popen_kwargs(hide_window=True),
            )
        reap_detached_process(proc)
    except (OSError, ValueError, RuntimeErrorBase):
        return


def stop_menubar(home: Path, disable_autostart: bool = True,
                 uninstall_login: bool = False) -> Dict[str, Any]:
    home = home.expanduser().resolve()
    if disable_autostart and (home / "automation.json").is_file():
        _set_menubar_policy_flag(home, False)
    removed_agent = uninstall_launch_agent() if uninstall_login else False
    probed = probe_menubar_running(home)
    if not probed["running"] or not probed["pid"]:
        return {"status": "NOT_RUNNING", "login_agent_removed": removed_agent}
    pid = probed["pid"]
    terminate_process(pid)
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        if not probe_menubar_running(home)["running"]:
            return {"status": "STOPPED", "pid": pid, "login_agent_removed": removed_agent}
        time.sleep(0.05)
    raise RuntimeErrorBase(f"Menu bar / tray process {pid} did not exit within 4 seconds")


def _resolve_noomesh_repo(repo_root: Optional[Path] = None) -> Optional[Path]:
    candidates: List[Path] = []
    if repo_root is not None:
        candidates.append(repo_root.expanduser().resolve())
    else:
        candidates.append(Path(__file__).resolve().parents[1])
        candidates.append((Path.home() / "Developer" / "NooMesh").expanduser().resolve())
    for cand in candidates:
        if cand.is_dir() and (cand / ".git").exists():
            return cand
    return None


def _run_git(repo: Path, args: List[str], timeout: int = 30) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    return subprocess.run(
        ["git", "-C", str(repo)] + args,
        capture_output=True, text=True, timeout=timeout, env=env,
    )


def update_noomesh(home: Path, approve: bool, repo_root: Optional[Path] = None,
                   rebuild_menubar: bool = True) -> Dict[str, Any]:
    require(approve, "Explicit approval required to update NooMesh")
    home = home.expanduser().resolve()
    require_private_location(home)
    repo = _resolve_noomesh_repo(repo_root)
    if repo is None:
        return {
            "status": "FAILED",
            "commits_pulled": 0,
            "relaunch_required": False,
            "message": "未找到 NooMesh Git 源码目录（默认位于 ~/Developer/NooMesh）",
        }

    head_res = _run_git(repo, ["rev-parse", "--short", "HEAD"])
    if head_res.returncode != 0:
        return {
            "status": "FAILED",
            "repo": str(repo),
            "commits_pulled": 0,
            "relaunch_required": False,
            "message": "无法读取当前 Git 提交版本",
        }
    before_sha = head_res.stdout.strip()
    branch_res = _run_git(repo, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = branch_res.stdout.strip() if branch_res.returncode == 0 else "HEAD"

    dirty_res = _run_git(repo, ["status", "--porcelain"])
    if dirty_res.returncode == 0 and dirty_res.stdout.strip():
        return {
            "status": "DIRTY_WORKTREE",
            "repo": str(repo),
            "branch": branch,
            "before_sha": before_sha,
            "after_sha": before_sha,
            "commits_pulled": 0,
            "relaunch_required": False,
            "message": "源码目录存在未提交改动，已跳过自动更新",
        }

    fetch_res = _run_git(repo, ["fetch", "origin", "--prune"], timeout=35)
    if fetch_res.returncode != 0:
        err = (fetch_res.stderr or fetch_res.stdout).strip().splitlines()
        detail = err[-1][:120] if err else "网络或远端不可达"
        return {
            "status": "FAILED",
            "repo": str(repo),
            "branch": branch,
            "before_sha": before_sha,
            "after_sha": before_sha,
            "commits_pulled": 0,
            "relaunch_required": False,
            "message": f"拉取远端失败：{detail}",
        }

    switched_from_branch: Optional[str] = None
    if branch != "main":
        local_main = _run_git(repo, ["show-ref", "--verify", "--quiet", "refs/heads/main"])
        if local_main.returncode == 0:
            checkout_res = _run_git(repo, ["checkout", "main"], timeout=30)
        else:
            checkout_res = _run_git(repo, ["checkout", "-b", "main", "--track", "origin/main"], timeout=30)
        if checkout_res.returncode != 0:
            err = (checkout_res.stderr or checkout_res.stdout).strip().splitlines()
            detail = err[-1][:120] if err else "无法切换到 main 分支"
            return {
                "status": "FAILED",
                "repo": str(repo),
                "branch": branch,
                "before_sha": before_sha,
                "after_sha": before_sha,
                "commits_pulled": 0,
                "relaunch_required": False,
                "message": f"切换到 main 分支失败：{detail}",
            }
        switched_from_branch = branch
        branch = "main"
        post_checkout_res = _run_git(repo, ["rev-parse", "--short", "HEAD"])
        post_checkout_sha = post_checkout_res.stdout.strip() if post_checkout_res.returncode == 0 else before_sha
    else:
        post_checkout_sha = before_sha

    upstream_res = _run_git(repo, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"])
    if upstream_res.returncode == 0 and upstream_res.stdout.strip():
        upstream = upstream_res.stdout.strip()
    elif branch == "main":
        upstream = "origin/main"
    else:
        return {
            "status": "NO_UPSTREAM",
            "repo": str(repo),
            "branch": branch,
            "before_sha": before_sha,
            "after_sha": post_checkout_sha,
            "commits_pulled": 0,
            "relaunch_required": False,
            "message": f"当前分支 {branch} 未关联远端跟踪分支",
        }

    counts_res = _run_git(repo, ["rev-list", "--left-right", "--count", f"HEAD...{upstream}"])
    if counts_res.returncode != 0:
        return {
            "status": "FAILED",
            "repo": str(repo),
            "branch": branch,
            "switched_from_branch": switched_from_branch,
            "before_sha": before_sha,
            "after_sha": post_checkout_sha,
            "commits_pulled": 0,
            "relaunch_required": False,
            "message": f"无法对比远端分支 {upstream}",
        }
    parts = counts_res.stdout.strip().split()
    ahead = int(parts[0]) if len(parts) >= 1 and parts[0].isdigit() else 0
    behind = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0

    if ahead > 0 and behind > 0:
        return {
            "status": "DIVERGED",
            "repo": str(repo),
            "branch": branch,
            "switched_from_branch": switched_from_branch,
            "before_sha": before_sha,
            "after_sha": post_checkout_sha,
            "commits_pulled": 0,
            "relaunch_required": False,
            "message": f"分支 {branch} 与远端已分叉（超前 {ahead} / 落后 {behind}），请手动合并",
        }

    commits_pulled = 0
    if behind > 0:
        pull_res = _run_git(repo, ["merge", "--ff-only", upstream], timeout=45)
        if pull_res.returncode != 0:
            err = (pull_res.stderr or pull_res.stdout).strip().splitlines()
            detail = err[-1][:120] if err else "fast-forward 合并失败"
            return {
                "status": "FAILED",
                "repo": str(repo),
                "branch": branch,
                "switched_from_branch": switched_from_branch,
                "before_sha": before_sha,
                "after_sha": post_checkout_sha,
                "commits_pulled": 0,
                "relaunch_required": False,
                "message": f"快进更新失败：{detail}",
            }
        commits_pulled = behind

    after_res = _run_git(repo, ["rev-parse", "--short", "HEAD"])
    after_sha = after_res.stdout.strip() if after_res.returncode == 0 else before_sha
    code_changed = commits_pulled > 0 or after_sha != before_sha

    editable_same_repo = (Path(__file__).resolve().parents[1] == repo.resolve())
    package_reinstalled = False
    if code_changed and not editable_same_repo:
        pip_cmd = [sys.executable, "-m", "pip", "install", "--no-deps", "--no-build-isolation", str(repo)]
        pip_res = subprocess.run(pip_cmd, capture_output=True, text=True, timeout=120)
        if pip_res.returncode != 0:
            pip_res = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--no-deps", str(repo)],
                capture_output=True, text=True, timeout=120,
            )
        if pip_res.returncode != 0:
            err = (pip_res.stderr or pip_res.stdout).strip().splitlines()
            detail = err[-1][:120] if err else "pip 安装失败"
            return {
                "status": "FAILED",
                "repo": str(repo),
                "branch": branch,
                "switched_from_branch": switched_from_branch,
                "before_sha": before_sha,
                "after_sha": after_sha,
                "commits_pulled": commits_pulled,
                "relaunch_required": False,
                "message": f"拉取成功但安装失败：{detail}",
            }
        package_reinstalled = True

    host_restarted = False
    if code_changed or package_reinstalled:
        from .host import ensure_host, stop_host
        try:
            stop_host(home)
        except Exception:
            pass
        try:
            ensure_host(home)
            host_restarted = True
        except Exception:
            pass

    binary_rebuilt = False
    relaunch_required = False
    relaunch_argv: List[str] = []
    if rebuild_menubar and sys.platform == "darwin":
        swift_src = repo / "adapters" / "macos_menubar" / "NooMeshMenuBar.swift"
        if swift_src.is_file():
            app_dir = home / "app" / "NooMeshMenuBar.app" / "Contents"
            binary_path = app_dir / "MacOS" / "NooMeshMenuBar"
            stamp_file = app_dir / "build.sha256"
            old_stamp = stamp_file.read_text(encoding="utf-8").strip() if stamp_file.is_file() else ""
            new_stamp = file_digest(swift_src)
            if not binary_path.is_file() or old_stamp != new_stamp:
                built = build_macos_menubar_app(home, runtime_root=repo)
                binary_rebuilt = True
                probed = probe_menubar_running(home)
                launcher_root = repo if editable_same_repo else None
                if probed["login_agent_installed"]:
                    install_launch_agent(home, built, runtime_root=launcher_root)
                relaunch_required = bool(probed["running"])
                relaunch_argv = _launcher_command_args(home, built, runtime_root=launcher_root)
    elif rebuild_menubar and sys.platform == "win32":
        cs_src = repo / "adapters" / "windows_tray" / "NooMeshTray.cs"
        if cs_src.is_file():
            app_dir = home / "app" / "NooMeshTray"
            stamp_file = app_dir / "build.sha256"
            old_stamp = stamp_file.read_text(encoding="utf-8").strip() if stamp_file.is_file() else ""
            new_stamp = file_digest(cs_src)
            current_bin = _current_windows_tray_binary(home)
            if current_bin is None or not current_bin.is_file() or old_stamp != new_stamp:
                built = build_windows_tray_app(home, runtime_root=repo)
                binary_rebuilt = True
                probed = probe_menubar_running(home)
                launcher_root = repo if editable_same_repo else None
                if probed["login_agent_installed"]:
                    install_windows_startup(home, built, runtime_root=launcher_root)
                relaunch_required = bool(probed["running"])
                relaunch_argv = _launcher_command_args(home, built, runtime_root=launcher_root)
                if probed["running"] and probed["pid"]:
                    relaunch_argv = relaunch_argv + ["--wait-pid", str(probed["pid"])]

    if not code_changed and not binary_rebuilt:
        status_label = "UP_TO_DATE"
        if switched_from_branch:
            message = f"已从 {switched_from_branch} 切换至 main，已是最新版本 ({after_sha})"
        else:
            message = f"已是最新版本 ({after_sha})"
    elif commits_pulled == 0 and binary_rebuilt and not code_changed:
        status_label = "UPDATED"
        if switched_from_branch:
            message = (
                f"已从 {switched_from_branch} 切换至 main 并重新编译最新界面 ({after_sha})"
                + ("，正在重启菜单栏…" if relaunch_required else "")
            )
        else:
            message = f"已重新编译最新界面 ({after_sha})" + ("，正在重启菜单栏…" if relaunch_required else "")
    elif commits_pulled == 0:
        status_label = "UPDATED"
        message = (
            f"已从 {switched_from_branch} 切换至最新 main ({before_sha} → {after_sha})"
            + ("，正在重启菜单栏…" if relaunch_required else "")
        )
    else:
        status_label = "UPDATED"
        prefix = f"已从 {switched_from_branch} 切换至 main 并更新" if switched_from_branch else "已更新"
        message = (
            f"{prefix} +{commits_pulled} 个提交 ({before_sha} → {after_sha})"
            + ("，正在重启菜单栏…" if relaunch_required else "")
        )

    return {
        "status": status_label,
        "repo": str(repo),
        "branch": branch,
        "switched_from_branch": switched_from_branch,
        "before_sha": before_sha,
        "after_sha": after_sha,
        "commits_pulled": commits_pulled,
        "package_reinstalled": package_reinstalled,
        "host_restarted": host_restarted,
        "binary_rebuilt": binary_rebuilt,
        "relaunch_required": relaunch_required,
        "relaunch_argv": relaunch_argv,
        "message": message,
    }
