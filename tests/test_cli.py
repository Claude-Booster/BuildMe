"""CLI launcher: argparse behaviour, clean errors, hook silence, sys.path/bytecode rules.

Most cases run in-process through reusectl.main; a few `slow` smoke tests use real subprocesses.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import types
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
CID = "20260101-abcdef"


def _sub(*args, stdin=b""):
    return subprocess.run(
        [sys.executable, str(ROOT / "reusectl.py"), *args],
        input=stdin,
        capture_output=True,
        env=os.environ.copy(),
        timeout=60,
    )


def _main(argv, monkeypatch, capsys, stdin=b""):
    """In-process reusectl.main with fake stdin; returns (code, out, err)."""
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(stdin)))
    try:
        code = reusectl.main(list(argv))
    except SystemExit as e:
        code = e.code
    cap = capsys.readouterr()
    return code, cap.out, cap.err


@pytest.mark.parametrize("sub", SUBS)
def test_each_subcommand_has_help(sub, monkeypatch, capsys):
    code, out, _ = _main([sub, "--help"], monkeypatch, capsys)
    assert code == 0 and "usage:" in out


def test_top_level_help_lists_all(monkeypatch, capsys):
    code, out, _ = _main(["--help"], monkeypatch, capsys)
    assert code == 0 and all(s in out for s in SUBS)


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
def test_bad_args_exit_2_with_usage_no_traceback(rhome, args, monkeypatch, capsys):
    code, _, err = _main(args, monkeypatch, capsys)
    assert code == 2 and "usage:" in err and "Traceback" not in err


@pytest.mark.parametrize("args", [["status", CID], ["hash", CID], ["hash", "nope"]])
def test_unknown_candidate_clean_line(rhome, args, monkeypatch, capsys):
    code, _, err = _main(args, monkeypatch, capsys)
    assert code == 1 and "Traceback" not in err and len(err.strip().splitlines()) == 1


def test_unknown_cluster_decline_clean_line(rhome, monkeypatch, capsys):
    code, _, err = _main(["decline", "c-nonexistent", "no reason"], monkeypatch, capsys)
    assert code == 1 and "unknown cluster" in err and len(err.strip().splitlines()) == 1


def test_keyerror_is_caught(rhome, monkeypatch, capsys):
    def boom(*a, **k):
        raise KeyError("c-x")

    monkeypatch.setattr(reusectl._lifecycle(), "decline", boom)
    code, _, err = _main(["decline", "c-x", "why"], monkeypatch, capsys)
    assert code == 1 and "unknown" in err and "Traceback" not in err


def test_unexpected_exception_is_one_clean_line(rhome, monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(reusectl._lifecycle(), "decline", boom)
    code, _, err = _main(["decline", "c-x", "why"], monkeypatch, capsys)
    assert code == 1 and err.strip() == "reusectl: internal error (RuntimeError)"


def test_missing_manifest_or_verdict_clean(rhome, tmp_path, monkeypatch, capsys):
    code, _, err = _main(
        ["propose", str(tmp_path / "nope.json"), str(tmp_path)], monkeypatch, capsys
    )
    assert code == 1 and "Traceback" not in err
    code, _, err = _main(["review", CID, str(tmp_path / "nope.json")], monkeypatch, capsys)
    assert code == 1 and "Traceback" not in err


def test_status_and_inventory_and_verify_audit_empty(rhome, tmp_path, monkeypatch, capsys):
    code, out, _ = _main(["status"], monkeypatch, capsys)
    assert code == 0 and json.loads(out) == []
    code, out, _ = _main(["inventory", str(tmp_path)], monkeypatch, capsys)
    assert code == 0 and isinstance(json.loads(out), list)
    code, out, _ = _main(["verify-audit"], monkeypatch, capsys)
    assert code == 0 and "ok" in out


@pytest.mark.parametrize("sub", ["session", "capture", "stop"])
@pytest.mark.parametrize("stdin", [b"", b"\xff\xfe not json", b"[]", b'{"session_id":"s"}'])
def test_hooks_exit_0_and_silent(rhome, sub, stdin, monkeypatch, capsys):
    code, out, err = _main([sub], monkeypatch, capsys, stdin)
    assert code == 0 and out == "" and "Traceback" not in err


def test_guard_no_decision_prints_nothing(rhome, monkeypatch, capsys):
    payload = json.dumps({"tool_name": "Read", "tool_input": {"file_path": "x"}}).encode()
    code, out, _ = _main(["guard"], monkeypatch, capsys, payload)
    assert code == 0 and out == ""


def _deny_payload(rhome):
    return {
        "tool_name": "Write",
        "session_id": "s",
        "tool_input": {"file_path": str(rhome / "state" / "x.json")},
    }


def test_guard_denies_governance_write(rhome, monkeypatch, capsys):
    payload = json.dumps(_deny_payload(rhome)).encode()
    code, out, _ = _main(["guard"], monkeypatch, capsys, payload)
    assert code == 0
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_non_tty_human_commands_refused(rhome, monkeypatch, capsys):
    for args in (
        ["approve", CID, "--by", "me"],
        ["promote", CID],
        ["rollback", CID],
        ["reject", CID, "bad"],
    ):
        code, _, err = _main(args, monkeypatch, capsys)
        assert code == 1, args
        assert "interactive" in err and "Traceback" not in err


def test_launcher_sets_path_before_core_import():
    src = (ROOT / "reusectl.py").read_text(encoding="utf-8")
    top = src.split("from reusectl_core", 1)[0]
    assert "dont_write_bytecode = True" in top
    assert "sys.path.insert(0" in top


def test_allowed_tools_patterns_give_no_decision(rhome):
    """Rendered skill allowed-tools Bash patterns are not an auto-approval path."""
    from reusectl_core import guard, paths

    p = ROOT / "assets" / "skills" / "reuse-candidate" / "SKILL.md"
    text = p.read_text(encoding="utf-8")
    line = next(ln for ln in text.splitlines() if ln.startswith("allowed-tools:"))
    rendered = line.replace("{{REUSECTL}}", paths.reusectl_cmd())
    pats = [t[len("Bash(") : -1] for t in rendered.split(", ") if t.startswith("Bash(")]
    assert len(pats) == 4
    for pat in pats:
        ctx = {"session_id": "s", "cwd": str(rhome)}
        decision, _ = guard.decide("Bash", {"command": pat}, ctx)
        assert decision is None, pat


# ------------------------------------------------------------------ slow subprocess smoke
def _copy_pkg(dst: Path) -> None:
    dst.mkdir()
    shutil.copy2(ROOT / "reusectl.py", dst / "reusectl.py")
    shutil.copytree(
        ROOT / "reusectl_core",
        dst / "reusectl_core",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )


@pytest.mark.slow
def test_subprocess_bad_args_and_guard_deny(rhome):
    p = _sub("bogus")
    assert p.returncode == 2 and b"usage:" in p.stderr and b"Traceback" not in p.stderr
    p = _sub("guard", stdin=json.dumps(_deny_payload(rhome)).encode())
    assert p.returncode == 0
    assert json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.slow
@pytest.mark.parametrize("flags", [("-I",), ()])
def test_launcher_works_isolated_and_writes_no_bytecode(rhome, tmp_path, flags):
    """Copy launcher+package; run under -I (or PYTHONSAFEPATH): imports resolve, no .pyc."""
    dst = tmp_path / "inst"
    _copy_pkg(dst)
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


@pytest.mark.slow
@pytest.mark.parametrize("broken", ["audit.py", "lifecycle.py"])
def test_guard_fails_closed_when_core_module_broken(rhome, tmp_path, broken):
    """A core import failure must never turn PreToolUse into a non-blocking error."""
    dst = tmp_path / "inst"
    _copy_pkg(dst)
    mod = dst / "reusectl_core" / broken
    mod.write_text(
        "raise RuntimeError('boom')\n" + mod.read_text(encoding="utf-8"), encoding="utf-8"
    )

    def run(sub, stdin):
        return subprocess.run(
            [sys.executable, str(dst / "reusectl.py"), sub],
            input=stdin,
            capture_output=True,
            timeout=60,
        )

    p = run("guard", json.dumps(_deny_payload(rhome)).encode())
    # blocking exit 2, or an explicit deny decision; never a silent exit 0/1
    denied = p.returncode == 0 and b'"permissionDecision": "deny"' in p.stdout
    assert p.returncode == 2 or denied, (p.returncode, p.stdout, p.stderr)
    if broken == "audit.py":  # hooks cannot import at all
        assert p.returncode == 2 and b"closed" in p.stderr
    for sub in ("capture", "stop", "session"):
        q = run(sub, b'{"session_id":"s","prompt":"x"}')
        assert q.returncode == 0 and q.stdout == b"", sub
