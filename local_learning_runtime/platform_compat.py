"""Cross-platform OS primitives (POSIX & Windows) using Python stdlib only."""

import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO, Dict, Optional, Sequence

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"
IS_POSIX = os.name == "posix"


def safe_chmod(path: Path, mode: int) -> None:
    """Apply POSIX file permissions where supported; no-op on Windows."""
    if not IS_POSIX:
        return
    try:
        path.chmod(mode)
    except OSError:
        pass


def lock_file_exclusive(handle: BinaryIO, blocking: bool = True,
                        timeout: Optional[float] = None) -> bool:
    """Acquire an OS-enforced exclusive lock on byte 0 of ``handle``.

    Returns True when the lock is acquired, False if ``blocking`` is False and
    another process already holds the lock.
    """
    if IS_POSIX:
        import fcntl
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        if blocking and timeout is not None:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return True
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        return False
                    time.sleep(0.02)
        try:
            fcntl.flock(handle.fileno(), flags)
            return True
        except BlockingIOError:
            return False

    if IS_WINDOWS:
        import msvcrt
        deadline = (time.monotonic() + timeout) if (blocking and timeout is not None) else None
        while True:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                if not blocking:
                    return False
                if deadline is not None and time.monotonic() >= deadline:
                    return False
                time.sleep(0.02)

    return True


def unlock_file(handle: BinaryIO) -> None:
    """Release an exclusive lock acquired via :func:`lock_file_exclusive`."""
    if IS_POSIX:
        import fcntl
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
    elif IS_WINDOWS:
        import msvcrt
        try:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass


def is_lock_held(lock_file: Path) -> bool:
    """Non-blocking probe for whether another process holds ``lock_file``."""
    if not lock_file.is_file():
        return False
    try:
        with lock_file.open("a+b") as handle:
            if not lock_file_exclusive(handle, blocking=False):
                return True
            unlock_file(handle)
            return False
    except PermissionError:
        return True
    except OSError:
        return False


def detached_popen_kwargs(hide_window: bool = True) -> Dict[str, Any]:
    """Return ``subprocess.Popen`` kwargs for a detached background child."""
    if IS_POSIX:
        return {"start_new_session": True}
    if IS_WINDOWS:
        flags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        )
        if hide_window:
            flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return {"creationflags": flags}
    return {}


def terminate_process(pid: int) -> None:
    """Terminate a local process cleanly across POSIX and Windows."""
    if IS_WINDOWS:
        import ctypes
        PROCESS_TERMINATE = 0x0001
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
        if handle:
            try:
                ctypes.windll.kernel32.TerminateProcess(handle, 0)
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
            return
        os.kill(pid, signal.SIGTERM)
        return
    os.kill(pid, signal.SIGTERM)


def reap_detached_process(proc: subprocess.Popen) -> None:
    """Reap a fire-and-forget child asynchronously to avoid POSIX zombies and Python ResourceWarnings."""
    def _wait() -> None:
        try:
            proc.wait()
        except OSError:
            pass
    threading.Thread(target=_wait, daemon=True).start()


def open_path_in_os(path: Path) -> bool:
    """Open a local file or directory with the OS default handler."""
    if IS_MACOS:
        reap_detached_process(subprocess.Popen(
            ["/usr/bin/open", str(path)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ))
        return True
    if IS_WINDOWS:
        os.startfile(str(path))  # type: ignore[attr-defined]
        return True
    xdg = shutil.which("xdg-open")
    if xdg:
        reap_detached_process(subprocess.Popen(
            [xdg, str(path)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ))
        return True
    return False


def quote_shell_command(argv: Sequence[str]) -> str:
    """Quote an argv vector for the current OS shell (POSIX sh / Windows cmd)."""
    if IS_WINDOWS:
        return subprocess.list2cmdline(list(argv))
    return " ".join(shlex.quote(arg) for arg in argv)
