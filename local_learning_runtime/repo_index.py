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

from . import repo_jvm, repo_swift
from .activity import activity_cooccurrences
from .core import RuntimeErrorBase, canonical, digest, now, require, workspace_file
from .history import _git
from .privacy import EMAIL, JWT, redact_text
from .ranking import (compute_cooccurrence, cooccurrence_score, merge_cooccurrence,
                      select_balanced_by_bucket, term_doc_stats)

FORMAT = 8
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
                     "androidmanifest.xml", "dockerfile", "makefile", "package.swift", "project.swift",
                     "workspace.swift", "podfile", "cmakelists.txt", ".swiftlint.yml", ".swift-format",
                     ".editorconfig", ".prettierrc", "ruff.toml", "tsconfig.json"))
CODE = frozenset((".py", ".kt", ".java", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".swift", ".cs",
                  ".h", ".c", ".cpp", ".cc", ".rb", ".m", ".mm", ".php", ".scala"))
ENTRY = frozenset(("main", "__main__", "index", "app", "server", "application", "mainactivity", "appdelegate"))
SOURCE_DIRS = frozenset(("src", "main", "kotlin", "java", "lib", "pkg", "app", "core", "cmd",
                         "internal", "sources", "source", "classes", "swift", "objc", "modules",
                         "packages", "commonmain", "androidmain"))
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
    if name in CONFIGS or name.endswith(".podspec"):
        return "config"
    if name.endswith(".schema.json"):
        return "schema"
    if path.suffix.lower() in (".md", ".rst", ".adoc"):
        return "doc"
    if path.suffix.lower() in CODE:
        test = any(
            p.lower() in ("tests", "test", "__tests__", "androidtest", "uitests", "unittests", "spec")
            or p.lower().endswith(("tests", "uitests", "unittests"))
            for p in path.parts[:-1]
        )
        if test or re.search(r"(^test_|_test$|\.test$|\.spec$|Tests?$)", path.stem):
            return "test"
        return "source"
    return None


def _allowed_github_norm(parts):
    """Allow declarative .github instruction/guideline Markdown only; block workflows/secrets."""
    low = [p.lower() for p in parts]
    if low[0] != ".github":
        return False
    if len(low) == 1:
        return True
    if low[1] in ("copilot-instructions.md", "contributing.md") and len(low) == 2:
        return True
    if low[1] in ("instructions", "guidelines"):
        if len(low) == 2:
            return True
        return all(not seg.startswith(".") for seg in low[2:]) and (low[-1].endswith(".md") or "." not in low[-1])
    return False


def permitted(path):
    relative = path.as_posix()
    if (path.drive or path.root or not path.parts or len(path.parts) > 32 or len(relative) > 400
            or not relative.isprintable() or "\\" in relative or EMAIL.search(relative) or JWT.search(relative)):
        return False
    gh_norm = _allowed_github_norm(path.parts)
    for idx, p in enumerate(path.parts):
        if p.lower() in IGNORED or PRIVATE.search(p):
            return False
        if p.startswith(".") and p not in CONFIGS and not (gh_norm and idx == 0):
            return False
        if p.lower().endswith((".egg-info", ".min.js", ".generated.cs", "_pb2.py", ".g.dart")):
            return False
    return True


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


def candidates(root, goal, stop, counts, guard, cursor, *, seed_dirs=()):
    """Resume a bounded directory pass, diving into seeded modules, goal and source subtrees first."""
    initial = cursor.pop("folders", None)
    if initial:
        queue = deque(initial)
    else:
        ordered = ["."]
        for d in seed_dirs:
            if d and d != "." and d not in ordered and (root / d).is_dir():
                ordered.append(d)
        queue = deque(ordered)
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
              "bases": [], "di_bindings": [], "assertions": [], "hints": [], "scripts": [], "dynamic": 0, "parsed": "metadata"}
    try:
        text = data.decode("utf-8-sig")
        if "\0" in text or re.search(r"(?i)(@generated|auto[- ]generated|generated .*do not edit)", text[:300]):
            return None
        low_suf = path.suffix.lower()
        if low_suf == ".py":
            tree = ast.parse(text)
            PythonSymbols(path, result).visit(tree)
            result["parsed"] = "ast"
        elif low_suf in (".kt", ".java"):
            repo_jvm.parse(text, result, kotlin=low_suf == ".kt")
        elif low_suf == ".swift" and result["role"] != "config":
            repo_swift.parse_swift(text, result)
        elif low_suf in (".m", ".mm", ".h") and result["role"] != "config":
            repo_swift.parse_objc(text, result)
        elif low_suf in (".ts", ".tsx", ".js", ".go", ".rs"):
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


def _read_small_text(root, relative, max_bytes=262144):
    try:
        path = checked_path(root, relative)
        if not path.is_file() or path.is_symlink() or path.stat().st_size > max_bytes:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except (OSError, RuntimeErrorBase, ValueError):
        return None


def _safe_subdir(root, rel_str):
    rel = re.sub(r"/+", "/", rel_str.strip().replace("\\", "/")).strip("/")
    if not rel or rel == ".":
        return None
    p = Path(rel)
    if not permitted(p):
        return None
    try:
        full = (root / p).resolve()
        if not full.is_relative_to(root.resolve()) or (root / p).is_symlink() or not full.is_dir():
            return None
        return p.as_posix()
    except (OSError, ValueError):
        return None


def _norm_mod_key(name):
    return re.sub(r"[^a-z0-9]", "", name.lower())


MAX_TOPOLOGY_MODULES = 1000
MAX_MODULE_DEPS = 64
_PUBLIC_SURFACE_FILES = ("consumer-rules.pro", "proguard-rules.pro", "index.d.ts", "module-info.java")
_PUBLIC_SURFACE_DIRS = ("api", "contracts", "contract", "public", "exported")


