"""Recorded session metadata: {session_id: {model, agent_type, nested, ts}}."""

from __future__ import annotations

from .io import read_json, write_json
from .lock import state_lock

SESSIONS = "state/sessions.json"


def get(sid: str) -> dict | None:
    data = read_json(SESSIONS, {})
    rec = data.get(sid) if isinstance(data, dict) else None
    return rec if isinstance(rec, dict) else None


def put(sid: str, rec: dict) -> None:
    with state_lock():
        data = read_json(SESSIONS, {})
        if not isinstance(data, dict):
            data = {}
        data[sid] = rec
        write_json(SESSIONS, data)
