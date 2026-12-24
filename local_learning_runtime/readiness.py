"""Small, local-only Dream readiness summaries. Do not start hosts, models or jobs on reads."""

from collections import Counter

from . import episodes, host_dream, tutor
from .core import RuntimeErrorBase, require
from .history import task_counts
from .learning import load_policy


def local_hint_enabled(store, workspace):
    try:
        store.workspace(workspace)
        load_policy(store, workspace)
    except (RuntimeErrorBase, ValueError, OSError):
        return False
    row = store.db.execute("SELECT value FROM state WHERE key=?", ("local_capture:" + workspace,)).fetchone()
    return bool(row and row[0] == "enabled")


def set_local_hint(store, workspace, enabled, approve):
    require(approve is True and type(enabled) is bool, "Confirm the local reminder preference")
    with store.transaction():
        store.workspace(workspace)
        key = "local_capture:" + workspace
        if enabled:
            load_policy(store, workspace)
            require(host_dream.status(store, workspace)["status"] == "DISABLED",
                    "Disable the selected Dream host before using local-only hints")
            store.db.execute("INSERT OR IGNORE INTO state VALUES (?,?)", (key, "enabled"))
        else:
            store.db.execute("DELETE FROM state WHERE key=?", (key,))
    return {"status": "ENABLED" if enabled else "DISABLED", "workspace": workspace, "local_only": True}


def reader_headline(view, status):
    if not view["count"] and status["pending"]:
        return "先复核候选经验和讲解，再将有用的内容留给下次工作。"
    if not view["count"] and (status["queued"] or status["questions"] or status["uncertain"] or status["in_progress"]):
        return status["next_step"]
    return view["headline"]


def dream_status(store, workspace):
    store.workspace(workspace)
    try:
        policy = load_policy(store, workspace)
    except (RuntimeErrorBase, ValueError, OSError):
        policy = {}
    authorized = bool(policy)
    offline = authorized and policy.get("auto_dream_source") is True
    host = host_dream.status(store, workspace)
    counts = Counter(job["status"] for job in host["jobs"])
    provider = host["host"] or "none"
    background = bool(host.get("background"))
    enabled = authorized and provider == "none" and local_hint_enabled(store, workspace)
    # Use the same consent generation and queue layout as the reader action handler.
    _, entries = tutor._queue(store, workspace) if authorized and host["host"] else (None, {})
    replies = sum("reply" in q for q in entries.values())
    questions = len(entries) - replies
    drafts = counts["DRAFT"]
    staged = sum(item["status"] == "PENDING" for item in episodes._rows(store, workspace))
    pending = staged + drafts + replies
    model = store.db.execute("SELECT 1 FROM state WHERE key=?", ("teaching_model:" + workspace,)).fetchone()
    local = bool(model and provider == "none")
    label = {"codex": "Codex", "copilot": "Copilot", "none": "未选择宿主"}[provider]
    mode = "已允许后台调用" if background else "仅活跃会话" if host["host"] else (
        "已配置本地模型" if local else "本地采集提醒已开" if enabled else "本地整理")
    detail = "空闲整理" + ("已开启" if offline else "未开启") + " · " + label + " · " + mode
    if host["host"] and (counts["QUEUED"] or questions):
        detail += f" · 待处理 {counts['QUEUED'] + questions}"
    history = task_counts(store, workspace)
    if history["recorded_tasks"]:
        detail += f" · 任务 {history['recorded_tasks']} 条（含补记 {history['task_notes']} 条）"
    if authorized and history["recorded_tasks"] == history["task_notes"]:
        detail += " · 尚未自动记录任务，请检查会话目录和客户端钩子"
        if not history["git_commits"]:
            history["preview"] = f"llr git-history preview --workspace {workspace}"
    if history["git_commits"]:
        detail += f" · Git 提交 {history['git_commits']} 条（未验证）"
    if not authorized:
        next_step = "当前工作区未授权自动学习，请先检查工作区设置。"
    elif counts["UNCERTAIN"]:
        next_step = "上次调用的结果不确定，请先核对宿主用量，再决定是否重试。"
    elif pending:
        next_step = f"待审核 · 经验 {staged} 条，讲解 {drafts} 份，回答 {replies} 条。请先核对引用的来源。"
    elif counts["SENDING"] or counts["LEASED"]:
        next_step = "宿主正在处理学习素材，返回后可在这里审核草稿。"
    elif questions or counts["QUEUED"]:
        next_step = f"待处理 · 讲解 {counts['QUEUED']} 份，追问 {questions} 条。"
        next_step += (f"请在 {label} 活跃会话中继续。" if questions or not background else
                      "下次空闲整理或系统调度时尝试处理。" if offline else "请按需唤醒或检查系统调度。")
    elif host["host"]:
        next_step = f"在 {label} 完成有价值的任务后，可提交一条经验候选。"
    elif enabled:
        next_step = "下次任务会提示 Agent 留下候选经验。NooMesh 不会把它自动发送给云端宿主。"
    else:
        next_step = "开启收尾提醒后，当前 Agent 可以把重要决定留作本地候选，交由你审核。"
    return {"task_history": history, "workspace": workspace, "authorized": authorized, "offline": offline, "host": provider,
            "background": background, "local_model": local, "local_hints": enabled,
            "episodes": staged, "drafts": drafts, "replies": replies, "pending": pending,
            "queued": counts["QUEUED"], "questions": questions, "uncertain": counts["UNCERTAIN"],
            "in_progress": counts["LEASED"] + counts["SENDING"], "detail": detail, "next_step": next_step}
