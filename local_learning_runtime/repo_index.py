"""Bounded structural summaries. Repository code is never imported or executed."""

import ast
import json
import os
import re
import stat
import subprocess
import time
from collections import Counter, deque
from pathlib import Path

from . import repo_jvm
from .core import RuntimeErrorBase, canonical, digest, now, require, workspace_file
from .history import _git
from .privacy import EMAIL, JWT, redact_text
from .ranking import compute_cooccurrence, cooccurrence_score, term_doc_stats

FORMAT = 7
MAX_FILE = 1024 * 1024
MAX_BYTES = 32 * MAX_FILE
MAX_ENTRIES = 25000
IGNORED = frozenset(("node_modules", "build", "dist", "target", "out", "__pycache__", "vendor",
                     "third_party", "third-party", "thirdparty", "pods", "coverage", "venv", "env",
                     "generated", "deriveddata", "fixtures_secrets", "dependencies", "bin", "obj"))
PRIVATE = re.compile(r"secret|credential|password|private[-_.]?key|keystore|id_rsa|api[-_.]?key|"
                     r"(?:^|[._-])(?:token|tokens|auth|env|cookie|cert)(?:$|[._-])", re.I)
CONFIGS = frozenset(("pyproject.toml", "package.json", "cargo.toml", "setup.cfg", "go.mod", "pom.xml",
                     "settings.gradle", "settings.gradle.kts", "build.gradle", "build.gradle.kts",
                     "androidmanifest.xml", "dockerfile", "makefile", "package.swift", "cmakelists.txt",
                     ".editorconfig", ".prettierrc", "ruff.toml", "tsconfig.json"))
CODE = frozenset((".py", ".kt", ".java", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".swift", ".cs",
                  ".h", ".c", ".cpp", ".cc", ".rb", ".m", ".mm", ".php", ".scala"))
ENTRY = frozenset(("main", "__main__", "index", "app", "server", "application", "mainactivity"))
SOURCE_DIRS = frozenset(("src", "main", "kotlin", "java", "lib", "pkg", "app", "core", "cmd",
                         "internal", "sources", "commonmain", "androidmain"))
DEFERRED_DIRS = frozenset(("res", "assets", "resources", "docs", "doc", "locales", "i18n", "l10n",
                           "screenshots", "snapshots", "testdata", "fixtures", "fonts", "images", "icons", "raw"))
DEFERRED_PREFIXES = ("drawable", "mipmap", "values", "layout", "anim", "color", "menu", "xml")


# Common concepts in a goal or a document heading. Keep compound identifiers
# separate from their parts so inspect_symbol outranks an unrelated inspect_*.
CONCEPTS = {
    "架构": "architecture", "设计": "design", "入口": "entry", "模块": "module", "启动": "startup",
    "调用链": "architecture", "依赖": "dependency", "风格": "style", "规范": "convention",
    "测试": "test", "回归": "regression", "验证": "validate", "配置": "config", "路由": "router",
    "导航": "navigation", "搜索": "search", "缓存": "cache", "同步": "sync", "存储": "store",
    "数据库": "database", "网络": "network", "日志": "log", "图谱": "graph", "接口": "api",
}
STOP_WORDS = frozenset(("repo", "the", "this", "and", "add", "for", "with", "use", "from", "code", "change",
                        "file", "learn", "update", "new", "how", "can", "should", "run", "support", "schema"))


def terms(text, *, split=True):
    normalized = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text)
    words = {w.rstrip("_") for w in re.findall(r"[a-z][a-z0-9_]*", normalized.lower())}
    if split:
        words.update(part for word in list(words) for part in word.split("_"))
    result = {w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith(("ss", "us", "is")) else w
              for w in words if len(w) >= 3}
    if not text.isascii():
        result.update(word for phrase, word in CONCEPTS.items() if phrase in text)
        result.update(re.findall(r"[\u3400-\u9fff]{2,}", text))
    return result - STOP_WORDS


GOAL_INTENT = frozenset(("architecture", "architectural", "design", "style", "convention", "pattern",
                         "repository", "codebase", "project", "implementation", "explore", "understand",
                         "write", "writing", "prepare", "pull", "request", "study", "about", "please",
                         "want", "learning", "help", "read", "into", "its", "our", "what"))
