"""Hash-chained audit log (change detection, not tamper-proof)."""
from __future__ import annotations

import hashlib
import json
import os
import time

from . import paths
from .io import read_json, write_json
from .lock import state_lock

LOG = "state/audit.jsonl"
HEAD = "state/audit.head"
GENESIS = "0" * 64


def _digest(prev: str, body: dict) -> str:
    blob = json.dumps(
        body, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
    )
    return hashlib.sha256((prev + blob).encode("utf-8")).hexdigest()


def _lines() -> list[str]:
    try:
        with open(paths.home() / LOG, encoding="utf-8") as f:
            return [ln for ln in f.read().split("\n") if ln]
    except OSError:
        return []


def append(event: str, **kw) -> None:
    with state_lock():
        paths.sub("state")
        lines = _lines()
        prev = GENESIS
        if lines:
            try:
                prev = json.loads(lines[-1])["hash"]
            except (ValueError, KeyError, TypeError):
                prev = GENESIS
        # normalise through JSON so the hashed body equals what verify() re-reads
        body = json.loads(
            json.dumps({"ts": time.time(), "event": event, "data": kw}, default=str)
        )
        rec = {**body, "prev": prev, "hash": _digest(prev, body)}
        with open(paths.home() / LOG, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            f.flush()
            os.fsync(f.fileno())
        write_json(HEAD, {"n": len(lines) + 1, "hash": rec["hash"]})


def verify() -> tuple[bool, int]:
    """(ok, record_count). Detects edits, deletions and tail truncation.

    Change detection only, not tamper-proof. A crash between the log append and the
    audit.head update leaves head one record behind and verify reports False; this
    window is accepted.
    """
    with state_lock():
        lines = _lines()
        head = read_json(HEAD, None)
        prev = GENESIS
        for i, ln in enumerate(lines):
            try:
                rec = json.loads(ln)
                body = {k: rec[k] for k in ("ts", "event", "data")}
                ok = rec["prev"] == prev and rec["hash"] == _digest(prev, body)
            except (ValueError, KeyError, TypeError):
                ok = False
            if not ok:
                return False, i
            prev = rec["hash"]
        if head is None:
            return (not lines), len(lines)
        if head.get("n") != len(lines) or head.get("hash") != prev:
            return False, len(lines)
        return True, len(lines)