def _strip_slash_comments(text):
    """Strip // line comments outside string literals without altering URLs or quoted paths."""
    out = []
    for line in text.splitlines():
        quote = None
        escaped = False
        cut = len(line)
        for i, ch in enumerate(line):
            if escaped:
                escaped = False
                continue
            if ch == "\\" and quote is not None:
                escaped = True
                continue
            if quote is not None:
                if ch == quote:
                    quote = None
                continue
            if ch in ('"', "'"):
                quote = ch
                continue
            if ch == "/" and i + 1 < len(line) and line[i + 1] == "/":
                cut = i
                break
        out.append(line[:cut])
    return "\n".join(out)


def _detect_public_surface(root, rel_dir):
    """Detect generic exported/contract surface markers inside a module directory."""
    found = []
    mod_dir = root / rel_dir
    if not mod_dir.is_dir():
        return found
    for fname in _PUBLIC_SURFACE_FILES:
        cand = mod_dir / fname
        if cand.is_file() and not cand.is_symlink():
            found.append(fname)
    for dname in _PUBLIC_SURFACE_DIRS:
        cand = mod_dir / dname
        if cand.is_dir() and not cand.is_symlink():
            found.append(dname + "/")
    try:
        for entry in sorted(os.scandir(mod_dir), key=lambda e: e.name):
            if entry.is_file(follow_symlinks=False) and entry.name.endswith(".api"):
                found.append(entry.name)
                if len(found) >= 8:
                    break
    except OSError:
        pass
    return found[:8]


def _infer_module_layer(name, path, public_surface=(), in_degree=0, out_degree=0):
    """Assign a vendor-neutral architectural layer from module path tokens and DAG centrality."""
    tokens = {
        tok for tok in re.split(r"[^a-z0-9]+", (name + " " + path).lower())
        if tok
    }
    if tokens & {"test", "tests", "testing", "instrumentationtests", "androidtest", "flaky", "benchmark", "benchmarks", "baselineprofile"}:
        return "test"
    if tokens & {"contract", "contracts", "api", "facade", "interfaces", "schema", "schemas", "proto", "protos"}:
        return "contract"
    if tokens & {"sample", "samples", "demo", "tools", "plugin", "plugins", "buildsrc", "scripts", "docs", "doc", "coverage"}:
        return "support"
    if tokens & {"app", "apk", "application", "host", "shell", "cli", "server", "entrypoint", "launcher"}:
        return "app"
    if tokens & {"service", "services", "transport", "network", "networking", "http", "rpc", "client", "sdk", "data", "repository", "storage"}:
        return "service"
    if tokens & {"feature", "features", "ui", "ux", "screen", "screens", "view", "views", "widget", "widgets", "component", "components", "compose"}:
        return "feature"
    if tokens & {"core", "common", "shared", "base", "foundation", "util", "utils", "model", "models", "designsystem", "theme", "theming", "logging", "telemetry"}:
        return "core"
    if public_surface and in_degree >= 3:
        return "contract"
    if in_degree >= 4 and in_degree >= out_degree * 2:
        return "core"
    if out_degree >= 4 and in_degree == 0:
        return "app"
    return "domain"


def _discover_manifests(root, filenames, max_depth=2, *, stop_at_root=True):
    """Find manifest files at root or shallow non-ignored subdirectories (up to max_depth)."""
    found = []
    for fname in filenames:
        cand = root / fname
        if cand.is_file() and not cand.is_symlink() and permitted(Path(fname)):
            found.append((0, fname))
    if (found and stop_at_root) or max_depth <= 0:
        return found
    queue = deque([(root, "", 0)])
    visited = 0
    while queue and visited < 512:
        folder, rel_prefix, depth = queue.popleft()
        if depth >= max_depth:
            continue
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            visited += 1
            if visited >= 512:
                break
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
            name = entry.name
            if name.startswith(".") or name.lower() in IGNORED or PRIVATE.search(name):
                continue
            sub_rel = f"{rel_prefix}/{name}" if rel_prefix else name
            if not permitted(Path(sub_rel)):
                continue
            sub_path = folder / name
            for fname in filenames:
                mf_rel = f"{sub_rel}/{fname}"
                cand = sub_path / fname
                if cand.is_file() and not cand.is_symlink() and permitted(Path(mf_rel)):
                    found.append((depth + 1, mf_rel))
            if depth + 1 < max_depth:
                queue.append((sub_path, sub_rel, depth + 1))
    return found


def _parse_gradle_settings(root, manifest_rel):
    """Parse Gradle settings.gradle(.kts) resolving nested subproject directories."""
    text = _read_small_text(root, manifest_rel, max_bytes=524288)
    if not text:
        return []
    clean = _strip_slash_comments(text)
    manifest_dir = Path(manifest_rel).parent.as_posix()
    manifest_prefix = "" if manifest_dir in ("", ".") else manifest_dir + "/"
    overrides = {}
    for m in re.finditer(
        r'''project\(\s*["'](:[^"']+)["']\s*\)\.projectDir\s*=\s*(?:file|File)\(\s*(?:(?:rootDir|settingsDir)\s*,\s*)?["']([^"']+)["']\s*\)''',
        clean,
    ):
        overrides[m.group(1)] = m.group(2)
    seen_names = []
    seen_set = set()
    for inc in re.finditer(r"\binclude\s*(?:\(([^)]*)\)|([^\n;]+))", clean):
        chunk = inc.group(1) or inc.group(2) or ""
        for raw in re.findall(r'''["'](:?[A-Za-z0-9_.:/-]+)["']''', chunk):
            mod_name = raw if raw.startswith(":") else ":" + raw
            if mod_name not in seen_set:
                seen_set.add(mod_name)
                seen_names.append(mod_name)
    modules = []
    for mod_name in seen_names[:MAX_TOPOLOGY_MODULES]:
        raw_dir = overrides.get(mod_name, mod_name.lstrip(":").replace(":", "/"))
        if raw_dir.startswith("./"):
            raw_dir = raw_dir[2:]
        rel_dir = _safe_subdir(root, manifest_prefix + raw_dir)
        if not rel_dir:
            continue
        modules.append({
            "name": mod_name,
            "path": rel_dir,
            "manifest": manifest_rel,
            "deps": [],
            "api_deps": [],
            "test_deps": [],
            "public_surface": _detect_public_surface(root, rel_dir),
        })
    return modules