GOAL_PHRASES = re.compile(r"学习|了解|探索|理解|分析|梳理|自主|一下|这个|当前|仓库|项目|代码|架构|设计|"
                          r"思路|风格|规范|用于|准备|将来|以后|编写|提交|如何|帮我|我想|以及|相关|[的和与为写去]")


def goal_terms(goal):
    """Separate the intent to study a repository from the feature to study."""
    cleaned = GOAL_PHRASES.sub(" ", goal)
    for phrase, word in CONCEPTS.items():
        cleaned = cleaned.replace(phrase, f" {word} ")
    return terms(cleaned) - GOAL_INTENT


def role(path):
    name = path.name.lower()
    if name in CONFIGS:
        return "config"
    if name.endswith(".schema.json"):
        return "schema"
    if path.suffix.lower() in (".md", ".rst", ".adoc"):
        return "doc"
    if path.suffix.lower() in CODE:
        test = any(p.lower() in ("tests", "test", "__tests__", "androidtest", "spec") for p in path.parts)
        if test or re.search(r"(^test_|_test$|\.test$|\.spec$|Tests?$)", path.stem):
            return "test"
        return "source"
    return None


def permitted(path):
    relative = path.as_posix()
    if (path.drive or path.root or not path.parts or len(path.parts) > 32 or len(relative) > 400
            or not relative.isprintable() or "\\" in relative or EMAIL.search(relative) or JWT.search(relative)):
        return False
    return all(p.lower() not in IGNORED and not PRIVATE.search(p)
               and (not p.startswith(".") or p in CONFIGS)
               and not p.lower().endswith((".egg-info", ".min.js", ".generated.cs", "_pb2.py", ".g.dart"))
               for p in path.parts)


def checked_path(root, relative):
    require(isinstance(relative, str) and permitted(Path(relative)), "Excluded or invalid source path")
    path = workspace_file(root, relative)
    require(path == root / relative, "Source links are excluded")
    return path


def stamp(info):
    # On Windows (Python 3.12+), os.stat().st_ctime_ns reports creation time
    # while os.fstat().st_ctime_ns reports NTFS ChangeTime (CPython #157671).
    ctime = info.st_birthtime_ns if os.name == "nt" and hasattr(info, "st_birthtime_ns") else info.st_ctime_ns
    return canonical([info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, ctime])


def read_file(root, relative, remaining):
    path = checked_path(root, relative)
    flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0)
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(os.open(path, flags), "rb") as stream:
        before = os.fstat(stream.fileno())
        require(stat.S_ISREG(before.st_mode) and before.st_size <= MAX_FILE, "Source exceeds inspection limit")
        require(before.st_size <= remaining, "Read byte budget exhausted")
        data = stream.read(before.st_size)
        require(len(data) == before.st_size and stamp(before) == stamp(os.fstat(stream.fileno())),
                "File changed during inspection")
    return data, stamp(before)


def _dir_deferred(rel):
    name = rel.name.lower()
    return name in DEFERRED_DIRS or name.startswith(DEFERRED_PREFIXES)


def _dir_code_descent(rel):
    parts = [p.lower() for p in rel.parts]
    return parts[-1] in SOURCE_DIRS or "kotlin" in parts[:-1] or "java" in parts[:-1]


