"""Read-only routing hints from the current authorized workspace catalog."""

import json
from pathlib import Path
import re
import unicodedata

from .discovery import _load_automation_data, infer_platform
from .learning import EN_STOPWORDS, LOW_SALIENCE_TERMS
from .topic_signals import match_signals


_GENERIC = EN_STOPWORDS | LOW_SALIENCE_TERMS | set(
               "generic app apps src main core mobile web desktop client server project workspace "
               "projects workspaces repo repos code build test tests testing docs development tools chat agent "
               "feature release default debug update review login setup data model source local sdk api "
               "viewmodel oncreate getvalue 安卓 苹果 项目 工作区 测试 登录 开发".split())


def eligible_workspaces(store):
    policy = _load_automation_data(store)
    allowed = policy.get("workspaces")
    if policy.get("local_only") is not True or not isinstance(allowed, list):
        return {}
    try:
        ignored = {Path(p).expanduser().resolve() for p in policy.get("ignored_workspace_roots") or []
                   if isinstance(p, str) and p}
        # Manual folders and automatically discovered repositories share this registry.
        allowed = set(allowed)
        rows = store.db.execute("SELECT id,root,platform FROM workspaces ORDER BY id")
        return {row["id"]: dict(row) for row in rows if row["id"] in allowed
                and Path(row["root"]) not in ignored and Path(row["root"]).is_dir()}
    except (OSError, RuntimeError, ValueError, TypeError):
        return {}


def _fold(text):
    return unicodedata.normalize("NFKC", text).casefold()


def _mentions(text, label, minimum=3):
    if not isinstance(label, str) or not 1 <= len(label) <= 200:
        return False
    label = _fold(label.strip())
    letters = sum(c.isalpha() for c in label)
    if label in _GENERIC or letters < (3 if re.search(r"[\u3400-\u9fff]", label) else minimum):
        return False
    # ASCII boundaries allow a project name adjacent to Chinese prose. Never match a slug fragment.
    return label in text and bool(re.search(r"(?<![a-z0-9_@-])" + re.escape(label) + r"(?![a-z0-9_@-])", text))


def _knowledge_matches(store, catalog, text):
    # Bound SQL parameters even when the folder list is larger than SQLite's variable limit.
    ids = tuple(catalog)
    matches = {}
    for start in range(0, len(ids), 256):
        batch = _knowledge_batch(store, ids[start:start + 256], text)
        if batch is None:
            return {}
        matches.update(batch)
    return matches


def _knowledge_batch(store, ids, text):
    placeholders = ",".join("?" for _ in ids)
    words = set(re.findall(r"[a-z0-9_]+", text))
    matches = {}
    for table, qualifier in (("themes", ""), ("memos", " AND lifecycle='active'")):
        rows = store.db.execute(f"SELECT workspace,body FROM {table} WHERE workspace IN ({placeholders})"
                                + qualifier + " LIMIT 257", ids)
        for index, row in enumerate(rows):
            if index == 256:
                return None  # An omitted project could share the same alias or symbol.
            try:
                spec = json.loads(row["body"])
                if table == "themes":
                    if any(_mentions(text, label, 5) for label in [spec["title"], *spec["aliases"]]):
                        matches[row["workspace"]] = "theme"
                    continue
                for anchor in spec["verification"]["anchors"]:
                    for declaration in anchor.get("symbols", []):
                        for token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", declaration):
                            if (len(token) >= 6 and token.casefold() in words and token.casefold() not in _GENERIC
                                    and re.search(r"[a-z][A-Z]|[a-zA-Z]_[a-zA-Z]", token)):
                                matches.setdefault(row["workspace"], "symbol")
            except (ValueError, TypeError, KeyError, AttributeError):
                continue
    return matches


def match_chat(store, text, *, names_only=False):
    """Classify one user turn. No paths, prompts or knowledge text leave the matcher."""
    empty = {"status": "NO_MATCH", "workspace": None, "basis": "none"}
    if not isinstance(text, str) or not text.strip() or len(text) > 8000:
        return empty
    catalog = eligible_workspaces(store)
    if not catalog:
        return empty
    # A pasted local path or file name is not a discussion of the project.
    text = re.sub(r"(?<![a-z0-9:/])(?:file://|[a-z]:[\\/]|~/|/|\.{1,2}/)\S+", " ", _fold(text))
    text = re.sub(r"(?<![a-z0-9:/])[a-z0-9_./-]+\.(?:py|js|ts|kt|swift|md|txt|json|java|go|rs)\b", " ", text)
    # A folder or ID such as NorthBeacon is often written as two words in chat.
    joined = {a + b for a, b in re.findall(
        r"(?=(?<![a-z0-9_@-])([a-z]{3,})[ \t]+([a-z]{3,})(?![a-z0-9_@-]))", text)}
    hits = {}
    for ws, row in catalog.items():
        stem = ws.removesuffix("/" + row["platform"])
        names = {stem, stem.rsplit("/", 1)[-1], Path(row["root"]).name}
        if "/" in ws and _mentions(text, ws):
            hits[ws] = "workspace_id"
        elif any(_mentions(text, label) or (_fold(label) in joined and _fold(label) not in _GENERIC)
                 for label in names):
            hits[ws] = "project_name"
    if len(hits) > 1 and len({ws.removesuffix("/" + catalog[ws]["platform"]) for ws in hits}) == 1:
        explicit = {ws: basis for ws, basis in hits.items() if basis == "workspace_id"}
        platform = infer_platform(text)
        hits = explicit or {ws: basis for ws, basis in hits.items() if catalog[ws]["platform"] == platform} or hits
    if not hits and not names_only:
        hits = _knowledge_matches(store, catalog, text)
    if not hits and not names_only:
        hits = match_signals(store, catalog, text)
    if len(hits) > 1:
        return {"status": "AMBIGUOUS", "workspace": None, "basis": "ambiguous"}
    if not hits:
        return empty
    workspace, basis = next(iter(hits.items()))
    return {"status": "MATCHED", "workspace": workspace, "basis": basis}