def _parse_gradle_build_deps(btxt, self_name, mod_by_norm):
    """Extract typed (api, implementation, test) inter-module dependencies from build.gradle(.kts)."""
    clean = _strip_slash_comments(btxt)
    api_deps, impl_deps, test_deps = [], [], []
    seen_api, seen_impl, seen_test = set(), set(), set()

    def record(dep, kind):
        if not dep or dep == self_name:
            return
        if kind == "test":
            if dep not in seen_test and len(test_deps) < MAX_MODULE_DEPS:
                seen_test.add(dep)
                test_deps.append(dep)
        elif kind == "api":
            if dep not in seen_api and len(api_deps) < MAX_MODULE_DEPS:
                seen_api.add(dep)
                api_deps.append(dep)
            if dep not in seen_impl and len(impl_deps) < MAX_MODULE_DEPS:
                seen_impl.add(dep)
                impl_deps.append(dep)
        else:
            if dep not in seen_impl and len(impl_deps) < MAX_MODULE_DEPS:
                seen_impl.add(dep)
                impl_deps.append(dep)

    def cfg_kind(cfg):
        low = (cfg or "").lower()
        if "test" in low:
            return "test"
        if low == "api" or low.endswith("api"):
            return "api"
        return "implementation"

    # Match single-line and multiline configuration calls: api(\n project(":a")\n) or implementation(projects.foo.bar)
    for m in re.finditer(
        r'''\b([A-Za-z][A-Za-z0-9_]*)\s*(?:\(\s*|\s+)project\(\s*(?:path\s*=\s*)?["'](:[^"']+)["']\s*\)''',
        clean,
        re.S,
    ):
        record(m.group(2), cfg_kind(m.group(1)))
    for m in re.finditer(
        r"\b([A-Za-z][A-Za-z0-9_]*)\s*(?:\(\s*|\s+)projects\.([a-zA-Z0-9_.]+)",
        clean,
        re.S,
    ):
        dep = mod_by_norm.get(_norm_mod_key(m.group(2)))
        if dep:
            record(dep, cfg_kind(m.group(1)))
    return impl_deps, api_deps, test_deps


def _discover_suffix_manifests(root, suffix, max_depth=3, max_entries=1024):
    """Find manifest files ending with `suffix` (e.g. `.podspec`) up to `max_depth`."""
    found = []
    queue = deque([(root, "", 0)])
    visited = 0
    low_suffix = suffix.lower()
    while queue and visited < max_entries:
        folder, rel_prefix, depth = queue.popleft()
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            visited += 1
            if visited >= max_entries:
                break
            if entry.is_symlink():
                continue
            name = entry.name
            if name.startswith(".") or name.lower() in IGNORED or PRIVATE.search(name):
                continue
            sub_rel = f"{rel_prefix}/{name}" if rel_prefix else name
            if not permitted(Path(sub_rel)):
                continue
            if entry.is_file(follow_symlinks=False) and name.lower().endswith(low_suffix):
                found.append((depth, sub_rel))
            elif entry.is_dir(follow_symlinks=False) and depth < max_depth:
                queue.append((folder / name, sub_rel, depth + 1))
    return found


def _extract_balanced(text, open_idx, open_ch="(", close_ch=")"):
    """Return (inner_text, close_idx) for balanced delimiters, skipping quoted strings."""
    depth = 0
    quote = None
    escaped = False
    n = len(text)
    for idx in range(open_idx, n):
        ch = text[idx]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[open_idx + 1:idx], idx
    return "", -1


def _glob_dir_prefix(glob_pattern):
    """Extract the concrete directory prefix before any wildcard or filename in a source glob."""
    norm = glob_pattern.strip().replace("\\", "/").lstrip("./")
    if not norm:
        return ""
    parts = []
    for seg in norm.split("/"):
        if not seg or any(ch in seg for ch in ("*", "?", "{", "}", "[")):
            break
        if "." in seg and seg.rsplit(".", 1)[-1].lower() in ("swift", "m", "mm", "h", "c", "cpp"):
            break
        parts.append(seg)
    return "/".join(parts)


def _extract_bracket_list(body, key_regex):
    m = re.search(key_regex, body)
    if not m:
        return ""
    open_idx = body.find("[", m.start())
    if open_idx < 0:
        return ""
    inner, _ = _extract_balanced(body, open_idx, "[", "]")
    return inner


def _disambiguate_manifest_modules(raw_mods):
    """Namespace colliding module names across different manifests and resolve deps intra-manifest first."""
    name_counts = Counter(rec["name"] for rec in raw_mods)
    by_manifest_norm = {}
    by_global_norm = {}
    for rec in raw_mods:
        orig_name = rec["name"]
        if name_counts[orig_name] > 1:
            mf_dir = Path(rec["manifest"]).parent.as_posix()
            prefix = mf_dir if mf_dir not in ("", ".") else rec["path"]
            rec["name"] = f"{prefix}:{orig_name}"
        rec["_orig_name"] = orig_name
        norm_orig = _norm_mod_key(orig_name)
        by_manifest_norm[(rec["manifest"], norm_orig)] = rec["name"]
        if name_counts[orig_name] == 1:
            by_global_norm[norm_orig] = rec["name"]
    for rec in raw_mods:
        is_test = rec.pop("_is_test", False)
        rec.pop("_orig_name", None)
        resolved = []
        for dep in rec.pop("_raw_deps", ()):
            norm_dep = _norm_mod_key(dep)
            target = by_manifest_norm.get((rec["manifest"], norm_dep)) or by_global_norm.get(norm_dep)
            if target and target != rec["name"] and target not in resolved:
                resolved.append(target)
        if is_test:
            rec["test_deps"] = resolved[:MAX_MODULE_DEPS]
        else:
            rec["deps"] = resolved[:MAX_MODULE_DEPS]
    return raw_mods


