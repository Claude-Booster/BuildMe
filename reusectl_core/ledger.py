"""Cluster ledger: counts repeated tasks and emits the reuse signal."""
from __future__ import annotations

import contextlib
import hashlib
import time

from . import audit, paths, tokens
from .io import hid, read_json, write_json
from .lock import state_lock

LEDGER = "state/ledger.json"
THRESHOLD = 3
MAX_OPEN = 3
COOLDOWN = 14 * 86400
SIGNAL_EXPIRY = 7 * 86400
PRUNE_IDLE = 90 * 86400
PENDING_TTL = 86400
EVENTS_CAP = 50
STATES = ("counting", "signaled", "candidate", "done")
OPEN_STATES = ("signaled", "candidate")


def _now() -> float:
    return time.time()


def _load() -> dict:
    """Read the ledger; a corrupt file is quarantined and counting continues fresh."""
    p = paths.home() / LEDGER
    if not p.exists():
        return {"clusters": {}, "pending": {}}
    data = read_json(LEDGER, None)
    if (
        isinstance(data, dict)
        and isinstance(data.get("clusters"), dict)
        and isinstance(data.setdefault("pending", {}), dict)
    ):
        return data
    with contextlib.suppress(OSError):
        p.replace(p.with_name(f"{p.name}.corrupt-{int(_now())}"))
    return {"clusters": {}, "pending": {}}


def _maintain(led: dict, now: float) -> None:
    for c in led["clusters"].values():
        if c["state"] == "signaled" and now - c.get("signaled_ts", now) >= SIGNAL_EXPIRY:
            c["state"] = "counting"
            c["cooldown_until"] = now + COOLDOWN
    led["clusters"] = {
        k: c
        for k, c in led["clusters"].items()
        if c["state"] in OPEN_STATES or now - c.get("last_ts", now) < PRUNE_IDLE
    }
    led["pending"] = {
        k: v for k, v in led["pending"].items() if now - v.get("ts", 0) < PENDING_TTL
    }


def record_capture(session: str, ws: str, sig) -> None:
    """Remember the latest prompt of a session; counted only when its Stop completes."""
    with state_lock():
        led = _load()
        key = hid(session)
        if sig:
            led["pending"][key] = {"ws": ws or "", "sig": sig, "ts": _now()}
        else:
            led["pending"].pop(key, None)
        _maintain(led, _now())
        write_json(LEDGER, led)


def record_stop(session: str) -> str | None:
    """Count the pending prompt; return additionalContext text on reaching threshold."""
    with state_lock():
        led = _load()
        now = _now()
        pend = led["pending"].pop(hid(session), None)
        _maintain(led, now)
        text = _count(led, pend, now) if pend else None
        write_json(LEDGER, led)
        return text


def _count(led: dict, pend: dict, now: float) -> str | None:
    sig = pend["sig"]
    best, best_score = None, 0.0
    for cid, c in led["clusters"].items():
        if tokens.similar(sig, c["sig"]):
            score = tokens.similarity(sig, c["sig"])
            if best is None or score > best_score:
                best, best_score = cid, score
    if best is None:
        best = "c-" + hashlib.sha256(",".join(sig).encode()).hexdigest()[:10]
        led["clusters"][best] = {
            "sig": sig, "state": "counting", "count": 0, "events": [],
            "first_ts": now, "last_ts": now, "cooldown_until": 0,
        }
    c = led["clusters"][best]
    c["count"] += 1
    c["last_ts"] = now
    c["events"] = (c["events"] + [{"ws": pend["ws"], "ts": now}])[-EVENTS_CAP:]
    if c["state"] != "counting" or c["count"] < THRESHOLD or now < c.get("cooldown_until", 0):
        return None
    if sum(1 for x in led["clusters"].values() if x["state"] in OPEN_STATES) >= MAX_OPEN:
        return None
    c["state"], c["signaled_ts"] = "signaled", now
    audit.append("signal", cluster=best, count=c["count"])
    return (
        f"REUSE THRESHOLD reached: a similar task has now been requested {c['count']} times "
        f"(cluster {best}). Consider whether a reusable skill, agent or rule would help, and "
        f"if so propose it with reusectl (propose); otherwise record 'reusectl decline {best} "
        f"<reason>'. Do not create or install any asset yourself."
    )


def get_cluster(cid: str) -> dict | None:
    with state_lock():
        c = _load()["clusters"].get(cid)
        return {**c, "id": cid} if c else None


def set_cluster_state(cid: str, state: str, cooldown: bool = False) -> None:
    if state not in STATES:
        raise ValueError(f"unknown cluster state: {state}")
    with state_lock():
        led = _load()
        c = led["clusters"].get(cid)
        if c is None:
            raise KeyError(cid)
        c["state"] = state
        if state == "signaled":
            c["signaled_ts"] = _now()
        if cooldown:
            c["cooldown_until"] = _now() + COOLDOWN
        write_json(LEDGER, led)
        audit.append("cluster-state", cluster=cid, state=state, cooldown=cooldown)


def workspaces(cid: str) -> set[str]:
    c = get_cluster(cid)
    return {e["ws"] for e in c["events"] if e.get("ws")} if c else set()


def decline(cluster: str, reason: str) -> None:
    """Record 'no asset needed': back to counting with a cooldown."""
    with state_lock():
        led = _load()
        c = led["clusters"].get(cluster)
        if c is None:
            raise KeyError(cluster)
        c["state"], c["reason"] = "counting", str(reason)[:500]
        c["cooldown_until"] = _now() + COOLDOWN
        write_json(LEDGER, led)
        audit.append("decline", cluster=cluster, reason=c["reason"])
