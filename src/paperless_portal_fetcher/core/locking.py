# SPDX-License-Identifier: GPL-3.0-or-later
"""Cross-process filesystem locks for scheduler and per-account runs."""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from .errors import AccountLocked, SchedulerLocked

_LOCK_ERRORS: tuple[type[Exception], ...] = (BlockingIOError, PermissionError)


@contextmanager
def _acquire_lock(path: Path, error_factory: type[Exception]) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except _LOCK_ERRORS as exc:
            raise error_factory("lock is already held") from exc
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            yield
        finally:
            with suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextmanager
def account_lock(locks_dir: Path, account_id: str) -> Iterator[None]:
    """Acquire a non-blocking exclusive lock for one account."""

    with _acquire_lock(locks_dir / f"account-{account_id}.lock", AccountLocked):
        yield


@contextmanager
def scheduler_lock(locks_dir: Path) -> Iterator[None]:
    """Acquire the single-scheduler lock for one state directory."""

    with _acquire_lock(locks_dir / "scheduler.lock", SchedulerLocked):
        yield


def is_lock_held(path: Path) -> bool:
    """Return whether another process currently holds the lock (best effort)."""

    if not path.exists():
        return False
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)