def _parse_swift_package_manifests(root):
    """Parse SwiftPM Package.swift targets and inter-target dependency edges."""
    candidates = _discover_manifests(root, ("Package.swift",), max_depth=2, stop_at_root=False)
    if not candidates:
        return [], []
    raw_mods = []
    used_manifests = []
    seen_keys = set()
    for _, mf_rel in candidates[:32]:
        text = _read_small_text(root, mf_rel, max_bytes=524288)
        if not text:
            continue
        clean = _strip_slash_comments(text)
        mf_dir = Path(mf_rel).parent.as_posix()
        mf_prefix = "" if mf_dir in ("", ".") else mf_dir + "/"
        found_in_mf = False
        target_rx = re.compile(r"\.(target|executableTarget|testTarget|macro|systemLibrary)\s*\(")
        scan_pos = 0
        while scan_pos < len(clean):
            m = target_rx.search(clean, scan_pos)
            if not m:
                break
            t_kind = m.group(1)
            open_idx = clean.find("(", m.start())
            if open_idx < 0:
                break
            body, close_idx = _extract_balanced(clean, open_idx, "(", ")")
            if close_idx < 0:
                break
            scan_pos = close_idx + 1
            if not body:
                continue
            nm = re.search(r'\bname\s*:\s*"([^"]+)"', body)
            if not nm:
                continue
            t_name = nm.group(1).strip()
            if not t_name:
                continue
            pm = re.search(r'\bpath\s*:\s*"([^"]+)"', body)
            is_test = t_kind == "testTarget"
            dir_cands = []
            if pm:
                raw_p = pm.group(1).strip().lstrip("./")
                if not raw_p:
                    dir_cands.append(mf_dir if mf_dir not in ("", ".") else ".")
                else:
                    dir_cands.append(mf_prefix + raw_p)
            else:
                default_parent = "Tests" if is_test else "Sources"
                dir_cands.extend([
                    f"{mf_prefix}{default_parent}/{t_name}",
                    f"{mf_prefix}{t_name}",
                    f"{mf_prefix}Source/{t_name}",
                    f"{mf_prefix}{default_parent}",
                ])
            rel_dir = None
            for cand in dir_cands:
                if cand == ".":
                    rel_dir = "."
                    break
                rel_dir = _safe_subdir(root, cand)
                if rel_dir:
                    break
            if not rel_dir:
                continue
            dedup_key = (mf_rel, t_name, rel_dir)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            dep_chunk = _extract_bracket_list(body, r"\bdependencies\s*:\s*\[")
            raw_deps = []
            if dep_chunk:
                for dm in re.finditer(
                    r'(?:\.(?:target|byName|product)\s*\([^)]*\bname\s*:\s*"([^"]+)"|^\s*"([^"]+)"|,\s*"([^"]+)")',
                    dep_chunk,
                    re.M,
                ):
                    dep_name = dm.group(1) or dm.group(2) or dm.group(3)
                    if dep_name and dep_name not in raw_deps:
                        raw_deps.append(dep_name)
            raw_mods.append({
                "name": t_name,
                "path": rel_dir,
                "manifest": mf_rel,
                "deps": [],
                "api_deps": [],
                "test_deps": [],
                "public_surface": _detect_public_surface(root, rel_dir) if rel_dir != "." else [],
                "_raw_deps": raw_deps,
                "_is_test": is_test,
            })
            found_in_mf = True
            if len(raw_mods) >= MAX_TOPOLOGY_MODULES:
                break
        if found_in_mf:
            used_manifests.append(mf_rel)
    if not raw_mods:
        return [], []
    return _disambiguate_manifest_modules(raw_mods), used_manifests


