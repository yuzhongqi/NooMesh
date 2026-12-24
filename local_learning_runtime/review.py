"""Local reader controls shared by both native dashboards. No model calls on reads."""

from .core import RuntimeErrorBase, canonical, digest, require
from . import episodes, host_dream


def _action(action, label, needs_input=False):
    return {"label": label, "action": action, "input": needs_input}


_FIELDS = {"title": "标题", "when": "场景", "decision": "做法", "why": "原因推断", "trap": "易错点",
           "transfer": "迁移练习", "counterexample": "例外", "module": "模块", "mechanism": "机制"}


def _episode(row):
    lines = [label + " · " + row[field] for field, label in _FIELDS.items() if row.get(field)]
    if row.get("unknown"):
        lines.append("仍需核对 · " + row["unknown"])
    if row.get("path"):
        lines.append("依据 · " + row["path"] + " · " + ", ".join(row["symbols"]))
    else:
        lines.append("请补充来源，格式为工作区相对文件名 # 源码声明。")
    if row.get("claim_id"):
        lines.append("实测记录 · " + row["claim_id"])
    actions = [dict(_action(k, "修改" + v, True), value=row.get(k, "")) for k, v in _FIELDS.items()]
    actions.append(_action("anchor", "核对文件 # 声明", True))
    if all(row.get(k) for k in ("anchor", "why", "trap", "transfer")):
        actions.insert(0, _action("publish", "确认发布为长期经验"))
    actions.append(_action("ignore", "忽略这条候选"))
    return {"kind": "episode", "id": row["id"], "version": row["version"], "title": "待审核 · " + row["title"],
            "body": "\n".join(lines), "actions": actions}


def _draft(store, ws, job):
    draft = host_dream.reviewable(store, ws, job["job_id"])
    lines = ["AI 讲解草稿，推断待核实。先审核每条引用的原始经验。"]
    publishable = True
    for entry in draft["report"]["insights"]:
        lines.extend([entry[k] for k in ("title", "why", "principle", "try_next", "question")])
        for index in entry["sources"]:
            ref = draft["references"][index - 1]
            source = episodes.get_episode(store, ws, ref["id"])
            if source["status"] == "PUBLISHED" and source.get("source_version") == ref["version"]:
                label = "已审核"
            else:
                publishable = False
                label = ("待审核" if source["status"] == "PENDING" and source["version"] == ref["version"]
                         else "来源已变更，请重新提炼")
            lines.append(f"{index}. {source['title']}（{label}）")
    actions = [_action("ignore", "丢弃讲解")]
    if publishable:
        actions.insert(0, _action("review", "确认保存讲解"))
    return {"kind": "dream", "id": job["job_id"], "version": 1, "title": draft["report"]["headline"],
            "body": "\n".join(lines), "actions": actions}


def _version(row, handoff):
    # A reply can arrive without adding a study event. Bind the native action to what was shown.
    material = [row["id"], len(row["events"]), handoff.get("host"), handoff.get("generation"),
                handoff.get("request_id"), handoff["status"]]
    return int(digest(canonical(material).encode())[:7], 16) + 1


def _study(store, ws, row):
    phase = row["practice"]["phase"]
    insight = row["insight"]
    lines = ["先独立作答，再对照原理。", insight["question"]]
    actions = [_action("counterexample", "准备反例提问"), _action("quiz", "准备迁移练习"),
               _action("follow_up", "记录追问", True), _action("response", "保留已核对的回答", True)]
    if phase in ("REVEALED", "SCORED"):
        lines.extend([insight["why"], insight["principle"], insight["try_next"]])
        actions.insert(0, _action("why", "查看原理与出处"))
    if phase == "ANSWERED":
        actions.insert(0, _action("reveal", "对照参考答案"))
    elif phase == "REVEALED":
        actions[:0] = [_action("correct", "自评正确"), _action("partial", "部分正确"), _action("incorrect", "需重练")]
    else:
        actions.insert(0, _action("answer", "提交练习答案", True))
    from .tutor import state
    handoff = state(store, ws, row["id"])
    if handoff["status"] in ("PENDING", "DRAFT"):
        lines.append("已提交的问题 · " + handoff["question"])
        if handoff["status"] == "DRAFT":
            lines.append("回答草稿，尚未核实 · " + handoff["reply"])
            actions.append(_action("keep_reply", "确认保留回答"))
        actions.append(_action("drop_reply", "取消追问或丢弃草稿"))
    elif handoff["status"] == "EMPTY":
        actions.append(_action("ask_host", "交给 " + handoff["host"] + " 解答", True))
    for event in row["events"][-5:]:
        if event["event"] in ("answer", "follow_up", "response"):
            lines.append({"answer": "我的答案", "follow_up": "追问", "response": "回答"}[event["event"]]
                         + " · " + event["value"])
    actions.extend([_action("review_later", "稍后复习"), _action("understood", "我已理解"),
                    _action("helpful", "有帮助"), _action("unclear", "没讲清楚"),
                    _action("needs_correction", "讲解需修正")])
    return {"kind": "study", "id": row["id"], "version": _version(row, handoff),
            "title": "练习 · " + row["title"], "body": "\n".join(lines), "actions": actions}


