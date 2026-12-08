"""Guard-written, reusectl-consumed attestations (60 s TTL, single use)."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import time
import uuid

from . import paths
from .io import write_json

TTL = 60
REPLACE_RETRIES = 20


class AttestError(Exception):
    """Attestation missing, expired, mismatched or replayed."""


def key_for(sub: str, arg: str) -> str:
    return f"{sub}-{hashlib.sha256(arg.encode('utf-8')).hexdigest()[:16]}"


def command_sha(argv: list[str]) -> str:
    """sha256 over subcommand+args (callers strip interpreter/launcher first)."""
    return hashlib.sha256("\0".join(argv).encode("utf-8")).hexdigest()


def argv_from_command(command: str) -> list[str]:
    """Guard side: split a command (posix), dropping interpreter and launcher tokens.

    Only safe on a command that already passed the guard's re.fullmatch allowlist;
    it does not validate that the first two tokens are the interpreter and launcher.
    """
    return shlex.split(command, posix=True)[2:]


def _name(key: str) -> str:
    return f"state/attest/{key}.json"


def write(key: str, rec: dict) -> None:
    rec = {**rec}
    rec.setdefault("ts", time.time())
    write_json(_name(key), rec)


def _fresh(rec: dict) -> bool:
    ts = rec.get("ts")
    return isinstance(ts, (int, float)) and 0 <= time.time() - ts <= TTL


def peek_fresh(key: str) -> dict | None:
    try:
        with open(paths.home() / _name(key), encoding="utf-8") as f:
            rec = json.load(f)
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) and _fresh(rec) else None


def consume(key: str, argv: list[str]) -> dict:
    """Atomically move the attestation to used/ (single winner), then validate it.

    Burning the attestation on TTL or sha failure is deliberate: fail closed, single use.
    """
    src = paths.home() / _name(key)
    dst = paths.sub("state", "attest", "used") / f"{key}.{uuid.uuid4().hex}.json"
    for attempt in range(REPLACE_RETRIES):
        try:
            os.replace(src, dst)
            break
        except PermissionError as e:
            if attempt == REPLACE_RETRIES - 1:
                raise AttestError("attestation locked") from e
            time.sleep(0.02)
        except OSError as e:
            raise AttestError("no attestation (missing or already consumed)") from e
    try:
        with open(dst, encoding="utf-8") as f:
            rec = json.load(f)
    except (OSError, ValueError) as e:
        raise AttestError("attestation unreadable") from e
    if not isinstance(rec, dict) or not _fresh(rec):
        raise AttestError("attestation expired")
    if rec.get("command_sha") != command_sha(argv):
        raise AttestError("attestation command mismatch")
    return rec