def _parse_tuist_project_manifests(root):
    """Parse Tuist Project.swift target definitions and inter-target dependency edges."""
    candidates = _discover_manifests(root, ("Project.swift",), max_depth=2, stop_at_root=False)
    if not candidates:
        return [], []
    raw_mods = []
    used_manifests = []
    seen_keys = set()
    for _, mf_rel in candidates[:64]:
        text = _read_small_text(root, mf_rel, max_bytes=524288)
        if not text:
            continue
        clean = _strip_slash_comments(text)
        mf_dir = Path(mf_rel).parent.as_posix()
        mf_prefix = "" if mf_dir in ("", ".") else mf_dir + "/"
        found_in_mf = False
        tuist_target_rx = re.compile(r"(?:\bTarget(?:\s*\.\s*target)?|\.target)\s*\(")
        scan_pos = 0
        while scan_pos < len(clean):
            m = tuist_target_rx.search(clean, scan_pos)
            if not m:
                break
            open_idx = clean.find("(", m.start())
            if open_idx < 0:
                break
            body, close_idx = _extract_balanced(clean, open_idx, "(", ")")
            if close_idx < 0:
                break
            scan_pos = close_idx + 1
            if not body:
                continue
            # Distinguish real Tuist Target declarations from TargetDependency `.target(name: ...)` entries.
            if not any(k in body for k in ("product:", "sources:", "destinations:", "platform:", "bundleId:")):
                continue
            nm = re.search(r'\bname\s*:\s*"([^"]+)"', body)
            if not nm:
                continue
            t_name = nm.group(1).strip()
            if not t_name:
                continue
            pm = re.search(r"\bproduct\s*:\s*\.([A-Za-z0-9_]+)", body)
            product = pm.group(1).lower() if pm else ""
            is_test = "test" in product or t_name.lower().endswith(("tests", "uitests"))
            dir_cands = []
            src_arr = _extract_bracket_list(body, r"\bsources\s*:\s*\[")
            if src_arr:
                for sm in re.findall(r'"([^"]+)"', src_arr)[:4]:
                    pref = _glob_dir_prefix(sm)
                    if pref:
                        dir_cands.append(mf_prefix + pref)
            else:
                sm = re.search(r'\bsources\s*:\s*"([^"]+)"', body)
                if sm:
                    pref = _glob_dir_prefix(sm.group(1))
                    if pref:
                        dir_cands.append(mf_prefix + pref)
            dir_cands.extend([
                f"{mf_prefix}{t_name}",
                f"{mf_prefix}Sources/{t_name}",
                f"{mf_prefix}Tests/{t_name}" if is_test else f"{mf_prefix}Source/{t_name}",
            ])
            rel_dir = None
            for cand in dir_cands:
                rel_dir = _safe_subdir(root, cand)
                if rel_dir:
                    break
            if not rel_dir:
                continue
            dedup_key = (mf_rel, t_name, rel_dir)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            dep_chunk = _extract_bracket_list(body, r"\bdependencies\s*:\s*\[")
            raw_deps = []
            if dep_chunk:
                for dm in re.finditer(
                    r'\.(?:target\s*\(\s*name\s*:\s*"([^"]+)"|project\s*\(\s*target\s*:\s*"([^"]+)")',
                    dep_chunk,
                ):
                    dep_name = dm.group(1) or dm.group(2)
                    if dep_name and dep_name not in raw_deps:
                        raw_deps.append(dep_name)
            raw_mods.append({
                "name": t_name,
                "path": rel_dir,
                "manifest": mf_rel,
                "deps": [],
                "api_deps": [],
                "test_deps": [],
                "public_surface": _detect_public_surface(root, rel_dir),
                "_raw_deps": raw_deps,
                "_is_test": is_test,
            })
            found_in_mf = True
            if len(raw_mods) >= MAX_TOPOLOGY_MODULES:
                break
        if found_in_mf:
            used_manifests.append(mf_rel)
    if not raw_mods:
        return [], []
    return _disambiguate_manifest_modules(raw_mods), used_manifests


def _parse_podspec_manifests(root):
    """Parse CocoaPods *.podspec files to map pod modules and intra-repo pod dependencies."""
    candidates = _discover_suffix_manifests(root, ".podspec", max_depth=3)
    if not candidates:
        return [], []
    raw_mods = []
    used_manifests = []
    seen_keys = set()
    for _, mf_rel in candidates[:256]:
        text = _read_small_text(root, mf_rel, max_bytes=131072)
        if not text:
            continue
        nm = re.search(r"""\.\s*name\s*=\s*['"]([^'"]+)['"]""", text)
        pod_name = nm.group(1).strip() if nm else Path(mf_rel).stem
        if not pod_name:
            continue
        mf_parent = Path(mf_rel).parent
        parent_rel = "" if mf_parent.as_posix() in ("", ".") else mf_parent.as_posix() + "/"
        grand_rel = ""
        if mf_parent.parent.as_posix() not in ("", "."):
            grand_rel = mf_parent.parent.as_posix() + "/"
        elif mf_parent.as_posix() not in ("", "."):
            grand_rel = ""

        dir_cands = []
        for sm in re.finditer(r"""\.\s*source_files\s*=\s*(?:\[([^\]]+)\]|['"]([^'"]+)['"])""", text):
            raw_globs = re.findall(r"""['"]([^'"]+)['"]""", sm.group(1)) if sm.group(1) else [sm.group(2)]
            for g in raw_globs[:3]:
                pref = _glob_dir_prefix(g)
                if pref:
                    dir_cands.append(parent_rel + pref)
                    if mf_parent.as_posix() not in ("", "."):
                        dir_cands.append(grand_rel + pref)
        dir_cands.extend([
            f"{parent_rel}{pod_name}",
            f"{grand_rel}{pod_name}" if mf_parent.as_posix() not in ("", ".") else pod_name,
            f"{parent_rel}Sources/{pod_name}",
            f"{grand_rel}Sources/{pod_name}" if mf_parent.as_posix() not in ("", ".") else f"Sources/{pod_name}",
        ])
        if mf_parent.as_posix() not in ("", ".") and "template" not in mf_parent.name.lower() and "podspec" not in mf_parent.name.lower():
            dir_cands.append(mf_parent.as_posix())
        rel_dir = None
        for cand in dir_cands:
            rel_dir = _safe_subdir(root, cand)
            if rel_dir:
                break
        if not rel_dir:
            continue
        dedup_key = (pod_name, rel_dir)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        raw_deps = []
        for dm in re.finditer(r"""\.\s*dependency\s+['"]([^'"/]+)(?:/[^'"]*)?['"]""", text):
            dep = dm.group(1).strip()
            if dep and dep != pod_name and dep not in raw_deps:
                raw_deps.append(dep)
        raw_mods.append({
            "name": pod_name,
            "path": rel_dir,
            "manifest": mf_rel,
            "deps": [],
            "api_deps": [],
            "test_deps": [],
            "public_surface": _detect_public_surface(root, rel_dir),
            "_raw_deps": raw_deps,
        })
        used_manifests.append(mf_rel)
        if len(raw_mods) >= MAX_TOPOLOGY_MODULES:
            break
    if not raw_mods:
        return [], []
    return _disambiguate_manifest_modules(raw_mods), used_manifests


def _finalize_topology_layers(modules):
    """Refine module layers with DAG in-degree / out-degree across declared modules."""
    known = {m["name"] for m in modules}
    in_deg, out_deg = Counter(), Counter()
    for m in modules:
        for d in m.get("deps", ()):
            if d in known and d != m["name"]:
                out_deg[m["name"]] += 1
                in_deg[d] += 1
    for m in modules:
        m["layer"] = _infer_module_layer(
            m["name"], m["path"], m.get("public_surface", ()),
            in_degree=in_deg[m["name"]], out_degree=out_deg[m["name"]],
        )
    return modules


