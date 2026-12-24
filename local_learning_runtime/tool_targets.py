"""Extract explicit local targets from tool arguments, never commands or tool output."""

import json
import os
from pathlib import Path
import re
from typing import List, Optional
from urllib.parse import unquote, urlsplit

from .porting import EDIT_TOOLS, READ_TOOLS


_EDITS = {name.lower() for name in EDIT_TOOLS} | {"write_file", "edit_file", "insert_edit_into_file"}
_FILES = _EDITS | {name.lower() for name in READ_TOOLS} | {"read", "view_image", "list_dir"}
_COMMANDS = {"exec_command", "bash", "shell", "shell_command", "run_in_terminal", "powershell",
             "run_tests", "test", "build"}
_DIR_KEYS = ("workdir", "workDir", "work_dir", "cwd", "workingDirectory", "working_directory")
_FILE_KEYS = ("path", "filePath", "file_path", "uri", "directory")
_MAX_TARGETS = 24
_MAX_INPUT = 256_000


def _resolve(value, base):
    if (not isinstance(value, str) or not value.strip() or len(value) > 4096
            or value != value.strip() or not value.isprintable()):
        raise ValueError
    if value.lower().startswith("file:"):
        uri = urlsplit(value)
        if (uri.netloc.lower() not in ("", "localhost") or uri.query or uri.fragment
                or re.search(r"%(?![a-fA-F0-9]{2})", uri.path)):
            raise ValueError
        value = unquote(uri.path, errors="strict")
        if os.name == "nt" and re.match(r"^/[A-Za-z]:/", value):
            value = value[1:]
        if not Path(value).is_absolute() or not value.isprintable():
            raise ValueError
    path = Path(value)
    if (value.replace("\\", "/").startswith("//") or (os.name != "nt" and "\\" in value)
            or (not path.is_absolute() and (path.anchor or re.match(r"^[A-Za-z][\w+.-]*:", value)))):
        raise ValueError
    return (base / path).resolve()


def _patch_paths(text):
    if not isinstance(text, str) or len(text) > _MAX_INPUT:
        raise ValueError
    lines = text.replace("\r\n", "\n").strip().split("\n")
    if lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
        raise ValueError
    paths = []
    for index, line in enumerate(lines[1:-1], 1):
        if not line.startswith("*** ") or line == "*** End of File":
            continue
        header = re.fullmatch(r"\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)", line)
        if line.startswith("*** Move to:") and not lines[index - 1].startswith("*** Update File:"):
            raise ValueError
        if not header or len(paths) >= _MAX_TARGETS:
            raise ValueError
        paths.append(header[1])
    if not paths:
        raise ValueError
    return paths


def tool_name(payload):
    name = payload.get("toolName", payload.get("tool_name"))
    if not isinstance(name, str):
        return ""
    return name.lower().removeprefix("functions.").removeprefix("functions__")


def tool_kind(name):
    if name in _COMMANDS:
        return "command"
    if name in _EDITS:
        return "edit"
    return "read"


def tool_targets(payload: dict, cwd: Path) -> Optional[List[Path]]:
    """None means no explicit target. An empty list rejects invalid or partial targets."""
    name = tool_name(payload)
    if name not in _FILES and name not in _COMMANDS:
        return None
    args = payload.get("toolArgs", payload.get("tool_input"))
    if args is None:
        return None
    try:
        if isinstance(args, str):
            if len(args) > _MAX_INPUT:
                return []
            if name in _COMMANDS and not args.lstrip().startswith("{"):
                return None
            if name != "apply_patch" or not args.lstrip().startswith("***"):
                args = json.loads(args)
            if name == "apply_patch" and isinstance(args, str):
                args = {"patch": args}
        if not isinstance(args, dict) or not cwd.is_absolute():
            return []
        dirs = {_resolve(args[k], cwd) for k in _DIR_KEYS if k in args}
        if len(dirs) > 1:
            return []
        base = next(iter(dirs), cwd)
        if name in _COMMANDS:
            return list(dirs) or None
        paths = [args[k] for k in _FILE_KEYS if k in args]
        for key in ("paths", "filePaths", "file_paths", "files", "replacements"):
            if key not in args:
                continue
            items = args[key]
            if not isinstance(items, list) or not 1 <= len(items) <= _MAX_TARGETS:
                return []
            for item in items:
                if isinstance(item, dict):
                    targets = [item[k] for k in _FILE_KEYS if k in item]
                    if not targets:
                        return []
                    paths.extend(targets)
                else:
                    paths.append(item)
        if name == "apply_patch":
            for key in ("input", "patch"):
                if key in args:
                    paths.extend(_patch_paths(args[key]))
        if len(paths) > _MAX_TARGETS:
            return []
        return list(dict.fromkeys(_resolve(path, base) for path in paths)) or list(dirs) or None
    except (OSError, ValueError, RuntimeError):
        return []
