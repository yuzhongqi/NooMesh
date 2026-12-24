"""Private, versioned episode candidates. Only a reviewed Memo can become a rule."""

import json
import re
from pathlib import Path

from .core import (MAX_PACKET_BYTES, RuntimeErrorBase, canonical, digest, file_digest, identifier,
                   now, object_fields, require, verify_anchor, workspace_file)
from .drafts import _check_privacy, _source_path, draft_from_claim
from .learning import load_policy
from .memos import get_memo, propose_memo, validate_memo, verify_memo_live
from .topics import category


_REQUIRED = {"task", "title", "signal", "when", "decision"}
_TEXT = {"title": 120, "when": 500, "goal": 300, "decision": 600, "trap": 500, "why": 600,
         "transfer": 600, "counterexample": 300, "unknown": 300}
_LABELS = {"module", "mechanism", "model", "task_type", "complexity"}
_COUNTS = {"corrections", "rework"}
_FIELDS = set(_TEXT) | _LABELS | _COUNTS | _REQUIRED | {"path", "symbols", "claim_id"}
_PRIVATE = re.compile(r"[\x00-\x1f\x7f]|://|\[private:|(?:^|\s)(?:/|~/|[a-z]:[\\/]|\\\\)|"
                      r"\b(?:sk-|ghp_)[\w-]{16,}|\b[\da-f]{32,}\b|\bapi[_-]?key\s*[:=]", re.I)


def _prefix(workspace):
    return "episodes:" + digest(workspace.encode()) + ":"


def _identity(workspace, task):
    return "episode-" + digest(canonical([workspace, task]).encode())[:32]


def forget_episodes(store, workspace):
    """Called in the same transaction as workspace removal."""
    store.db.execute("DELETE FROM state WHERE key GLOB ?", (_prefix(workspace) + "*",))


def _get(store, workspace, episode_id):
    identifier(episode_id, "Episode ID")
    row = store.db.execute("SELECT value FROM state WHERE key=?", (_prefix(workspace) + episode_id,)).fetchone()
    return json.loads(row[0]) if row else None


def get_episode(store, workspace, episode_id):
    store.workspace(workspace)
    row = _get(store, workspace, episode_id)
    require(row and row["workspace"] == workspace and row["id"] == episode_id, "Episode not found")
    return row