def candidates(root, goal, stop, counts, guard, cursor):
    """Resume a bounded directory pass, diving into goal and source subtrees first."""
    queue = deque(cursor.pop("folders", None) or ["."])
    queued = set(queue)
    files = set(cursor.pop("pending", ()))
    target = goal_terms(goal)
    while queue and counts["entries"] < MAX_ENTRIES and time.monotonic() < stop:
        relative = queue.popleft()
        queued.discard(relative)
        offset = cursor.pop("offset", 0)
        previous = cursor.pop("stamp", None)
        folder = root / relative
        children = []
        paused = False
        try:
            if (relative != "." and not permitted(Path(relative))) or folder.resolve() != folder:
                counts["excluded"] += 1
                continue
            fingerprint = stamp(folder.stat())
            # Inserting or deleting a directory entry can change enumeration order.
            start = offset if fingerprint == previous else 0
            with os.scandir(folder) as listing:
                for index, entry in enumerate(listing):
                    if index % 128 == 0:
                        guard()
                    if counts["entries"] >= MAX_ENTRIES or time.monotonic() >= stop:
                        paused = True
                        cursor.update(offset=max(index, start), stamp=fingerprint)
                        break
                    if index < start:
                        continue
                    counts["entries"] += 1
                    rel = Path(entry.path).relative_to(root)
                    if not permitted(rel) or entry.is_symlink():
                        counts["excluded"] += 1
                    elif entry.is_dir(follow_symlinks=False):
                        if rel.as_posix() not in queued:
                            children.append(rel)
                    elif role(rel) and entry.is_file(follow_symlinks=False):
                        files.add(rel.as_posix())
        except (OSError, RuntimeError):
            counts["unavailable"] += 1
        front, normal, deferred = [], [], []
        for child in children:
            if _dir_deferred(child):
                deferred.append(child)
            elif (target and (target & terms(child.as_posix()))) or _dir_code_descent(child):
                front.append(child)
            else:
                normal.append(child)
        front.sort(key=lambda p: (-len(target & terms(p.as_posix())), -len(target & terms(p.name)),
                                  not _dir_code_descent(p), p))
        normal.sort(key=lambda p: (-len(target & terms(p.name)), p))
        deferred.sort(key=lambda p: (-len(target & terms(p.name)), p))
        for child in reversed(front):
            queue.appendleft(child.as_posix())
        if paused:
            queue.appendleft(relative)
            queued.add(relative)
        queue.extend(p.as_posix() for p in normal + deferred)
        queued.update(p.as_posix() for p in front + normal + deferred)
    if queue:
        cursor["folders"] = list(queue)
    counts["remaining_dirs"] = len(queue)
    return files


def module_name(path):
    parts = list(path.with_suffix("").parts)
    if len(parts) > 1 and parts[0] == "src":
        parts.pop(0)
    if len(parts) > 1 and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def dotted(expr):
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        prefix = dotted(expr.value)
        if prefix:
            return prefix + "." + expr.attr
    return ""


