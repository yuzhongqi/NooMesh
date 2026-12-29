"""Provision the optional Feishu SDK only on an explicit connection request."""

import importlib.util
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from .core import RuntimeErrorBase
from .platform_compat import lock_file_exclusive, unlock_file


_VERSION = "1.10.0"
# Importing the SDK eagerly loads the entire API and creates an event loop. Keep
# that work (and any import warnings) out of the Host and status snapshots.
_PROBE = """
import inspect, sys
if sys.argv[1]:
    sys.path.insert(0, sys.argv[1])
from lark_oapi import register_app
from lark_oapi.ws import Client
inspect.signature(register_app).bind(on_qr_code=None, cancel_event=None, source="noomesh",
                                     app_preset={}, create_only=True, addons={"preset": False})
"""


def _target(home: Path) -> Path:
    # Some dependencies include native modules specific to this Python version.
    return home / f"feishu-sdk-{sys.implementation.cache_tag}-{_VERSION}"


def _prepared(path: Path) -> bool:
    try:
        return ((path / "lark_oapi" / "__init__.py").is_file()
                and (path / f"lark_oapi-{_VERSION}.dist-info" / "METADATA").is_file())
    except OSError:
        return False


def _installed() -> bool:
    try:
        if importlib.util.find_spec("lark_oapi") is None:
            return False
        from importlib.metadata import version
        match = re.fullmatch(r"1\.(\d+)(?:\.\d+)*(?:\.post\d+)?", version("lark-oapi") or "")
        return bool(match and int(match[1]) >= 10)
    except (ImportError, OSError, ValueError):
        return False


def sdk_available(home: Path) -> bool:
    """Read-only check used by the Host. Never install or import the SDK here."""
    return _prepared(_target(home)) or _installed()


def activate_sdk(home: Path) -> None:
    """Use the verified fallback in the QR or listener process only."""
    target = _target(home)
    if _prepared(target) and str(target) not in sys.path:
        sys.path.insert(0, str(target))


def _run(args: list, timeout: int) -> None:
    subprocess.run(args, check=True, timeout=timeout, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _works(path: str = "") -> bool:
    # Verify the private installation without borrowing packages from the venv.
    try:
        _run([sys.executable, "-I", "-B", *(["-S"] if path else []), "-c", _PROBE, path], 30)
        return True
    except subprocess.CalledProcessError:
        return False


def _install(target: Path) -> None:
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".feishu-") as tmp:
        work = Path(tmp)
        staging = work / "site"
        staging.mkdir(mode=0o700)
        python = sys.executable
        if importlib.util.find_spec("pip") is None:
            # Bootstrap pip only in a disposable virtual environment.
            _run([python, "-I", "-m", "venv", str(work / "venv")], 30)
            python = str(work / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
        # Preserve pip's configured registry, proxy and CA settings.
        _run([python, "-I", "-m", "pip", "--disable-pip-version-check", "--no-input",
              "install", "--target", str(staging), "--only-binary=:all:", "--no-cache-dir",
              f"lark-oapi=={_VERSION}"], 180)
        if not _prepared(staging) or not _works(str(staging)):
            raise RuntimeErrorBase("飞书组件验证失败，请更新 NooMesh 后重试。")
        if target.exists():
            target.replace(work / "old")
        staging.replace(target)


def ensure_sdk(home: Path) -> None:
    """Reuse a working venv SDK or publish a verified private installation."""
    try:
        target = _target(home)
        if not _prepared(target) and _installed() and _works():
            return
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (home / "feishu-sdk.lock").open("a+b") as lock:
            if not lock_file_exclusive(lock, blocking=False):
                raise RuntimeErrorBase("飞书组件正在准备中，请稍后重试。")
            try:
                if not _prepared(target) or not _works(str(target)):
                    _install(target)
            finally:
                unlock_file(lock)
    except (OSError, subprocess.SubprocessError):
        raise RuntimeErrorBase("飞书组件准备失败，请检查网络和可用磁盘空间后重试。") from None