def _write(store, row):
    store.db.execute("INSERT INTO state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (_prefix(row["workspace"]) + row["id"], canonical(row)))


def _summary(row):
    return {k: row[k] for k in _FIELDS if k in row}


def _claim(store, workspace, claim_id, task):
    # A scoped runtime observation only verifies those recorded predicates.
    draft = draft_from_claim(store, workspace, claim_id)
    origin = store.db.execute("SELECT t.task FROM task_runs t JOIN milestones m ON m.task_run=t.id "
                              "WHERE t.workspace=? AND m.claim_id=?", (workspace, claim_id)).fetchone()
    require(origin and origin["task"] == task, "Claim belongs to a different task")
    return draft["source"]["version"]


def _memo(row):
    require(all(row.get(k) for k in ("why", "trap", "transfer", "anchor")),
            "Review the rationale, pitfall, next step and exact source before publication")
    tags = [row[k] for k in ("module", "mechanism") if row.get(k)]
    trap = row["trap"] + (" 例外 · " + row["counterexample"] if row.get("counterexample") else "")
    boundary = "已核对工作区内的源码和声明。原因与适用范围仍需结合实际任务判断。"
    if row.get("unknown"):
        boundary += " 仍需核对 · " + row["unknown"]
    return {"schema": "llr.memo.v2", "workspace": row["workspace"], "id": row["id"], "kind": "rule",
            "title": row["title"], "when": row["when"], "rule": row["decision"], "trap": trap,
            "lesson": {"why": row["why"], "basis": "inferred", "transfer": row["transfer"]},
            "tags": list(dict.fromkeys(tags)),
            "verification": {"method": "source_symbol_contract", "anchors": [row["anchor"]],
                             "summary": boundary}}


def _prepare(store, workspace, summary, version, previous=None, refresh=False):
    root = Path(store.workspace(workspace)["root"])
    object_fields(summary, _REQUIRED, _FIELDS - _REQUIRED)
    identifier(summary["task"], "Task")
    require(summary["signal"] in ("correction", "review", "decision", "check"), "Unknown episode signal")
    require(len(canonical(summary).encode()) <= MAX_PACKET_BYTES - 2000, "Shorten the episode")
    _check_privacy(summary)
    for key in _TEXT.keys() & summary.keys():
        value = summary[key]
        require(isinstance(value, str) and value == value.strip() and not _PRIVATE.search(value)
                and 1 <= len(value) <= _TEXT[key], f"Write a concise, private {key}")
    for key in _LABELS & summary.keys():
        value = summary[key]
        require(isinstance(value, str) and re.fullmatch(r"[\w.-]{1,60}", value)
                and any(c.isalnum() for c in value), f"Use a short label for {key}")
    for key in _COUNTS & summary.keys():
        require(type(summary[key]) is int and 0 <= summary[key] <= 10000, "Invalid reported count")
    require(len(summary["title"]) >= 6 and summary["title"].casefold() != summary["task"].casefold()
            and not re.fullmatch(r"(?:fix|update|refactor|format|rename)\s+\S+(?:\s+\S+)?[.!]?|"
                                 r"(?:修复|处理|更新|解决)(?:了)?[^，。！？：,!?]{0,20}(?:问题|任务|故障|缺陷|bug)[。！]?",
                                 summary["title"], re.I), "The title should convey a lesson")
    stamp = now()
    row = dict(summary, workspace=workspace, id=_identity(workspace, summary["task"]), status="PENDING",
               version=version, created_at=previous["created_at"] if previous else stamp, updated_at=stamp,
               basis="inferred", verification="UNVERIFIED", category=category(dict(summary, kind="memo")))
    if "claim_id" in summary:
        row["claim_version"] = _claim(store, workspace, summary["claim_id"], summary["task"])
        row["verification"] = "SCOPED_OBSERVATION"
    if "path" in summary or "symbols" in summary:
        path = summary.get("path")
        _source_path(path)
        symbols = summary.get("symbols")
        require(isinstance(symbols, list) and 1 <= len(symbols) <= 16 and
                all(isinstance(s, str) and not _PRIVATE.search(s) for s in symbols), "Supply exact source symbols")
        if previous and not refresh and (path, symbols) == (previous.get("path"), previous.get("symbols")):
            row["anchor"] = previous["anchor"]
        else:
            source = workspace_file(root, path)
            require(source.stat().st_size <= 2 * 1024 * 1024, "Source exceeds 2 MiB")
            row["anchor"] = {"path": path, "symbols": symbols, "sha256": file_digest(source)}
        verify_anchor(root, row["anchor"], require_exact=True)
        if all(row.get(k) for k in ("why", "trap", "transfer")):
            validate_memo(store, _memo(row))
    require(len(canonical(row).encode()) <= MAX_PACKET_BYTES - 512, "Shorten the episode")
    return row


def capture_episode(store, workspace, summary, expected_version=0):
    """Stage a summary. Task identity deliberately excludes the client, session and retry number."""
    load_policy(store, workspace)
    require(type(expected_version) is int and expected_version >= 0, "Invalid episode version")
    object_fields(summary, _REQUIRED, _FIELDS - _REQUIRED)
    identifier(summary["task"], "Task")
    key = _identity(workspace, summary["task"])
    with store.transaction():
        old = _get(store, workspace, key)
        if old and (old["status"] != "PENDING" or _summary(old) == summary):
            return {"status": "NOOP", "id": key, "task": old["task"], "version": old["version"]}
        require((old["version"] if old else 0) == expected_version, "Episode version conflict")
        row = _prepare(store, workspace, summary, expected_version + 1, old)
        _write(store, row)
    return {"status": "CAPTURED", "id": key, "task": row["task"], "version": row["version"]}


_CHECKS = {"test": "测试", "run_tests": "测试", "build": "构建"}


def check_summary(store, run_id, task):
    # Only named checks count. A shell success after an unrelated failure proves nothing.
    traces = store.db.execute("SELECT tool,result_type FROM tool_traces WHERE task_run=? "
                              "ORDER BY created_at DESC,rowid DESC LIMIT 128", (run_id,))
    latest = {}
    for trace in traces:
        tool, state = trace["tool"], trace["result_type"]
        if tool not in _CHECKS:
            continue
        if latest.setdefault(tool, state) == "success" and state == "failure":
            summary = {"task": task, "title": _CHECKS[tool] + "先失败后返回成功，核对两次检查是否一致",
                       "when": "任务中重复调用同名工具", "signal": "check",
                       "decision": "请对照两次调用的目标、条件和结果。",
                       "unknown": "未确认两次检查是否相同，修复原因和任务结果待核实。"}
            return summary
    return None


def capture_turn(store, workspace, session, payload):
    """A hook must never block task completion or copy an arbitrary transcript into knowledge."""
    try:
        current = store.db.execute("SELECT id,task FROM task_runs WHERE workspace=? AND session=? "
                                   "ORDER BY updated_at DESC,rowid DESC LIMIT 1", (workspace, session)).fetchone()
        summary = payload.get("noomesh_episode")
        if summary is None:
            text = payload.get("last_assistant_message") or payload.get("last-assistant-message")
            if isinstance(text, str):
                block = re.search(r"(?:^|\n)`{3}noomesh-episode\s*\n([^`]+)\n`{3}\s*\Z", text[-MAX_PACKET_BYTES:])
                if block:
                    summary = json.loads(block[1])
        if summary is not None:
            require(isinstance(summary, dict), "Invalid host summary")
            if current and "task" not in summary:
                summary = dict(summary, task=current["task"])
            return capture_episode(store, workspace, summary)
        if not current:
            return None
        summary = check_summary(store, current["id"], current["task"])
        if summary:
            return capture_episode(store, workspace, summary)
    except (ValueError, KeyError, OSError, TypeError, RecursionError, RuntimeErrorBase):
        return None
    return None


def _rows(store, workspace):
    store.workspace(workspace)
    rows = store.db.execute("SELECT value FROM state WHERE key GLOB ? ORDER BY rowid DESC",
                            (_prefix(workspace) + "*",))
    for row in rows:
        yield json.loads(row[0])


def episode_list(store, workspace, limit=20, cursor=0):
    require(type(limit) is int and 1 <= limit <= 100 and type(cursor) is int and cursor >= 0,
            "Choose an episode page of 1-100 items with a nonnegative cursor")
    pending = (r for r in _rows(store, workspace) if r["status"] == "PENDING")
    result = {"workspace": workspace, "items": [], "next_cursor": None, "model_calls": 0}
    for i, row in enumerate(pending):
        if i < cursor:
            continue
        if len(result["items"]) >= limit:
            result["next_cursor"] = i
            break
        result["items"].append(row)
        if len(canonical(result).encode()) > MAX_PACKET_BYTES - 32:
            result["items"].pop()
            result["next_cursor"] = i
            break
    return result


def _current(store, row):
    if row["status"] == "IGNORED":
        return False
    try:
        ws = row["workspace"]
        if row.get("anchor"):
            verify_anchor(Path(store.workspace(ws)["root"]), row["anchor"], require_exact=True)
        if row.get("claim_id") and _claim(store, ws, row["claim_id"], row["task"]) != row["claim_version"]:
            return False
        if row["status"] == "PUBLISHED":
            memo = get_memo(store, ws, row["memo_id"])
            return memo["version"] == row["memo_version"] and not verify_memo_live(store, ws, row["memo_id"])["anchor_drift"]
        return True
    except (RuntimeErrorBase, OSError, ValueError, KeyError, TypeError):
        return False


def _teaching_source(store, row, *, pinned_version=None):
    """New briefs only select drafts. An exact queued revision may survive publication."""
    from .semantic import _safe_text
    if row["status"] == "PENDING":
        version = row["version"]
    elif row["status"] == "PUBLISHED" and pinned_version is not None:
        version = row.get("source_version")
    else:
        return None
    if pinned_version is not None and version != pinned_version:
        return None
    if not all(row.get(k) for k in ("anchor", "why", "trap", "transfer")) or not _current(store, row):
        return None
    item = {k: row[k] for k in ("id", "title", "when", "why", "basis", "category")}
    item.update(kind="memo", version=version, takeaway=row["transfer"])
    for key in ("title", "when", "why", "takeaway"):
        text = item[key]
        try:
            _safe_text(text)
        except RuntimeErrorBase:
            return None
        if re.search(r"[/\\]|\b(?:PR|bug|issue)[ #\-]*\d+\b|[{}]", text, re.I):
            return None
    return item


def teaching_sources(store, workspace):
    """Apply the privacy filter before capping the eligible window."""
    items = []
    for row in _rows(store, workspace):
        item = _teaching_source(store, row)
        if item:
            items.append(item)
        if len(items) >= 8:
            break
    return items


def queued_sources(store, workspace, references):
    """Rebuild only already queued sources, in their original order, without scanning history."""
    items = []
    for ref in references:
        row = _get(store, workspace, ref["id"])
        if not row or row["workspace"] != workspace or row["id"] != ref["id"]:
            return []
        item = _teaching_source(store, row, pinned_version=ref["version"])
        if not item:
            return []
        items.append(item)
    return items


def patterns(store, workspace, limit=6):
    """Match local module and mechanism labels. Do not infer causes from a common symptom."""
    require(type(limit) is int and 1 <= limit <= 12, "Choose 1-12 comparisons")
    groups = {}
    for row in _rows(store, workspace):
        if not row.get("mechanism") or not row.get("module") or not _current(store, row):
            continue
        labels = tuple(row[k].casefold().replace("_", "-") for k in ("module", "mechanism"))
        groups.setdefault(labels, []).append(row)
    result = []
    for labels, rows in sorted(groups.items(), key=lambda item: (-len(item[1]), item[0])):
        if len(rows) < 2:
            break
        examples = [{k: row[k] if k in ("id", "task", "version") else row[k][:120]
                     for k in ("id", "version", "task", "title", "when", "decision", "counterexample", "unknown")
                     if k in row} for row in rows[:3]]
        result.append({"module": labels[0], "mechanism": labels[1], "title": examples[0]["title"],
                       "task_count": len(rows), "examples": examples, "status": "FOR_REVIEW",
                       "notice": "请比较触发条件和例外。相同的标注不能证明存在共同根因。"})
        if len(canonical(result).encode()) > MAX_PACKET_BYTES:
            result.pop()
            break
        if len(result) == limit:
            break
    return result


def review_episode(store, workspace, episode_id, expected_version, action, approve, edits=None):
    """Review and publish atomically. Corrections change the revision bound to host work."""
    require(approve is True, "Explicit approval required to review an episode")
    require(type(expected_version) is int and expected_version > 0, "Invalid episode version")
    require(action in ("ignore", "edit", "publish"), "Unknown review action")
    if edits is not None:
        object_fields(edits, set(), _FIELDS - {"task"})
    require(not edits or action != "ignore", "Ignore cannot modify a draft")
    require(action != "edit" or edits, "Provide a correction")

    def pending():
        old = get_episode(store, workspace, episode_id)
        require(old["version"] == expected_version, "Episode version conflict")
        require(old["status"] == "PENDING", "Only a pending episode can be reviewed")
        return old

    row = pending()
    if edits:
        refresh = action == "edit" and {"path", "symbols"} <= edits.keys()
        row = _prepare(store, workspace, dict(_summary(row), **edits), expected_version + 1, row, refresh)
    if action == "publish":
        def link(current_store, spec, version):
            pending()
            require(current_store.db.execute(
                "SELECT 1 FROM memo_versions WHERE workspace=? AND id=? LIMIT 1",
                (workspace, spec["id"])).fetchone() is None, "A Memo already owns this historical ID")
            require(_current(current_store, row), "Episode evidence changed")
            _write(current_store, dict(row, status="PUBLISHED", updated_at=now(), version=row["version"] + 1,
                                       source_version=row["version"], memo_id=spec["id"], memo_version=version))
        propose_memo(store, _memo(row), 0, True, on_publish=link)
    else:
        with store.transaction():
            pending()
            if action == "ignore":
                row = dict(row, status="IGNORED", updated_at=now(), version=row["version"] + 1)
            _write(store, row)
    current = get_episode(store, workspace, episode_id)
    return {"id": episode_id, "version": current["version"],
            "status": "UPDATED" if action == "edit" else current["status"],
            **{k: current[k] for k in ("memo_id", "memo_version", "source_version") if k in current}}
