"""Cross-process state lock (released by the OS if the holder dies)."""

from __future__ import annotations

import contextlib
import os
import threading
import time

from . import paths

_local = threading.local()
ACQUIRE_TIMEOUT = 30.0  # seconds (Windows spin lock only; flock blocks)


def _acquire(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        deadline = time.monotonic() + ACQUIRE_TIMEOUT
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError("state lock not acquired in time") from None
                time.sleep(0.01)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX)


def _release(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def state_lock():
    """Exclusive lock on locks/state.lock. Re-entrant within a thread."""
    depth = getattr(_local, "depth", 0)
    if depth:
        _local.depth = depth + 1
        try:
            yield
        finally:
            _local.depth -= 1
        return
    path = paths.sub("locks") / "state.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        _acquire(fd)
        _local.depth = 1
        try:
            yield
        finally:
            _local.depth = 0
            _release(fd)
    finally:
        os.close(fd)