class PythonSymbols(ast.NodeVisitor):
    # At most one line per construct per declaration. Conditions, exception
    # messages, base expressions and other source text never enter the index.
    constructs = {
        "If": "branch", "IfExp": "branch", "Match": "branch",
        "For": "loop", "While": "loop", "AsyncFor": "async_loop",
        "With": "context", "AsyncWith": "async_context",
        "Try": "try", "TryStar": "try", "ExceptHandler": "catch", "Raise": "throw",
        "Await": "await", "Yield": "yield", "YieldFrom": "yield",
    }

    def __init__(self, path, result):
        self.result = result
        self.package = result["module"].split(".")
        if path.name != "__init__.py":
            self.package.pop()
        self.scope = ""
        self.owner = ""
        self.structure = {}
        self.bindings = {"": {}}

    def generic_visit(self, node):
        kind = self.constructs.get(type(node).__name__)
        if kind:
            self.structure.setdefault(kind, node.lineno)
            if kind == "try" and node.finalbody:
                self.structure.setdefault("cleanup", node.finalbody[0].lineno)
        super().generic_visit(node)

    def define(self, node):
        previous, owner, structure = self.scope, self.owner, self.structure
        self.structure = {}
        cls = isinstance(node, ast.ClassDef)
        resolved_bases = []
        if cls and node.bases:
            self.structure["base"] = node.bases[0].lineno
            for base in node.bases:
                raw = dotted(base)
                if raw:
                    resolved = self.resolve(raw)
                    if resolved:
                        resolved_bases.append((resolved, base.lineno))
        self.scope = (self.scope + "." + node.name).lstrip(".")
        if cls:
            self.owner = self.scope
            for resolved, lineno in resolved_bases:
                self.result["bases"].append([self.scope, resolved, lineno])
        flags = {"class": cls}
        if not cls:
            args = node.args.posonlyargs + node.args.args + node.args.kwonlyargs
            flags = {"async": isinstance(node, ast.AsyncFunctionDef),
                     "typed": bool(node.returns or any(arg.annotation for arg in args))}
            if flags["async"]:
                self.structure["async"] = node.lineno
        flags["structure"] = self.structure
        self.result["definitions"].append([self.scope, node.lineno, node.end_lineno, flags])
        self.bindings[self.scope] = {}
        if not cls:
            for arg in args:
                self.bindings[self.scope][arg.arg] = dotted(arg.annotation)
        for child in node.body:
            self.visit(child)
        self.scope, self.owner, self.structure = previous, owner, structure

    visit_ClassDef = visit_FunctionDef = visit_AsyncFunctionDef = define

    def visit_Import(self, node):
        for name in node.names:
            top = name.name.split(".")[0]
            self.bindings[self.scope][name.asname or top] = name.name if name.asname else top
            self.result["imports"].append([name.name, node.lineno])

    def visit_ImportFrom(self, node):
        package = []
        if node.level:
            if node.level > len(self.package):
                return
            package = self.package[:len(self.package) + 1 - node.level]
        base = ".".join(package + ([node.module] if node.module else []))
        for name in node.names:
            if name.name != "*":
                target = (base + "." + name.name).strip(".")
                self.bindings[self.scope][name.asname or name.name] = target
                self.result["imports"].append([target, node.lineno])

    def visit_Assign(self, node):
        self.generic_visit(node)
        for target in node.targets:
            if isinstance(target, ast.Name):
                value = dotted(node.value.func) if isinstance(node.value, ast.Call) else ""
                self.bindings[self.scope][target.id] = value

    def resolve(self, name):
        first, dot, tail = name.partition(".")
        if first in ("self", "cls") and self.owner:
            return self.result["module"] + "." + self.owner + dot + tail
        scope = self.scope
        while True:
            names = self.bindings[scope]
            if first in names:
                base = names[first]
                if not base:
                    return ""
                origin, _, rest = base.partition(".")
                if origin in self.bindings[""] and origin != first:
                    base = self.bindings[""][origin] + ("." + rest if rest else "")
                return base + dot + tail
            if not scope:
                return name
            scope = scope.rpartition(".")[0]

    def visit_Call(self, node):
        raw = dotted(node.func)
        if raw.startswith("self.assert") or raw in ("pytest.raises", "pytest.fail"):
            self.result["assertions"].append([self.scope, node.lineno])
        name = self.resolve(raw)
        if name:
            self.result["calls"].append([self.scope, name, node.lineno])
        else:
            self.result["dynamic"] += 1
        self.generic_visit(node)

    def visit_Assert(self, node):
        self.result["assertions"].append([self.scope, node.lineno])
        self.generic_visit(node)

    def visit_If(self, node):
        if not self.scope and isinstance(node.test, ast.Compare) and dotted(node.test.left) == "__name__":
            self.result["entry"] = True
        self.generic_visit(node)