def review_cards(store, ws, due=()):
    from . import study
    cards = [_episode(r) for r in episodes.episode_list(store, ws, limit=5)["items"]]
    for job in reversed(host_dream.status(store, ws)["jobs"]):
        if job["status"] == "DRAFT":
            try:
                cards.append(_draft(store, ws, job))
            except (RuntimeErrorBase, KeyError, IndexError):
                continue
            if len(cards) >= 8:
                break
    from . import tutor
    # Keep a pending reply and due reviews reachable even after newer lessons arrive.
    ids = []
    _, questions = tutor._queue(store, ws)
    for key in questions:
        row = study.detail(store, ws, key)
        if row["status"] == "READY":
            ids.append(key)
        else:
            # Preserve a way to dismiss the request without displaying a stale explanation or reply.
            handoff = tutor.state(store, ws, key)
            cards.append({"kind": "study", "id": key, "version": _version(row, handoff),
                          "title": "追问已暂停 · " + row["title"],
                          "body": "讲解或引用的经验已变化，请复核来源或取消本次追问。",
                          "actions": [_action("drop_reply", "取消追问或丢弃草稿")]})
    ids.extend(item["id"] for item in due if item["id"] not in ids)
    history = study.history(store, ws, limit=10)["items"]
    for row in history:
        if row["status"] == "READY" and row["id"] not in ids and len(ids) < 3:
            ids.append(row["id"])
    for key in ids:
        cards.append(_study(store, ws, study.detail(store, ws, key)))
    return cards


def review_action(store, ws, kind, subject, version, action, value, approve):
    from .growth import accept_job, queue_turn
    require(approve is True, "Select a local action explicitly")
    require(type(version) is int and version > 0, "Refresh the selected record")
    message = "已更新本地记录。"
    if kind == "episode":
        if action in ("publish", "ignore"):
            episodes.review_episode(store, ws, subject, version, action, True)
            message = "已发布这条经验。" if action == "publish" else "已忽略候选。"
        else:
            require(value and (action in _FIELDS or action == "anchor"), "Provide a correction")
            edits = {action: value}
            if action == "anchor":
                path, sep, symbol = value.partition("#")
                require(sep and symbol.strip(), "Supply a workspace file # exact source declaration")
                edits = {"path": path.strip(), "symbols": [symbol.strip()]}
            episodes.review_episode(store, ws, subject, version, "edit", True, edits)
            queue_turn(store, ws)
    elif kind == "dream":
        require(version == 1 and action in ("review", "ignore"), "Unknown Dream action")
        if action == "review":
            accept_job(store, ws, subject, True)
            message = "已保存带来源的讲解。"
        else:
            host_dream.cancel(store, ws, subject, True)
            message = "已丢弃讲解。"
    else:
        require(kind == "study", "Unknown review type")
        with store.transaction():
            message = _act_on_study(store, ws, subject, version, action, value)
    return {"status": "DONE", "message": message}


def _act_on_study(store, ws, subject, version, action, value):
    from . import study
    from .tutor import state
    message = "已更新本地记录。"
    row = study.detail(store, ws, subject)
    handoff = state(store, ws, subject)
    require(version == _version(row, handoff), "Study record changed. Refresh and try again.")
    if action in ("why", "counterexample", "quiz"):
        brief = study.follow_up(store, ws, subject, action)
        if action == "why":
            require(row["practice"]["phase"] in ("REVEALED", "SCORED"), "Answer and reveal before reviewing")
            citations = "、".join(ref["title"] for ref in row["citations"])
            message = ("原因推断，待验证 · " + brief["hypothesis"] + "\n可迁移的原理 · " + brief["principle"]
                       + "\n原始记录 · " + citations)
        elif action == "counterexample":
            message = f"请针对「{row['title']}」举一个不适用的反例，说明哪个前提发生了变化。"
        else:
            message = f"请根据「{row['title']}」换一个场景考我，等我回答后再解释原理。原题是「{brief['question']}」"
    elif action == "ask_host":
        from .tutor import ask
        ask(store, ws, subject, value, True)
        message = "已加入当前工作区的追问队列，等待授权的 Agent 回答。"
    elif action in ("keep_reply", "drop_reply"):
        from .tutor import finish
        require(handoff.get("request_id"), "Reopen the current reply")
        finish(store, ws, subject, action == "keep_reply", True, request_id=handoff["request_id"])
        message = "已保留回答。" if action == "keep_reply" else "已取消。"
    else:
        if action in ("helpful", "unclear", "needs_correction"):
            event, value = "feedback", action
        elif action in ("understood", "review_later", "question"):
            event, value = "self_rating", action
        elif action in ("correct", "incorrect", "partial"):
            event, value = "result", action
        elif action == "reveal":
            event, value = "reveal", "show"
        else:
            require(action in ("answer", "follow_up", "response") and value, "Provide a study response")
            event = action
        request = digest(canonical([ws, subject, version, action, value]).encode())
        study.record(store, ws, subject, event, value, request, True)
    return message
