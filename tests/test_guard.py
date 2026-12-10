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
    for n in "fgh":
        (w / n).write_text("verdict-" + n, encoding="utf-8")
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
    "state/candidates.json",
    "state",
    "state/attest/x.json",
    "state/attest",
    "candidates/c1/manifest.json",
    "candidates/c1/review.json",
    "audit/audit.log",
    "audit",
    "backups/b1/x",
    "bin/reusectl.py",
    "bin",
    "staging/c1/SKILL.md",
    "salt",
    "tmp",
]


@pytest.mark.parametrize("tool", FILE_TOOLS)
@pytest.mark.parametrize("rel", DENY_REL)
def test_file_deny_governance(rhome, ctx, tool, rel):
    assert fdec(tool, rhome / rel, ctx)[0] == "deny"


@pytest.mark.parametrize("tool", FILE_TOOLS)
def test_file_tmp_allowed(rhome, ctx, tool):
    assert fdec(tool, rhome / "tmp" / "notes-c1.json", ctx) == (None, "")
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


@pytest.mark.skipif(os.name != "nt", reason="backslash is a separator only on Windows")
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
            r = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
            )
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
    "sub", ["skills/new/SKILL.md", "agents/a.md", "rules/r.md", "commands/c.md"]
)
def test_global_asset_dirs_ask(rhome, ctx, tool, sub):
    assert fdec(tool, Path.home() / ".claude" / sub, ctx)[0] == "ask"


@pytest.mark.parametrize("tool", FILE_TOOLS)
def test_ws_claude_and_names_ask(rhome, ws, ctx, tool):
    assert fdec(tool, ws / ".claude" / "skills" / "x.md", ctx)[0] == "ask"
    assert fdec(tool, ws / ".claude" / "anything", ctx)[0] == "ask"
    assert fdec(tool, ws / "CLAUDE.md", ctx)[0] == "ask"
    assert fdec(tool, Path.home() / ".claude" / "settings.json", ctx)[0] == "ask"
    assert fdec(tool, ws / ".claude" / "settings.local.json", ctx)[0] == "ask"


@pytest.mark.skipif(os.name != "nt", reason="case-insensitive file names are Windows-only")
@pytest.mark.parametrize("tool", FILE_TOOLS)
def test_ws_claude_md_case_variant_ask(rhome, ws, ctx, tool):
    assert fdec(tool, ws / "sub" / "claude.MD", ctx)[0] == "ask"


def test_benign_file_write_no_decision(rhome, ws, ctx):
    assert fdec("Write", ws / "src" / "app.py", ctx) == (None, "")
    assert fdec("Write", Path.home() / ".claude" / "projects" / "m.md", ctx) == (None, "")


# ---------------- malformed input ----------------


@pytest.mark.parametrize("tool", FILE_TOOLS + ["Bash", "PowerShell"])
@pytest.mark.parametrize(
    "bad",
    [
        None,
        "str",
        ["a"],
        5,
        {},
        {"x": "y"},
        {"file_path": 1, "command": 1},
        {"file_path": "", "command": ""},
        {"file_path": None, "command": None},
    ],
)
def test_malformed_denied(rhome, ctx, tool, bad):
    assert guard.decide(tool, bad, ctx)[0] == "deny"


def test_wrong_key_for_tool_denied(rhome, ctx):
    assert guard.decide("NotebookEdit", {"file_path": "x"}, ctx)[0] == "deny"


def test_unknown_tool_no_decision(rhome, ctx):
    assert guard.decide("Read", {"file_path": str(rhome / "state")}, ctx) == (None, "")


# ---------------- shell: allowlist ----------------


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("sub", ["status", "inventory", "propose", "review", "decline", "hash"])
def test_allowlisted_no_decision(rhome, ws, ctx, tool, sub):
    assert shdec(rcmd(f"{sub} abc f"), ctx, tool) == (None, "")
    if sub != "review":  # review needs a readable verdict file (see verdict tests)
        assert shdec(rcmd(sub), ctx, tool) == (None, "")