def extract_topology(root):
    """Read declarative workspace/build manifests (root or nested) to map full module DAG and export files."""
    root = Path(root).resolve()
    manifests, modules, export_files = [], [], []
    kind = "directory"
    marker_names = ("gradle/libs.versions.toml", "CMakeLists.txt", "INTEGRATION_GUIDE.md",
                    "README.md", "STRINGS.md", "DESIGN.md", "AGENTS.md", "CLAUDE.md")
    for marker in marker_names:
        if (root / marker).is_file() and not (root / marker).is_symlink() and permitted(Path(marker)):
            export_files.append(marker)

    # 1. Gradle multi-module workspace (root or nested up to depth 2, e.g. android/settings.gradle.kts)
    gradle_candidates = _discover_manifests(root, ("settings.gradle.kts", "settings.gradle"), max_depth=2)
    best_gradle = None
    for depth, mf_rel in gradle_candidates:
        parsed_mods = _parse_gradle_settings(root, mf_rel)
        if not parsed_mods:
            continue
        score = (depth, -len(parsed_mods), mf_rel)
        if best_gradle is None or score < best_gradle[0]:
            best_gradle = (score, mf_rel, parsed_mods)
    if best_gradle is not None:
        _, mf_rel, modules = best_gradle
        kind = "gradle"
        manifests.append(mf_rel)
        mf_dir = Path(mf_rel).parent.as_posix()
        if mf_dir not in ("", "."):
            for marker in ("gradle/libs.versions.toml", "README.md", "DESIGN.md", "AGENTS.md"):
                nested_marker = f"{mf_dir}/{marker}"
                if (nested_marker not in export_files and (root / nested_marker).is_file()
                        and not (root / nested_marker).is_symlink() and permitted(Path(nested_marker))):
                    export_files.append(nested_marker)
        mod_by_norm = {_norm_mod_key(rec["name"]): rec["name"] for rec in modules}
        for rec in modules:
            for bf in ("build.gradle.kts", "build.gradle"):
                btxt = _read_small_text(root, rec["path"] + "/" + bf, max_bytes=131072)
                if not btxt:
                    continue
                impl_deps, api_deps, test_deps = _parse_gradle_build_deps(btxt, rec["name"], mod_by_norm)
                rec["deps"] = impl_deps
                rec["api_deps"] = api_deps
                rec["test_deps"] = test_deps
                break

    # 2. Cargo workspace (Cargo.toml, root or depth 1)
    if not modules:
        for _, mf_rel in _discover_manifests(root, ("Cargo.toml",), max_depth=1):
            text = _read_small_text(root, mf_rel)
            if not text or "[workspace]" not in text:
                continue
            mf_dir = Path(mf_rel).parent.as_posix()
            mf_prefix = "" if mf_dir in ("", ".") else mf_dir + "/"
            m = re.search(r"members\s*=\s*\[([^\]]*)\]", text, re.S)
            if not m:
                continue
            found_mods = []
            base_dir = root if not mf_prefix else (root / mf_dir)
            for pat in re.findall(r'''["']([^"']+)["']''', m.group(1))[:128]:
                candidates_dirs = (
                    [p.relative_to(root).as_posix() for p in sorted(base_dir.glob(pat)) if p.is_dir()]
                    if "*" in pat else [mf_prefix + pat]
                )
                for d in candidates_dirs[:64]:
                    rel = _safe_subdir(root, d)
                    if rel:
                        found_mods.append({
                            "name": rel, "path": rel, "manifest": mf_rel,
                            "deps": [], "api_deps": [], "test_deps": [],
                            "public_surface": _detect_public_surface(root, rel),
                        })
            if found_mods:
                kind = "cargo"
                manifests.append(mf_rel)
                modules = found_mods[:MAX_TOPOLOGY_MODULES]
                break

    # 3. Node / TypeScript workspaces (package.json, root or depth 1)
    if not modules:
        for _, mf_rel in _discover_manifests(root, ("package.json",), max_depth=1):
            text = _read_small_text(root, mf_rel)
            if not text:
                continue
            try:
                pkg = json.loads(text)
            except ValueError:
                continue
            ws = pkg.get("workspaces")
            pats = ws if isinstance(ws, list) else (ws.get("packages", []) if isinstance(ws, dict) else [])
            if not pats:
                continue
            mf_dir = Path(mf_rel).parent.as_posix()
            mf_prefix = "" if mf_dir in ("", ".") else mf_dir + "/"
            base_dir = root if not mf_prefix else (root / mf_dir)
            found_mods = []
            pkg_name_to_mod = {}
            for pat in pats[:64]:
                if not isinstance(pat, str) or pat.startswith("!"):
                    continue
                hits = ([p.relative_to(root).as_posix() for p in sorted(base_dir.glob(pat)) if p.is_dir()]
                        if "*" in pat else [mf_prefix + pat])
                for d in hits[:64]:
                    rel = _safe_subdir(root, d)
                    if rel:
                        rec = {
                            "name": rel, "path": rel, "manifest": mf_rel,
                            "deps": [], "api_deps": [], "test_deps": [],
                            "public_surface": _detect_public_surface(root, rel),
                        }
                        found_mods.append(rec)
                        sub_txt = _read_small_text(root, rel + "/package.json", max_bytes=65536)
                        if sub_txt:
                            try:
                                sp = json.loads(sub_txt)
                                if isinstance(sp.get("name"), str) and sp["name"]:
                                    pkg_name_to_mod[sp["name"]] = rel
                                rec["_raw_deps"] = list((sp.get("dependencies") or {}).keys())
                                rec["_raw_dev"] = list((sp.get("devDependencies") or {}).keys())
                            except ValueError:
                                pass
            if found_mods:
                kind = "npm"
                manifests.append(mf_rel)
                for rec in found_mods:
                    rec["deps"] = [pkg_name_to_mod[d] for d in rec.pop("_raw_deps", ())
                                   if d in pkg_name_to_mod and pkg_name_to_mod[d] != rec["name"]][:MAX_MODULE_DEPS]
                    rec["test_deps"] = [pkg_name_to_mod[d] for d in rec.pop("_raw_dev", ())
                                        if d in pkg_name_to_mod and pkg_name_to_mod[d] != rec["name"]][:MAX_MODULE_DEPS]
                modules = found_mods[:MAX_TOPOLOGY_MODULES]
                break

    # 4. Go workspace (go.work, root or depth 1)
    if not modules:
        for _, mf_rel in _discover_manifests(root, ("go.work",), max_depth=1):
            text = _read_small_text(root, mf_rel)
            if not text:
                continue
            mf_dir = Path(mf_rel).parent.as_posix()
            mf_prefix = "" if mf_dir in ("", ".") else mf_dir + "/"
            found_mods = []
            for m in re.finditer(r"(?:^|\s)\./([A-Za-z0-9_./-]+)", text):
                rel = _safe_subdir(root, mf_prefix + m.group(1))
                if rel:
                    found_mods.append({
                        "name": rel, "path": rel, "manifest": mf_rel,
                        "deps": [], "api_deps": [], "test_deps": [],
                        "public_surface": _detect_public_surface(root, rel),
                    })
            if found_mods:
                kind = "go"
                manifests.append(mf_rel)
                modules = found_mods[:MAX_TOPOLOGY_MODULES]
                break

    # 5. Swift / Apple workspaces (SwiftPM Package.swift, Tuist Project.swift, CocoaPods *.podspec)
    if not modules:
        swift_candidates = []
        for sw_kind, parser_fn in (
            ("tuist", _parse_tuist_project_manifests),
            ("swiftpm", _parse_swift_package_manifests),
            ("cocoapods", _parse_podspec_manifests),
        ):
            sw_mods, sw_mfs = parser_fn(root)
            if sw_mods:
                swift_candidates.append((len(sw_mods), sw_kind, sw_mods, sw_mfs))
        if swift_candidates:
            swift_candidates.sort(key=lambda item: (-item[0], item[1]))
            _, kind, modules, sw_mfs = swift_candidates[0]
            manifests.extend(sw_mfs[:8])

    # 6. Directory-level L1 fallback (works for Python, non-manifest repos, and docs trees)
    if not modules:
        try:
            for entry in sorted(os.scandir(root), key=lambda e: e.name):
                if entry.is_dir(follow_symlinks=False) and not entry.is_symlink():
                    rel = _safe_subdir(root, entry.name)
                    if rel:
                        modules.append({
                            "name": rel, "path": rel, "manifest": "",
                            "deps": [], "api_deps": [], "test_deps": [],
                            "public_surface": _detect_public_surface(root, rel),
                        })
        except OSError:
            pass
        if (root / "pyproject.toml").is_file():
            manifests.append("pyproject.toml")

    _finalize_topology_layers(modules)
    return {"kind": kind, "manifests": manifests[:8], "modules": modules[:MAX_TOPOLOGY_MODULES],
            "export_files": export_files[:16]}


