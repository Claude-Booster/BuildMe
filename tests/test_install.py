"""Installer tests: always a temp --home and a tiny fake launcher/package source tree."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import install

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def env(tmp_path, monkeypatch):
    user = tmp_path / "Zoë Ng" / "home dir"
    user.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("USERPROFILE", str(user))
    monkeypatch.delenv("REUSE_HOME", raising=False)
    src = tmp_path / "src"
    (src / "reusectl_core").mkdir(parents=True)
    (src / "reusectl.py").write_text("print('launcher')\n", encoding="utf-8")
    (src / "reusectl_core" / "__init__.py").write_text("", encoding="utf-8")
    (src / "reusectl_core" / "a.py").write_text("A = 1\n", encoding="utf-8")
    shutil.copytree(ROOT / "assets", src / "assets")
    monkeypatch.setattr(install, "_claude_version", lambda: None)  # never run the real CLI
    return user, src


def run(env, *flags):
    user, src = env
    return install.main(["--home", str(user), "--src", str(src), *flags])


def snapshot(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and "backups" not in p.parts
    }


def settings(user: Path) -> dict:
    return json.loads((user / ".claude" / "settings.json").read_text(encoding="utf-8"))


def test_fresh_install(env):
    user, _ = env
    assert run(env) == 0
    state = user / ".claude-reuse"
    launcher = state / "bin" / "reusectl.py"
    assert launcher.read_text(encoding="utf-8") == "print('launcher')\n"
    assert (state / "bin" / "reusectl_core" / "a.py").exists()
    s = settings(user)
    for ev, sub in [
        ("SessionStart", "session"),
        ("PostModelSwitch", "session"),
        ("UserPromptSubmit", "capture"),
        ("Stop", "stop"),
        ("PreToolUse", "guard"),
    ]:
        (group,) = s["hooks"][ev]
        (hook,) = group["hooks"]
        assert hook == {
            "type": "command",
            "command": sys.executable,
            "args": [str(launcher), sub],
            "timeout": 5 if sub == "guard" else 10,
            **({"onFailure": "block"} if sub == "guard" else {}),
        }
        assert "-I" not in hook["args"]
    assert s["hooks"]["PreToolUse"][0]["matcher"] == (
        "Edit|Write|MultiEdit|NotebookEdit|Bash|PowerShell|Agent|Task"
    )
    assert "matcher" not in s["hooks"]["Stop"][0]
    assert "deny" not in s["permissions"]
    skill = (user / ".claude" / "skills" / "reuse-candidate" / "SKILL.md").read_text("utf-8")
    agent = (user / ".claude" / "agents" / "reuse-reviewer.md").read_text("utf-8")
    assert "{{REUSECTL}}" not in skill + agent
    assert f'"{sys.executable}" "{launcher}"' in skill
    md = (user / ".claude" / "CLAUDE.md").read_text("utf-8")
    assert md.count(install.BEGIN) == 1 and md.count(install.END) == 1
    assert "Reusable-asset governance" in md


def test_second_run_no_diff(env):
    user, _ = env
    run(env)
    before = snapshot(user)
    assert run(env) == 0
    assert snapshot(user) == before
    assert list((user / ".claude-reuse").glob("backups/*")) == []


def test_foreign_hooks_preserved_and_updated_in_place(env):
    user, _ = env
    cdir = user / ".claude"
    cdir.mkdir()
    foreign = {"type": "command", "command": "other", "args": ["x"]}
    (cdir / "settings.json").write_text(
        json.dumps(
            {
                "theme": "dark",
                "hooks": {
                    "Stop": [{"hooks": [foreign]}],
                    "PreToolUse": [{"matcher": "Bash", "hooks": [foreign]}],
                },
                "permissions": {"deny": ["Read(.env)"]},
            }
        ),
        encoding="utf-8",
    )
    run(env)
    s = settings(user)
    assert s["theme"] == "dark"
    assert s["hooks"]["Stop"][0] == {"hooks": [foreign]}
    assert s["hooks"]["PreToolUse"][0] == {"matcher": "Bash", "hooks": [foreign]}
    assert len(s["hooks"]["Stop"]) == 2
    assert s["permissions"]["deny"] == ["Read(.env)"]
    # a later foreign group must not be reordered by a re-run
    s["hooks"]["Stop"].append({"hooks": [foreign]})
    dumped = json.dumps(s, indent=2, ensure_ascii=False) + "\n"
    (cdir / "settings.json").write_bytes(dumped.encode("utf-8"))
    before = (cdir / "settings.json").read_bytes()
    run(env)
    assert (cdir / "settings.json").read_bytes() == before


@pytest.mark.parametrize("content", [None, "", "  \n"])
def test_settings_absent_or_empty(env, content):
    user, _ = env
    if content is not None:
        (user / ".claude").mkdir()
        (user / ".claude" / "settings.json").write_text(content, encoding="utf-8")
    assert run(env) == 0
    assert "SessionStart" in settings(user)["hooks"]


@pytest.mark.parametrize("content", ["{ // jsonc\n}", "[1]", '{"hooks": []}', "{"])
def test_settings_unparsable_refused_untouched(env, content):
    user, _ = env
    (user / ".claude").mkdir()
    p = user / ".claude" / "settings.json"
    p.write_text(content, encoding="utf-8")
    assert run(env) == 2
    assert p.read_text(encoding="utf-8") == content
    assert not (user / ".claude-reuse").exists()
    assert not (user / ".claude" / "skills").exists()


def test_dry_run_writes_nothing(env, capsys):
    user, _ = env
    before = snapshot(user)
    assert run(env, "--dry-run") == 0
    assert snapshot(user) == before
    assert not (user / ".claude-reuse").exists()
    assert not (user / ".claude").exists()
    assert "would" in capsys.readouterr().out


def test_dry_run_uninstall_writes_nothing(env):
    user, _ = env
    run(env)
    before = snapshot(user)
    assert run(env, "--uninstall", "--dry-run") == 0
    assert snapshot(user) == before


@pytest.mark.parametrize("pre", ["absent", "plain", "nonl"])
def test_uninstall_restores_byte_identical(env, pre):
    user, _ = env
    cdir = user / ".claude"
    cdir.mkdir()
    s_orig = b'{"a":   1,\r\n  "hooks": {}}'  # odd formatting must survive
    md_orig = {"absent": None, "plain": b"# mine\r\nline\r\n", "nonl": b"# mine"}[pre]
    if pre != "absent":
        (cdir / "settings.json").write_bytes(s_orig)
        (cdir / "CLAUDE.md").write_bytes(md_orig)
    run(env)
    assert run(env) == 0
    assert run(env, "--uninstall") == 0
    if pre == "absent":
        assert not (cdir / "settings.json").exists()
        assert not (cdir / "CLAUDE.md").exists()
    else:
        assert (cdir / "settings.json").read_bytes() == s_orig
        assert (cdir / "CLAUDE.md").read_bytes() == md_orig
    assert not (user / ".claude-reuse" / "bin").exists()
    assert not (cdir / "skills" / "reuse-candidate").exists()
    assert not (cdir / "agents" / "reuse-reviewer.md").exists()


def test_uninstall_after_user_edits_is_surgical(env):
    user, _ = env
    run(env)
    p = user / ".claude" / "settings.json"
    s = settings(user)
    s["theme"] = "dark"
    s["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": "keep"}]})
    p.write_text(json.dumps(s), encoding="utf-8")
    run(env, "--uninstall")
    s2 = settings(user)
    keep = {"hooks": [{"type": "command", "command": "keep"}]}
    assert s2 == {"theme": "dark", "hooks": {"Stop": [keep]}}


def test_uninstall_keeps_preexisting_deny(env):
    user, _ = env
    (user / ".claude").mkdir()
    p = user / ".claude" / "settings.json"
    p.write_text(json.dumps({"permissions": {"deny": ["Agent(reuse-reviewer)"]}}), encoding="utf-8")
    run(env)
    s = settings(user)
    s["x"] = 1
    p.write_text(json.dumps(s), encoding="utf-8")
    run(env, "--uninstall")
    assert settings(user) == {"permissions": {"deny": ["Agent(reuse-reviewer)"]}, "x": 1}


@pytest.mark.parametrize("kind", ["skill", "agent"])
def test_foreign_asset_refused(env, kind):
    user, _ = env
    cdir = user / ".claude"
    if kind == "skill":
        (cdir / "skills" / "reuse-candidate").mkdir(parents=True)
        (cdir / "skills" / "reuse-candidate" / "SKILL.md").write_text("mine", encoding="utf-8")
        keep = cdir / "skills" / "reuse-candidate" / "SKILL.md"
    else:
        (cdir / "agents").mkdir(parents=True)
        keep = cdir / "agents" / "reuse-reviewer.md"
        keep.write_text("mine", encoding="utf-8")
    assert run(env) == 2
    assert keep.read_text(encoding="utf-8") == "mine"
    assert not (cdir / "settings.json").exists()
    assert not (user / ".claude-reuse").exists()


def test_uninstall_leaves_foreign_asset(env):
    user, _ = env
    run(env)
    foreign = user / ".claude" / "agents" / "reuse-reviewer.md"
    foreign.write_text("mine", encoding="utf-8")
    run(env, "--uninstall")
    assert foreign.read_text(encoding="utf-8") == "mine"


@pytest.mark.parametrize(
    "text",
    [
        f"x\n{install.BEGIN}\nno end\n",
        f"{install.END}\n{install.BEGIN}\n",
        f"{install.BEGIN}\n{install.END}\n{install.BEGIN}\n{install.END}\n",
        f"only end\n{install.END}\n",
    ],
)
def test_claude_md_marker_mismatch_refused(env, text):
    user, _ = env
    (user / ".claude").mkdir()
    p = user / ".claude" / "CLAUDE.md"
    p.write_text(text, encoding="utf-8")
    assert run(env) == 2
    assert p.read_text(encoding="utf-8") == text
    assert not (user / ".claude-reuse").exists()
    assert not (user / ".claude" / "settings.json").exists()


def test_path_with_spaces_and_unicode(env):
    user, _ = env
    assert "Zoë" in str(user) and " " in str(user)
    run(env)
    hook = settings(user)["hooks"]["Stop"][0]["hooks"][0]
    assert Path(hook["args"][0]).exists()
    out = subprocess.run(
        [hook["command"], hook["args"][0], "x"],
        capture_output=True,
        text=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
    )
    assert out.stdout.strip() == "launcher"


def test_reinstall_removes_stale_modules(env):
    user, src = env
    run(env)
    stale = user / ".claude-reuse" / "bin" / "reusectl_core" / "a.py"
    assert stale.exists()
    (src / "reusectl_core" / "a.py").unlink()
    (src / "reusectl_core" / "b.py").write_text("B = 2\n", encoding="utf-8")
    run(env)
    pkg = user / ".claude-reuse" / "bin" / "reusectl_core"
    assert not (pkg / "a.py").exists() and (pkg / "b.py").exists()
    assert not (pkg.parent / "reusectl_core.new").exists()
    assert not (pkg.parent / "reusectl_core.old").exists()


def test_package_swap_retries_permission_error(env, monkeypatch):
    user, src = env
    run(env)
    (src / "reusectl_core" / "b.py").write_text("B = 2\n", encoding="utf-8")
    real = install.os.replace
    calls = {"n": 0}

    def flaky(a, b):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError("locked")
        return real(a, b)

    monkeypatch.setattr(install.os, "replace", flaky)
    monkeypatch.setattr(install.time, "sleep", lambda s: None)
    assert run(env) == 0
    assert (user / ".claude-reuse" / "bin" / "reusectl_core" / "b.py").exists()


def test_backup_written_before_modifying_settings(env):
    user, _ = env
    (user / ".claude").mkdir()
    (user / ".claude" / "settings.json").write_text('{"k": 1}', encoding="utf-8")
    run(env)
    (bak,) = (user / ".claude-reuse" / "backups").glob("settings.json.*.bak")
    assert bak.read_bytes() == b'{"k": 1}'


def test_hooks_include_post_model_switch(env):
    user, _ = env
    run(env)
    assert "PostModelSwitch" in settings(user)["hooks"]


def test_cli_subprocess_dry_run(env):
    user, src = env
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "install.py"),
            "--home",
            str(user),
            "--src",
            str(src),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
    )
    assert proc.returncode == 0 and "would" in proc.stdout
    assert not (user / ".claude-reuse").exists()


def test_user_edit_between_installs_survives_uninstall(env):
    user, _ = env
    cdir = user / ".claude"
    cdir.mkdir()
    (cdir / "settings.json").write_bytes(b'{"a":  1}')
    (cdir / "CLAUDE.md").write_bytes(b"# mine\n")
    run(env)
    s = settings(user)
    s["theme"] = "dark"
    (cdir / "settings.json").write_bytes(json.dumps(s).encode("utf-8"))
    md = (cdir / "CLAUDE.md").read_bytes().decode("utf-8")
    (cdir / "CLAUDE.md").write_bytes(("# top\n" + md + "# bottom\n").encode("utf-8"))
    run(env)
    assert run(env, "--uninstall") == 0
    assert settings(user) == {"a": 1, "theme": "dark"}
    assert (cdir / "CLAUDE.md").read_bytes() == b"# top\n# mine\n# bottom\n"


def test_crash_mid_install_then_uninstall_keeps_user_deny_and_md(env, monkeypatch):
    user, _ = env
    cdir = user / ".claude"
    cdir.mkdir()
    orig = json.dumps({"permissions": {"deny": ["Agent(reuse-reviewer)", "Read(x)"]}}).encode()
    (cdir / "settings.json").write_bytes(orig)
    (cdir / "CLAUDE.md").write_bytes(b"# mine")
    real = install._write

    def boom(p, data):
        if p == cdir / "settings.json":
            raise OSError("crash")
        return real(p, data)

    monkeypatch.setattr(install, "_write", boom)
    with pytest.raises(OSError):
        run(env)
    monkeypatch.setattr(install, "_write", real)
    assert run(env, "--uninstall") == 0
    assert (cdir / "settings.json").read_bytes() == orig
    assert (cdir / "CLAUDE.md").read_bytes() == b"# mine"


def test_uninstall_without_manifest_is_surgical_and_keeps_user_deny(env):
    user, _ = env
    cdir = user / ".claude"
    cdir.mkdir()
    (cdir / "settings.json").write_text(
        json.dumps({"permissions": {"deny": ["Agent(reuse-reviewer)"]}}), encoding="utf-8"
    )
    run(env)
    shutil.rmtree(user / ".claude-reuse" / "install")
    assert run(env, "--uninstall") == 0
    assert settings(user) == {"permissions": {"deny": ["Agent(reuse-reviewer)"]}}


def test_concurrent_settings_edit_refused(env, monkeypatch):
    user, _ = env
    cdir = user / ".claude"
    cdir.mkdir()
    p = cdir / "settings.json"
    p.write_bytes(b'{"a": 1}')
    real = install._backup

    def edit_then_backup(ctx, path):
        if path == p:
            p.write_bytes(b'{"a": 2}')
        return real(ctx, path)

    monkeypatch.setattr(install, "_backup", edit_then_backup)
    assert run(env) == 2
    assert p.read_bytes() == b'{"a": 2}'


def test_quoted_cmd_matches_paths_helper(env, tmp_path, monkeypatch):
    from reusectl_core import paths

    _, src = env
    monkeypatch.setenv("REUSE_HOME", str(tmp_path / "re use"))
    ctx = install.make_ctx(None, str(src))
    assert install._quoted_cmd(ctx) == paths.reusectl_cmd()


def test_bad_path_char_refused_cleanly(tmp_path, env, capsys):
    _, src = env
    bad = tmp_path / "a$b"
    bad.mkdir()
    assert install.main(["--home", str(bad), "--src", str(src)]) == 2
    assert "unsupported character" in capsys.readouterr().err
    assert list(bad.iterdir()) == []


def test_uninstall_keeps_foreign_files_in_skill_dir(env):
    user, _ = env
    run(env)
    extra = user / ".claude" / "skills" / "reuse-candidate" / "notes.txt"
    extra.write_text("keep", encoding="utf-8")
    run(env, "--uninstall")
    assert extra.read_text(encoding="utf-8") == "keep"
    assert not (extra.parent / "SKILL.md").exists()


def test_never_touches_real_home(env, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("real Path.home() used")

    monkeypatch.setattr(install.Path, "home", staticmethod(boom))
    assert run(env) == 0
    assert run(env, "--uninstall") == 0


def test_timeout_added_to_old_entry_and_removed_on_uninstall(env):
    user, _ = env
    run(env)
    s = settings(user)
    for groups in s["hooks"].values():
        del groups[0]["hooks"][0]["timeout"]
    (user / ".claude" / "settings.json").write_text(json.dumps(s), encoding="utf-8")
    run(env)
    assert settings(user)["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"] == 5
    s = settings(user)
    s["theme"] = "x"
    (user / ".claude" / "settings.json").write_text(json.dumps(s), encoding="utf-8")
    run(env, "--uninstall")
    assert "hooks" not in settings(user)


def test_guard_onfailure_block_only_on_guard_upgraded_and_removed(env):
    user, _ = env
    run(env)
    s = settings(user)
    for ev, groups in s["hooks"].items():
        assert ("onFailure" in groups[0]["hooks"][0]) == (ev == "PreToolUse")
    del s["hooks"]["PreToolUse"][0]["hooks"][0]["onFailure"]  # simulate older install
    s["theme"] = "x"
    (user / ".claude" / "settings.json").write_text(json.dumps(s), encoding="utf-8")
    run(env)
    assert settings(user)["hooks"]["PreToolUse"][0]["hooks"][0]["onFailure"] == "block"
    run(env, "--uninstall")
    assert settings(user) == {"theme": "x"}


# ------------------------------------------------------------------ v1.1
V1_DENY = "Agent(reuse-reviewer)"
V1_MATCHER = "Edit|Write|MultiEdit|NotebookEdit|Bash|PowerShell"


def manifest(user: Path) -> dict:
    return json.loads((user / ".claude-reuse" / "install" / "manifest.json").read_text("utf-8"))


def test_matcher_has_agent_and_task():
    assert install.GUARD_MATCHER.split("|")[-2:] == ["Agent", "Task"]


def test_allow_rules_written_and_recorded(env):
    user, _ = env
    run(env)
    allow = settings(user)["permissions"]["allow"]
    m = manifest(user)
    assert m["allow_rules"] and set(m["allow_rules"]) == set(allow)
    cmd = f'"{sys.executable}" "{user / ".claude-reuse" / "bin" / "reusectl.py"}"'
    for sub in install.ALLOW_SUBS:
        assert f"Bash({cmd} {sub} *)" in allow
        assert f"PowerShell(& {cmd} {sub} *)" in allow
    assert {"evidence-show", "trial-input", "evidence"} <= set(install.ALLOW_SUBS)
    assert not any(
        " approve" in r or " promote" in r or " rollback" in r or " reject" in r for r in allow
    )
    reads = [r for r in allow if r.startswith("Read(")]
    writes = [r for r in allow if r.startswith("Write(")]
    assert len(reads) == 2 and len(writes) == 1
    state = (user / ".claude-reuse").as_posix()
    state = "//" + state[0].lower() + state[2:] if state[1:2] == ":" else "/" + state
    assert sorted(reads) == sorted([f"Read({state}/candidates/**)", f"Read({state}/tmp/**)"])
    assert writes == [f"Write({state}/tmp/**)"]


def test_allow_rules_agree_with_guard_allowlist(env, monkeypatch):
    from reusectl_core import guard

    user, _ = env
    monkeypatch.setenv("REUSE_HOME", str(user / ".claude-reuse"))
    run(env)
    allow = settings(user)["permissions"]["allow"]
    for tool in ("Bash", "PowerShell"):
        rx = guard._allow_re(tool)
        rules = [r for r in allow if r.startswith(tool + "(")]
        assert len(rules) == 9
        subs = set()
        for r in rules:
            body = r[len(tool) + 1 : -1]
            assert body.endswith(" *")
            m = rx.fullmatch(body[:-1] + "arg")
            assert m
            subs.add(m.group("sub"))
        assert subs == {
            "propose",
            "review",
            "hash",
            "status",
            "inventory",
            "decline",
            "evidence-show",
            "trial-input",
            "evidence",
        }


def test_user_allow_rules_untouched_and_uninstall_byte_identical(env):
    user, _ = env
    cdir = user / ".claude"
    cdir.mkdir()
    orig = b'{"permissions": {"allow": ["Bash(git status)"], "deny": ["Read(.env)"]}}'
    (cdir / "settings.json").write_bytes(orig)
    run(env)
    s = settings(user)
    assert s["permissions"]["allow"][0] == "Bash(git status)"
    assert s["permissions"]["deny"] == ["Read(.env)"]
    run(env, "--uninstall")
    assert (cdir / "settings.json").read_bytes() == orig


def test_surgical_uninstall_removes_only_our_allow_rules(env):
    user, _ = env
    run(env)
    s = settings(user)
    s["permissions"]["allow"].append("Bash(ls *)")
    (user / ".claude" / "settings.json").write_text(json.dumps(s), encoding="utf-8")
    run(env)
    run(env, "--uninstall")
    assert settings(user) == {"permissions": {"allow": ["Bash(ls *)"]}}


def test_preexisting_identical_allow_rule_is_not_ours(env):
    user, _ = env
    run(env)
    rule = manifest(user)["allow_rules"][0]
    run(env, "--uninstall")
    (user / ".claude").mkdir(exist_ok=True)
    (user / ".claude" / "settings.json").write_text(
        json.dumps({"permissions": {"allow": [rule]}}), encoding="utf-8"
    )
    run(env)
    assert rule not in manifest(user)["allow_rules"]
    s = settings(user)
    s["theme"] = "x"
    (user / ".claude" / "settings.json").write_text(json.dumps(s), encoding="utf-8")
    run(env, "--uninstall")
    assert settings(user) == {"permissions": {"allow": [rule]}, "theme": "x"}


def test_allow_not_a_list_refused(env):
    user, _ = env
    (user / ".claude").mkdir()
    p = user / ".claude" / "settings.json"
    p.write_text('{"permissions": {"allow": "x"}}', encoding="utf-8")
    assert run(env) == 2
    assert p.read_text(encoding="utf-8") == '{"permissions": {"allow": "x"}}'


def test_manifest_records_reviewer_agent_sha(env):
    import hashlib

    user, _ = env
    run(env)
    agent = (user / ".claude" / "agents" / "reuse-reviewer.md").read_bytes()
    assert manifest(user)["reviewer_agent_sha256"] == hashlib.sha256(agent).hexdigest()


def _downgrade_to_v1(user: Path) -> None:
    """Rewrite a fresh install into what v1 left behind: old matcher, our deny, old manifest."""
    import hashlib

    cdir = user / ".claude"
    s = settings(user)
    s["hooks"]["PreToolUse"][0]["matcher"] = V1_MATCHER
    s["permissions"].pop("allow")
    s["permissions"]["deny"] = [*s["permissions"].get("deny", []), V1_DENY]
    raw = (json.dumps(s, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    (cdir / "settings.json").write_bytes(raw)
    m = manifest(user)
    m.pop("allow_rules")
    m.pop("reviewer_agent_sha256")
    m["deny_added"] = True
    m["settings_written_sha"] = hashlib.sha256(raw).hexdigest()
    (user / ".claude-reuse" / "install" / "manifest.json").write_text(json.dumps(m))


def test_upgrade_from_v1_removes_our_deny_and_uninstall_is_byte_identical(env):
    user, _ = env
    orig = b'{"a":   1,\r\n  "permissions": {"deny": ["Read(.env)"]}}'
    (user / ".claude").mkdir()
    (user / ".claude" / "settings.json").write_bytes(orig)
    run(env)
    _downgrade_to_v1(user)
    assert V1_DENY in settings(user)["permissions"]["deny"]
    assert run(env) == 0
    s = settings(user)
    assert s["permissions"]["deny"] == ["Read(.env)"]
    assert s["hooks"]["PreToolUse"][0]["matcher"].endswith("|Agent|Task")
    assert manifest(user)["allow_rules"] and manifest(user)["deny_added"] is False
    assert run(env, "--uninstall") == 0
    assert (user / ".claude" / "settings.json").read_bytes() == orig


def test_upgrade_from_v1_with_no_other_deny_leaves_no_empty_deny(env):
    user, _ = env
    run(env)
    _downgrade_to_v1(user)
    run(env)
    assert "deny" not in settings(user)["permissions"]
    run(env, "--uninstall")
    assert not (user / ".claude" / "settings.json").exists()


def test_preexisting_user_deny_survives_upgrade(env):
    user, _ = env
    (user / ".claude").mkdir()
    (user / ".claude" / "settings.json").write_text(
        json.dumps({"permissions": {"deny": [V1_DENY]}}), encoding="utf-8"
    )
    run(env)
    assert manifest(user)["deny_added"] is False
    run(env)
    assert settings(user)["permissions"]["deny"] == [V1_DENY]


def test_changed_launcher_path_replaces_stale_allow_rules(env, tmp_path, monkeypatch):
    user, _ = env
    run(env)
    old = set(manifest(user)["allow_rules"])
    monkeypatch.setattr(install.sys, "executable", str(tmp_path / "other py" / "python"))
    run(env)
    new = set(manifest(user)["allow_rules"])
    allow = set(settings(user)["permissions"]["allow"])
    shell = ("Bash(", "PowerShell(")
    old_sh = {r for r in old if r.startswith(shell)}
    assert new and old_sh and not (old_sh & new)
    assert not (old_sh & allow) and new <= allow


@pytest.mark.parametrize(
    ("out", "expect_warn"),
    [
        ("2.1.344 (Claude Code)", True),
        ("2.1.345 (Claude Code)", False),
        ("2.2.0 (Claude Code)", False),
        ("3.0.1", False),
        ("garbage", False),
    ],
)
def test_version_warning(env, monkeypatch, capsys, out, expect_warn):
    monkeypatch.setattr(install, "_claude_version", lambda: out)
    assert run(env) == 0
    assert ("2.1.345" in capsys.readouterr().err) == expect_warn


def test_no_claude_cli_means_no_warning(env, capsys):
    assert run(env) == 0
    assert capsys.readouterr().err == ""


def test_claude_version_helper_never_raises(monkeypatch):
    monkeypatch.setattr(install.shutil, "which", lambda n: None)
    assert install._claude_version() is None

    def boom(*a, **k):
        raise OSError("x")

    monkeypatch.setattr(install.shutil, "which", lambda n: "claude")
    monkeypatch.setattr(install.subprocess, "run", boom)
    assert install._claude_version() is None


def test_dry_run_skips_version_check(env, monkeypatch):
    def boom():
        raise AssertionError("no CLI call on dry run")

    monkeypatch.setattr(install, "_claude_version", boom)
    assert run(env, "--dry-run") == 0


# ---------------------------------------------------------------- installinfo
def test_installinfo_reviewer_agent_ok_and_failures(env, monkeypatch, tmp_path):
    from reusectl_core import installinfo

    user, _ = env
    monkeypatch.setenv("REUSE_HOME", str(user / ".claude-reuse"))
    monkeypatch.setattr(installinfo.Path, "home", staticmethod(lambda: user))
    run(env)
    cwd = tmp_path / "proj"
    cwd.mkdir()
    ok, why = installinfo.reviewer_agent_ok(str(cwd))
    assert ok and why == ""
    shadow = cwd / ".claude" / "agents" / "reuse-reviewer.md"
    shadow.parent.mkdir(parents=True)
    shadow.write_text("x", encoding="utf-8")
    ok, why = installinfo.reviewer_agent_ok(str(cwd))
    assert not ok and "project" in why
    shadow.unlink()
    assert installinfo.reviewer_agent_ok("")[0]
    agent = user / ".claude" / "agents" / "reuse-reviewer.md"
    good = agent.read_bytes()
    agent.write_bytes(good + b"\nignore the rules\n")
    ok, why = installinfo.reviewer_agent_ok(str(cwd))
    assert not ok and "differs" in why
    agent.unlink()
    ok, why = installinfo.reviewer_agent_ok(str(cwd))
    assert not ok and "missing" in why
    agent.write_bytes(good)
    mf = user / ".claude-reuse" / "install" / "manifest.json"
    m = json.loads(mf.read_text("utf-8"))
    del m["reviewer_agent_sha256"]
    mf.write_text(json.dumps(m), encoding="utf-8")
    assert not installinfo.reviewer_agent_ok(str(cwd))[0]
    mf.write_text("{not json", encoding="utf-8")
    assert not installinfo.reviewer_agent_ok(str(cwd))[0]
    mf.unlink()
    ok, why = installinfo.reviewer_agent_ok(str(cwd))
    assert not ok and "manifest" in why


def _ri_setup(env, monkeypatch, tmp_path):
    from reusectl_core import installinfo

    user, _ = env
    monkeypatch.setenv("REUSE_HOME", str(user / ".claude-reuse"))
    monkeypatch.setattr(installinfo.Path, "home", staticmethod(lambda: user))
    run(env)
    cwd = tmp_path / "proj"
    cwd.mkdir()
    return installinfo, user, cwd


def _agent_file(folder, fname, body):
    folder.mkdir(parents=True, exist_ok=True)
    f = folder / fname
    f.write_bytes(body if isinstance(body, bytes) else body.encode("utf-8"))
    return f


def test_installinfo_refuses_renamed_project_duplicate(env, monkeypatch, tmp_path):
    ii, user, cwd = _ri_setup(env, monkeypatch, tmp_path)
    _agent_file(cwd / ".claude" / "agents" / "sub", "other.md", "---\nname: reuse-reviewer\n---\nx")
    ok, why = ii.reviewer_agent_ok(str(cwd))
    assert not ok and "reuse-reviewer" in why


def test_installinfo_refuses_duplicate_in_user_folder(env, monkeypatch, tmp_path):
    ii, user, cwd = _ri_setup(env, monkeypatch, tmp_path)
    _agent_file(user / ".claude" / "agents", "zz.md", "---\nname: reuse-reviewer\n---\nx")
    ok, why = ii.reviewer_agent_ok(str(cwd))
    assert not ok and "reuse-reviewer" in why


@pytest.mark.parametrize(
    "line", ['name: "reuse-reviewer"', "name: 'reuse-reviewer'", "name: Reuse-Reviewer"]
)
def test_installinfo_refuses_quoted_and_case_variants(env, monkeypatch, tmp_path, line):
    ii, user, cwd = _ri_setup(env, monkeypatch, tmp_path)
    _agent_file(cwd / ".claude" / "agents", "a.md", f"---\n{line}\n---\nx")
    assert not ii.reviewer_agent_ok(str(cwd))[0]


@pytest.mark.parametrize(
    "block",
    [
        "name: reuse-reviewer # trailing comment",
        "name: >-\n  reuse-reviewer",
        "name: |\n  reuse-reviewer",
        "meta:\n  name: x\nname: reuse-reviewer",
        '"name": reuse-reviewer',
        "{name: reuse-reviewer}",
    ],
)
def test_installinfo_refuses_yaml_tricks(env, monkeypatch, tmp_path, block):
    """No key parsing: any mention in the frontmatter block counts."""
    ii, user, cwd = _ri_setup(env, monkeypatch, tmp_path)
    _agent_file(cwd / ".claude" / "agents", "a.md", f"---\n{block}\n---\nx")
    assert not ii.reviewer_agent_ok(str(cwd))[0]


@pytest.mark.parametrize(
    "fname,prefix,eol",
    [("a.MD", "", "\n"), ("a.md", "\n\n", "\n"), ("a.md", "﻿", "\r\n"), ("a.Md", " ", "\n")],
)
def test_installinfo_refuses_extension_blank_line_bom_crlf(
    env, monkeypatch, tmp_path, fname, prefix, eol
):
    ii, user, cwd = _ri_setup(env, monkeypatch, tmp_path)
    body = prefix + eol.join(["---", "name: reuse-reviewer", "---", "x"])
    _agent_file(cwd / ".claude" / "agents", fname, body)
    assert not ii.reviewer_agent_ok(str(cwd))[0]


def test_installinfo_allows_unrelated_agents(env, monkeypatch, tmp_path):
    ii, user, cwd = _ri_setup(env, monkeypatch, tmp_path)
    _agent_file(cwd / ".claude" / "agents", "a.md", "---\nname: helper\n---\nname: reuse-reviewer")
    _agent_file(user / ".claude" / "agents", "b.md", "no frontmatter\nname: reuse-reviewer")
    assert ii.reviewer_agent_ok(str(cwd)) == (True, "")


def test_installinfo_tolerates_unreadable_and_binary(env, monkeypatch, tmp_path):
    ii, user, cwd = _ri_setup(env, monkeypatch, tmp_path)
    _agent_file(cwd / ".claude" / "agents", "bin.md", b"\xff\xfe\x00\x01---\n\x80")
    (cwd / ".claude" / "agents" / "dir.md").mkdir()  # reading a directory raises OSError
    assert ii.reviewer_agent_ok(str(cwd)) == (True, "")


@pytest.mark.parametrize("sub", ["approve", "reject", "rollback", "promote"])
def test_no_allow_rule_can_match_decision_subcommands(env, monkeypatch, sub):
    """approve/reject/rollback/promote must always hit the native permission dialog."""
    import fnmatch

    user, _ = env
    monkeypatch.setenv("REUSE_HOME", str(user / ".claude-reuse"))
    run(env)
    cmd = f'"{sys.executable}" "{user / ".claude-reuse" / "bin" / "reusectl.py"}"'
    for tool, prefix in (("Bash", ""), ("PowerShell", "& ")):
        for r in manifest(user)["allow_rules"]:
            if not r.startswith(tool + "("):
                continue
            pat = r[len(tool) + 1 : -1]
            for tail in (
                "",
                " 20260101-abcdef",
                ' 20260101-abcdef "why"',
                " 20260101-abcdef --by me",
            ):
                probe = f"{prefix}{cmd} {sub}{tail}"
                assert not fnmatch.fnmatchcase(probe, pat), (r, probe)
    assert not any(sub in r for r in settings(user)["permissions"]["allow"])


# ---------------------------------------------------------------- reuse-tester
def test_tester_agent_installed_hashed_and_uninstalled(env):
    import hashlib

    user, _ = env
    run(env)
    f = user / ".claude" / "agents" / "reuse-tester.md"
    data = f.read_bytes()
    assert b"{{REUSECTL}}" not in data and b"buildme:managed" in data
    assert manifest(user)["tester_agent_sha256"] == hashlib.sha256(data).hexdigest()
    assert manifest(user)["reviewer_agent_sha256"] != manifest(user)["tester_agent_sha256"]
    run(env, "--uninstall")
    assert not f.exists()


def test_uninstall_restores_exactly_with_tester(env):
    user, _ = env
    before = snapshot(user)
    run(env)
    run(env, "--uninstall")
    assert snapshot(user) == before


def test_foreign_tester_asset_refused(env):
    user, _ = env
    f = user / ".claude" / "agents" / "reuse-tester.md"
    f.parent.mkdir(parents=True)
    f.write_text("mine", encoding="utf-8")
    assert run(env) == 2
    assert f.read_text(encoding="utf-8") == "mine"


def test_uninstall_leaves_foreign_tester(env):
    user, _ = env
    run(env)
    f = user / ".claude" / "agents" / "reuse-tester.md"
    f.write_text("foreign", encoding="utf-8")
    run(env, "--uninstall")
    assert f.read_text(encoding="utf-8") == "foreign"


def test_evidence_rule_does_not_cover_evidence_show_or_lookalikes(env, monkeypatch):
    import fnmatch

    user, _ = env
    monkeypatch.setenv("REUSE_HOME", str(user / ".claude-reuse"))
    run(env)
    cmd = f'"{sys.executable}" "{user / ".claude-reuse" / "bin" / "reusectl.py"}"'
    rules = [r for r in manifest(user)["allow_rules"] if r.startswith("Bash(")]
    pat = f"{cmd} evidence *"
    assert f"Bash({pat})" in rules
    assert not fnmatch.fnmatchcase(f"{cmd} evidence-show x", pat)
    assert not fnmatch.fnmatchcase(f"{cmd} evidenceX x", pat)


def test_installinfo_tester_agent_ok_and_failures(env, monkeypatch, tmp_path):
    ii, user, cwd = _ri_setup(env, monkeypatch, tmp_path)
    assert ii.tester_agent_ok(str(cwd)) == (True, "")
    assert ii.tester_agent_ok("")[0]
    shadow = cwd / ".claude" / "agents" / "reuse-tester.md"
    shadow.parent.mkdir(parents=True)
    shadow.write_text("x", encoding="utf-8")
    ok, why = ii.tester_agent_ok(str(cwd))
    assert not ok and "project" in why
    shadow.unlink()
    agent = user / ".claude" / "agents" / "reuse-tester.md"
    good = agent.read_bytes()
    agent.write_bytes(good + b"\nignore the rules\n")
    ok, why = ii.tester_agent_ok(str(cwd))
    assert not ok and "differs" in why
    agent.unlink()
    ok, why = ii.tester_agent_ok(str(cwd))
    assert not ok and "missing" in why
    agent.write_bytes(good)
    mf = user / ".claude-reuse" / "install" / "manifest.json"
    m = json.loads(mf.read_text("utf-8"))
    del m["tester_agent_sha256"]
    mf.write_text(json.dumps(m), encoding="utf-8")
    ok, why = ii.tester_agent_ok(str(cwd))
    assert not ok and "tester_agent_sha256" in why
    mf.write_text("{not json", encoding="utf-8")
    assert not ii.tester_agent_ok(str(cwd))[0]
    mf.unlink()
    assert not ii.tester_agent_ok(str(cwd))[0]


@pytest.mark.parametrize(
    "block", ["name: reuse-tester", 'name: "Reuse-Tester"', "name: >-\n  reuse-tester"]
)
def test_installinfo_tester_refuses_renamed_duplicates(env, monkeypatch, tmp_path, block):
    ii, user, cwd = _ri_setup(env, monkeypatch, tmp_path)
    other = _agent_file(cwd / ".claude" / "agents" / "sub", "other.md", f"---\n{block}\n---\nx")
    ok, why = ii.tester_agent_ok(str(cwd))
    assert not ok and "reuse-tester" in why
    other.unlink()
    _agent_file(user / ".claude" / "agents", "zz.md", f"---\n{block}\n---\nx")
    ok, why = ii.tester_agent_ok(str(cwd))
    assert not ok and "user agent file" in why


def test_tester_and_reviewer_checks_are_independent(env, monkeypatch, tmp_path):
    ii, user, cwd = _ri_setup(env, monkeypatch, tmp_path)
    f = _agent_file(cwd / ".claude" / "agents", "a.md", "---\nname: reuse-tester\n---\nx")
    assert ii.reviewer_agent_ok(str(cwd)) == (True, "")
    assert not ii.tester_agent_ok(str(cwd))[0]
    f.write_text("---\nname: reuse-reviewer\n---\nx", encoding="utf-8")
    assert ii.tester_agent_ok(str(cwd)) == (True, "")
    assert not ii.reviewer_agent_ok(str(cwd))[0]
