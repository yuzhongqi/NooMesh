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
from .activity import activity_cooccurrences
from .core import RuntimeErrorBase, canonical, digest, now, require, workspace_file
from .history import _git
from .privacy import EMAIL, JWT, redact_text
from .ranking import (compute_cooccurrence, cooccurrence_score, merge_cooccurrence,
                      select_balanced_by_bucket, term_doc_stats)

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


def _read_small_text(root, relative, max_bytes=262144):
    try:
        path = checked_path(root, relative)
        if not path.is_file() or path.is_symlink() or path.stat().st_size > max_bytes:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except (OSError, RuntimeErrorBase, ValueError):
        return None


def _safe_subdir(root, rel_str):
    rel = rel_str.strip().strip("/").replace("\\", "/")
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


def extract_topology(root):
    """Read tiny declarative workspace/build manifests first to map L1 modules and export files."""
    manifests, modules, export_files = [], [], []
    kind = "directory"
    for marker in ("gradle/libs.versions.toml", "CMakeLists.txt", "INTEGRATION_GUIDE.md",
                   "README.md", "STRINGS.md", "DESIGN.md"):
        if (root / marker).is_file() and not (root / marker).is_symlink() and permitted(Path(marker)):
            export_files.append(marker)

    # 1. Gradle multi-module workspace (settings.gradle.kts / settings.gradle)
    gradle_name = next((n for n in ("settings.gradle.kts", "settings.gradle") if (root / n).is_file()), None)
    if gradle_name:
        text = _read_small_text(root, gradle_name)
        if text:
            kind = "gradle"
            manifests.append(gradle_name)
            overrides = {}
            for m in re.finditer(
                r'''project\(\s*["'](:[^"']+)["']\s*\)\.projectDir\s*=\s*(?:file|File)\(\s*(?:rootDir\s*,\s*)?["']([^"']+)["']\s*\)''',
                text,
            ):
                overrides[m.group(1)] = m.group(2)
            seen_names = []
            for inc in re.finditer(r"\binclude\s*(?:\(([^)]*)\)|([^\n;]+))", text):
                chunk = inc.group(1) or inc.group(2) or ""
                for raw in re.findall(r'''["'](:?[A-Za-z0-9_.:/-]+)["']''', chunk):
                    mod_name = raw if raw.startswith(":") else ":" + raw
                    if mod_name not in seen_names:
                        seen_names.append(mod_name)
            mod_by_norm = {}
            for mod_name in seen_names[:160]:
                raw_dir = overrides.get(mod_name, mod_name.lstrip(":").replace(":", "/"))
                rel_dir = _safe_subdir(root, raw_dir)
                if not rel_dir:
                    continue
                rec = {"name": mod_name, "path": rel_dir, "deps": []}
                modules.append(rec)
                mod_by_norm[_norm_mod_key(mod_name)] = mod_name
            # Parse bounded inter-module dependencies from build.gradle(.kts)
            for rec in modules[:80]:
                for bf in ("build.gradle.kts", "build.gradle"):
                    btxt = _read_small_text(root, rec["path"] + "/" + bf, max_bytes=65536)
                    if not btxt:
                        continue
                    deps = []
                    for dm in re.finditer(r'''project\(\s*["'](:[^"']+)["']\s*\)''', btxt):
                        dep = dm.group(1)
                        if dep != rec["name"] and dep not in deps:
                            deps.append(dep)
                    for am in re.finditer(r"\bprojects\.([a-zA-Z0-9_.]+)", btxt):
                        dep = mod_by_norm.get(_norm_mod_key(am.group(1)))
                        if dep and dep != rec["name"] and dep not in deps:
                            deps.append(dep)
                    rec["deps"] = deps[:16]
                    break

    # 2. Cargo workspace (Cargo.toml)
    if not modules and (root / "Cargo.toml").is_file():
        text = _read_small_text(root, "Cargo.toml")
        if text and "[workspace]" in text:
            kind = "cargo"
            manifests.append("Cargo.toml")
            m = re.search(r"members\s*=\s*\[([^\]]*)\]", text, re.S)
            if m:
                for pat in re.findall(r'''["']([^"']+)["']''', m.group(1))[:64]:
                    candidates_dirs = (
                        [p.relative_to(root).as_posix() for p in sorted(root.glob(pat)) if p.is_dir()]
                        if "*" in pat else [pat]
                    )
                    for d in candidates_dirs[:32]:
                        rel = _safe_subdir(root, d)
                        if rel:
                            modules.append({"name": rel, "path": rel, "deps": []})

    # 3. Node / TypeScript workspaces (package.json)
    if not modules and (root / "package.json").is_file():
        text = _read_small_text(root, "package.json")
        if text:
            try:
                pkg = json.loads(text)
            except ValueError:
                pkg = {}
            ws = pkg.get("workspaces")
            pats = ws if isinstance(ws, list) else (ws.get("packages", []) if isinstance(ws, dict) else [])
            if pats:
                kind = "npm"
                manifests.append("package.json")
                for pat in pats[:32]:
                    if not isinstance(pat, str) or pat.startswith("!"):
                        continue
                    hits = ([p.relative_to(root).as_posix() for p in sorted(root.glob(pat)) if p.is_dir()]
                            if "*" in pat else [pat])
                    for d in hits[:32]:
                        rel = _safe_subdir(root, d)
                        if rel:
                            modules.append({"name": rel, "path": rel, "deps": []})

    # 4. Go workspace (go.work)
    if not modules and (root / "go.work").is_file():
        text = _read_small_text(root, "go.work")
        if text:
            kind = "go"
            manifests.append("go.work")
            for m in re.finditer(r"(?:^|\s)\./([A-Za-z0-9_./-]+)", text):
                rel = _safe_subdir(root, m.group(1))
                if rel:
                    modules.append({"name": rel, "path": rel, "deps": []})

    # 5. Directory-level L1 fallback (works for Python, non-manifest repos, and docs trees)
    if not modules:
        try:
            for entry in sorted(os.scandir(root), key=lambda e: e.name):
                if entry.is_dir(follow_symlinks=False) and not entry.is_symlink():
                    rel = _safe_subdir(root, entry.name)
                    if rel:
                        modules.append({"name": rel, "path": rel, "deps": []})
        except OSError:
            pass
        if (root / "pyproject.toml").is_file():
            manifests.append("pyproject.toml")

    return {"kind": kind, "manifests": manifests[:8], "modules": modules[:160], "export_files": export_files[:12]}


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
    in_scope = sum(1 for p in selected if p == clean or p.startswith(clean + "/"))
    return {"scope": clean, "indexed_new": new_count, "reused": reused, "total_in_scope": in_scope}
