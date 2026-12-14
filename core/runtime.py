"""Process-wide runtime coordination: signal-safe draining and single-instance locking."""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path


class ShutdownRequested(RuntimeError):
    """Raised internally when shutdown/draining prevents starting a new external call."""


class RunnerLockBusy(RuntimeError):
    """Raised when another tracker runner already holds the shared output lock."""


# Plain module-level bool: safe to set inside a Python signal handler with zero locks.
_SHUTDOWN_REQUESTED = False


def is_shutting_down() -> bool:
    return _SHUTDOWN_REQUESTED


def request_shutdown() -> None:
    global _SHUTDOWN_REQUESTED
    _SHUTDOWN_REQUESTED = True


def reset_shutdown() -> None:
    global _SHUTDOWN_REQUESTED
    _SHUTDOWN_REQUESTED = False


@contextmanager
def acquire_runner_lock(lock_path: str | Path):
    """Hold a non-blocking cross-process lock on the shared output volume."""
    if os.name != "posix":
        yield
        return

    import fcntl

    target = Path(lock_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_file = open(target, "a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RunnerLockBusy(f"已有另一个监控实例正在运行（锁文件: {target}）") from exc
        try:
            lock_file.seek(0)
            lock_file.truncate()
            lock_file.write(f"{os.getpid()}\n")
            lock_file.flush()
        except OSError:
            pass
        yield lock_file
    finally:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_file.close()
