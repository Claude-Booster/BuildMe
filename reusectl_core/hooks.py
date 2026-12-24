"""Hook entry points: session, capture, stop, guard.

session, capture and stop never raise and exit 0. guard fails closed: on an internal error it
emits a deny decision when the input mentions governance paths, otherwise it exits 2.
"""

from __future__ import annotations

import io
import json
import os
import sys
import time

from . import ledger, sessions, tokens
from .io import read_stdin_json


def _str(payload: dict, key: str) -> str:
    v = payload.get(key)
    return v if isinstance(v, str) else ""


def session() -> None:
    """SessionStart / PostModelSwitch: record model, agent_type, informational nested flag."""
    try:
        p = read_stdin_json()
        sid = _str(p, "session_id")
        if not sid:
            return
        prev = sessions.get(sid) or {}
        # informational only (shown at approve, never a refusal gate): the session that
        # launched this process differs from the hook's own session
        parent = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
        sessions.put(
            sid,
            {
                "model": _str(p, "model") or _str(p, "to_model") or prev.get("model"),
                "agent_type": _str(p, "agent_type") or prev.get("agent_type"),
                "nested": bool(parent) and parent != sid,
                "ts": time.time(),
            },
        )
    except Exception:
        pass


def capture() -> None:
    """UserPromptSubmit: remember the prompt's signature (never the prompt)."""
    try:
        p = read_stdin_json()
        sid, prompt = _str(p, "session_id"), _str(p, "prompt")
        if sid and prompt and not _str(p, "agent_id"):  # subagent turns are not repeats
            ledger.record_capture(sid, _str(p, "cwd"), tokens.signature(prompt))
    except Exception:
        pass


def stop() -> None:
    """Stop: count the completed turn; emit non-error feedback at the threshold."""
    try:
        p = read_stdin_json()
        sid = _str(p, "session_id")
        text = ledger.record_stop(sid) if sid and not _str(p, "agent_id") else None
        if text:
            out = {"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": text}}
            sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False).encode("utf-8"))
            sys.stdout.buffer.flush()
    except Exception:
        pass


def guard() -> None:
    """PreToolUse: delegate to the guard module; fail closed if it cannot run."""
    raw = b""
    try:
        raw = sys.stdin.buffer.read()

        class _Replay:
            buffer = io.BytesIO(raw)

        sys.stdin = _Replay()  # type: ignore[assignment]
        from . import guard as _guard

        _guard.main()
    except Exception as exc:  # noqa: BLE001
        text = raw.decode("utf-8", "replace").lower().replace("\\", "/")
        keys = ("reusect", "claude-re", "reuse_home", ".claude", "claude.md", "settings")
        if any(k in text for k in keys):
            out = {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": f"guard unavailable ({type(exc).__name__}); closed",
                }
            }
            sys.stdout.write(json.dumps(out))
            sys.stdout.flush()
        else:
            sys.stderr.write(f"guard unavailable ({type(exc).__name__})\n")
            sys.exit(2)
