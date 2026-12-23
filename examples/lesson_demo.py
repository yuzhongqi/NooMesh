"""Build a private, synthetic reading list without touching any existing NooMesh state."""

import argparse
import tempfile
from pathlib import Path

from local_learning_runtime.core import Store, file_digest
from local_learning_runtime.knowledge import export_portal
from local_learning_runtime.feedback import record_feedback
from local_learning_runtime.learning import authorize, begin_task, record_tool_trace
from local_learning_runtime.memos import propose_memo, revise_memo
from local_learning_runtime.reflection import learning_digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New directory outside any Git worktree")
    args = parser.parse_args()
    workspace = "example/generic"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        repo = root / "example"
        repo.mkdir()
        store = Store(root / "state")
        try:
            store.register(workspace, repo, "generic")
            authorize(store, [workspace], True)
            for key, title, why, basis in [
                ("language", "切换账号后，重新加载语言设置才能避免沿用上一个账号的偏好",
                 "示例中的语言设置只在启动时加载，切换账号后仍保留原值。", "observed"),
                ("theme", "切换账号后主题没有变化，先检查主题缓存的生命周期",
                 "主题缓存可能比账号会话存活得更久，还需要检查切换时的实际行为。", "inferred"),
            ]:
                source = repo / (key + ".py")
                source.write_text(f"def start(account):\n    return account.{key}\n", encoding="utf-8")
                spec = {
                    "schema": "llr.memo.v2", "workspace": workspace, "id": key, "kind": "trap",
                    "title": title, "tags": ["账户切换"], "when": "同一设备切换账户后，界面偏好没有更新。",
                    "rule": "检查当前用户的偏好是否在切换时重新加载。",
                    "trap": "仅测试冷启动，可能遗漏连续登录两个账号的场景。",
                    "lesson": {"basis": basis, "why": why,
                               "transfer": "用偏好不同的两个账号连续登录，观察界面是否跟随当前账号更新。"},
                    "verification": {"method": "source_symbol_contract",
                                     "summary": "示例源码中 start 在启动时读取账号偏好，未执行真实应用。",
                                     "anchors": [{"path": source.name, "symbols": ["def start"],
                                                  "sha256": file_digest(source)}]},
                }
                propose_memo(store, spec, 0, True)
            revise_memo(store, workspace, "language", 1, {
                "title": "切换账号时应重新读取当前用户的语言设置",
                "why": "示例代码在启动时读取语言偏好。账号切换后的实际行为还需要单独验证。",
            }, True)
            record_feedback(store, workspace, "language", 2, "helpful", True)
            for task in ("language", "theme"):
                run = begin_task(store, workspace, "example", task, "Synthetic check")
                record_tool_trace(store, workspace, run, "run_tests", "failure", 1)
                record_tool_trace(store, workspace, run, "run_tests", "success", 2)
            digest = learning_digest(store, workspace)
            assert digest["review"]["feedback"]["helpful"] == 1
            assert digest["review"]["recovery_candidates"][0]["task_count"] == 2
            assert digest["counts"] == {"new": 1, "revised": 1}
            for item in digest["items"]:
                print(item["change"], item["title"])
            print(export_portal(store, workspace, args.output)["html"])
        finally:
            store.close()


if __name__ == "__main__":
    main()
