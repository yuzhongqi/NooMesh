"""Trusted learning providers selected from the registered workspace root."""

from pathlib import Path
from typing import NamedTuple

from .core import require


class BackgroundSubmission(NamedTuple):
    """Keep an unattended answer in memory until the checkpoint owns the write lock."""
    pending: dict
    plan: dict
    limited: bool


def registered():
    from . import repo_learning
    return (repo_learning,)


def names(root):
    return [provider.NAME for provider in registered() if provider.matches(root)]


def available(store, workspace):
    root = Path(store.workspace(workspace)["root"])
    return tuple(provider for provider in registered() if provider.matches(root))


def require_capability(store, workspace, name):
    provider = next((p for p in available(store, workspace) if p.NAME == name), None)
    require(provider is not None, f"Workspace does not support {name} learning")
    return provider


def for_question(store, workspace, kind, *, internal=False):
    for provider in registered():
        if kind in provider.QUESTIONS or (internal and kind in provider.STEPS):
            return require_capability(store, workspace, provider.NAME)
    return None