def summarize(path, data, key):
    result = {"format": FORMAT, "role": role(path), "module": module_name(path),
              "entry": path.stem.lower() in ENTRY, "definitions": [], "imports": [], "calls": [],
              "bases": [], "assertions": [], "hints": [], "scripts": [], "dynamic": 0, "parsed": "metadata"}
    try:
        text = data.decode("utf-8-sig")
        if "\0" in text or re.search(r"(?i)(@generated|auto[- ]generated|generated .*do not edit)", text[:300]):
            return None
        if path.suffix == ".py":
            tree = ast.parse(text)
            PythonSymbols(path, result).visit(tree)
            result["parsed"] = "ast"
        elif path.suffix in (".kt", ".java"):
            repo_jvm.parse(text, result, kotlin=path.suffix == ".kt")
        elif path.suffix in (".ts", ".tsx", ".js", ".swift", ".go", ".rs"):
            result["parsed"] = "declarations"
            for line, content in enumerate(text.splitlines(), 1):
                match = re.match(r"\s*(?:(?:export|default|abstract|internal|public|private|open|data|"
                                 r"final|suspend|async|static|pub|override)\s+)*"
                                 r"(class|interface|object|fun|func|function|struct|fn|enum)\s+(\w+)", content)
                if match:
                    kind, name = match.groups()
                    result["definitions"].append([name, line, line, {"declaration": kind}])
                    result["entry"] |= name == "main"
                    if kind in ("class", "interface", "struct", "enum"):
                        tail = content[match.end():].split("{", 1)[0]
                        tail = re.sub(r"<[^>]*>", "", tail)
                        if path.suffix in (".ts", ".tsx", ".js"):
                            for clause in re.findall(r"\b(?:extends|implements)\s+([\w.,\s]+)", tail):
                                for base in re.findall(r"[A-Za-z_][\w.]*", clause):
                                    if base not in ("extends", "implements"):
                                        result["bases"].append([name, base, line])
                        elif path.suffix == ".swift" and ":" in tail:
                            clause = tail.split(":", 1)[1].split("where", 1)[0]
                            for base in re.findall(r"[A-Za-z_][\w.]*", clause):
                                result["bases"].append([name, base, line])
        elif result["role"] in ("config", "schema", "doc"):
            scripts = False
            fence = None
            for line, raw in enumerate(text.splitlines(), 1):
                content = raw.strip()[:200]
                if path.name == "pyproject.toml":
                    if content.startswith("["):
                        scripts = content == "[project.scripts]"
                    elif scripts:
                        match = re.fullmatch(r'''[\w.-]+\s*=\s*["']([\w.]+):([\w.]+)["']''', content)
                        if match:
                            result["scripts"].append([".".join(match.groups()), line])
                if len(result["hints"]) >= 48:
                    continue
                if result["role"] == "doc":
                    if fence:
                        if content.startswith(fence) and not content.strip(fence[0]):
                            fence = None
                        continue
                    marker = re.match(r"^(?:`{3,}|~{3,})", content)
                    if marker:
                        fence = marker[0]
                        continue
                    if not re.match(r"^#{1,4}\s+", content) or PRIVATE.search(content):
                        continue
                    hint = redact_text(content.lstrip("# ")[:100], key)
                elif result["role"] == "schema":
                    match = re.match(r'"([\w.-]+)"\s*:', content)
                    if not match:
                        continue
                    hint = match[1]
                else:
                    match = re.match(r"(?:indent_style|indent_size|line-length|line_length|quote-style|"
                                     r"max_line_length|tab_width|end_of_line)\s*=\s*[\w\"'-]+$", content)
                    if not match:
                        continue
                    hint = match[0]
                result["hints"].append([hint, line])
    except (SyntaxError, RecursionError, UnicodeError, ValueError, OverflowError):
        result.update(parsed="unparsed", definitions=[], calls=[], bases=[], imports=[], assertions=[])
    if len(canonical(result).encode()) > MAX_FILE:
        result.update(parsed="limited", definitions=[], calls=[], bases=[], imports=[], assertions=[], scripts=[])
    return result


def inspect_symbol(root, relative, symbol, remaining, key):
    path = Path(relative)
    require(path.suffix == ".py", "Symbol inspection currently requires Python source")
    data, _ = read_file(root, relative, remaining)
    body = summarize(path, data, key)
    require(body and body["parsed"] == "ast", "Unable to inspect generated or unparsed source")
    local = symbol.removeprefix(body["module"] + ".")
    definitions = [{"name": name, "line": line, "end": end} for name, line, end, _ in body["definitions"]
                   if name == local or ("." not in local and name.split(".")[-1] == local)]
    references = sorted({node.lineno for node in ast.walk(ast.parse(data.decode("utf-8-sig")))
                         if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load)
                         and (getattr(node, "id", None) or getattr(node, "attr", None)) == local.split(".")[-1]})
    return {"kind": "source_symbol", "path": relative, "symbol": symbol, "sha256": digest(data),
            "bytes": len(data), "status": "FOUND" if definitions else "UNKNOWN",
            "definitions": definitions[:32], "references": references[:128],
            "partial": len(definitions) > 32 or len(references) > 128,
            "meaning": "Static definitions and same-name references in one file only"}


