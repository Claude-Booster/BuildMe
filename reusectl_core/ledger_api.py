"""Ledger interface; implemented by Task 2, imported by Task 4. Names are stable.

Task 2 must fill these bodies in this file (or forward to its ledger module from here)
so that `from reusectl_core import ledger_api` keeps working unchanged.
"""
from __future__ import annotations


def get_cluster(cid: str) -> dict | None:
    raise NotImplementedError


def set_cluster_state(cid: str, state: str, cooldown: bool = False) -> None:
    raise NotImplementedError


def workspaces(cid: str) -> set[str]:
    raise NotImplementedError
