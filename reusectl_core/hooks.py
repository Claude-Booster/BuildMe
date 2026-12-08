"""Hook entry points: session, capture, stop, guard. Never raise; exit 0."""
from __future__ import annotations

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
        sessions.put(sid, {
            "model": _str(p, "model") or _str(p, "to_model") or prev.get("model"),
            "agent_type": _str(p, "agent_type") or prev.get("agent_type"),
            "nested": bool(parent) and parent != sid,
            "ts": time.time(),
        })
    except Exception:
        pass


def capture() -> None:
    """UserPromptSubmit: remember the prompt's signature (never the prompt)."""
    try:
        p = read_stdin_json()
        sid, prompt = _str(p, "session_id"), _str(p, "prompt")
        if sid and prompt:
            ledger.record_capture(sid, _str(p, "cwd"), tokens.signature(prompt))
    except Exception:
        pass


def stop() -> None:
    """Stop: count the completed turn; emit non-error feedback at the threshold."""
    try:
        sid = _str(read_stdin_json(), "session_id")
        text = ledger.record_stop(sid) if sid else None
        if text:
            out = {"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": text}}
            sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False).encode("utf-8"))
            sys.stdout.buffer.flush()
    except Exception:
        pass


def guard() -> None:
    """PreToolUse: delegate to the guard module (imported lazily)."""
    from . import guard as _guard

    _guard.main()