def _collect_git_cochanges(root, toplevel, head, previous, stop, *, max_commits=300):
    """Build a bounded file co-change companion graph from read-only local Git history."""
    if not head or toplevel is None:
        return {}, False
    if (previous.get("co_changes_commit") == head
            and isinstance(previous.get("co_changes"), dict)):
        return previous["co_changes"], True
    if stop - time.monotonic() <= 6:
        return {}, False
    try:
        rel_root = root.resolve().relative_to(toplevel.resolve()).as_posix()
    except (OSError, ValueError):
        return {}, False
    prefix = "" if rel_root in ("", ".") else rel_root + "/"
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    try:
        proc = subprocess.run(
            ["git", "--no-pager", "--no-replace-objects",
             "-c", "core.quotepath=false", "-c", "core.usegvfshelper=false", "-c", "core.gvfs=0",
             "log", "--no-show-signature", "--no-notes", "--first-parent", "-m",
             "--name-only", "--pretty=format:__COMMIT__%H",
             f"--max-count={max_commits}", "HEAD", "--", "."],
            cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}, False
    if proc.returncode != 0 and not proc.stdout:
        return {}, False
    raw = proc.stdout.decode("utf-8", "replace")
    exists_cache = {}

    def valid_rel(git_path):
        if prefix:
            if not git_path.startswith(prefix):
                return None
            rel = git_path[len(prefix):]
        else:
            rel = git_path
        if not rel:
            return None
        cached = exists_cache.get(rel)
        if cached is not None:
            return rel if cached else None
        ok = False
        try:
            if permitted(Path(rel)):
                candidate = checked_path(root, rel)
                ok = candidate.is_file() and not candidate.is_symlink()
        except (OSError, RuntimeErrorBase, ValueError):
            ok = False
        exists_cache[rel] = ok
        return rel if ok else None

    groups = []
    current = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("__COMMIT__"):
            if len(current) >= 2:
                groups.append(current)
            current = []
            continue
        rel = valid_rel(line)
        if rel:
            current.append(rel)
    if len(current) >= 2:
        groups.append(current)
    return compute_cooccurrence(
        groups, min_count=2, min_confidence=0.25, max_group_size=35,
        max_neighbors=6, max_items=1500, target_key="path",
    ), True


