"""End to end: real launcher in subprocesses, isolated REUSE_HOME/HOME/USERPROFILE."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import types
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
    """Drives the launcher. In-process (default) calls reusectl.main; install() + inproc=False
    switches to real subprocesses of a copied launcher."""

    def __init__(self, rhome: Path, tmp: Path, monkeypatch, capsys):
        self.home = rhome
        self.ws = tmp / "workspace"
        self.ws.mkdir()
        self.mp = monkeypatch
        self.capsys = capsys
        self.inproc = True
        self.launcher = None
        self.env = os.environ.copy()
        self.env.pop("CLAUDE_CODE_SESSION_ID", None)
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        (rhome / "tmp").mkdir(parents=True, exist_ok=True)
        # legacy tests skip the v1.3 pre-review checks; test_full_flow_with_checks enables them
        (rhome / "config.json").write_text('{"pre_review_checks": false}', encoding="utf-8")

    def checks_on(self):
        (self.home / "config.json").unlink()

    def fake_install(self):
        """What install.py leaves behind for the reviewer-definition check (manifest + agent)."""
        agent = Path.home() / ".claude" / "agents" / "reuse-reviewer.md"
        agent.parent.mkdir(parents=True, exist_ok=True)
        agent.write_bytes(b"---\nname: reuse-reviewer\nmodel: opus\n---\n")
        manifest = self.home / "install" / "manifest.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        sha = hashlib.sha256(agent.read_bytes()).hexdigest()
        tester = agent.with_name("reuse-tester.md")
        tester.write_bytes(b"---\nname: reuse-tester\ntools: Glob\n---\n")
        tsha = hashlib.sha256(tester.read_bytes()).hexdigest()
        manifest.write_text(
            json.dumps({"reviewer_agent_sha256": sha, "tester_agent_sha256": tsha}),
            encoding="utf-8",
        )

    def install(self):
        """Copy launcher + package to REUSE_HOME/bin and use real subprocesses."""
        bin_dir = self.home / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "reusectl.py", bin_dir / "reusectl.py")
        shutil.copytree(
            ROOT / "reusectl_core",
            bin_dir / "reusectl_core",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        self.launcher = str(bin_dir / "reusectl.py")
        self.inproc = False

    def run(self, *args, stdin=b"", env=None):
        if not self.inproc:
            return subprocess.run(
                [sys.executable, self.launcher, *args],
                input=stdin,
                capture_output=True,
                env=env or self.env,
                timeout=60,
            )
        self.mp.setattr(sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(stdin)))
        try:
            code = reusectl.main(list(args))
        except SystemExit as e:
            code = e.code
        cap = self.capsys.readouterr()
        return types.SimpleNamespace(
            returncode=code, stdout=cap.out.encode("utf-8"), stderr=cap.err.encode("utf-8")
        )

    def hook(self, sub, payload):
        p = self.run(sub, stdin=json.dumps(payload).encode("utf-8"))
        assert p.returncode == 0, p.stderr
        return p.stdout.decode("utf-8")

    def session(self, sid, **kw):
        out = self.hook("session", {"session_id": sid, "model": "claude-test-1", **kw})
        assert out == ""

    def guard_bash(self, sid, argv, agent_type="", agent_id="", model="", mode=""):
        command = " ".join([paths.reusectl_cmd(), *argv])
        payload = {
            "tool_name": "Bash",
            "session_id": sid,
            "cwd": str(self.ws),
            "agent_type": agent_type,
            "agent_id": agent_id,
            "model": model,
            "permission_mode": mode,
            "tool_input": {"command": command},
        }
        return self.hook("guard", payload)

    def guard_agent(self, sid, prompt, **tool_input):
        payload = {
            "tool_name": "Agent",
            "session_id": sid,
            "cwd": str(self.ws),
            "agent_type": "",
            "agent_id": "",
            "model": "claude-sonnet-5-5",
            "permission_mode": "",
            "tool_input": {"subagent_type": "reuse-tester", "prompt": prompt, **tool_input},
        }
        return self.hook("guard", payload)

    def decision(self, out):
        return json.loads(out)["hookSpecificOutput"]["permissionDecision"] if out else None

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
        assert self.guard_bash(sid, ["propose", manifest, payload], model="claude-sonnet-5-5") == ""
        p = self.run("propose", manifest, payload)
        return p, (CID_RE.search(p.stdout.decode()) or [None])[0]

    def review(
        self,
        cid,
        sid="S2",
        verdict="approve-for-human",
        agent_type="reuse-reviewer",
        agent_id="rev-1",
        model="claude-opus-4-1",
    ):
        self.session(sid, agent_type=agent_type)
        h = self.run("hash", cid).stdout.decode().strip()
        vf = self.tmp(f"review-{cid}.json")
        vf.write_text(
            json.dumps({"hash": h, "verdict": verdict, "blocking": [], "non_blocking": ["fine"]}),
            encoding="utf-8",
        )
        out = self.guard_bash(sid, ["review", cid, vf.as_posix()], agent_type, agent_id, model)
        assert out == "", out
        return self.run("review", cid, vf.as_posix())

    def status(self, cid):
        return json.loads(self.run("status", cid).stdout)[0]["status"]


@pytest.fixture
def e2e(rhome, tmp_path, monkeypatch, capsys):
    e = Env(rhome, tmp_path, monkeypatch, capsys)
    e.fake_install()
    return e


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


@pytest.mark.parametrize("real", [False, pytest.param(True, marks=pytest.mark.slow)])
def test_full_flow(e2e, human, real):
    if real:  # real launcher subprocesses for hooks/propose/review (human steps stay in-process)
        e2e.install()
    # 3 similar prompts through the capture + stop hooks -> threshold signal
    cluster = e2e.signal(fast=False)
    assert cluster.startswith("c-")

    # creator proposes, guard attests first
    p, cid = e2e.propose(cluster)
    assert cid, p.stderr
    assert p.returncode == 0
    assert e2e.status(cid) == "inactive"
    assert list((e2e.home / "state" / "attest" / "used").glob("propose-*"))

    # the Opus reviewer subagent (same session is fine: identity is agent_id + model)
    p = e2e.review(cid, sid="S1")
    assert p.returncode == 0, p.stderr
    assert e2e.status(cid) == "reviewed"

    # human steps (in-process seam on every OS): approve is approve-and-install
    code, out, err = human("approve", cid, "--by", "tester")
    assert code == 0, err
    target = e2e.ws / ".claude" / "skills" / NAME / "SKILL.md"
    assert target.is_file()
    assert e2e.status(cid) == "promoted"
    assert not (e2e.tmp(NAME)).exists()  # cleanup of the proposal sources under REUSE_HOME/tmp
    assert not (e2e.home / "candidates" / cid / "payload").exists()
    code, out, err = human("rollback", cid)
    assert code == 0, err
    assert not (e2e.ws / ".claude" / "skills" / NAME).exists()
    assert e2e.status(cid) == "rolled-back"

    v = e2e.run("verify-audit")
    assert v.returncode == 0 and b"ok" in v.stdout


def test_full_flow_with_checks(e2e, human):
    """v1.3: lint + verified samples + tester launch gate + evidence + review + approve."""
    e2e.checks_on()
    cluster = e2e.signal()
    sid = "S1"
    e2e.session(sid)
    manifest, payload = e2e.draft(cluster)
    samples = e2e.tmp(f"{NAME}.samples.json")
    samples.write_text(
        json.dumps(
            {
                "positive": [PROMPT, PROMPT.replace("billing", "payroll"), PROMPT + " please"],
                "negative": ["what is the weather forecast for tomorrow in Paris"],
            }
        ),
        encoding="utf-8",
    )
    argv = ["propose", manifest, payload, "--samples", samples.as_posix()]
    assert e2e.guard_bash(sid, argv, model="claude-sonnet-5-5") == ""
    p = e2e.run(*argv)
    assert p.returncode == 0, p.stderr
    cid = CID_RE.search(p.stdout.decode())[0]
    assert (e2e.home / "candidates" / cid / "lint.json").is_file()

    def run_check(kind, n, reply):
        targv = ["trial-input", cid, kind, str(n)]
        assert e2e.guard_bash(sid, targv, model="claude-sonnet-5-5") == ""
        p = e2e.run(*targv)
        assert p.returncode == 0, p.stderr
        prompt = p.stdout.decode()
        # the guard lets the exact prompt through once, and only once
        assert e2e.guard_agent(sid, prompt) == ""
        assert e2e.decision(e2e.guard_agent(sid, prompt)) == "deny"
        assert e2e.decision(e2e.guard_agent(sid, prompt + " tampered")) == "deny"
        f = e2e.tmp(f"evidence-{cid}-{kind}-{n}-1.txt")
        f.write_text(reply, encoding="utf-8")
        eargv = ["evidence", cid, kind, str(n), f.as_posix()]
        assert e2e.guard_bash(sid, eargv, model="claude-sonnet-5-5") == ""
        p = e2e.run(*eargv)
        assert p.returncode == 0, p.stderr

    for n in (1, 2, 3):
        run_check("trigger", n, json.dumps({"selected": NAME, "why": "matches"}))
        run_check("dryrun", n, "I would list the steps and give the answer.")
    run_check("trigger", 4, json.dumps({"selected": "none", "why": "unrelated"}))

    shown = e2e.run("evidence-show", cid).stdout.decode()
    assert "trigger" in shown and "dryrun" in shown

    p = e2e.review(cid, sid="S1")
    assert p.returncode == 0, p.stderr
    assert e2e.status(cid) == "reviewed"
    code, out, err = human("approve", cid, "--by", "tester")
    assert code == 0, err
    assert (e2e.ws / ".claude" / "skills" / NAME / "SKILL.md").is_file()
    assert not (e2e.home / "candidates" / cid / "samples.json").exists()
    assert not list(e2e.tmp().glob(f"evidence-{cid}-*"))
    code, out, err = human("rollback", cid)  # integrity still verifies after cleanup
    assert code == 0, err
    assert e2e.run("verify-audit").returncode == 0


def test_review_without_evidence_refused_when_checks_on(e2e):
    e2e.checks_on()
    cluster = e2e.signal()
    e2e.session("S1")
    manifest, payload = e2e.draft(cluster)
    samples = e2e.tmp("s.json")
    samples.write_text(
        json.dumps(
            {"positive": [PROMPT, PROMPT + " now"], "negative": ["tell me a joke about cats"]}
        ),
        encoding="utf-8",
    )
    argv = ["propose", manifest, payload, "--samples", samples.as_posix()]
    assert e2e.guard_bash("S1", argv, model="claude-sonnet-5-5") == ""
    cid = CID_RE.search(e2e.run(*argv).stdout.decode())[0]
    p = e2e.review(cid, sid="S1")
    assert p.returncode != 0 and e2e.status(cid) == "inactive"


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


def test_review_from_main_session_denied_by_guard(e2e):
    cluster = e2e.signal()
    p, cid = e2e.propose(cluster, sid="S1")
    assert p.returncode == 0
    e2e.session("S1")
    h = e2e.run("hash", cid).stdout.decode().strip()
    vf = e2e.tmp("v.json")
    vf.write_text(json.dumps({"hash": h, "verdict": "approve-for-human"}), encoding="utf-8")
    out = e2e.guard_bash("S1", ["review", cid, vf.as_posix()], model="claude-opus-4-1")
    assert e2e.decision(out) == "deny"
    assert e2e.run("review", cid, vf.as_posix()).returncode == 1  # and no attestation exists
    assert e2e.status(cid) == "inactive"


def test_reviewer_in_the_same_session_as_the_creator_is_accepted(e2e):
    cluster = e2e.signal()
    p, cid = e2e.propose(cluster, sid="S1")
    assert e2e.review(cid, sid="S1").returncode == 0
    assert e2e.status(cid) == "reviewed"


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
    out = e2e.guard_bash(
        "S2", ["review", cid, vf.as_posix()], "reuse-reviewer", "rev-1", "claude-opus-4-1"
    )
    assert out == "", out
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
        for mode in ("", "auto", "acceptEdits"):  # only `default` may ask, and never for promote
            out = e2e.guard_bash("S1", argv, mode=mode)
            assert e2e.decision(out) == "deny", (argv, mode)
    assert e2e.decision(e2e.guard_bash("S1", ["promote", cid], mode="default")) == "deny"


def test_in_session_approve_reject_rollback_via_dialog_attestation(e2e):
    """The guard asks in default mode and stamps an attestation; reusectl runs with no TTY."""
    cluster = e2e.signal()
    p, cid = e2e.propose(cluster)
    assert e2e.review(cid).returncode == 0
    out = e2e.guard_bash("S1", ["approve", cid], mode="default")
    assert e2e.decision(out) == "ask", out
    p = e2e.run("approve", cid)  # no --by, no TTY
    assert p.returncode == 0, p.stderr
    assert e2e.status(cid) == "promoted"
    assert (e2e.ws / ".claude" / "skills" / NAME / "SKILL.md").is_file()
    assert b"via=session" in (e2e.home / "state" / "candidates.json").read_bytes()
    # the same attestation cannot be replayed
    assert e2e.run("approve", cid).returncode == 1
    out = e2e.guard_bash("S1", ["rollback", cid], mode="default")
    assert e2e.decision(out) == "ask", out
    assert e2e.run("rollback", cid).returncode == 0
    assert e2e.status(cid) == "rolled-back"
    assert not (e2e.ws / ".claude" / "skills" / NAME).exists()
    assert e2e.run("verify-audit").returncode == 0


def test_in_session_reject_via_dialog_attestation(e2e):
    cluster = e2e.signal()
    p, cid = e2e.propose(cluster)
    out = e2e.guard_bash("S1", ["reject", cid, "unneeded"], mode="default")
    assert e2e.decision(out) == "ask", out
    assert e2e.run("reject", cid, "unneeded").returncode == 0
    assert e2e.status(cid) == "rejected"
    assert not e2e.tmp(NAME).exists()


def test_non_attested_approve_without_tty_refused(e2e):
    cluster = e2e.signal()
    p, cid = e2e.propose(cluster)
    assert e2e.review(cid).returncode == 0
    p = e2e.run("approve", cid)
    assert p.returncode == 1 and b"interactive" in p.stderr
    assert e2e.status(cid) == "reviewed"


@pytest.mark.slow
def test_non_tty_approve_refused_in_subprocess(e2e):
    e2e.install()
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
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=10)
    os.close(master)
    return proc.returncode, buf.decode("utf-8", "replace")


@needs_pty
@pytest.mark.slow
def test_pty_approve_rollback(e2e):
    e2e.install()
    cluster = e2e.signal()
    p, cid = e2e.propose(cluster)
    assert e2e.review(cid).returncode == 0
    base = [sys.executable, e2e.launcher]
    code, out = _pty_run([*base, "approve", cid, "--by", "tester"], cid, e2e.env)
    assert code == 0, out
    assert (e2e.ws / ".claude" / "skills" / NAME / "SKILL.md").is_file()
    code, out = _pty_run([*base, "rollback", cid], cid, e2e.env)
    assert code == 0, out
    assert e2e.status(cid) == "rolled-back"


@needs_pty
@pytest.mark.slow
def test_pty_defeats_isatty_documented(e2e):
    """Documented limitation: require_human() is a speed bump, not a security boundary.

    Anything able to allocate a pty (a model with a POSIX shell) satisfies isatty().
    The guard denying approve/promote/rollback/reject commands is the real barrier.
    """
    code = "from reusectl_core import lifecycle; lifecycle.require_human()"
    env = {**e2e.env, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    rc, _ = _pty_run([sys.executable, "-c", code], None, env)
    assert rc == 0  # require_human() raised nothing; output is dropped on some platforms
