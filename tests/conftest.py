"""Shared fixtures: isolated state home and subprocess hook runner."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def rhome(tmp_path, monkeypatch):
    """Isolated REUSE_HOME/HOME/USERPROFILE under tmp_path; returns the state home."""
    user = tmp_path / "user"
    user.mkdir()
    state_home = tmp_path / "reuse"
    monkeypatch.setenv("REUSE_HOME", str(state_home))
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("USERPROFILE", str(user))
    return state_home


@pytest.fixture
def run_hook(rhome):
    """run_hook(sub, payload) -> (code, stdout, stderr); runs reusectl.py <sub> with JSON stdin."""

    def _run(sub, payload):
        if isinstance(payload, (bytes, bytearray)):
            data = bytes(payload)
        elif isinstance(payload, str):
            data = payload.encode("utf-8")
        else:
            data = json.dumps(payload).encode("utf-8")
        proc = subprocess.run(
            [sys.executable, str(ROOT / "reusectl.py"), sub],
            input=data,
            capture_output=True,
            env=os.environ.copy(),
            timeout=30,
        )
        return (
            proc.returncode,
            proc.stdout.decode("utf-8", "replace"),
            proc.stderr.decode("utf-8", "replace"),
        )

    return _run