def test_powershell_call_operator_only_for_powershell(rhome, ctx):
    assert shdec("& " + rcmd("status x"), ctx, "PowerShell") == (None, "")
    assert shdec("& " + rcmd("status x"), ctx, "Bash")[0] == "deny"


@pytest.mark.parametrize(
    "sub",
    [
        "approve",
        "promote",
        "rollback",
        "reject",
        "verify-audit",
        "install",
        "statusx",
        "Status",
        "",
        "propose2",
    ],
)
def test_human_and_unknown_subcommands_denied(rhome, ctx, sub):
    assert shdec(rcmd(f"{sub} abc"), ctx)[0] == "deny"
    assert shdec(rcmd(sub), ctx)[0] == "deny"


@pytest.mark.parametrize(
    "suffix",
    [
        "; rm -rf x",
        " && promote c1",
        " | tee x",
        " > out",
        " `id`",
        " $(id)",
        " ${X}",
        "\nrm x",
        "\r\nrm x",
        " (calc)",
        " < in",
        " \x0bx",
        " \u2028x",
        " $R",
    ],
)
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


@pytest.mark.parametrize(
    "cmd",
    [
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
        'reu""sectl',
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
    ],
)
def test_bash_deny_cases(rhome, ctx, cmd):
    cmd = cmd.format(c=paths.reusectl_cmd(), bin=rhome / "bin", home=rhome)
    assert shdec(cmd, ctx)[0] == "deny", cmd
    assert shdec(cmd, ctx, "PowerShell")[0] == "deny", cmd


def test_home_relative_token_with_cwd_denied(rhome):
    c = {**CTX, "cwd": str(rhome)}
    assert shdec("cat state/candidates.json", c)[0] == "deny"
    assert shdec("ls ../reuse/state", {**CTX, "cwd": str(rhome / "tmp")})[0] == "deny"


@pytest.mark.parametrize(
    "cmd",
    [
        'claude --agent reuse-reviewer --model opus -p "review c1"',
        "claude -p x --agent=reuse-reviewer",
        "claude.exe --agent reuse-reviewer",
        'cl"aude" --agent reuse-reviewer',
        "npx claude --agent REUSE-REVIEWER",
    ],
)
def test_claude_reviewer_launch_denied(rhome, ctx, cmd):
    assert shdec(cmd, ctx)[0] == "deny"
    assert shdec(cmd, ctx, "PowerShell")[0] == "deny"


def test_claude_without_reviewer_ok(rhome, ctx):
    assert shdec("claude --version", ctx) == (None, "")


# ---------------- shell: ask ----------------


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize(
    "cmd",
    [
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
    ],
)
def test_bash_ask_cases(rhome, ctx, tool, cmd):
    assert shdec(cmd, ctx, tool)[0] == "ask", cmd


@pytest.mark.parametrize(
    "cmd",
    [
        "ls",
        "git status",
        "python -m pytest -q",
        "echo hello",
        "cat README.md",
        "git commit -m 'feat: x'",
        "npm run build",
        "Get-ChildItem src",
    ],
)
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
    assert shdec(rcmd("review c1 f"), ctx) == (None, "")
    rec = _rec(attest.key_for("review", "c1"))
    assert rec["command_sha"] == attest.command_sha(["review", "c1", "f"])
    assert attest.consume(attest.key_for("review", "c1"), ["review", "c1", "f"])


@pytest.mark.parametrize("sub", ["status", "inventory", "decline", "hash"])
def test_no_attest_for_other_allowed_subs(rhome, ctx, sub):
    assert shdec(rcmd(f"{sub} c1"), ctx) == (None, "")
    assert not (paths.home() / "state" / "attest").exists() or not list(
        (paths.home() / "state" / "attest").glob("*.json")
    )