def scan(store, workspace, goal, max_files, max_bytes, stop, key, guard):
    root = Path(store.workspace(workspace)["root"])
    require(root.is_dir(), "Workspace root unavailable")
    counts = Counter(files=0, bytes=0, reused=0, limited=0)
    row = store.db.execute("SELECT body,updated_at FROM repo_indexes WHERE workspace=?", (workspace,)).fetchone()
    snapshot = json.loads(row["body"]) if row else {}
    cursor = snapshot.get("cursor", {}) if snapshot.get("format") == FORMAT else {}
    excluded = cursor.pop("excluded", {})
    known = {row["path"]: row for row in store.db.execute(
        "SELECT path,stamp,sha256,updated_at FROM repo_files WHERE workspace=? AND json_extract(body,'$.format')=?",
        (workspace, FORMAT))}
    pending = candidates(root, goal, stop, counts, guard, cursor)
    target = goal_terms(goal)
    selected = {p: sha for p, sha in snapshot.get("paths", {}).items() if p in known and known[p]["sha256"] == sha}
    updates, changed = [], []
    # Keep unchecked paths on timeout. Graph readers independently verify every
    # stamp before including a file, even while an index pass is incomplete.
    for index, relative in enumerate(list(known) + list(excluded)):
        if index % 128 == 0:
            guard()
        if time.monotonic() >= stop:
            counts["limited"] = 1
            break
        old = known.get(relative)
        fingerprint = old["stamp"] if old else excluded[relative]
        try:
            path = checked_path(root, relative)
            if role(path) and os.access(path, os.R_OK):
                if stamp(path.stat()) == fingerprint:
                    if old:
                        selected[relative] = old["sha256"]
                        counts["reused"] += 1
                    continue
                pending.add(relative)
        except (OSError, RuntimeErrorBase, RuntimeError):
            pass
        selected.pop(relative, None)
        excluded.pop(relative, None)
    pending.difference_update(selected, excluded)
    counts["candidates"] = len(pending)

    head = None
    from .discovery import _git_toplevel
    toplevel = _git_toplevel(root)
    if toplevel is not None and stop - time.monotonic() > 8:
        try:
            head = _git(root, "rev-parse", "--verify", "HEAD").decode().strip()
        except (RuntimeErrorBase, UnicodeError):
            pass
    co_changes, co_done = _collect_git_cochanges(root, toplevel, head, snapshot, stop)

    pending_terms = {rel: terms(rel) for rel in pending} if target and pending else {}
    path_idf, path_df_ratios = (
        term_doc_stats(target, list(pending_terms.values())) if pending_terms else ({}, {})
    )
    path_goal_scores = {
        rel: 6.0 * cooccurrence_score(
            target, pending_terms[rel], path_idf,
            header_terms=terms(Path(rel).stem), df_ratios=path_df_ratios,
        )
        for rel in pending_terms
    }
    scan_co_boost = {}
    if co_changes and path_goal_scores:
        for seed_rel, seed_score in sorted(path_goal_scores.items(), key=lambda p: -p[1])[:24]:
            if seed_score <= 0:
                break
            for comp in co_changes.get(seed_rel, ()):
                boost = min(24.0, 0.5 * seed_score * comp["confidence"])
                if boost > scan_co_boost.get(comp["path"], 0.0):
                    scan_co_boost[comp["path"]] = boost

    def priority(path):
        relative = path.as_posix()
        old = known.get(relative)
        kind = role(path)
        is_root = len(path.parts) == 1
        score = path_goal_scores.get(relative, 0.0) + scan_co_boost.get(relative, 0.0)
        if kind == "source":
            score += 5 if path.stem.lower() in ENTRY else 3
        elif kind == "test":
            score += 2
        elif is_root and (path.name.lower() in CONFIGS or path.stem.lower() in ("readme", "contributing")):
            score += 4
        if old is not None:
            score += 8
        return -score, old["updated_at"] if old else "", len(path.parts), relative

    saved_at = now()
    paths = sorted(map(Path, pending), key=priority) if time.monotonic() < stop else ()
    for path in paths:
        if counts["files"] >= max_files or time.monotonic() >= stop or counts["bytes"] >= max_bytes:
            break
        guard()
        relative = path.as_posix()
        remaining = max_bytes - counts["bytes"]
        try:
            if remaining < MAX_FILE and remaining < checked_path(root, relative).stat().st_size <= MAX_FILE:
                continue  # A smaller file may still fit. Retry this one next time.
            data, fingerprint = read_file(root, relative, remaining)
        except (OSError, RuntimeErrorBase, RuntimeError):
            pending.discard(relative)
            counts["unavailable"] += 1
            continue
        pending.discard(relative)
        counts["files"] += 1
        counts["bytes"] += len(data)
        sha = digest(data)
        body = None
        if relative in known and known[relative]["sha256"] == sha:
            cached = store.db.execute("SELECT body FROM repo_files WHERE workspace=? AND path=? AND sha256=?",
                                      (workspace, relative, sha)).fetchone()
            if cached and json.loads(cached[0]).get("format") == FORMAT:
                body = cached[0]
                counts["reused"] += 1
        if not body:
            summary = summarize(path, data, key)
            if not summary:
                counts["excluded"] += 1
                excluded[relative] = fingerprint
                continue
            body = canonical(summary)
            if relative in known:
                changed.append(relative)
        selected[relative] = sha
        updates.append((workspace, relative, sha, fingerprint, body, saved_at))
    cursor.update(pending=sorted(pending), excluded=excluded)
    counts["pending"] = len(pending)
    if pending or counts["remaining_dirs"]:
        counts["limited"] = 1
    revision = digest(canonical([workspace, FORMAT, selected]).encode())
    snapshot = {"format": FORMAT, "commit": head, "counts": dict(counts), "paths": selected,
                "changed": changed, "cursor": cursor,
                "co_changes": co_changes, "co_changes_commit": head if co_done else None}
    with store.transaction():
        guard()
        current = store.db.execute("SELECT updated_at FROM repo_indexes WHERE workspace=?", (workspace,)).fetchone()
        require((current and current[0]) == (row and row["updated_at"]), "A newer scan already updated this workspace")
        store.db.executemany("DELETE FROM repo_files WHERE workspace=? AND path=?",
                             ((workspace, p) for p in known.keys() - selected.keys()))
        store.db.executemany("INSERT OR REPLACE INTO repo_files VALUES (?,?,?,?,?,?)", updates)
        store.db.execute("INSERT OR REPLACE INTO repo_indexes VALUES (?,?,?,?)",
                         (workspace, revision, canonical(snapshot), saved_at))
    return {"kind": "repo_index", "revision": revision, "commit": head, "counts": dict(counts),
            "indexed": len(selected), "changed": len(changed), "partial": bool(counts["limited"] or counts["unavailable"])}
