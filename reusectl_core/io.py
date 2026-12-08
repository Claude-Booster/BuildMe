"""Atomic JSON IO, hook stdin parsing, salt and keyed hashing."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import sys
import time
from pathlib import Path

from . import paths
from .lock import state_lock

REPLACE_RETRIES = 20


def _path(name: str) -> Path:
    return paths.home() / name


def read_json(name: str, default):
    try:
        with open(_path(name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(name: str, obj) -> None:
    target = _path(name)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(REPLACE_RETRIES):
            try:
                os.replace(tmp, target)
                return
            except PermissionError:
                if attempt == REPLACE_RETRIES - 1:
                    raise
                time.sleep(0.02)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def read_stdin_json() -> dict:
    """Hook stdin as bytes -> utf-8 -> dict. Never raises; {} on any bad input."""
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))  # tolerate PowerShell BOM
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def salt() -> bytes:
    """Per-install random salt, created exactly once (O_CREAT|O_EXCL under lock)."""
    path = paths.sub("state") / "salt"
    with state_lock():
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            existing = path.read_bytes()
            if len(existing) == 32:
                return existing
            # crash between create and write left a short file: regenerate under lock
            fd = os.open(path, os.O_WRONLY | os.O_TRUNC, 0o600)
        value = os.urandom(32)
        with os.fdopen(fd, "wb") as f:
            f.write(value)
            f.flush()
            os.fsync(f.fileno())
        return value


def hid(s: str) -> str:
    return hmac.new(salt(), s.encode("utf-8"), hashlib.sha256).hexdigest()[:16]