def _module_matcher(topology):
    """Map any relative path to its deepest declared module path, or its top 2 directory segments."""
    mod_paths = sorted((m["path"] for m in topology.get("modules", ())), key=len, reverse=True)

    def owner(relative):
        for mp in mod_paths:
            if relative == mp or relative.startswith(mp + "/"):
                return mp
        parts = Path(relative).parts
        if len(parts) <= 1:
            return "."
        return "/".join(parts[:min(2, len(parts) - 1)])

    return owner


def _rank_topology_modules(topology, target):
    """Score declared workspace modules against goal terms using IDF + co-occurrence."""
    mods = topology.get("modules", ())
    if not mods or not target:
        return {}
    mod_terms = [terms(m["name"] + " " + m["path"]) for m in mods]
    idf, ratios = term_doc_stats(target, mod_terms)
    scores = {}
    for mod, m_terms in zip(mods, mod_terms):
        score = cooccurrence_score(
            target, m_terms, idf,
            header_terms=terms(mod["name"].split(":")[-1].split("/")[-1]),
            df_ratios=ratios,
        )
        if score > 0:
            scores[mod["path"]] = score
    return scores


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
    target = goal_terms(goal)
    topology = extract_topology(root)
    mod_scores = _rank_topology_modules(topology, target)
    seed_dirs = [p for p, _ in sorted(mod_scores.items(), key=lambda x: (-x[1], x[0]))[:16]]
    pending = candidates(root, goal, stop, counts, guard, cursor, seed_dirs=seed_dirs)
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
    act_co = activity_cooccurrences(store, workspace)
    combined_co = merge_cooccurrence(("git", co_changes), ("activity", act_co)) if (co_changes or act_co) else {}
    bucket_of = _module_matcher(topology)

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
    if combined_co and path_goal_scores:
        for seed_rel, seed_score in sorted(path_goal_scores.items(), key=lambda p: -p[1])[:24]:
            if seed_score <= 0:
                break
            for comp in combined_co.get(seed_rel, ()):
                boost = min(24.0, 0.5 * seed_score * comp["confidence"])
                if boost > scan_co_boost.get(comp["path"], 0.0):
                    scan_co_boost[comp["path"]] = boost

    def priority(path):
        relative = path.as_posix()
        old = known.get(relative)
        kind = role(path)
        is_root = len(path.parts) == 1
        mod_boost = 4.0 * mod_scores.get(bucket_of(relative), 0.0) if mod_scores else 0.0
        score = path_goal_scores.get(relative, 0.0) + scan_co_boost.get(relative, 0.0) + mod_boost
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
    ordered_paths = sorted(map(Path, pending), key=priority) if time.monotonic() < stop else []
    paths = (
        select_balanced_by_bucket(
            ordered_paths, lambda p: bucket_of(p.as_posix()),
            max_files * 2, soft_cap_ratio=0.14, min_bucket_cap=20,
        )
        if len(ordered_paths) > max_files else ordered_paths
    )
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
                "changed": changed, "cursor": cursor, "topology": topology,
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
    if len(selected) <= 1500:
        from .repo_full_graph import materialize_graph
        from .repo_norms import sync_repo_norms
        materialize_graph(store, workspace, topology=topology)
        sync_repo_norms(store, workspace, root=root, key=key)
    return {"kind": "repo_index", "revision": revision, "commit": head, "counts": dict(counts),
            "indexed": len(selected), "changed": len(changed), "partial": bool(counts["limited"] or counts["unavailable"])}