@pytest.mark.parametrize("cmd", ["review c1; ls", "review c1 $X"])
def test_no_attest_for_denied(rhome, ctx, cmd):
    assert shdec(rcmd(cmd), ctx)[0] == "deny"
    assert (
        not list((paths.home() / "state" / "attest").glob("*.json"))
        if (paths.home() / "state" / "attest").exists()
        else True
    )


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
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": ti,
        **{"session_id": "s1", "cwd": str(Path.cwd()), **kw},
    }


def test_main_deny_schema(rhome, monkeypatch, capsys):
    out = json.loads(
        run_main(monkeypatch, capsys, payload("Write", {"file_path": str(rhome / "state" / "x")}))
    )
    assert set(out) == {"hookSpecificOutput"}
    h = out["hookSpecificOutput"]
    assert set(h) == {"hookEventName", "permissionDecision", "permissionDecisionReason"}
    assert h["hookEventName"] == "PreToolUse"
    assert h["permissionDecision"] == "deny"
    assert isinstance(h["permissionDecisionReason"], str) and h["permissionDecisionReason"]


def test_main_ask_schema(rhome, monkeypatch, capsys):
    out = json.loads(
        run_main(monkeypatch, capsys, payload("Bash", {"command": "cp x ~/.claude/skills/"}))
    )
    assert out["hookSpecificOutput"]["permissionDecision"] == "ask"


def test_main_no_decision_empty_output(rhome, monkeypatch, capsys):
    assert run_main(monkeypatch, capsys, payload("Bash", {"command": rcmd("status")})) == ""
    assert run_main(monkeypatch, capsys, payload("Bash", {"command": "ls"})) == ""


def test_main_passes_session_ctx_to_attestation(rhome, ws, monkeypatch, capsys):
    p = payload(
        "Bash",
        {"command": rcmd("review c9 f")},
        session_id="S9",
        agent_type="reuse-reviewer",
        agent_id="a1",
        cwd=str(ws),
    )
    assert run_main(monkeypatch, capsys, p) == ""
    rec = _rec(attest.key_for("review", "c9"))
    assert (rec["session_id"], rec["agent_type"], rec["agent_id"]) == ("S9", "reuse-reviewer", "a1")


def test_main_top_level_agent_fields_absent(rhome, ws, monkeypatch, capsys):
    cmd = {"command": rcmd("review c9 f")}
    assert run_main(monkeypatch, capsys, payload("Bash", cmd, cwd=str(ws))) == ""
    assert _rec(attest.key_for("review", "c9"))["agent_id"] == ""


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"not json",
        b"[1,2]",
        b"\xff\xfe\x00garbage",
        b"null",
        b'{"tool_name": ',
    ],
)
def test_main_garbage_without_governance_silent(rhome, monkeypatch, capsys, raw):
    assert run_main(monkeypatch, capsys, raw) == ""


