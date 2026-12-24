"""Resolve a pull request against eligible local Git origins without contacting a host."""

from pathlib import Path
import re
from typing import Optional
from urllib.parse import unquote, urlsplit

from .chat_match import eligible_workspaces
from .core import RuntimeErrorBase
from .discovery import _git_toplevel, match_workspace
from .history import _git


def _identity(url, *, pull):
    if not isinstance(url, str) or not 1 <= len(url) <= 4096 or not url.isprintable() or "\\" in url:
        raise ValueError
    if not pull:
        url = re.sub(r"^git@([\w.-]+):", r"ssh://git@\1/", url)
    parts = urlsplit(url)
    if parts.scheme not in ("https", "ssh") or not parts.hostname:
        raise ValueError
    if pull and (parts.scheme != "https" or parts.username is not None):
        raise ValueError
    if parts.port not in (None, 443 if parts.scheme == "https" else 22):
        raise ValueError
    host = parts.hostname
    path = [unquote(x, errors="strict").lower() for x in parts.path.removeprefix("/").removesuffix("/").split("/")]
    if any(x in ("", ".", "..") or not x.isprintable() or re.search(r"[/\\?#@%]", x) for x in path):
        raise ValueError
    if host.endswith(".visualstudio.com"):
        org = host.removesuffix(".visualstudio.com")
        if not re.fullmatch(r"[a-z0-9-]+", org):
            raise ValueError
        if path[0] == "defaultcollection":
            path.pop(0)
        host, path = "dev.azure.com", [org, *path]
    elif not pull and host == "ssh.dev.azure.com" and len(path) == 4 and path[0] == "v3":
        host, path = "dev.azure.com", [path[1], path[2], "_git", path[3]]
    if host == "github.com":
        marker, size = "pull", 2
    elif host == "dev.azure.com" and len(path) >= 4 and path[2] == "_git":
        marker, size = "pullrequest", 4
    else:
        raise ValueError
    number = None
    if pull:
        if (len(path) < size + 2 or path[size] != marker
                or not re.fullmatch(r"[1-9][0-9]{0,17}", path[size + 1])):
            raise ValueError
        number = int(path[size + 1])
        path = path[:size]
    else:
        if len(path) != size:
            raise ValueError
        path[-1] = path[-1].removesuffix(".git")
    if not path[-1] or (host == "github.com" and not all(re.fullmatch(r"[a-z0-9_.-]+", x) for x in path)):
        raise ValueError
    return "/".join([host, *path]), number


def parse_pull_request(url):
    try:
        return _identity(url, pull=True)
    except ValueError:
        return None, None


def _origin(root):
    try:
        if (root / ".git").is_symlink():
            return None
        data = _git(root, "config", "--local", "--no-includes", "--null", "--get-all", "remote.origin.url")
        if data.count(b"\0") == 1:
            return _identity(data[:-1].decode("utf-8"), pull=False)[0]
    except (ValueError, OSError, RuntimeErrorBase):
        pass
    return None


def resolve_pull_request(store, url: str, path: Optional[str] = None):
    """A path can narrow matching checkouts, never enlarge the registered scope."""
    repository, number = parse_pull_request(url)
    result = {"status": "NO_MATCH", "workspace": None, "basis": "pull_request",
              "number": number, "repository": repository}
    if not repository:
        return result
    catalog = eligible_workspaces(store)
    try:
        if path is not None:
            if (not isinstance(path, str) or len(path) > 4096 or not path.isprintable()
                    or path.replace("\\", "/").startswith("//") or not Path(path).is_absolute()):
                return result
            target = Path(path).resolve(strict=True)
            if not (target.is_file() or target.is_dir()) or ".git" in target.parts:
                return result
            directory = target if target.is_dir() else target.parent
            status, rows, linked = match_workspace(store, directory)
            if status != "DISCOVERED" or rows[0]["is_alias"]:
                return result
            owner = rows[0]["id"]
            if owner not in catalog:
                return result
            catalog = {owner: catalog[owner]}
        matches, origins = [], {}
        for workspace, row in catalog.items():
            root = Path(row["root"])
            repo = _git_toplevel(root)
            if not repo or root.is_symlink():
                continue
            if path is not None and not linked and _git_toplevel(directory) != repo:
                continue
            if repo not in origins:
                origins[repo] = _origin(repo)
            if origins[repo] == repository:
                matches.append((workspace, repo == root))
        if len(matches) > 1:
            result["status"] = "AMBIGUOUS"
        elif matches and (matches[0][1] or (path is not None and target.is_file())):
            result.update(status="MATCHED", workspace=matches[0][0])
    except (OSError, RuntimeError, ValueError):
        pass
    return result


def origin_matches(root, repository):
    """A linked review must still belong to the same local checkout at recall time."""
    try:
        root = Path(root)
        repo = _git_toplevel(root)
        return bool(repository and repo and root.resolve(strict=True) == root and _origin(repo) == repository)
    except (OSError, RuntimeError, ValueError):
        return False
