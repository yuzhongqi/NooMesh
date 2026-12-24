"""Generate What We Learned from synthetic work. No model, network or personal store."""

import argparse
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from local_learning_runtime.core import Store, file_digest, require_private_location
from local_learning_runtime.feedback import record_feedback
from local_learning_runtime.learning import authorize, begin_task, record_tool_trace
from local_learning_runtime.learning_page import render_page
from local_learning_runtime.memos import propose_memo
from local_learning_runtime.teaching import explore, learning_home, save_explanation


# Title, context, explanation, transfer, classification hint and evidence boundary.
EXAMPLES = [
    ("加载偏好时应先确认当前账号", "切换账号后，设置页仍显示上一个人的主题。",
     "偏好缓存在进程里，而账号会话可能更早结束。", "用主题不同的两个账号连续切换，记录读取偏好的时间。",
     "状态", "示例对象在进程内保留了上次读取的值。"),
    ("让读屏用户知道后台任务是否已完成", "进度条消失后，焦点仍停留在提交按钮上。",
     "只靠图标颜色表达完成状态，读屏软件可能得不到更新。", "用键盘提交一次，再听一遍读屏软件给出的操作结果。",
     "无障碍", "演示界面只有颜色变化，未测试真实设备。"),
    ("冷启动与页面重入需要分别验证", "首次打开设置页时正确，返回页面后出现旧数据。",
     "重入时复用了原来的页面实例，初始化逻辑可能没有重新执行。", "比较第一次进入和返回时的加载次数。",
     "测试", "模拟记录中只有首次进入触发了初始化。"),
    ("延迟回归要分开看首屏和后台加载", "预加载之后，首屏出现得更快，但后台任务耗时增加。",
     "提前启动的工作可能和首屏渲染争用资源。", "固定测试设备和数据集，比较首屏与后台完成时间的分布。",
     "性能", "这是一次合成计时示例，真实收益需要在目标设备上测量。"),
    ("排查重复提示时先数清事件来源", "网络恢复后，同一条通知连续弹出。",
     "网络重连与页面恢复可能都注册了同一个监听器。", "分别触发重连和页面恢复，记录注册及回调次数。",
     "调试", "示例记录只显示重复回调，尚不能确认注册路径。"),
    ("接口只表达调用方真正需要的能力", "增加导出格式时，调用方也要了解每种格式的内部选项。",
     "格式细节进入通用接口后，新增选项可能影响其他调用方。", "尝试增加一种导出格式，观察公共接口是否需要改动。",
     "架构", "示例接口将导出交给实现方。"),
    ("把功能状态留在功能模块里", "为聊天增加一个可选参数，需要决定由谁保存它。",
     "如果核心层持有具体选项，它可能需要随着每个新功能改变。", "替换功能实现，确认核心层仍只依赖通用契约。",
     "架构", "示例只检查模块边界，未执行真实产品代码。"),
]


def build(output: Path):
    output = output.expanduser().resolve()
    require_private_location(output)
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repo = root / "repo"
        repo.mkdir()
        workspace = "example/chat"
        store = Store(root / "state")
        try:
            store.register(workspace, repo, "generic")
            authorize(store, [workspace], True)
            for i, (title, context, why, action, tag, evidence) in enumerate(EXAMPLES):
                source = repo / f"sample_{i}.txt"
                source.write_text(evidence, encoding="utf-8")
                memo = {"schema": "llr.memo.v2", "id": f"lesson-{i}", "workspace": workspace, "kind": "rule",
                        "title": title, "when": context, "rule": action, "trap": "把单次现象当成普遍结论。",
                        "tags": [tag], "lesson": {"why": why, "basis": "inferred", "transfer": action},
                        "verification": {"method": "source_symbol_contract", "summary": evidence,
                                         "anchors": [{"path": source.name, "sha256": file_digest(source)}]}}
                stamp = datetime.now(timezone.utc) - timedelta(days=2 if i < 3 else 0)
                with patch("local_learning_runtime.memos.now", return_value=stamp.isoformat()):
                    propose_memo(store, memo, 0, True)
            record_feedback(store, workspace, "lesson-5", 1, "helpful", True)
            for task in ("test-one", "test-two"):
                key = begin_task(store, workspace, "demo", task, "Synthetic test")
                record_tool_trace(store, workspace, key, "test", "failure", 1)
                record_tool_trace(store, workspace, key, "test", "success", 2)
            # A reviewed example supplied by the host. No live inference or external provider.
            brief = explore(store, workspace, 1)
            indices = {item["subject"]: item["number"] for item in brief["sources"]}
            if "lesson-5" in indices and "lesson-6" in indices:
                save_explanation(store, workspace, {
                    "workspace": workspace, "revision": brief["revision"], "days": 1,
                    "headline": "增加一个新功能时，为什么核心模块也得改？",
                    "insights": [{
                        "title": "让变化留在拥有它的模块里",
                        "why": "聊天选项和导出格式都可能频繁变化。公共接口一旦暴露具体选项，每次加功能都可能迫使调用方一起修改。",
                        "principle": "当多个实现共享同一行为时，把行为放进契约，细节由各自的模块管理。如果调用方确实需要决定策略，就要显式表达这个选择。",
                        "try_next": "给导出功能增加一种格式，列出需要改动的文件。若聊天核心也出现在清单里，沿着依赖方向找出引入耦合的位置。",
                        "question": "如果用户必须在发送前选择导出策略，哪些信息应该进入公共契约，哪些仍由实现保管？",
                        "sources": [indices["lesson-6"], indices["lesson-5"]],
                    }],
                }, True)
            today, week = (learning_home(store, workspace, n) for n in (1, 7))
            page = render_page(today, week)
            with output.open("x", encoding="utf-8") as handle:
                handle.write(page)
            print(output)
        finally:
            store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="A new HTML file outside Git")
    build(parser.parse_args().output)
