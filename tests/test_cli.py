"""CLI launcher: argparse behaviour, clean errors, hook silence, sys.path/bytecode rules."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import reusectl  # noqa: E402

SUBS = [
    "session",
    "capture",
    "stop",
    "guard",
    "status",
    "inventory",
    "propose",
    "review",
    "decline",
    "hash",
    "approve",
    "promote",
    "rollback",
    "reject",
    "verify-audit",
]


def _sub(*args, stdin=b"", env=None, python_flags=()):
    return subprocess.run(
        [sys.executable, *python_flags, str(ROOT / "reusectl.py"), *args],
        input=stdin,
        capture_output=True,
        env=env or os.environ.copy(),
        timeout=60,
    )


@pytest.mark.parametrize("sub", SUBS)
def test_each_subcommand_has_help(sub, capsys):
    with pytest.raises(SystemExit) as e:
        reusectl.main([sub, "--help"])
    assert e.value.code == 0
    assert "usage:" in capsys.readouterr().out


def test_top_level_help_lists_all(capsys):
    with pytest.raises(SystemExit) as e:
        reusectl.main(["--help"])
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert all(s in out for s in SUBS)


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["bogus"],
        ["propose"],
        ["propose", "only-one"],
        ["review", "x"],
        ["hash"],
        ["approve"],
        ["decline", "c1"],
        ["reject", "id"],
        ["status", "a", "b"],
    ],
)
def test_bad_args_exit_2_with_usage_no_traceback(rhome, args):
    p = _sub(*args)
    assert p.returncode == 2
    err = p.stderr.decode()
    assert "usage:" in err
    assert "Traceback" not in err


def test_unknown_candidate_clean_line(rhome):
    for args in (["status", "20260101-abcdef"], ["hash", "20260101-abcdef"], ["hash", "nope"]):
        p = _sub(*args)
        assert p.returncode == 1
        err = p.stderr.decode().strip()
        assert "Traceback" not in err and len(err.splitlines()) == 1


def test_unknown_cluster_decline_clean_line(rhome):
    p = _sub("decline", "c-nonexistent", "no reason")
    assert p.returncode == 1
    err = p.stderr.decode().strip()
    assert "unknown cluster" in err and "Traceback" not in err and len(err.splitlines()) == 1


def test_keyerror_is_caught(rhome, monkeypatch, capsys):
    def boom(*a, **k):
        raise KeyError("c-x")

    monkeypatch.setattr(reusectl.lifecycle, "decline", boom)
    assert reusectl.main(["decline", "c-x", "why"]) == 1
    err = capsys.readouterr().err
    assert "unknown" in err and "Traceback" not in err


def test_missing_manifest_or_verdict_clean(rhome, tmp_path):
    p = _sub("propose", str(tmp_path / "nope.json"), str(tmp_path))
    assert p.returncode == 1 and b"Traceback" not in p.stderr
    p = _sub("review", "20260101-abcdef", str(tmp_path / "nope.json"))
    assert p.returncode == 1 and b"Traceback" not in p.stderr


def test_status_and_inventory_and_verify_audit_empty(rhome, tmp_path):
    p = _sub("status")
    assert p.returncode == 0 and json.loads(p.stdout) == []
    p = _sub("inventory", str(tmp_path))
    assert p.returncode == 0 and isinstance(json.loads(p.stdout), list)
    p = _sub("verify-audit")
    assert p.returncode == 0 and b"ok" in p.stdout


@pytest.mark.parametrize("sub", ["session", "capture", "stop"])
@pytest.mark.parametrize("stdin", [b"", b"\xff\xfe not json", b"[]", b'{"session_id":"s"}'])
def test_hooks_exit_0_and_silent(rhome, sub, stdin):
    p = _sub(sub, stdin=stdin)
    assert p.returncode == 0
    assert p.stdout == b""
    assert b"Traceback" not in p.stderr


def test_guard_no_decision_prints_nothing(rhome):
    payload = json.dumps({"tool_name": "Read", "tool_input": {"file_path": "x"}}).encode()
    p = _sub("guard", stdin=payload)
    assert p.returncode == 0 and p.stdout == b""


def test_guard_denies_governance_write(rhome, tmp_path):
    payload = {
        "tool_name": "Write",
        "session_id": "s",
        "tool_input": {"file_path": str(rhome / "state" / "x.json")},
    }
    p = _sub("guard", stdin=json.dumps(payload).encode())
    assert p.returncode == 0
    out = json.loads(p.stdout)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"


def test_non_tty_human_commands_refused(rhome):
    for args in (
        ["approve", "20260101-abcdef", "--by", "me"],
        ["promote", "20260101-abcdef"],
        ["rollback", "20260101-abcdef"],
        ["reject", "20260101-abcdef", "bad"],
    ):
        p = _sub(*args, stdin=b"")
        assert p.returncode == 1, args
        assert b"interactive" in p.stderr and b"Traceback" not in p.stderr


@pytest.mark.parametrize("flags", [("-I",), ()])
def test_launcher_works_isolated_and_writes_no_bytecode(rhome, tmp_path, flags):
    """Copy launcher+package; run under -I (or PYTHONSAFEPATH): imports resolve, no .pyc."""
    dst = tmp_path / "inst"
    dst.mkdir()
    shutil.copy2(ROOT / "reusectl.py", dst / "reusectl.py")
    shutil.copytree(
        ROOT / "reusectl_core",
        dst / "reusectl_core",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    env = os.environ.copy()
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    env.pop("PYTHONPATH", None)
    if not flags:
        env["PYTHONSAFEPATH"] = "1"
    p = subprocess.run(
        [sys.executable, *flags, str(dst / "reusectl.py"), "verify-audit"],
        capture_output=True,
        env=env,
        cwd=str(tmp_path),
        timeout=60,
        stdin=subprocess.DEVNULL,
    )
    assert p.returncode == 0, p.stderr.decode()
    assert not list(dst.rglob("__pycache__"))
    assert not list(dst.rglob("*.pyc"))


def test_launcher_sets_path_before_core_import():
    src = (ROOT / "reusectl.py").read_text(encoding="utf-8")
    top = src.split("from reusectl_core", 1)[0]
    assert "dont_write_bytecode = True" in top
    assert "sys.path.insert(0" in top


def test_allowed_tools_patterns_give_no_decision(rhome):
    """Rendered skill allowed-tools Bash patterns are not an auto-approval path."""
    from reusectl_core import guard, paths

    text = (ROOT / "assets" / "skills" / "reuse-candidate" / "SKILL.md").read_text(encoding="utf-8")
    line = next(ln for ln in text.splitlines() if ln.startswith("allowed-tools:"))
    rendered = line.replace("{{REUSECTL}}", paths.reusectl_cmd())
    pats = [t[len("Bash(") : -1] for t in rendered.split(", ") if t.startswith("Bash(")]
    assert len(pats) == 4
    for pat in pats:
        decision, _ = guard.decide("Bash", {"command": pat}, {"session_id": "s", "cwd": str(rhome)})
        assert decision is None, pat
