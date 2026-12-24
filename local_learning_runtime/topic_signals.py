"""Local-only topic hints from individual knowledge records or a new project's README."""

import json
import os
from pathlib import Path
import re
import stat

from .learning import LOW_SALIENCE_TERMS, tokenize


_GENERIC = LOW_SALIENCE_TERMS | set(
    "about help please explain discuss support implement design create improve review release project workspace "
    "feature version plan work need want make documentation readme install configure setup system service client "
    "server mobile desktop local user account model chat agent login generic developer application software "
    "source repository guide example usage development interface running testing command request settings "
    "功能 系统 项目 工作区 工作 代码 版本 开发 设计 测试 应用 支持 配置 文档 需要 优化 方案 实现 用户 账号 登录 "
    "问题 帮忙 讨论 更新 修复 接口 软件 目前 模型 会话 架构 解决 需求 处理 相关 服务 客户端 客户 规划".split())


# Strip common phrases before generating Chinese bigrams across their boundaries.
_ZH_GENERIC = re.compile("|".join(sorted((t for t in _GENERIC if not t.isascii()), key=len, reverse=True)))


def _terms(text):
    words = tokenize(_ZH_GENERIC.sub(" ", text.casefold()), _GENERIC) - _GENERIC
    return {word[:-1] if len(word) >= 6 and word.endswith("s") and not word.endswith("ss") else word
            for word in words if re.fullmatch(r"[a-z]{4,}|[\u4e00-\u9fff]{2}", word)}


def _specific(terms):
    # Overlapping Chinese bigrams from a single three-character word are one clue.
    latin = [term for term in terms if term.isascii()]
    han = set("".join(term for term in terms if not term.isascii()))
    return (len(latin) >= 2 and sum(map(len, latin)) >= 11) or len(han) >= 4 or bool(latin and han)


def _readme(root):
    for name in ("README.md", "README", "README.rst", "readme.md"):
        path = root / name
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or path.resolve(strict=True) != path:
                continue
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            with os.fdopen(os.open(path, flags), "rb") as stream:
                if not os.path.samestat(info, os.fstat(stream.fileno())):
                    return ""
                return stream.read(4096).decode("utf-8", "ignore")
        except (OSError, RuntimeError):
            continue
    return ""


def _records(store, workspace):
    return store.db.execute(
        "SELECT 'theme',body FROM themes WHERE workspace=? UNION ALL "
        "SELECT 'memo',body FROM memos WHERE workspace=? AND lifecycle='active' UNION ALL "
        "SELECT 'solution',body FROM solutions WHERE workspace=? AND lifecycle='verified' LIMIT 257",
        (workspace,) * 3)


def match_signals(store, catalog, text):
    """Use only the caller's eligible catalog. Return all plausible owners so ties can abstain."""
    query = _terms(text)
    if not _specific(query):
        return {}
    hits = {}
    for workspace, row in catalog.items():
        root = Path(row["root"])
        if not root.is_dir() or root.is_symlink():
            continue
        count = 0
        for count, (kind, body) in enumerate(_records(store, workspace), 1):
            if count > 256:
                return {}  # An incomplete search cannot establish unique ownership.
            try:
                spec = json.loads(body)
                if kind == "theme":
                    fields = [spec["title"], spec["summary"], *spec["aliases"]]
                elif kind == "memo":
                    fields = [spec["title"], spec["when"]]
                else:
                    fields = [spec["problem"]["goal"]]
                if _specific(query & _terms(" ".join(fields)[:2000])):
                    hits[workspace] = "topic"
                    break
            except (KeyError, ValueError, TypeError):
                continue
        if not count:
            # Do not combine scattered hits across unrelated README sections.
            for paragraph in re.split(r"\n\s*\n", _readme(root)):
                if _specific(query & _terms(paragraph[:500])):
                    hits[workspace] = "topic"
                    break
    return hits
