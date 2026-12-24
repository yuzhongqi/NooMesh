"""Offline learning page contract. No browser, model, or real workspace is required."""

import base64
import hashlib
import re
import unittest
from html.parser import HTMLParser

from local_learning_runtime.core import RuntimeErrorBase
from local_learning_runtime.learning_page import render_page


class Markup(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.tags = []
        self.feed(page)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def find(self, tag):
        return [attrs for name, attrs in self.tags if name == tag]


def lesson(title="切换账户后重新加载配置", **fields):
    return dict({"kind": "memo", "subject": "cache", "title": title, "category": "架构",
                 "basis": "inferred", "why": "缓存可能跨越多个会话。", "when": "切换账户时",
                 "takeaway": "切换两次，比较配置。", "verification": "检查账户 A 和 B 的设置。",
                 "question": "冷启动测试容易遗漏什么？", "needs_correction": False}, **fields)


def view(days, items=(), **fields):
    return dict({"workspace": "demo/generic", "date": "2026-12-24", "days": days,
                 "headline": "配置缓存要和用户会话一起更新", "count": len(items),
                 "items": list(items), "mode": "local", "insights": [], "review": {}}, **fields)


class LearningPageTests(unittest.TestCase):
    def test_period_selection_topic_filters_and_visible_sources(self):
        history = [lesson(), lesson("上次的检查", category="测试", kind="claim", basis="observed"),
                   lesson("第二个架构问题", basis="unspecified")]
        insight = {"title": "缓存边界", "why": "多处共享了设置对象。", "principle": "确认数据的所有者。",
                   "try_next": "核对第二次登录。", "question": "哪些缓存适合共享？", "sources": [0, 1, 0]}
        page = render_page(view(1), view(7, history, insights=[insight], mode="model"), days=7)
        markup = Markup(page)
        periods = {a["id"]: a for a in markup.find("section") if "id" in a}
        self.assertIn("hidden", periods["p1"])
        self.assertNotIn("hidden", periods["p7"])
        self.assertIn("架构 2", page)
        self.assertIn("测试 1", page)
        self.assertIn("本地模型推断，待验证", page)
        self.assertIn("推断待验证", page)
        self.assertIn("当时实测", page)
        self.assertIn("依据待核对", page)
        self.assertIn(insight["principle"], page)
        self.assertIn(insight["question"], page)
        details = [row for row in markup.find("details") if row.get("class") == "lesson"]
        self.assertEqual(len(details), 3)
        self.assertFalse(any("open" in a for a in details))
        self.assertEqual([a["href"] for a in markup.find("a")], ["#p7-lesson-0", "#p7-lesson-1"])
        self.assertEqual(len({a["id"] for a in details}), len(details))

    def test_empty_periods_and_incomplete_or_held_sources(self):
        empty = render_page(view(1), view(7))
        self.assertIn("还没有学习记录", empty)
        self.assertIn("回顾近 7 天", empty)
        self.assertFalse(Markup(empty).find("a"))
        items = [lesson(needs_correction=True)]
        invalid = [{"title": "BAD", "sources": src} for src in ([], [0], [-1], [3], [False], ["0"])]
        page = render_page(view(1, items, insights=invalid), view(7))
        self.assertIn("已暂停，待纠正", page)
        self.assertNotIn("BAD", page)
        self.assertNotIn(items[0]["takeaway"], page)
        self.assertNotIn(items[0]["question"], page)
        self.assertFalse(Markup(page).find("pre"))
        with self.assertRaises(RuntimeErrorBase):
            render_page(view(1), view(7, workspace="elsewhere/generic"))
        with self.assertRaises(RuntimeErrorBase):
            render_page(view(1), view(7), days=True)

    def test_quiz_recovery_signals_and_outcomes_are_distinct(self):
        review = {"feedback": {"helpful": 2}, "solution_runs": {"verified": 3, "trials": 1},
                  "recovery_candidates": [{"title": "重复的工具信号", "task_count": 4}]}
        page = render_page(view(1, [lesson(why=None)], mode="fallback", review=review), view(7))
        for text in ("模型未生成可用讲解", "没有解释原因", "一分钟自测", "复制提问给 Agent", "冷启动测试",
                     "阅读反馈", "本地流程", "已验证复用", "重复的工具信号", "任务结果和原因仍需核实"):
            self.assertIn(text, page)
        self.assertTrue(all("hidden" in a for a in Markup(page).find("pre")))

    def test_keyboard_and_script_free_reading_fallbacks(self):
        page = render_page(view(1, [lesson()]), view(7, [lesson()]))
        markup = Markup(page)
        self.assertTrue(markup.find("noscript"))
        self.assertEqual(markup.find("html")[0]["class"], "static")
        self.assertIn(".static main>section[hidden],.static pre[hidden]{display:block!important}", page)
        self.assertTrue(all(a.get("aria-label") and a.get("tabindex") == "0" for a in markup.find("pre")))
        self.assertEqual([a["aria-controls"] for a in markup.find("button") if "aria-controls" in a], ["p1", "p7"])
        self.assertEqual(len(markup.find("details")), len(markup.find("summary")))
        self.assertIn("请手动复制", page)

    def test_untrusted_text_never_enters_a_script_attribute_or_external_link(self):
        hostile = '</script><img onerror="bad()" src="https://example.invalid"><script>'
        record = lesson(hostile, question=hostile, why=hostile, category=hostile, verification=hostile)
        insight = {"title": hostile, "why": hostile, "principle": hostile, "question": hostile, "sources": [0]}
        page = render_page(view(1, [record], workspace=hostile, insights=[insight], headline=hostile),
                           view(7, [record], workspace=hostile))
        tags = Markup(page)
        self.assertFalse(tags.find("img"))
        self.assertTrue(all(a["href"].startswith("#") for a in tags.find("a")))
        self.assertFalse(any(key.startswith("on") for _, attrs in tags.tags for key in attrs))
        self.assertIn("&lt;/script&gt;&lt;img", page)
        csp, = [tag["content"] for tag in tags.find("meta") if tag.get("http-equiv") == "Content-Security-Policy"]
        self.assertIn("default-src 'none'", csp)
        self.assertNotIn("unsafe-inline", csp)
        for kind in ("script", "style"):
            self.assertEqual(len(tags.find(kind)), 1)
            body, = re.findall(f"<{kind}>(.*?)</{kind}>", page, re.S)
            self.assertNotIn("bad()", body)
            self.assertNotIn("innerHTML", body)
            expected = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
            self.assertIn(f"{kind}-src 'sha256-{expected}'", csp)
