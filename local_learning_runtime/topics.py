"""Small bilingual topic vocabulary and offline teaching prompts for human readers."""

import re
from collections import Counter


# Each entry pairs recognition terms with a transferable idea, a check and a question.
_TOPICS = {
    "架构设计": (r"架构|依赖|解耦|分层|抽象|模块|职责|接口隔离|\b(?:architectur\w*|dependenc\w*|decoupl\w*|module[s]?|interface[s]?|boundar\w*)\b",
             "改变实现细节时，观察哪些调用方也必须修改，可以检验职责边界是否清晰。",
             "画出本次改动的依赖方向，替换一个实现，列出必须跟着修改的模块。",
             "换掉一个实现后，哪些调用方理应保持不变？"),
    "性能优化": (r"性能|延迟|吞吐|内存|耗时|卡顿|\b(?:performance|latency|throughput|cpu|memory usage|profil\w+|benchmark\w*)\b",
             "比较耗时或资源开销时，先固定输入和运行环境，才能缩小差异的来源。",
             "用同一组输入分别跑两种实现，记录中位数、慢请求和资源用量。",
             "如果负载翻倍，哪项指标可能先恶化？"),
    "调试排障": (r"调试|排查|故障|崩溃|异常|报错|复现|根因|排障|\b(?:debug\w*|diagnos\w*|crash\w*|exception|bug|incident|troubleshoot\w*|failure)\b",
             "同一个症状可能有多个原因。逐项改变条件，找到最早出现差异的位置。",
             "写下两种可能解释，选择能把它们区分开的最小复现实验。",
             "哪一项观察能推翻目前最可能的解释？"),
    "状态与生命周期": (r"缓存|状态|生命周期|切换账号|账号切换|切换账户|账户切换|会话|并发|异步|\b(?:cach\w*|state|lifecycle|session[s]?|account[s]?|async\w*|concurren\w*|race condition)\b",
                 "当保存状态的对象比数据的有效期更长时，旧值可能进入下一次操作。",
                 "对比首次进入和连续切换两次的结果，记录状态从何处读取、何时失效。",
                 "如果对象没有销毁，哪个事件应该让旧值失效？"),
    "测试验证": (r"测试|验证|断言|回归|用例|\b(?:test\w*|validat\w*|verif\w*|assert\w*|regression|coverage|qa)\b",
             "一次通过只支持检查覆盖的行为。反例可以说明检查是否真的会发现问题。",
             "保留输入，只改变一个预期条件，确认检查会在预期位置失败。",
             "什么样的错误实现也可能通过当前检查？"),
    "构建与发布": (r"构建|编译|发布|打包|部署|\b(?:build\w*|gradle|compiler?|deploy\w*|release|packaging|ci|xcode)\b",
              "构建结果依赖源码、工具链及环境，复现时需要分开对照。",
              "在干净目录中使用同一版本工具链重跑，比较最早出现差异的步骤。",
              "哪些本机条件会让同一份代码在另一台机器上表现不同？"),
    "产品体验": (r"交互|用户体验|无障碍|布局|界面|\b(?:accessibility|layout|design|ux|ui|interaction|usability)\b",
             "界面是否有效取决于用户能否完成任务，还需要考虑中断和恢复。",
             "模拟首次使用和中途退出再返回，检查用户能否判断下一步。",
             "如果用户错过第一条提示，还能完成操作吗？"),
    "其他": (r"(?!)", "经验的适用范围由当时的条件决定。把结论带到新场景前，先检查这些条件。",
           "找一个只改变一项条件的例子，记录结果是否仍符合预期。", "如果只改变一个前提，原结论还成立吗？"),
}
_PATTERNS = {name: re.compile(value[0], re.I) for name, value in _TOPICS.items()}


def category(item):
    # A specific tag/title outweighs keyword matches in generic verification advice.
    scores = Counter()
    for weight, text in ((6, " ".join(item.get("tags", []))), (4, item["title"]),
                         (2, item.get("when")), (1, item.get("why")), (1, item.get("takeaway"))):
        for topic, pattern in _PATTERNS.items():
            if text and pattern.search(text):
                scores[topic] += weight
    if scores:
        return scores.most_common(1)[0][0]
    return "测试验证" if item["kind"] == "claim" else "其他"


def prepare(item):
    topic = category(item)
    item.pop("tags", None)
    item["category"] = topic
    item["why"] = item.get("why") or "原记录没有确认原因，复盘时请先检查当时的条件。"
    item["needs_correction"] = bool(item.get("needs_correction"))
    question = _TOPICS[topic][3]
    item["question"] = ("这条经验正在等待纠正，请先核对证据。" if item["needs_correction"] else
                        f"请以「{item['title']}」为例，区分观察和推断。{question}请给出反例和可验证的小练习。")
    return item


def summary(items, days):
    usable = [i for i in items if not i["needs_correction"]]
    if not usable:
        return "有经验待纠正，请先核对原始依据。" if items else ("今天还没有新记录，可回顾近七天。" if days == 1 else "近七天还没有学习记录。")
    lead = next((i for i in usable if i["kind"] == "memo"), usable[0])
    label = "待验证 · " if lead["basis"] == "inferred" else ""
    topics = Counter(i["category"] for i in usable)
    focus, total = topics.most_common(1)[0]
    if total > 1:
        lead = next(i for i in usable if i["category"] == focus)
        label = "待验证 · " if lead["basis"] == "inferred" else ""
        return f"{focus}有 {total} 条相关记录。{label}{lead['title'][:100]}"
    return f"{lead['category']} · {label}{lead['title'][:110]}"


def exercises(items, eligible):
    """Offer a comparison exercise, without treating coincident topics as corroboration."""
    groups = {}
    for index in eligible:
        groups.setdefault(items[index]["category"], []).append(index)
    insights = []
    for topic, examples in sorted(groups.items(), key=lambda pair: -len(pair[1]))[:3]:
        _, principle, action, question = _TOPICS[topic]
        refs = examples[:2]
        if len(refs) > 1:
            title = f"{topic} · 这两个场景有哪些相同的前提？"
            why = "把两条记录的触发条件和验证方法并排列出。先找出差异，再判断能否沿用同一个做法。"
        else:
            title = topic + " · " + question
            why = items[refs[0]]["why"]
        insights.append({"title": title, "why": why, "principle": principle, "try_next": action,
                         "question": question, "sources": refs})
    return insights
