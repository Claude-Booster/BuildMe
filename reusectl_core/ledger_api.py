"""Stable ledger interface for lifecycle code; each function forwards to `ledger`."""

from __future__ import annotations

from . import ledger


def get_cluster(cid: str) -> dict | None:
    return ledger.get_cluster(cid)


def set_cluster_state(cid: str, state: str, cooldown: bool = False) -> None:
    ledger.set_cluster_state(cid, state, cooldown)


def workspaces(cid: str) -> set[str]:
    return ledger.workspaces(cid)