def scan_scope(store, workspace, scope, *, goal="", max_files=60,
               max_bytes=4 * 1024 * 1024, max_seconds=8, key=None):
    """On-demand bounded incremental scan for one workspace-relative file or directory prefix."""
    require(isinstance(scope, str) and 0 < len(scope.strip()) <= 400, "Scope must be a bounded relative path")
    clean = scope.strip().strip("/").replace("\\", "/")
    rel_scope = Path(clean)
    require(permitted(rel_scope), "Excluded or invalid drilldown scope")
    root = Path(store.workspace(workspace)["root"]).resolve()
    require(root.is_dir(), "Workspace root unavailable")
    raw_anchor = root / clean
    require(not raw_anchor.is_symlink() and raw_anchor.exists(), "Drilldown scope does not exist")
    anchor = raw_anchor.resolve()
    require(anchor == raw_anchor and anchor.is_relative_to(root) and (anchor.is_file() or anchor.is_dir()),
            "Source links or out-of-workspace scopes are excluded")

    from .learning import load_policy, privacy_key
    load_policy(store, workspace)
    key = key or privacy_key(store)
    stop = time.monotonic() + max_seconds
    row = store.db.execute("SELECT body,updated_at FROM repo_indexes WHERE workspace=?", (workspace,)).fetchone()
    snapshot = json.loads(row["body"]) if row else {"format": FORMAT, "commit": None, "counts": {},
                                                    "paths": {}, "changed": [], "cursor": {}}
    known = {r["path"]: r for r in store.db.execute(
        "SELECT path,stamp,sha256,updated_at FROM repo_files WHERE workspace=? AND json_extract(body,'$.format')=?",
        (workspace, FORMAT))}
    selected = {p: sha for p, sha in snapshot.get("paths", {}).items() if p in known and known[p]["sha256"] == sha}

    discovered = set()
    if anchor.is_file():
        if role(rel_scope):
            discovered.add(clean)
    else:
        queue = deque([clean])
        entries = 0
        while queue and entries < 4000 and time.monotonic() < stop:
            rel_dir = queue.popleft()
            folder = root / rel_dir
            try:
                if folder.resolve() != folder:
                    continue
                with os.scandir(folder) as listing:
                    for entry in listing:
                        entries += 1
                        if entries >= 4000 or time.monotonic() >= stop:
                            break
                        rel = Path(entry.path).relative_to(root)
                        if not permitted(rel) or entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if not _dir_deferred(rel):
                                queue.appendleft(rel.as_posix())
                            else:
                                queue.append(rel.as_posix())
                        elif role(rel) and entry.is_file(follow_symlinks=False):
                            discovered.add(rel.as_posix())
            except (OSError, RuntimeError):
                continue

    target = goal_terms(goal)
    to_parse = []
    reused = 0
    for rel in sorted(discovered):
        old = known.get(rel)
        try:
            p = checked_path(root, rel)
            if old and stamp(p.stat()) == old["stamp"]:
                selected[rel] = old["sha256"]
                reused += 1
                continue
        except (OSError, RuntimeErrorBase, RuntimeError):
            continue
        to_parse.append(Path(rel))

    if target and to_parse:
        p_terms = {p.as_posix(): terms(p.as_posix()) for p in to_parse}
        idf, ratios = term_doc_stats(target, list(p_terms.values()))
        to_parse.sort(key=lambda p: (
            -cooccurrence_score(target, p_terms[p.as_posix()], idf, header_terms=terms(p.stem), df_ratios=ratios),
            role(p) != "source", len(p.parts), p.as_posix(),
        ))
    else:
        to_parse.sort(key=lambda p: (role(p) != "source", len(p.parts), p.as_posix()))

    saved_at = now()
    updates, new_count, used_bytes = [], 0, 0
    for p in to_parse:
        if new_count >= max_files or used_bytes >= max_bytes or time.monotonic() >= stop:
            break
        rel = p.as_posix()
        try:
            data, fp = read_file(root, rel, max_bytes - used_bytes)
        except (OSError, RuntimeErrorBase, RuntimeError):
            continue
        sha = digest(data)
        summary = summarize(p, data, key)
        if not summary:
            continue
        selected[rel] = sha
        updates.append((workspace, rel, sha, fp, canonical(summary), saved_at))
        new_count += 1
        used_bytes += len(data)

    if updates or selected != snapshot.get("paths"):
        topology = snapshot.get("topology") or extract_topology(root)
        revision = digest(canonical([workspace, FORMAT, selected]).encode())
        new_snap = dict(snapshot, format=FORMAT, paths=selected, topology=topology)
        with store.transaction():
            store.db.executemany("INSERT OR REPLACE INTO repo_files VALUES (?,?,?,?,?,?)", updates)
            store.db.execute("INSERT OR REPLACE INTO repo_indexes VALUES (?,?,?,?)",
                             (workspace, revision, canonical(new_snap), saved_at))
        if len(selected) <= 1500:
            from .repo_full_graph import materialize_graph
            materialize_graph(store, workspace, topology=topology)
    in_scope = sum(1 for p in selected if p == clean or p.startswith(clean + "/"))
    return {"scope": clean, "indexed_new": new_count, "reused": reused, "total_in_scope": in_scope}
