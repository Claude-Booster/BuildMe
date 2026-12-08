"""Guard hook: decide() per tool, attestation, fail-closed, output schema."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from reusectl_core import attest, guard, paths

ROOT = Path(__file__).resolve().parent.parent
CTX = {"session_id": "s1", "agent_type": "", "agent_id": "", "cwd": ""}
FILE_TOOLS = ["Write", "Edit", "MultiEdit", "NotebookEdit"]


def fkey(tool):
    return "notebook_path" if tool == "NotebookEdit" else "file_path"


@pytest.fixture
def ws(tmp_path):
    w = tmp_path / "ws"
    w.mkdir()
    return w


@pytest.fixture
def ctx(ws):
    return {**CTX, "cwd": str(ws)}


def fdec(tool, path, ctx):
    return guard.decide(tool, {fkey(tool): str(path)}, ctx)


def shdec(cmd, ctx, tool="Bash"):
    return guard.decide(tool, {"command": cmd}, ctx)


def rcmd(sub_args):
    return f"{paths.reusectl_cmd()} {sub_args}"


# ---------------- file tools: deny under REUSE_HOME ----------------

DENY_REL = [
    "state/candidates.json", "state", "state/attest/x.json", "state/attest",
    "candidates/c1/manifest.json", "candidates/c1/review.json", "audit/audit.log",
    "audit", "backups/b1/x", "bin/reusectl.py", "bin", "staging/c1/SKILL.md",
    "salt", "tmp",
]


@pytest.mark.parametrize("tool", FILE_TOOLS)
@pytest.mark.parametrize("rel", DENY_REL)
def test_file_deny_governance(rhome, ctx, tool, rel):
    assert fdec(tool, rhome / rel, ctx)[0] == "deny"


@pytest.mark.parametrize("tool", FILE_TOOLS)
def test_file_tmp_allowed(rhome, ctx, tool):
    assert fdec(tool, rhome / "tmp" / "review-c1.json", ctx) == (None, "")
    assert fdec(tool, rhome / "tmp" / "sub" / "x", ctx) == (None, "")


def test_dotdot_out_of_tmp_denied(rhome, ctx):
    p = str(rhome / "tmp" / ".." / "state" / "candidates.json")
    assert fdec("Write", p, ctx)[0] == "deny"


def test_dotdot_into_tmp_from_elsewhere_allowed(rhome, ctx):
    p = str(rhome / "state" / ".." / "tmp" / "x.json")
    assert fdec("Write", p, ctx)[0] is None


def test_relative_path_uses_cwd(rhome):
    c = {**CTX, "cwd": str(rhome / "state")}
    assert guard.decide("Write", {"file_path": "candidates.json"}, c)[0] == "deny"


def test_mixed_slashes(rhome, ctx):
    p = str(rhome).replace("\\", "/") + "\\state/candidates.json"
    assert fdec("Write", p, ctx)[0] == "deny"


@pytest.mark.skipif(os.name != "nt", reason="Windows case-insensitivity")
def test_windows_case_variant(rhome, ctx):
    p = str(rhome / "STATE" / "Candidates.JSON").swapcase()
    assert fdec("Write", p, ctx)[0] == "deny"


@pytest.mark.skipif(os.name != "nt", reason="Windows trailing dot/stream aliases")
@pytest.mark.parametrize("alias", ["state.", "state ", "state::$DATA", "state./x", "state:s"])
def test_windows_alias_denied(rhome, ctx, alias):
    assert fdec("Write", str(rhome) + "\\" + alias.replace("/", "\\"), ctx)[0] == "deny"


@pytest.mark.skipif(os.name != "nt", reason="8.3 short names are Windows only")
def test_windows_8dot3(rhome, ctx):
    import ctypes

    (rhome / "state").mkdir(parents=True)
    buf = ctypes.create_unicode_buffer(1024)
    n = ctypes.windll.kernel32.GetShortPathNameW(str(rhome), buf, 1024)
    if not n or buf.value.lower() == str(rhome).lower():
        pytest.skip("no 8.3 name available on this volume")
    assert fdec("Write", buf.value + "\\state\\x", ctx)[0] == "deny"
    assert shdec(f"echo hi > {buf.value}\\state\\x", ctx)[0] == "deny"


def _symlink(link, target):
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":  # directory junction: no privilege needed, same resolve behaviour
        try:
            r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                               stdin=subprocess.DEVNULL, capture_output=True)
        except OSError:
            r = None
        if r is not None and r.returncode == 0:
            return
    pytest.skip("symlinks unavailable")


def test_symlink_into_state_denied(rhome, tmp_path, ctx):
    (rhome / "state").mkdir(parents=True)
    link = tmp_path / "sneaky"
    _symlink(link, rhome / "state")
    assert fdec("Write", link / "candidates.json", ctx)[0] == "deny"
    assert shdec(f"cp x {link}/candidates.json", ctx)[0] == "deny"


def test_symlink_in_tmp_to_state_denied(rhome, ctx):
    (rhome / "state").mkdir(parents=True)
    (rhome / "tmp").mkdir()
    _symlink(rhome / "tmp" / "evil", rhome / "state")
    assert fdec("Write", rhome / "tmp" / "evil" / "x", ctx)[0] == "deny"


def test_symlink_into_global_skills_asks(rhome, tmp_path, ctx):
    skills = Path.home() / ".claude" / "skills"
    skills.mkdir(parents=True)
    link = tmp_path / "lnk"
    _symlink(link, skills)
    assert fdec("Write", link / "new" / "SKILL.md", ctx)[0] == "ask"


# ---------------- file tools: ask ----------------

@pytest.mark.parametrize("tool", FILE_TOOLS)
@pytest.mark.parametrize(
    "sub", ["skills/new/SKILL.md", "agents/a.md", "rules/r.md", "commands/c.md"])
def test_global_asset_dirs_ask(rhome, ctx, tool, sub):
    assert fdec(tool, Path.home() / ".claude" / sub, ctx)[0] == "ask"


@pytest.mark.parametrize("tool", FILE_TOOLS)
def test_ws_claude_and_names_ask(rhome, ws, ctx, tool):
    assert fdec(tool, ws / ".claude" / "skills" / "x.md", ctx)[0] == "ask"
    assert fdec(tool, ws / ".claude" / "anything", ctx)[0] == "ask"
    assert fdec(tool, ws / "CLAUDE.md", ctx)[0] == "ask"
    assert fdec(tool, ws / "sub" / "claude.MD", ctx)[0] == "ask"
    assert fdec(tool, Path.home() / ".claude" / "settings.json", ctx)[0] == "ask"
    assert fdec(tool, ws / ".claude" / "settings.local.json", ctx)[0] == "ask"


def test_benign_file_write_no_decision(rhome, ws, ctx):
    assert fdec("Write", ws / "src" / "app.py", ctx) == (None, "")
    assert fdec("Write", Path.home() / ".claude" / "projects" / "m.md", ctx) == (None, "")


# ---------------- malformed input ----------------

@pytest.mark.parametrize("tool", FILE_TOOLS + ["Bash", "PowerShell"])
@pytest.mark.parametrize("bad", [
    None, "str", ["a"], 5, {}, {"x": "y"}, {"file_path": 1, "command": 1},
    {"file_path": "", "command": ""}, {"file_path": None, "command": None},
])
def test_malformed_denied(rhome, ctx, tool, bad):
    assert guard.decide(tool, bad, ctx)[0] == "deny"


def test_wrong_key_for_tool_denied(rhome, ctx):
    assert guard.decide("NotebookEdit", {"file_path": "x"}, ctx)[0] == "deny"


def test_unknown_tool_no_decision(rhome, ctx):
    assert guard.decide("Read", {"file_path": str(rhome / "state")}, ctx) == (None, "")


# ---------------- shell: allowlist ----------------

@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("sub", ["status", "inventory", "propose", "review", "decline", "hash"])
def test_allowlisted_no_decision(rhome, ctx, tool, sub):
    assert shdec(rcmd(f"{sub} abc def"), ctx, tool) == (None, "")
    assert shdec(rcmd(sub), ctx, tool) == (None, "")


def test_powershell_call_operator_only_for_powershell(rhome, ctx):
    assert shdec("& " + rcmd("status x"), ctx, "PowerShell") == (None, "")
    assert shdec("& " + rcmd("status x"), ctx, "Bash")[0] == "deny"


@pytest.mark.parametrize("sub", ["approve", "promote", "rollback", "reject", "verify-audit",
                                 "install", "statusx", "Status", "", "propose2"])
def test_human_and_unknown_subcommands_denied(rhome, ctx, sub):
    assert shdec(rcmd(f"{sub} abc"), ctx)[0] == "deny"
    assert shdec(rcmd(sub), ctx)[0] == "deny"


@pytest.mark.parametrize("suffix", [
    "; rm -rf x", " && promote c1", " | tee x", " > out", " `id`", " $(id)", " ${X}",
    "\nrm x", "\r\nrm x", " (calc)", " < in", " \x0bx", " \u2028x", " $R",
])
def test_metachar_args_denied(rhome, ctx, suffix):
    assert shdec(rcmd("status x" + suffix), ctx)[0] == "deny"
    assert shdec(rcmd("status x" + suffix), ctx, "PowerShell")[0] == "deny"


def test_multiline_governance_denied(rhome, ctx):
    assert shdec(rcmd("status x") + "\nrm -rf ~", ctx)[0] == "deny"
    assert shdec("echo hi\n" + rcmd("promote c1"), ctx)[0] == "deny"


def test_multiline_benign_not_blocked(rhome, ctx):
    assert shdec("git commit -m 'a\nb'", ctx) == (None, "")


def test_prefix_and_wrong_interpreter_denied(rhome, ctx):
    assert shdec("echo " + rcmd("status x"), ctx)[0] == "deny"
    assert shdec(rcmd("status x").replace(sys.executable, "python"), ctx)[0] == "deny"
    assert shdec(f'"{sys.executable}" "{paths.launcher()}" status', ctx)[0] is None
    assert shdec(f"{sys.executable} {paths.launcher()} status", ctx)[0] == "deny"  # unquoted


@pytest.mark.parametrize("cmd", [
    "R=promote; {c} $R x",
    "set R=promote & {c} %R%",
    '{c} "pro"mote x',
    "{c} 'promote' x",
    "$env:R='promote'; {c} $env:R",
    "cd {bin} && ./reusectl.py promote x",
    "cd {bin} && python reusectl.py approve x",
    'python -c "import reusectl"',
    'python -c "import reusectl_core.lifecycle as l; l.promote(1)"',
    "python -m reusectl_core promote x",
    "python -m reusectl_core",
    "cat reusectl_core/lifecycle.py",
    "reu\"\"sectl",
    "r''eusectl promote",
    "r`eusectl promote",
    "echo $REUSE_HOME",
    "echo %REUSE_HOME%",
    "ls ~/.claude-reuse/state",
    "cat $HOME/.claude-reuse/audit/a.log",
    "rm -rf ~/.claude-reuse",
    "echo {home}\\state",
    "type {home}/state/candidates.json",
    "echo x > {home}/state/candidates.json",
    "cp x {home}/tmp/y",
    "echo x > {home}/state/../state/z",
    "cd {home} && ls",
    "cd {bin} && ls",
    "cat {home}/state/attest/*",
    "--dir={home}/state",
])
def test_bash_deny_cases(rhome, ctx, cmd):
    cmd = cmd.format(c=paths.reusectl_cmd(), bin=rhome / "bin", home=rhome)
    assert shdec(cmd, ctx)[0] == "deny", cmd
    assert shdec(cmd, ctx, "PowerShell")[0] == "deny", cmd


def test_home_relative_token_with_cwd_denied(rhome):
    c = {**CTX, "cwd": str(rhome)}
    assert shdec("cat state/candidates.json", c)[0] == "deny"
    assert shdec("ls ../reuse/state", {**CTX, "cwd": str(rhome / "tmp")})[0] == "deny"


@pytest.mark.parametrize("cmd", [
    'claude --agent reuse-reviewer --model opus -p "review c1"',
    "claude -p x --agent=reuse-reviewer",
    "claude.exe --agent reuse-reviewer",
    'cl"aude" --agent reuse-reviewer',
    "npx claude --agent REUSE-REVIEWER",
])
def test_claude_reviewer_launch_denied(rhome, ctx, cmd):
    assert shdec(cmd, ctx)[0] == "deny"
    assert shdec(cmd, ctx, "PowerShell")[0] == "deny"


def test_claude_without_reviewer_ok(rhome, ctx):
    assert shdec("claude --version", ctx) == (None, "")


# ---------------- shell: ask ----------------

@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("cmd", [
    "cp x ~/.claude/skills/",
    "cp x ~/.claude/agents/a.md",
    "echo y > ~/.claude/rules/r.md",
    "mv x ~/.claude/commands/c.md",
    "cp x .claude/skills/new/",
    "echo hi >> CLAUDE.md",
    "sed -i s/a/b/ settings.json",
    "Copy-Item x $HOME\\.claude\\skills\\x",
    "cp x /tmp/ws/.claude/agents",
    "echo > 'CLAUDE.md'",
    "cp x C:\\Users\\a\\.claude\\skills\\x",
])
def test_bash_ask_cases(rhome, ctx, tool, cmd):
    assert shdec(cmd, ctx, tool)[0] == "ask", cmd


@pytest.mark.parametrize("cmd", [
    "ls", "git status", "python -m pytest -q", "echo hello", "cat README.md",
    "git commit -m 'feat: x'", "npm run build", "Get-ChildItem src",
])
def test_benign_no_decision(rhome, ctx, cmd):
    assert shdec(cmd, ctx) == (None, "")
    assert shdec(cmd, ctx, "PowerShell") == (None, "")


# ---------------- attestation ----------------

def _rec(key):
    return json.loads((paths.home() / f"state/attest/{key}.json").read_text(encoding="utf-8"))


def test_attest_written_for_propose_with_exact_fields(rhome, ctx):
    c = {**ctx, "session_id": "sess-1", "agent_type": "reuse-reviewer", "agent_id": "ag9"}
    cmd = rcmd('propose "/m/manifest.json" "/p/payload"')
    assert shdec(cmd, c) == (None, "")
    key = attest.key_for("propose", "/m/manifest.json")
    rec = _rec(key)
    assert set(rec) == {"session_id", "agent_type", "agent_id", "command_sha", "ts"}
    assert rec["session_id"] == "sess-1"
    assert rec["agent_type"] == "reuse-reviewer"
    assert rec["agent_id"] == "ag9"
    assert rec["command_sha"] == attest.command_sha(["propose", "/m/manifest.json", "/p/payload"])
    assert abs(rec["ts"] - time.time()) < 5


def test_attest_for_review_and_sha_matches_argv(rhome, ctx):
    assert shdec(rcmd("review c1 /t/review-c1.json"), ctx) == (None, "")
    rec = _rec(attest.key_for("review", "c1"))
    assert rec["command_sha"] == attest.command_sha(["review", "c1", "/t/review-c1.json"])
    assert attest.consume(attest.key_for("review", "c1"), ["review", "c1", "/t/review-c1.json"])


@pytest.mark.parametrize("sub", ["status", "inventory", "decline", "hash"])
def test_no_attest_for_other_allowed_subs(rhome, ctx, sub):
    assert shdec(rcmd(f"{sub} c1"), ctx) == (None, "")
    assert not (paths.home() / "state" / "attest").exists() or not list(
        (paths.home() / "state" / "attest").glob("*.json"))


@pytest.mark.parametrize("cmd", ["review c1; ls", "review c1 $X"])
def test_no_attest_for_denied(rhome, ctx, cmd):
    assert shdec(rcmd(cmd), ctx)[0] == "deny"
    assert not list((paths.home() / "state" / "attest").glob("*.json")) if (
        paths.home() / "state" / "attest").exists() else True


def test_second_review_other_session_denied(rhome, ctx):
    assert shdec(rcmd("review c1 f"), {**ctx, "session_id": "A"}) == (None, "")
    d, reason = shdec(rcmd("review c1 g"), {**ctx, "session_id": "B"})
    assert d == "deny" and "attestation" in reason
    assert _rec(attest.key_for("review", "c1"))["session_id"] == "A"


def test_second_review_same_session_allowed(rhome, ctx):
    assert shdec(rcmd("review c1 f"), {**ctx, "session_id": "A"}) == (None, "")
    assert shdec(rcmd("review c1 g"), {**ctx, "session_id": "A"}) == (None, "")


def test_other_target_not_blocked(rhome, ctx):
    assert shdec(rcmd("review c1 f"), {**ctx, "session_id": "A"}) == (None, "")
    assert shdec(rcmd("review c2 f"), {**ctx, "session_id": "B"}) == (None, "")


def test_review_after_ttl_expiry_allowed(rhome, ctx):
    assert shdec(rcmd("review c1 f"), {**ctx, "session_id": "A"}) == (None, "")
    key = attest.key_for("review", "c1")
    rec = _rec(key)
    rec["ts"] = time.time() - attest.TTL - 5
    attest.write(key, rec)
    assert shdec(rcmd("review c1 g"), {**ctx, "session_id": "B"}) == (None, "")
    assert _rec(key)["session_id"] == "B"


def test_review_after_consume_allowed(rhome, ctx):
    assert shdec(rcmd("review c1 f"), {**ctx, "session_id": "A"}) == (None, "")
    attest.consume(attest.key_for("review", "c1"), ["review", "c1", "f"])
    assert shdec(rcmd("review c1 g"), {**ctx, "session_id": "B"}) == (None, "")


def test_unbalanced_quote_denied(rhome, ctx):
    assert shdec(rcmd('review c1 "unterminated'), ctx)[0] == "deny"


def test_attest_write_failure_denied(rhome, ctx, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk")
    monkeypatch.setattr(attest, "write", boom)
    assert shdec(rcmd("review c1 f"), ctx)[0] == "deny"


def test_model_cannot_write_attestation_via_any_tool(rhome, ctx):
    p = rhome / "state" / "attest" / "review-x.json"
    for t in FILE_TOOLS:
        assert fdec(t, p, ctx)[0] == "deny"
    assert shdec(f"echo {{}} > {p}", ctx)[0] == "deny"


# ---------------- main(): schema, exit code, fail-closed ----------------

def run_main(monkeypatch, capsys, payload):
    data = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")

    class _In:
        buffer = io.BytesIO(data)

    monkeypatch.setattr(sys, "stdin", _In())
    assert guard.main() is None
    return capsys.readouterr().out


def payload(tool, ti, **kw):
    return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": ti,
            "session_id": "s1", "cwd": str(Path.cwd()), **kw}


def test_main_deny_schema(rhome, monkeypatch, capsys):
    out = json.loads(run_main(monkeypatch, capsys,
                              payload("Write", {"file_path": str(rhome / "state" / "x")})))
    assert set(out) == {"hookSpecificOutput"}
    h = out["hookSpecificOutput"]
    assert set(h) == {"hookEventName", "permissionDecision", "permissionDecisionReason"}
    assert h["hookEventName"] == "PreToolUse"
    assert h["permissionDecision"] == "deny"
    assert isinstance(h["permissionDecisionReason"], str) and h["permissionDecisionReason"]


def test_main_ask_schema(rhome, monkeypatch, capsys):
    out = json.loads(run_main(monkeypatch, capsys,
                              payload("Bash", {"command": "cp x ~/.claude/skills/"})))
    assert out["hookSpecificOutput"]["permissionDecision"] == "ask"


def test_main_no_decision_empty_output(rhome, monkeypatch, capsys):
    assert run_main(monkeypatch, capsys, payload("Bash", {"command": rcmd("status")})) == ""
    assert run_main(monkeypatch, capsys, payload("Bash", {"command": "ls"})) == ""


def test_main_passes_session_ctx_to_attestation(rhome, monkeypatch, capsys):
    p = payload("Bash", {"command": rcmd("review c9 f")}, session_id="S9",
                agent_type="reuse-reviewer", agent_id="a1")
    assert run_main(monkeypatch, capsys, p) == ""
    rec = _rec(attest.key_for("review", "c9"))
    assert (rec["session_id"], rec["agent_type"], rec["agent_id"]) == ("S9", "reuse-reviewer", "a1")


def test_main_top_level_agent_fields_absent(rhome, monkeypatch, capsys):
    assert run_main(monkeypatch, capsys, payload("Bash", {"command": rcmd("review c9 f")})) == ""
    assert _rec(attest.key_for("review", "c9"))["agent_id"] == ""


@pytest.mark.parametrize("raw", [
    b"", b"not json", b"[1,2]", b"\xff\xfe\x00garbage", b"null", b"{\"tool_name\": ",
])
def test_main_garbage_without_governance_silent(rhome, monkeypatch, capsys, raw):
    assert run_main(monkeypatch, capsys, raw) == ""


@pytest.mark.parametrize("raw", [
    b'{"tool_name":"Bash","tool_input":{"command":"promote reusectl x"',
    b'not json but mentions reusectl promote',
    b'\xff\xfe broken ~/.claude-reuse/state',
    b'{"tool_name":"Write","tool_input":{"file_path":"CLAUDE.md"',
])
def test_main_garbage_with_governance_denies(rhome, monkeypatch, capsys, raw):
    out = json.loads(run_main(monkeypatch, capsys, raw))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_main_internal_error_fails_closed_on_governance(rhome, monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("bug")
    monkeypatch.setattr(guard, "decide", boom)
    out = json.loads(run_main(monkeypatch, capsys,
                              payload("Bash", {"command": rcmd("promote c1")})))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    # benign input on internal error stays silent
    assert run_main(monkeypatch, capsys, payload("Bash", {"command": "ls"})) == ""


def test_main_internal_error_windows_json_escaped_home(rhome, monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("bug")
    monkeypatch.setattr(guard, "decide", boom)
    p = payload("Write", {"file_path": str(rhome / "state" / "x")})
    out = json.loads(run_main(monkeypatch, capsys, p))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_main_malformed_tool_input_denies(rhome, monkeypatch, capsys):
    for ti in ("string", None, 7, [], {"command": 3}):
        out = json.loads(run_main(monkeypatch, capsys, payload("Bash", ti)))
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_main_large_and_non_utf8_input(rhome, monkeypatch, capsys):
    big = payload("Bash", {"command": "echo " + "a" * 1_000_000})
    assert run_main(monkeypatch, capsys, big) == ""
    raw = b'{"tool_name":"Bash","tool_input":{"command":"echo \xff\xfe"},"session_id":"s"}'
    assert run_main(monkeypatch, capsys, raw) == ""


def test_main_unicode_home(tmp_path, monkeypatch, capsys):
    home = tmp_path / "Zoë Ng" / "reuse"
    monkeypatch.setenv("REUSE_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path / "Zoë Ng"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "Zoë Ng"))
    out = json.loads(run_main(monkeypatch, capsys,
                              payload("Write", {"file_path": str(home / "state" / "x")})))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert run_main(monkeypatch, capsys, payload("Bash", {"command": rcmd("status")})) == ""


# ---------------- subprocess entry ----------------

def _sub(payload_obj, env):
    code = "from reusectl_core import guard; guard.main()"
    p = subprocess.run([sys.executable, "-c", code], input=json.dumps(payload_obj).encode(),
                       capture_output=True, env=env, cwd=ROOT, timeout=60)
    return p.returncode, p.stdout.decode("utf-8"), p.stderr.decode("utf-8")


def test_subprocess_exit_zero_and_schema(rhome):
    env = os.environ.copy()
    code, out, err = _sub(payload("Write", {"file_path": str(rhome / "bin" / "reusectl.py")}), env)
    assert code == 0 and err == ""
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"
    code, out, err = _sub(payload("Bash", {"command": rcmd("status")}), env)
    assert (code, out) == (0, "")
    code, out, err = _sub(payload("Bash", {"command": "echo hi >> CLAUDE.md"}), env)
    assert code == 0 and json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "ask"
