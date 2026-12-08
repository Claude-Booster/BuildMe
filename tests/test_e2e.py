"""End to end: real launcher in subprocesses, isolated REUSE_HOME/HOME/USERPROFILE."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import reusectl  # noqa: E402
from reusectl_core import ledger, lifecycle, paths  # noqa: E402

PROMPT = "refactor the billing invoice export module into smaller testable functions"
CID_RE = re.compile(r"\b\d{8}-[0-9a-f]{6}\b")
NAME = "invoice-export-helper"


class Env:
    def __init__(self, rhome: Path, tmp: Path):
        self.home = rhome
        self.ws = tmp / "workspace"
        self.ws.mkdir()
        bin_dir = rhome / "bin"
        bin_dir.mkdir(parents=True)
        shutil.copy2(ROOT / "reusectl.py", bin_dir / "reusectl.py")
        shutil.copytree(
            ROOT / "reusectl_core",
            bin_dir / "reusectl_core",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        self.launcher = str(bin_dir / "reusectl.py")
        self.env = os.environ.copy()
        self.env.pop("CLAUDE_CODE_SESSION_ID", None)
        (rhome / "tmp").mkdir(parents=True, exist_ok=True)

    def run(self, *args, stdin=b"", env=None):
        return subprocess.run(
            [sys.executable, self.launcher, *args],
            input=stdin,
            capture_output=True,
            env=env or self.env,
            timeout=30,
        )

    def hook(self, sub, payload):
        p = self.run(sub, stdin=json.dumps(payload).encode("utf-8"))
        assert p.returncode == 0, p.stderr
        return p.stdout.decode("utf-8")

    def session(self, sid, **kw):
        out = self.hook("session", {"session_id": sid, "model": "claude-test-1", **kw})
        assert out == ""

    def guard_bash(self, sid, argv, agent_type=""):
        command = " ".join([paths.reusectl_cmd(), *argv])
        payload = {
            "tool_name": "Bash",
            "session_id": sid,
            "cwd": str(self.ws),
            "agent_type": agent_type,
            "tool_input": {"command": command},
        }
        return self.hook("guard", payload)

    def turn(self, sid, prompt=PROMPT):
        self.hook("capture", {"session_id": sid, "cwd": str(self.ws), "prompt": prompt})
        return self.hook("stop", {"session_id": sid})

    def tmp(self, *parts):
        return self.home.joinpath("tmp", *parts)

    # ---- staging helpers
    def signal(self, fast=True):
        """Return the signaled cluster id (fast = in-process ledger, else real hooks)."""
        if fast:
            from reusectl_core import tokens

            for i in range(3):
                ledger.record_capture(f"sig{i}", str(self.ws), tokens.signature(PROMPT))
                text = ledger.record_stop(f"sig{i}")
        else:
            for i in range(3):
                text = self.turn(f"sig{i}")
            text = json.loads(text)["hookSpecificOutput"]["additionalContext"]
        assert "REUSE THRESHOLD" in text
        return re.search(r"cluster (c-[0-9a-f]+)", text).group(1)

    def draft(self, cluster, name=NAME):
        payload = self.tmp(name)
        payload.mkdir(parents=True, exist_ok=True)
        (payload / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Use when exporting invoices.\n---\nSteps.\n",
            encoding="utf-8",
        )
        manifest = self.tmp(f"{name}.manifest.json")
        manifest.write_text(
            json.dumps(
                {
                    "name": name,
                    "type": "skill",
                    "scope": "workspace",
                    "target": f".claude/skills/{name}",
                    "workspace": str(self.ws),
                    "cluster": cluster,
                    "rationale": "repeated task",
                    "dedup_report": "no overlap found",
                    "tests": "run it once",
                }
            ),
            encoding="utf-8",
        )
        return manifest.as_posix(), payload.as_posix()

    def propose(self, cluster, sid="S1", name=NAME):
        self.session(sid)
        manifest, payload = self.draft(cluster, name)
        assert self.guard_bash(sid, ["propose", manifest, payload]) == ""
        p = self.run("propose", manifest, payload)
        return p, (CID_RE.search(p.stdout.decode()) or [None])[0]

    def review(self, cid, sid="S2", verdict="approve-for-human", agent_type="reuse-reviewer"):
        self.session(sid, agent_type=agent_type)
        h = self.run("hash", cid).stdout.decode().strip()
        vf = self.tmp(f"review-{cid}.json")
        vf.write_text(
            json.dumps({"hash": h, "verdict": verdict, "blocking": [], "non_blocking": ["fine"]}),
            encoding="utf-8",
        )
        assert self.guard_bash(sid, ["review", cid, vf.as_posix()], agent_type) == ""
        return self.run("review", cid, vf.as_posix())

    def status(self, cid):
        return json.loads(self.run("status", cid).stdout)[0]["status"]


@pytest.fixture
def e2e(rhome, tmp_path):
    return Env(rhome, tmp_path)


@pytest.fixture
def human(monkeypatch, capsys):
    """In-process human commands: require_human and the id prompt are stubbed."""
    monkeypatch.setattr(lifecycle, "require_human", lambda: None)

    def _run(*args):
        cid = args[1]
        monkeypatch.setattr("builtins.input", lambda prompt="": cid)
        code = reusectl.main(list(args))
        out = capsys.readouterr()
        return code, out.out, out.err

    return _run


def test_full_flow(e2e, human):
    # 3 similar prompts through the capture + stop hooks -> threshold signal
    cluster = e2e.signal(fast=False)
    assert cluster.startswith("c-")

    # creator proposes, guard attests first
    p, cid = e2e.propose(cluster)
    assert cid, p.stderr
    assert p.returncode == 0
    assert e2e.status(cid) == "inactive"
    assert list((e2e.home / "state" / "attest" / "used").glob("propose-*"))

    # independent reviewer session S2
    p = e2e.review(cid)
    assert p.returncode == 0, p.stderr
    assert e2e.status(cid) == "reviewed"

    # human steps (in-process seam on every OS)
    code, out, err = human("approve", cid, "--by", "tester")
    assert code == 0, err
    assert e2e.status(cid) == "approved"
    code, out, err = human("promote", cid)
    assert code == 0, err
    target = e2e.ws / ".claude" / "skills" / NAME / "SKILL.md"
    assert target.is_file()
    assert e2e.status(cid) == "promoted"
    code, out, err = human("rollback", cid)
    assert code == 0, err
    assert not (e2e.ws / ".claude" / "skills" / NAME).exists()
    assert e2e.status(cid) == "rolled-back"

    v = e2e.run("verify-audit")
    assert v.returncode == 0 and b"ok" in v.stdout


def test_reject_flow(e2e, human):
    cluster = e2e.signal()
    p, cid = e2e.propose(cluster)
    assert p.returncode == 0, p.stderr
    code, out, err = human("reject", cid, "not needed")
    assert code == 0, err
    assert e2e.status(cid) == "rejected"
    assert e2e.run("verify-audit").returncode == 0


def test_decline_flow(e2e):
    cluster = e2e.signal()
    p = e2e.run("decline", cluster, "retries only")
    assert p.returncode == 0, p.stderr
    again = e2e.run("decline", "c-missing", "x")
    assert again.returncode == 1


def test_review_from_creator_session_refused(e2e):
    cluster = e2e.signal()
    p, cid = e2e.propose(cluster, sid="S1")
    assert p.returncode == 0
    p = e2e.review(cid, sid="S1")
    assert p.returncode == 1
    assert b"independent" in p.stderr
    assert e2e.status(cid) == "inactive"


def test_review_without_reviewer_agent_refused(e2e):
    cluster = e2e.signal()
    p, cid = e2e.propose(cluster)
    p = e2e.review(cid, sid="S2", agent_type="")
    assert p.returncode == 1 and b"reuse-reviewer" in p.stderr


def test_review_without_guard_attestation_refused(e2e):
    cluster = e2e.signal()
    p, cid = e2e.propose(cluster)
    e2e.session("S2", agent_type="reuse-reviewer")
    h = e2e.run("hash", cid).stdout.decode().strip()
    vf = e2e.tmp("v.json")
    vf.write_text(json.dumps({"hash": h, "verdict": "approve-for-human"}), encoding="utf-8")
    p = e2e.run("review", cid, vf.as_posix())
    assert p.returncode == 1 and b"attestation" in p.stderr


def test_verdict_swapped_after_guard_refused(e2e):
    cluster = e2e.signal()
    p, cid = e2e.propose(cluster)
    e2e.session("S2", agent_type="reuse-reviewer")
    h = e2e.run("hash", cid).stdout.decode().strip()
    vf = e2e.tmp(f"review-{cid}.json")
    vf.write_text(json.dumps({"hash": h, "verdict": "revise"}), encoding="utf-8")
    assert e2e.guard_bash("S2", ["review", cid, vf.as_posix()], "reuse-reviewer") == ""
    vf.write_text(json.dumps({"hash": h, "verdict": "approve-for-human"}), encoding="utf-8")
    p = e2e.run("review", cid, vf.as_posix())
    assert p.returncode == 1 and b"changed after" in p.stderr


def test_promote_without_approve_refused(e2e, human):
    cluster = e2e.signal()
    p, cid = e2e.propose(cluster)
    assert e2e.review(cid).returncode == 0
    code, out, err = human("promote", cid)
    assert code == 1
    assert "cannot promote" in err
    assert not (e2e.ws / ".claude" / "skills" / NAME).exists()


def test_model_run_human_commands_denied_by_guard(e2e):
    cid = "20260101-abcdef"
    for argv in (
        ["approve", cid, "--by", "x"],
        ["promote", cid],
        ["rollback", cid],
        ["reject", cid, "why"],
        ["verify-audit"],
    ):
        out = json.loads(e2e.guard_bash("S1", argv))["hookSpecificOutput"]
        assert out["permissionDecision"] == "deny", argv


def test_non_tty_approve_refused_in_subprocess(e2e):
    cluster = e2e.signal()
    p, cid = e2e.propose(cluster)
    assert e2e.review(cid).returncode == 0
    p = e2e.run("approve", cid, "--by", "tester", stdin=cid.encode() + b"\n")
    assert p.returncode == 1 and b"interactive" in p.stderr
    assert e2e.status(cid) == "reviewed"


# ------------------------------------------------------------------ POSIX pty
try:
    import pty
except ImportError:  # Windows has no pty module
    pty = None

needs_pty = pytest.mark.skipif(
    pty is None, reason="pty is POSIX only; Windows covers these via the in-process seam tests"
)


def _pty_run(args, answer, env):
    """Run args with a pseudo-terminal as stdin/stdout; feed `answer` as typed input."""
    import select

    master, slave = pty.openpty()
    proc = subprocess.Popen(args, stdin=slave, stdout=slave, stderr=slave, env=env, close_fds=True)
    os.close(slave)
    if answer is not None:
        os.write(master, answer.encode() + b"\n")
    buf = b""
    deadline = time.time() + 30
    while time.time() < deadline:
        r, _, _ = select.select([master], [], [], 0.5)
        if r:
            try:
                chunk = os.read(master, 4096)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
        elif proc.poll() is not None:
            break
    proc.wait(timeout=10)
    os.close(master)
    return proc.returncode, buf.decode("utf-8", "replace")


@needs_pty
def test_pty_approve_promote_rollback(e2e):
    cluster = e2e.signal()
    p, cid = e2e.propose(cluster)
    assert e2e.review(cid).returncode == 0
    base = [sys.executable, e2e.launcher]
    code, out = _pty_run([*base, "approve", cid, "--by", "tester"], cid, e2e.env)
    assert code == 0, out
    code, out = _pty_run([*base, "promote", cid], cid, e2e.env)
    assert code == 0, out
    assert (e2e.ws / ".claude" / "skills" / NAME / "SKILL.md").is_file()
    code, out = _pty_run([*base, "rollback", cid], cid, e2e.env)
    assert code == 0, out
    assert e2e.status(cid) == "rolled-back"


@needs_pty
def test_pty_defeats_isatty_documented(e2e):
    """Documented limitation: require_human() is a speed bump, not a security boundary.

    Anything able to allocate a pty (a model with a POSIX shell) satisfies isatty().
    The guard denying approve/promote/rollback/reject commands is the real barrier.
    """
    code = "from reusectl_core import lifecycle; lifecycle.require_human(); print('PASSED')"
    env = {**e2e.env, "PYTHONPATH": str(ROOT)}
    rc, out = _pty_run([sys.executable, "-c", code], None, env)
    assert rc == 0 and "PASSED" in out
