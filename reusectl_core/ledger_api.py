"""Ledger interface; implemented by Task 2, imported by Task 4. Names are stable.

Task 2 must fill these bodies in this file (or forward to its ledger module from here)
so that `from reusectl_core import ledger_api` keeps working unchanged.
"""

from __future__ import annotations

from . import ledger


def get_cluster(cid: str) -> dict | None:
    return ledger.get_cluster(cid)


def set_cluster_state(cid: str, state: str, cooldown: bool = False) -> None:
    ledger.set_cluster_state(cid, state, cooldown)


def workspaces(cid: str) -> set[str]:
    return ledger.workspaces(cid)