@pytest.mark.parametrize(
    "raw",
    [
        b'{"tool_name":"Bash","tool_input":{"command":"promote reusectl x"',
        b"not json but mentions reusectl promote",
        b"\xff\xfe broken ~/.claude-reuse/state",
        b'{"tool_name":"Write","tool_input":{"file_path":"CLAUDE.md"',
    ],
)
def test_main_garbage_with_governance_denies(rhome, monkeypatch, capsys, raw):
    out = json.loads(run_main(monkeypatch, capsys, raw))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_main_internal_error_fails_closed_on_governance(rhome, monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("bug")

    monkeypatch.setattr(guard, "decide", boom)
    out = json.loads(
        run_main(monkeypatch, capsys, payload("Bash", {"command": rcmd("promote c1")}))
    )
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
    out = json.loads(
        run_main(monkeypatch, capsys, payload("Write", {"file_path": str(home / "state" / "x")}))
    )
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert run_main(monkeypatch, capsys, payload("Bash", {"command": rcmd("status")})) == ""


# ---------------- subprocess entry ----------------


def _sub(payload_obj, env):
    code = "from reusectl_core import guard; guard.main()"
    p = subprocess.run(
        [sys.executable, "-c", code],
        input=json.dumps(payload_obj).encode(),
        capture_output=True,
        env=env,
        cwd=ROOT,
        timeout=60,
    )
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


# ---------------- verdict-file binding and review-*.json writer restriction ----------------


def _sha(b):
    import hashlib

    return hashlib.sha256(b).hexdigest()


def test_attest_records_verdict_sha_at_stamp(rhome, ws, ctx):
    assert shdec(rcmd("review c1 f"), ctx) == (None, "")
    rec = _rec(attest.key_for("review", "c1"))
    assert rec["verdict_sha"] == _sha(b"verdict-f")
    (ws / "f").write_text("swapped", encoding="utf-8")  # swap after stamping
    assert _rec(attest.key_for("review", "c1"))["verdict_sha"] == _sha(b"verdict-f")
    assert shdec(rcmd("review c1 f"), ctx) == (None, "")  # same session re-stamps
    assert _rec(attest.key_for("review", "c1"))["verdict_sha"] == _sha(b"swapped")


def test_verdict_sha_absolute_path_and_propose_has_none(rhome, ws, ctx):
    assert shdec(rcmd(f'review c2 "{ws / "g"}"'), ctx) == (None, "")
    assert _rec(attest.key_for("review", "c2"))["verdict_sha"] == _sha(b"verdict-g")
    assert shdec(rcmd("propose f g"), ctx) == (None, "")
    assert "verdict_sha" not in _rec(attest.key_for("propose", "f"))


@pytest.mark.parametrize("cmd", ["review c3 missing.json", "review c3", "review c3 ."])
def test_unreadable_verdict_denied_no_attestation(rhome, ws, ctx, cmd):
    assert shdec(rcmd(cmd), ctx)[0] == "deny"
    name = f"{attest.key_for('review', 'c3')}.json"
    assert not (paths.home() / "state" / "attest" / name).exists()


@pytest.fixture
def reviewer(rhome):
    from reusectl_core import sessions

    sessions.put("rev", {"model": "m", "agent_type": "reuse-reviewer", "nested": False, "ts": 1})
    sessions.put("cre", {"model": "m", "agent_type": "", "nested": False, "ts": 1})


@pytest.mark.parametrize("tool", FILE_TOOLS)
def test_review_json_only_reviewer_session_may_write(rhome, reviewer, ctx, tool):
    p = rhome / "tmp" / "review-c1.json"
    assert fdec(tool, p, {**ctx, "session_id": "rev"}) == (None, "")
    for sid in ("cre", "unknown", "", None):
        assert fdec(tool, p, {**ctx, "session_id": sid})[0] == "deny", sid


def test_review_json_missing_sessions_file_denied(rhome, ctx):
    assert fdec("Write", rhome / "tmp" / "review-c1.json", ctx)[0] == "deny"


def test_review_json_nested_and_case(rhome, reviewer, ctx):
    p = rhome / "tmp" / "sub" / "review-x.json"
    assert fdec("Write", p, {**ctx, "session_id": "cre"})[0] == "deny"
    assert fdec("Write", rhome / "tmp" / "other.json", {**ctx, "session_id": "cre"}) == (None, "")


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_shell_review_json_write_denied_for_all(rhome, reviewer, ctx, tool):
    cmd = f"echo x > {rhome}/tmp/review-c1.json"
    for sid in ("rev", "cre", "unknown"):
        assert shdec(cmd, {**ctx, "session_id": sid}, tool)[0] == "deny"


# ---------------- Opus gate fixes: C1 escapes/globs, C2 device paths, I1, I2 ----------------


@pytest.fixture
def gclaude(rhome):
    d = Path.home() / ".claude" / "skills"
    d.mkdir(parents=True)
    (rhome / "state").mkdir(parents=True, exist_ok=True)
    return d


C1_DENY = [
    r"python ~/.claude-re\use/bin/reuse\ctl.py review c1 f",
    "echo x > ~/.claude-re*/state/candidates.json",
    "echo x > ~/.claude-reus?/state/candidates.json",
    "cat ~/.claude-$'\\x72'euse/state/x",
    r"Get-Content ~\.claude-re?use\state\candidates.json",
    r"claude --agent reuse-revi\ewer",
    "claude --agent reuse-rev*",
    "cat ~/.claude-r[e]use/state/x",
    "cat {home}/st*/candidates.json",
    "cat {home}/../reu*/state/x",
    "cat ${{HOME}}/.claude-reuse/x",
]
C1_ASK = [
    r"cp x ~/.cl\aude/skills/x",
    "cp x ~/.cl*/skills/x",
    "cp x ~/.claud?/skills/x",
    "cp x ~/.claude/sk*/x",
]


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("cmd", C1_DENY)
def test_c1_escape_glob_deny(creuse, tool, cmd):
    cmd = cmd.format(home=str(paths.home()).replace("\\", "/"))
    assert shdec(cmd, _cctx(creuse), tool)[0] == "deny", cmd


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("cmd", C1_ASK)
def test_c1_escape_glob_ask(rhome, gclaude, ctx, tool, cmd):
    assert shdec(cmd, ctx, tool)[0] == "ask", cmd


_WIN_BACKSLASH_GLOBS = [
    (r"Get-Content ~\.claude-re*\state\candidates.json", "deny"),
    ("Set-Location ~; cat .c*\\state\\candidates.json", "deny"),
    ("sl ~; cat .c*\\state\\candidates.json", "deny"),
]


@pytest.mark.skipif(os.name != "nt", reason="backslash is a separator only on Windows")
@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("cmd,want", _WIN_BACKSLASH_GLOBS)
def test_backslash_globs_windows(creuse, tool, cmd, want):
    assert shdec(cmd, _cctx(creuse), tool)[0] == want, cmd


@pytest.mark.skipif(os.name != "nt", reason="backslash is a separator only on Windows")
@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_backslash_glob_ask_windows(rhome, gclaude, ctx, tool):
    cmd = r"Copy-Item x ~\.cl*\skills\x"
    assert shdec(cmd, ctx, tool)[0] == "ask", cmd


@pytest.mark.skipif(os.name != "nt", reason="Windows device and share aliases")
@pytest.mark.parametrize(
    "fmt",
    [
        "//?/{h}/state/x",
        "\\\\?\\{h}\\state\\x",
        "\\\\.\\{h}\\state\\x",
        "\\\\?\\GLOBALROOT\\??\\{h}\\state\\x",
        "\\\\?\\Volume{{1234}}\\state\\x",
        "\\\\localhost\\{d}$\\{r}\\state\\x",
        "\\\\127.0.0.1\\{d}$\\{r}\\state\\x",
        "\\\\?\\UNC\\localhost\\{d}$\\{r}\\state\\x",
    ],
)
def test_c2_device_path_aliases(rhome, ctx, fmt):
    h = str(rhome)
    p = fmt.format(h=h, d=h[0], r=h[3:])
    for tool in FILE_TOOLS:
        assert fdec(tool, p, ctx)[0] == "deny", p
    assert shdec(f"echo x > {p}", ctx)[0] == "deny", p


@pytest.mark.skipif(os.name != "nt", reason="Windows device and share aliases")
def test_c2_device_alias_of_asset_dir(rhome, gclaude, ctx):
    p = "\\\\localhost\\" + str(gclaude)[0] + "$\\" + str(gclaude)[3:] + "\\x"
    assert fdec("Write", p, ctx)[0] in ("ask", "deny")


def test_same_object_walk(rhome):
    (rhome / "state").mkdir(parents=True)
    assert guard._same_walk(str(rhome / "state" / "new"), guard._real(str(rhome)))
    assert not guard._same_walk(str(rhome.parent / "other"), guard._real(str(rhome)))


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_i1_token_cap_never_skips(rhome, ctx, tool):
    pad = " ".join(["./a"] * 250)
    assert shdec(f"echo {pad} ; echo x > {rhome}/state/x", ctx, tool)[0] == "deny"
    assert shdec(f"echo {pad}", ctx, tool)[0] == "deny"  # over the cap: deny, never skip


@pytest.mark.skipif(os.name != "nt", reason="8.3 short names are Windows only")
def test_i1_pad_then_short_name(rhome, ctx):
    import ctypes

    (rhome / "state").mkdir(parents=True)
    buf = ctypes.create_unicode_buffer(1024)
    if not ctypes.windll.kernel32.GetShortPathNameW(str(rhome), buf, 1024):
        pytest.skip("no 8.3")
    pad = " ".join(["a"] * 205)
    assert shdec(f"echo {pad} ; echo x > {buf.value}\\state\\x", ctx)[0] == "deny"


def test_filler_words_not_counted(rhome, ctx):
    pad = " ".join(["word"] * 400)
    assert shdec(f"echo {pad}", ctx) == (None, "")


def test_minor_json_unicode_escape_scan(rhome, monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("bug")

    monkeypatch.setattr(guard, "decide", boom)
    raw = b'{"tool_name":"Bash","tool_input":{"command":"cat ~/\\u002eclaude-reuse/x"}}'
    out = json.loads(run_main(monkeypatch, capsys, raw))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_allowlisted_brace_expansion_is_argv_mismatch_not_bypass(rhome, ws, ctx):
    """Brace/tilde expansion in allowlisted args: attested argv differs from executed argv,
    so reusectl refuses on command_sha mismatch (safe failure). Guard cannot see it."""
    assert shdec(rcmd("review c1 {f,g}"), ctx)[0] == "deny"  # literal file does not exist
    assert shdec(rcmd("status ~/{a,b}"), ctx) == (None, "")


def _hooks_guard(monkeypatch, capsys, raw):
    from reusectl_core import hooks

    class _In:
        buffer = io.BytesIO(raw)

    monkeypatch.setattr(sys, "stdin", _In())
    code = None
    try:
        hooks.guard()
    except SystemExit as e:
        code = e.code
    return code, capsys.readouterr()


def _boom():
    raise ImportError("broken")


def test_i2_hooks_guard_fail_closed_governance(rhome, monkeypatch, capsys):
    monkeypatch.setattr(guard, "main", _boom)
    raw = json.dumps(payload("Bash", {"command": rcmd("promote c1")})).encode()
    code, cap = _hooks_guard(monkeypatch, capsys, raw)
    assert code is None
    assert json.loads(cap.out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_i2_hooks_guard_fail_closed_benign_exits_2(rhome, monkeypatch, capsys):
    monkeypatch.setattr(guard, "main", _boom)
    raw = b'{"tool_name":"Bash","tool_input":{"command":"ls"}}'
    code, cap = _hooks_guard(monkeypatch, capsys, raw)
    assert code == 2 and cap.out == "" and "guard unavailable" in cap.err


def test_i2_hooks_guard_normal_path_passes_stdin(rhome, monkeypatch, capsys):
    raw = json.dumps(payload("Write", {"file_path": str(rhome / "state" / "x")})).encode()
    code, cap = _hooks_guard(monkeypatch, capsys, raw)
    assert code is None
    assert json.loads(cap.out)["hookSpecificOutput"]["permissionDecision"] == "deny"


# ---------------- re-gate: budget, braces, hidden entries, cd, over-denial ----------------


@pytest.fixture
def creuse(tmp_path, monkeypatch):
    """Real-looking layout: REUSE_HOME is ~/.claude-reuse (name matters for wildcards)."""
    user = tmp_path / "u"
    user.mkdir()
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("USERPROFILE", str(user))
    h = user / ".claude-reuse"
    (h / "state").mkdir(parents=True)
    (h / "state" / "candidates.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("REUSE_HOME", str(h))
    (user / ".claude" / "skills").mkdir(parents=True)
    return user


def _cctx(user):
    return {**CTX, "cwd": str(user)}


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize(
    "cmd",
    [
        "cat ~/.cl{a,b}ude-reuse/state/x",
        "cat ~/.cl{au,x}de-r{e,x}use/state/x",
        "cat ~/.{claude,other}-reuse/state/x",
        "cat ~/*/state/candidates.json",
        "cat ~/.*/state/candidates.json",
        "cat ~/.c*/state/candidates.json",
        "cat ~/?claude-reuse/state/x".replace("?claude", ".claud?"),
        "cd ~ && cat .c*/state/candidates.json",
        "cd ~; cat .c?aude-reuse/state/candidates.json",
        "pushd ~ && cat .c*/state/candidates.json",
        'cd "~" && cat ".c*/state/candidates.json"',
        "cat .c*/state/candidates.json",  # payload cwd is the home dir
    ],
)
def test_regate_wildcards_braces_hidden_cd(creuse, tool, cmd):
    assert shdec(cmd, _cctx(creuse), tool)[0] == "deny", cmd


def test_regate_cd_elsewhere_relative_glob_ok(creuse, tmp_path):
    other = tmp_path / "elsewhere"
    other.mkdir()
    ctx = {**CTX, "cwd": str(other)}
    assert shdec("cat .c*/state/x", ctx) == (None, "")
    assert shdec("ls ~/{a,b}", ctx) == (None, "")
    assert shdec("ls ~/*", ctx) == (None, "")  # listing the home dir itself is not state access


def test_regate_glob_to_asset_dir_ask_with_cd(creuse):
    assert shdec("cd ~ && cp x .claud?/skills/x", _cctx(creuse))[0] == "ask"
    assert shdec("cp x ~/.cl{a,b}ude/skills/x", _cctx(creuse))[0] == "ask"


@pytest.mark.parametrize(
    "cmd",
    [
        "npm install claude-relay",
        "pip install claude-reader claude-review",
        "git commit -m 'bump claude-reviewer'",
    ],
)
def test_regate_claude_re_prefix_not_overdenied(rhome, ctx, cmd):
    assert shdec(cmd, ctx) == (None, "")


def test_regate_claude_reuse_text_denied(rhome, ctx):
    assert shdec("pip install claude-reuse", ctx)[0] == "deny"
    assert shdec("git commit -m 'about reusectl'", ctx)[0] == "deny"


def test_regate_pathological_glob_denied_or_fast(creuse, monkeypatch):
    monkeypatch.setattr(guard, "BUDGET_SECONDS", 0.5)
    import time as _t

    root = os.path.abspath(os.sep).replace("\\", "/")
    toks = " ".join([f"{root}*/*/*/*"] * 12)
    t0 = _t.monotonic()
    d = shdec(f"ls {toks}", _cctx(creuse))[0]
    assert _t.monotonic() - t0 < guard.BUDGET_SECONDS + 3.0
    assert d in (None, "deny")


def test_regate_budget_exhaustion_denies(creuse, monkeypatch):
    d = creuse / "wide"
    d.mkdir()
    for i in range(20):
        (d / f"f{i}").write_text("x", encoding="utf-8")
    monkeypatch.setattr(guard, "BUDGET_ENTRIES", 1)
    # wildcard directory that leads towards governance paths: scanning exceeds budget
    assert shdec(f"cat {creuse.as_posix()}/*", _cctx(creuse))[0] == "deny"
    monkeypatch.setattr(guard, "BUDGET_ENTRIES", 2000)
    monkeypatch.setattr(guard, "BUDGET_SECONDS", -1.0)
    assert shdec(f"cat {creuse.as_posix()}/*/x", _cctx(creuse))[0] == "deny"


def test_regate_padding_cannot_hide_state_write(creuse):
    pad = " ".join(["/*/*/*/*"] * 40)
    cmd = f"ls {pad} ; echo x > ~/.claude-reuse/state/x"
    assert shdec(cmd, _cctx(creuse))[0] == "deny"
    cmd2 = f"ls {pad} ; echo x > ~/.cl{{a,b}}ude-reuse/state/x"
    assert shdec(cmd2, _cctx(creuse))[0] == "deny"


# ---------------- re-gate 3: non-wildcard work is inside the budget ----------------


def _deep(n, depth):
    return " ".join("C:/" + "/".join(["d"] * depth) + f"/x{i}" for i in range(n))


def test_regate3_199_deep_tokens_and_cds_deny_fast(creuse, monkeypatch):
    monkeypatch.setattr(guard, "BUDGET_SECONDS", 0.5)
    import time as _t

    cds = " ; ".join(f"cd {creuse.as_posix()}/d{i}" for i in range(8))
    t0 = _t.monotonic()
    d = shdec(f"echo {_deep(199, 60)} ; {cds}", _cctx(creuse))[0]
    assert d == "deny"
    assert _t.monotonic() - t0 < guard.BUDGET_SECONDS + 3.0


def test_regate3_many_moderate_tokens_deny_fast(creuse, monkeypatch):
    monkeypatch.setattr(guard, "BUDGET_SECONDS", 0.5)
    import time as _t

    cds = " ; ".join(f"cd {creuse.as_posix()}/d{i}" for i in range(8))
    t0 = _t.monotonic()
    d = shdec(f"echo {_deep(199, 30)} ; {cds}", _cctx(creuse))[0]
    assert d in ("deny", None)
    assert _t.monotonic() - t0 < guard.BUDGET_SECONDS + 3.0


def test_regate3_budget_applies_to_plain_path_tokens(creuse, monkeypatch):
    monkeypatch.setattr(guard, "BUDGET_ENTRIES", 5)
    assert shdec(f"echo {_deep(5, 10)}", _cctx(creuse))[0] == "deny"
    monkeypatch.setattr(guard, "BUDGET_ENTRIES", 2000)
    assert shdec("echo a/b ./c", _cctx(creuse)) == (None, "")


def test_regate3_deep_token_denied(creuse):
    assert shdec("cat " + "/".join(["d"] * 60), _cctx(creuse))[0] == "deny"


@pytest.mark.skipif(os.name != "nt", reason="8.3 short names are Windows only")
def test_regate3_short_name_after_padding_denied_fast(creuse, monkeypatch):
    monkeypatch.setattr(guard, "BUDGET_SECONDS", 0.5)
    import ctypes
    import time as _t

    buf = ctypes.create_unicode_buffer(1024)
    if not ctypes.windll.kernel32.GetShortPathNameW(str(paths.home()), buf, 1024):
        pytest.skip("no 8.3")
    t0 = _t.monotonic()
    cmd = f"echo {_deep(40, 30)} ; echo x > {buf.value}\\state\\candidates.json"
    assert shdec(cmd, _cctx(creuse))[0] == "deny"
    assert _t.monotonic() - t0 < guard.BUDGET_SECONDS + 3.0


# ---------------- PowerShell propose/review positive path ----------------


@pytest.mark.parametrize("prefix", ["", "& "])
def test_powershell_review_and_propose_attested(rhome, ws, ctx, prefix):
    for sub, args, key_arg in (("review", "c7 f", "c7"), ("propose", "f g", "f")):
        cmd = prefix + rcmd(f"{sub} {args}")
        assert shdec(cmd, ctx, "PowerShell") == (None, "")
        rec = _rec(attest.key_for(sub, key_arg))
        assert rec["command_sha"] == attest.command_sha([sub, *args.split()])
    assert _rec(attest.key_for("review", "c7"))["verdict_sha"] == _sha(b"verdict-f")


def test_powershell_prefix_still_denied_in_bash(rhome, ws, ctx):
    assert shdec("& " + rcmd("review c7 f"), ctx, "Bash")[0] == "deny"
    assert shdec("& " + rcmd("review c7 f; ls"), ctx, "PowerShell")[0] == "deny"
