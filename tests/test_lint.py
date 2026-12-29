"""Tests for reusectl_core.lint (static validation, spec 4.2-4.4)."""

from __future__ import annotations

import json

import pytest

from reusectl_core import lint

DESC = "Use when the user wants to summarise meeting notes into action items."


def skill_md(extra: str = "", name: str = "meeting-notes", desc: str = DESC, body: str = "Body\n"):
    return f"---\nname: {name}\ndescription: {desc}\n{extra}---\n{body}"


def agent_md(tools: str = "Read, Grep", extra: str = "", name: str = "note-agent"):
    t = f"tools: {tools}\n" if tools is not None else ""
    return f"---\nname: {name}\ndescription: {DESC}\n{t}{extra}---\nBody\n"


def run_skill(text, name="meeting-notes", rationale="", inventory=None, extra_files=None):
    files = {"SKILL.md": text, **(extra_files or {})}
    m = {"name": name, "type": "skill", "scope": "user", "rationale": rationale}
    return lint.check("skill", m, files, inventory or [])


def run_agent(text, name="note-agent", rationale="", files=None):
    m = {"name": name, "type": "agent", "scope": "user", "rationale": rationale}
    return lint.check("agent", m, files or {f"{name}.md": text}, [])


def has(res, key, needle):
    return any(needle in e for e in res[key])


# --- constants / happy paths -------------------------------------------------


def test_constants():
    assert lint.LINT_VERSION == "1"
    assert lint.DOCS_DATE == "2026-12-26"


def test_happy_skill():
    r = run_skill(skill_md("allowed-tools: Read, Grep\n"))
    assert r["errors"] == []
    assert r["fields"]["name"] == "meeting-notes"
    json.dumps(r)


def test_happy_skill_no_tools():
    assert run_skill(skill_md())["errors"] == []


def test_happy_agent():
    r = run_agent(agent_md("Read, Grep, Glob", "model: sonnet\ncolor: blue\neffort: low\n"))
    assert r["errors"] == []
    assert r["fields"]["model"] == "sonnet"


def test_skill_extra_files_allowed():
    r = run_skill(skill_md(), extra_files={"reference.md": "x"})
    assert r["errors"] == []


def test_deterministic():
    a = run_skill(skill_md("bogus: 1\nzzz: 2\n"))
    b = run_skill(skill_md("bogus: 1\nzzz: 2\n"))
    assert a == b


# --- parser ------------------------------------------------------------------


def test_parse_ok():
    f, e = lint.parse_frontmatter("---\na: b\nc: 'd e'\nf: [x, y]\ng: true\nh: 3\n---\n")
    assert e == []
    assert f == {"a": "b", "c": "d e", "f": ["x", "y"], "g": True, "h": 3}


def test_crlf_ok():
    f, e = lint.parse_frontmatter("---\r\nname: a\r\n---\r\nbody")
    assert e == [] and f == {"name": "a"}


def test_bom_ok():
    f, e = lint.parse_frontmatter("\ufeff---\nname: a\n---\n")
    assert e == [] and f == {"name": "a"}


def test_double_quoted_escapes():
    f, e = lint.parse_frontmatter('---\na: "x \\"y\\" z"\n---\n')
    assert e == [] and f["a"] == 'x "y" z'


def test_single_quote_escape():
    f, e = lint.parse_frontmatter("---\na: 'it''s'\n---\n")
    assert e == [] and f["a"] == "it's"


def test_missing_opening():
    f, e = lint.parse_frontmatter("name: a\n---\n")
    assert f is None and e


def test_opening_not_line_one():
    f, e = lint.parse_frontmatter("\n---\nname: a\n---\n")
    assert f is None and e


def test_missing_closing():
    f, e = lint.parse_frontmatter("---\nname: a\n")
    assert f is None and "closing" in e[0]


def test_tab_error():
    f, e = lint.parse_frontmatter("---\nname:\ta\n---\n")
    assert f is None and any("tab" in x for x in e)


@pytest.mark.parametrize("marker", [">", "|", ">-", "|+"])
def test_block_scalar(marker):
    f, e = lint.parse_frontmatter(f"---\ndescription: {marker}\n  text\n---\n")
    assert f is None and e


def test_block_list():
    f, e = lint.parse_frontmatter("---\ntools:\n  - Read\n---\n")
    assert f is None and any("block list" in x for x in e)


def test_nested_map():
    f, e = lint.parse_frontmatter("---\nmetadata:\n  a: b\n---\n")
    assert f is None and e


def test_duplicate_key():
    f, e = lint.parse_frontmatter("---\na: 1\na: 2\n---\n")
    assert f is None and any("duplicate" in x for x in e)


def test_colon_space_in_plain():
    f, e = lint.parse_frontmatter("---\ndescription: use it: now\n---\n")
    assert f is None and e


def test_space_hash_in_plain():
    f, e = lint.parse_frontmatter("---\ndescription: use it # now\n---\n")
    assert f is None and e


def test_hash_inside_word_ok():
    f, e = lint.parse_frontmatter("---\ndescription: c#sharp\n---\n")
    assert e == [] and f["description"] == "c#sharp"


@pytest.mark.parametrize(
    "v", ["#x", "*a", "&a x", "!tag x", "%x", "@x", "`x`", "{a: b}", "[unclosed"]
)
def test_leading_indicator(v):
    f, e = lint.parse_frontmatter(f"---\na: {v}\n---\n")
    assert f is None and e


def test_comment_line_error():
    f, e = lint.parse_frontmatter("---\n# hi\na: b\n---\n")
    assert f is None and e


def test_trailing_text_after_quote():
    f, e = lint.parse_frontmatter("---\na: 'x' y\n---\n")
    assert f is None and e


def test_unterminated_quote():
    f, e = lint.parse_frontmatter("---\na: 'x\n---\n")
    assert f is None and e


def test_oversize_frontmatter():
    big = "---\na: " + "x" * 9000 + "\n---\n"
    f, e = lint.parse_frontmatter(big)
    assert f is None and any("8 KiB" in x for x in e)


def test_non_key_line():
    f, e = lint.parse_frontmatter("---\njust text\n---\n")
    assert f is None and e


def test_inline_list_with_parens_and_commas():
    f, e = lint.parse_frontmatter("---\ntools: [Read, 'Bash(git log *)', Grep]\n---\n")
    assert e == [] and f["tools"] == ["Read", "Bash(git log *)", "Grep"]


def test_inline_list_empty_item():
    f, e = lint.parse_frontmatter("---\ntools: [a, , b]\n---\n")
    assert f is None and e


def test_parse_non_text():
    f, e = lint.parse_frontmatter(None)  # type: ignore[arg-type]
    assert f is None and e


# --- typing of unquoted scalars ---------------------------------------------


@pytest.mark.parametrize("v", ["true", "null", "~", "yes", "no", "123", "1.5"])
def test_unquoted_special_in_string_field(v):
    r = run_skill(skill_md(f"license: {v}\n"))
    assert has(r, "errors", "license must be a string")


def test_quoted_special_ok():
    assert run_skill(skill_md('license: "true"\n'))["errors"] == []


def test_description_unquoted_true():
    r = run_skill(skill_md(desc="true"))
    assert has(r, "errors", "description must be a string")


def test_name_unquoted_number():
    r = run_skill(skill_md(name="123"), name="123")
    assert has(r, "errors", "name must be a string")


# --- required keys / frontmatter --------------------------------------------


def test_no_frontmatter():
    r = run_skill("just body")
    assert has(r, "errors", "line 1")


def test_missing_name():
    r = run_skill(f"---\ndescription: {DESC}\n---\n")
    assert has(r, "errors", "missing required key 'name'")


def test_missing_description():
    r = run_skill("---\nname: meeting-notes\n---\n")
    assert has(r, "errors", "missing required key 'description'")


def test_empty_description():
    r = run_skill(skill_md(desc="''"))
    assert has(r, "errors", "must not be empty")


def test_unknown_key_is_error():
    r = run_skill(skill_md("flavour: spicy\n"))
    assert has(r, "errors", "unknown skill frontmatter key 'flavour'")


def test_agent_key_not_valid_for_skill():
    r = run_skill(skill_md("tools: Read\n"))
    assert has(r, "errors", "unknown skill")


def test_skill_key_not_valid_for_agent():
    r = run_agent(agent_md(extra="allowed-tools: Read\n"))
    assert has(r, "errors", "unknown agent")


# --- name rules --------------------------------------------------------------


@pytest.mark.parametrize("n", ["a", "abc-def", "a1-b2-c3", "x" * 64])
def test_name_ok(n):
    r = run_skill(skill_md(name=n), name=n)
    assert not has(r, "errors", "name must match")


@pytest.mark.parametrize("n", ["Abc", "a_b", "-a", "a-", "a--b", "a b", "x" * 65, "é"])
def test_name_bad(n):
    r = run_skill(skill_md(name=f"'{n}'"), name=n)
    assert has(r, "errors", "name must match")


@pytest.mark.parametrize("n", ["claude-helper", "my-anthropic-tool", "claude"])
def test_name_reserved(n):
    r = run_skill(skill_md(name=n), name=n)
    assert has(r, "errors", "reserved word")


def test_name_mismatch_manifest():
    r = run_skill(skill_md(name="other-name"))
    assert has(r, "errors", "does not match the manifest")


# --- description rules -------------------------------------------------------


@pytest.mark.parametrize("d", ["'a <b> c'", "'x > y'", "'x < y'"])
def test_description_angle_brackets(d):
    r = run_skill(skill_md(desc=d))
    assert has(r, "errors", "'<' or '>'")


def test_description_control_chars():
    r = run_skill(skill_md(desc='"line\\nbreak and use when"'))
    assert has(r, "errors", "control characters")


def test_description_short_warning():
    r = run_skill(skill_md(desc="Use when x"))
    assert r["errors"] == []
    assert has(r, "warnings", "shorter than 40")


def test_description_no_cue_warning():
    r = run_skill(skill_md(desc="Summarises meeting notes into a list of actions quickly"))
    assert has(r, "warnings", "no when-to-use cue")


def test_description_with_cue_no_warning():
    r = run_skill(skill_md())
    assert not has(r, "warnings", "cue")


def test_listing_length_warning():
    r = run_skill(skill_md(desc="Use when " + "a" * 1600))
    assert has(r, "warnings", "1536")


def test_skill_500_line_warning():
    r = run_skill(skill_md(body="line\n" * 600))
    assert has(r, "warnings", "500 lines")


def test_skill_500_lines_boundary_no_warning():
    r = run_skill(skill_md(body="line\n" * 100))
    assert not has(r, "warnings", "500 lines")


def test_inventory_overlap_warning():
    inv = [{"name": "existing-notes", "description": DESC}]
    r = run_skill(skill_md(), inventory=inv)
    assert has(r, "warnings", "existing-notes")


def test_inventory_unrelated_no_warning():
    inv = [{"name": "other", "description": "Deploys kubernetes clusters to the cloud region"}]
    r = run_skill(skill_md(), inventory=inv)
    assert not has(r, "warnings", "similar")


def test_inventory_tolerates_bad_items():
    r = run_skill(skill_md(), inventory=[None, {}, {"name": "x"}, {"description": 5}, "s"])
    assert r["errors"] == []


# --- enums / forbidden / policy keys ----------------------------------------


@pytest.mark.parametrize("v", ["low", "medium", "high", "xhigh", "max"])
def test_effort_ok(v):
    assert run_skill(skill_md(f"effort: {v}\n"))["errors"] == []


def test_effort_bad():
    assert has(run_skill(skill_md("effort: extreme\n")), "errors", "effort must be")


def test_effort_list_does_not_crash():
    r = run_skill(skill_md("effort: [a, b]\n"))
    assert has(r, "errors", "effort must be")
    assert not has(r, "errors", "internal")


@pytest.mark.parametrize(
    "c", ["red", "blue", "green", "yellow", "purple", "orange", "pink", "cyan"]
)
def test_color_ok(c):
    assert run_agent(agent_md(extra=f"color: {c}\n"))["errors"] == []


def test_color_bad():
    assert has(run_agent(agent_md(extra="color: teal\n")), "errors", "color must be")


@pytest.mark.parametrize("m", ["inherit", "sonnet", "opus", "haiku", "fable"])
def test_model_ok(m):
    assert run_agent(agent_md(extra=f"model: {m}\n"))["errors"] == []


@pytest.mark.parametrize("m", ["gpt-4", "claude-sonnet-5-5", "'sonnet[1m]'"])
def test_model_bad(m):
    assert has(run_agent(agent_md(extra=f"model: {m}\n")), "errors", "model must be")


@pytest.mark.parametrize(
    "line",
    [
        "permissionMode: bypassPermissions",
        "isolation: worktree",
        "memory: user",
        "maxTurns: 5",
        "background: true",
        "omitClaudeMd: true",
        "experimental: x",
        "autoCompactWindow: 100",
        "initialPrompt: hi",
        "skills: [a]",
    ],
)
def test_forbidden_agent_keys(line):
    r = run_agent(agent_md(extra=line + "\n"))
    assert has(r, "errors", "forbidden by BuildMe policy")


@pytest.mark.parametrize(
    "line",
    ["shell: bash", "context: fork", "agent: Explore", "background: true", "paths: src/**"],
)
def test_forbidden_skill_keys(line):
    r = run_skill(skill_md(line + "\n"))
    assert has(r, "errors", "forbidden by BuildMe policy")


def test_hooks_and_mcp_forbidden():
    assert has(run_agent(agent_md(extra="hooks: x\n")), "errors", "'hooks'")
    assert has(run_agent(agent_md(extra="mcpServers: x\n")), "errors", "'mcpServers'")


def test_disable_model_invocation_true():
    r = run_skill(skill_md("disable-model-invocation: true\n"))
    assert has(r, "errors", "disable-model-invocation")


def test_disable_model_invocation_false_ok():
    assert run_skill(skill_md("disable-model-invocation: false\n"))["errors"] == []


@pytest.mark.parametrize("v", ["true", "false"])
def test_user_invocable_any(v):
    r = run_skill(skill_md(f"user-invocable: {v}\n"))
    assert has(r, "errors", "user-invocable")


# --- tools policy matrix -----------------------------------------------------


def test_agent_tools_required():
    r = run_agent(agent_md(tools=None))
    assert has(r, "errors", "must declare 'tools'")


def test_agent_disallowed_only_is_error():
    r = run_agent(agent_md(tools=None, extra="disallowedTools: Bash\n"))
    assert has(r, "errors", "must declare 'tools'")


def test_agent_empty_tools():
    r = run_agent(agent_md(tools="[]"))
    assert has(r, "errors", "at least one tool")


@pytest.mark.parametrize("t", ["'*'", "Agent", "Task", "Read, Agent", "Agent(general)"])
def test_banned_tools(t):
    assert run_agent(agent_md(t))["errors"]


@pytest.mark.parametrize("t", ["Bash", "PowerShell"])
def test_bare_shell(t):
    assert has(run_agent(agent_md(t)), "errors", "bare")
    assert has(run_skill(skill_md(f"allowed-tools: {t}\n")), "errors", "bare")


@pytest.mark.parametrize(
    "pat",
    [
        "python script.py",
        "python3 *",
        "node x.js",
        "pwsh -c x",
        "powershell -File x",
        "bash -c x",
        "sh -c x",
        "cmd /c x",
        "env FOO=1 x",
        "npx foo",
        "uvx foo",
        "curl http://x",
        "wget x",
        "eval x",
        "python:*",
        "/usr/bin/python x",
        "python.exe x",
        "PYTHON x",
    ],
)
def test_interpreter_patterns_banned(pat):
    r = run_skill(skill_md(f"allowed-tools: Bash({pat})\n"))
    assert has(r, "errors", "not allowed")


@pytest.mark.parametrize("pat", ["*", "* status", "?it status", "[gs]it x"])
def test_wildcard_first_token(pat):
    r = run_skill(skill_md(f"allowed-tools: Bash({pat})\n"))
    assert has(r, "errors", "wildcard")


def test_empty_shell_pattern():
    r = run_skill(skill_md("allowed-tools: Bash()\n"))
    assert has(r, "errors", "empty pattern")


def test_skill_shell_pattern_ok_without_rationale():
    r = run_skill(skill_md("allowed-tools: Read, Bash(git status *), Grep\n"))
    assert r["errors"] == []


def test_skill_space_separated_tools_with_parens():
    r = run_skill(skill_md("allowed-tools: Bash(git status *) Bash(git diff *) Read\n"))
    assert r["errors"] == []


def test_skill_inline_list_tools():
    r = run_skill(skill_md("allowed-tools: [Read, 'Bash(git log *)']\n"))
    assert r["errors"] == []


def test_unbalanced_parens():
    r = run_skill(skill_md("allowed-tools: Bash(git status\n"))
    assert has(r, "errors", "unbalanced")


def test_invalid_entry():
    r = run_skill(skill_md("allowed-tools: Read!\n"))
    assert has(r, "errors", "invalid entry")


@pytest.mark.parametrize("w", ["Write", "Edit", "MultiEdit", "NotebookEdit"])
def test_skill_write_needs_pattern(w):
    assert has(run_skill(skill_md(f"allowed-tools: {w}\n")), "errors", "path pattern")


def test_skill_write_with_pattern_ok():
    r = run_skill(skill_md("allowed-tools: Write(docs/**), Edit(docs/*.md)\n"))
    assert r["errors"] == []


def test_skill_write_empty_pattern():
    r = run_skill(skill_md("allowed-tools: Write()\n"))
    assert has(r, "errors", "path pattern")


def test_skill_web_and_mcp_not_gated():
    r = run_skill(skill_md("allowed-tools: WebFetch, WebSearch, mcp__srv__tool\n"))
    assert r["errors"] == []


# --- rationale gating (agents) ----------------------------------------------


def test_agent_write_gated():
    assert has(run_agent(agent_md("Read, Write")), "errors", "rationale")


def test_agent_write_with_rationale():
    r = run_agent(agent_md("Read, Write"), rationale="Needs Write to save the report.")
    assert r["errors"] == []


def test_agent_edit_gated_and_ok():
    assert run_agent(agent_md("Edit"))["errors"]
    assert run_agent(agent_md("Edit"), rationale="uses Edit for fixes")["errors"] == []


def test_agent_bash_pattern_gated():
    assert has(run_agent(agent_md("Bash(git status *)")), "errors", "rationale")


def test_agent_bash_pattern_rationale_full_entry():
    r = run_agent(agent_md("Bash(git status *)"), rationale="Runs Bash(git status *) read-only.")
    assert r["errors"] == []


def test_agent_bash_pattern_rationale_inner_pattern():
    r = run_agent(agent_md("Bash(git status *)"), rationale="Runs `git status *` read-only.")
    assert r["errors"] == []


def test_agent_bash_pattern_rationale_wrong_pattern():
    r = run_agent(agent_md("Bash(git status *)"), rationale="Runs git diff only.")
    assert has(r, "errors", "rationale")


def test_agent_interpreter_never_allowed_even_with_rationale():
    r = run_agent(agent_md("Bash(python x.py)"), rationale="Bash(python x.py) python x.py")
    assert has(r, "errors", "not allowed")


@pytest.mark.parametrize("t", ["WebFetch", "WebSearch", "mcp__srv__tool"])
def test_agent_web_mcp_gated(t):
    assert has(run_agent(agent_md(t)), "errors", t)
    assert run_agent(agent_md(t), rationale=f"needs {t}")["errors"] == []


def test_agent_read_only_tools_ungated():
    assert run_agent(agent_md("Read, Grep, Glob"))["errors"] == []


def test_agent_rationale_missing_or_non_string():
    m = {"name": "note-agent", "type": "agent", "rationale": 5}
    r = lint.check("agent", m, {"note-agent.md": agent_md("Write")}, [])
    assert has(r, "errors", "rationale")


# --- payload layout ----------------------------------------------------------


def test_skill_missing_skill_md():
    r = lint.check("skill", {"name": "meeting-notes"}, {"README.md": "x"}, [])
    assert has(r, "errors", "SKILL.md")


def test_skill_md_in_subdir_rejected():
    r = lint.check("skill", {"name": "meeting-notes"}, {"sub/SKILL.md": skill_md()}, [])
    assert has(r, "errors", "SKILL.md")


def test_agent_wrong_filename():
    r = run_agent(agent_md(), files={"other.md": agent_md()})
    assert has(r, "errors", "note-agent.md")


def test_agent_extra_file():
    r = run_agent(agent_md(), files={"note-agent.md": agent_md(), "x.md": "y"})
    assert has(r, "errors", "exactly one file")


def test_empty_payload():
    assert has(lint.check("skill", {"name": "a"}, {}, []), "errors", "no files")


# --- rules and scripts -------------------------------------------------------


def rule(text, name="style-rule"):
    return lint.check("rule", {"name": name}, {f"{name}.md": text}, [])


def test_rule_ok():
    assert rule("# Rule\nDo things.\n")["errors"] == []


def test_rule_empty():
    assert has(rule("  \n"), "errors", "non-empty")


def test_rule_size_limit():
    assert rule("a" * 4096)["errors"] == []
    assert has(rule("a" * 4097), "errors", "4 KiB")


def test_rule_size_counts_bytes():
    assert has(rule("é" * 2049), "errors", "4 KiB")


def test_rule_wrong_filename():
    r = lint.check("rule", {"name": "style-rule"}, {"x.md": "a"}, [])
    assert has(r, "errors", "style-rule.md")


def test_rule_has_no_fields_or_samples():
    assert rule("x")["fields"] == {}


def script(files):
    return lint.check("script", {"name": "tool"}, files, [])


def test_script_ok():
    assert script({"run.py": "print(1)", "my-tool_2.sh": "echo"})["errors"] == []


@pytest.mark.parametrize("n", ["a b.py", "a;b.sh", "é.py", "..", "x$.py", "a/..", "../x.py"])
def test_script_bad_names(n):
    assert has(script({n: "x"}), "errors", "must match")


def test_script_subdir_ok():
    assert script({"lib/helper.py": "x"})["errors"] == []


# --- robustness --------------------------------------------------------------


def test_unknown_kind():
    assert has(lint.check("plugin", {"name": "a"}, {"a": "b"}, []), "errors", "unknown asset type")


def test_non_dict_manifest():
    r = lint.check("skill", None, {"SKILL.md": skill_md()}, [])  # type: ignore[arg-type]
    assert has(r, "errors", "manifest")


def test_non_text_file_content():
    r = lint.check("skill", {"name": "a"}, {"SKILL.md": b"x"}, [])  # type: ignore[dict-item]
    assert r["errors"]


def test_non_dict_files():
    r = lint.check("skill", {"name": "a"}, None, [])  # type: ignore[arg-type]
    assert r["errors"]


def test_result_shape():
    r = run_skill(skill_md())
    assert set(r) == {"errors", "warnings", "fields"}
    assert isinstance(r["errors"], list) and isinstance(r["warnings"], list)


# --- final-gate hardening ------------------------------------------------------


def test_monitor_gated_like_shell():
    assert has(run_agent(agent_md("Read, Monitor")), "errors", "bare")
    assert has(run_skill(skill_md("allowed-tools: Monitor\n")), "errors", "bare")
    assert run_skill(skill_md("allowed-tools: Monitor(git log *)\n"))["errors"] == []
    assert has(run_skill(skill_md("allowed-tools: Monitor(python x)\n")), "errors", "not allowed")
    assert has(run_agent(agent_md("Monitor(git log *)")), "errors", "rationale")
    r = run_agent(agent_md("Monitor(git log *)"), rationale="Watches `git log *` output.")
    assert r["errors"] == []


@pytest.mark.parametrize(
    "pat",
    [
        '"python" x',
        "'python' x",
        "X=1 python *",
        "sudo python *",
        "sudo -u bob python x",
        "timeout 5 python x",
        "nohup nice -n 5 python x",
        "py -c *",
        "python3.12 *",
        "python3.12.exe x",
        "pythonw x",
        "zsh -c x",
        "ruby x",
        "perl x",
        "php x",
        "deno run x",
        "bun x",
        "ssh host",
        "scp a b",
        "nc host 1",
        "xargs bash -c x",
        "env python x",
    ],
)
def test_interpreter_bypasses_banned(pat):
    assert has(run_skill(skill_md(f"allowed-tools: Bash({pat})\n")), "errors", "not allowed")
    assert has(run_agent(agent_md(f"Bash({pat})"), rationale=pat), "errors", "not allowed")


@pytest.mark.parametrize(
    "pat",
    [
        r"C:\Python312\python.exe x",
        "C:/Windows/System32/cmd.exe /c x",
        r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe x",
        'p""ython x',
        r"pyth\on x",
        "py'th'on x",
        "python:*",
        "iex x",
        "Invoke-Expression x",
        "invoke-command x",
        "Start-Process x",
        "start-process python x",
        "start python x",
        "source x",
        "dash x",
        "ksh x",
        "fish x",
        "busybox sh",
        "wsl ls",
        "cscript x",
        "wscript x",
        "mshta x",
        ". ./x.sh",
        "& x",
        "sudo busybox x",
    ],
)
def test_more_interpreter_bypasses_banned(pat):
    assert has(run_skill(skill_md(f"allowed-tools: Bash({pat})\n")), "errors", "not allowed")
    r = run_agent(agent_md(f"PowerShell({pat})"), rationale=pat)
    assert has(r, "errors", "not allowed")


@pytest.mark.parametrize(
    "pat", ["git status; x", "git log | x", "git log && x", "git $(x)", "git `x`"]
)
def test_chaining_and_substitution_banned(pat):
    assert has(run_skill(skill_md(f"allowed-tools: Bash({pat})\n")), "errors", "chaining")


@pytest.mark.parametrize(
    "pat",
    [
        "git status *",
        "ls *",
        "git:*",
        "npm run test:*",
        "nice -n 10 git log",
        "sudo git status",
        r"C:\Tools\git.exe status *",
        "C:/Tools/git.exe status *",
    ],
)
def test_legitimate_patterns_still_accepted(pat):
    assert run_skill(skill_md(f"allowed-tools: Bash({pat})\n"))["errors"] == []


def test_wrapped_safe_command_ok():
    r = run_skill(skill_md('allowed-tools: Bash(sudo -n git status *), Bash("git" log *)\n'))
    assert r["errors"] == []
    assert has(run_skill(skill_md("allowed-tools: Bash(sudo *)\n")), "errors", "wildcard")


def test_description_hash_start_error():
    f, e = lint.parse_frontmatter("---\ndescription: #later\n---\n")
    assert f is None and e
    f, e = lint.parse_frontmatter("---\ntools: [#a, b]\n---\n")
    assert f is None and e


def test_unknown_tool_needs_rationale():
    assert has(run_skill(skill_md("allowed-tools: FooTool\n")), "errors", "unknown tool")
    assert has(run_agent(agent_md("Read, FooTool")), "errors", "unknown tool")
    assert run_agent(agent_md("FooTool"), rationale="uses FooTool daily")["errors"] == []
    assert has(run_agent(agent_md("FooTool"), rationale="FooToolbox"), "errors", "unknown tool")


def test_known_tools_accepted():
    r = run_skill(skill_md("allowed-tools: TodoWrite, Skill, SendMessage, Read, Glob\n"))
    assert r["errors"] == []


def test_rationale_whole_word_tool():
    assert has(run_agent(agent_md("Write"), rationale="Writes reports"), "errors", "rationale")
    assert has(run_agent(agent_md("Write"), rationale="Rewrite things"), "errors", "rationale")
    assert run_agent(agent_md("Write"), rationale="Uses `Write`, then stops.")["errors"] == []


def test_rationale_whole_word_mcp():
    r = run_agent(agent_md("mcp__x"), rationale="needs mcp__xyz")
    assert has(r, "errors", "rationale")
    assert run_agent(agent_md("mcp__x"), rationale="needs mcp__x.")["errors"] == []
    assert run_agent(agent_md("mcp__x"), rationale="needs mcp__x to read")["errors"] == []


def test_rationale_whole_word_shell_pattern():
    r = run_agent(agent_md("Bash(git status *)"), rationale="runs git status * and more")
    assert r["errors"] == []
    r = run_agent(agent_md("Bash(git log)"), rationale="runs git login checks")
    assert has(r, "errors", "rationale")
    r = run_agent(agent_md("Bash(git log)"), rationale="runs xgit log")
    assert has(r, "errors", "rationale")


@pytest.mark.parametrize(
    "pattern",
    [
        "icm x",
        "saps python",
        "watch python",
        "stdbuf -o0 python x",
        "ionice -c3 python x",
        "chroot / python x",
        "strace -f python x",
    ],
)
def test_aliases_and_more_wrappers_are_blocked(pattern):
    doc = (
        "---\nname: demo\ndescription: Use when testing demo things now.\n"
        f'allowed-tools: ["Bash({pattern})"]\n---\nbody\n'
    )
    manifest = {"name": "demo", "type": "skill", "scope": "workspace", "rationale": "x"}
    r = lint.check("skill", manifest, {"SKILL.md": doc}, [])
    assert r["errors"], pattern


_DOC = (
    "---\nname: demo\ndescription: Use when testing demo things now.\n"
    'allowed-tools: ["Bash({pattern})"]\n---\nbody\n'
)


def _lint_bash(pattern):
    manifest = {"name": "demo", "type": "skill", "scope": "workspace", "rationale": "x"}
    # the pattern is a real command: escape it for the double-quoted YAML scalar it sits in
    doc = _DOC.format(
        pattern=pattern.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")
    )
    return lint.check("skill", manifest, {"SKILL.md": doc}, [])


@pytest.mark.parametrize("name", sorted(lint.INTERPRETERS))
def test_every_interpreter_is_blocked_on_its_own(name):
    assert _lint_bash(f"{name} x")["errors"], name


@pytest.mark.parametrize("name", sorted(lint.WRAPPERS))
def test_every_wrapper_forwards_to_the_interpreter_after_it(name):
    assert _lint_bash(f"{name} python x")["errors"], name


@pytest.mark.parametrize("pattern", ["git status", "git log -5", "ls -la", "pytest -q"])
def test_plain_read_commands_still_pass(pattern):
    assert _lint_bash(pattern)["errors"] == [], pattern


@pytest.mark.parametrize(
    "pattern",
    [
        "npx.cmd x",
        "pnpx.cmd x",
        "bunx.cmd y",
        "node.bat x",
        "NPX.CMD x",
        "node.com x",
        "sudo npx.cmd x",
        "nodejs x",
        "tsx x",
        "ts-node x",
        "perl5.36 x",
        "ruby3.2 x",
        "node20 x",
        "C:/tools/npx.cmd x",
    ],
)
def test_launcher_extensions_and_versioned_names_are_blocked(pattern):
    assert _lint_bash(pattern)["errors"], pattern


@pytest.mark.parametrize(
    "pattern",
    [
        "php8.2 x",
        "nodejs18 x",
        "node-20 x",
        "python3.12-dbg x",
        "pypy x",
        "pypy3 x",
        "rubyw x",
        "wperl x",
        "pythonw3 x",
        "PHP8.3.EXE x",
        "sudo php8.2 x",
    ],
)
def test_more_versioned_and_variant_interpreters_are_blocked(pattern):
    assert _lint_bash(pattern)["errors"], pattern


@pytest.mark.parametrize(
    "pattern", ["nodemon", "rubocop", "pythonic", "noder", "node-sass", "phpunit", "pypyx"]
)
def test_similar_but_unrelated_names_still_pass(pattern):
    assert _lint_bash(pattern)["errors"] == [], pattern


def _lint_doc(doc):
    manifest = {"name": "demo", "type": "skill", "scope": "workspace", "rationale": "x"}
    return lint.check("skill", manifest, {"SKILL.md": doc}, [])


@pytest.mark.parametrize(
    "pattern",
    [
        "./x", "./x.sh", "x.ps1", ".\\x.ps1", "x.py", "x.vbs", "x.js", "x.bat", "x.wsf", "x.hta",
        "~/x", "../x", "bin/x", "sudo ./x", "timeout 5 ./x",
    ],
)  # fmt: skip
def test_relative_paths_and_script_files_are_blocked(pattern):
    assert _lint_bash(pattern)["errors"], pattern


@pytest.mark.parametrize(
    "pattern",
    ["py*", "sudo n*", "$SHELL -c *", "${SHELL} -c *", "$'python' -c *", "{python,} -c *",
     "/usr/bin/pytho? -c *", "(python -c x)", "pyth[o]n x"],
)  # fmt: skip
def test_wildcards_and_shell_expansion_in_the_command_name_are_blocked(pattern):
    assert _lint_bash(pattern)["errors"], pattern


@pytest.mark.parametrize(
    "pattern",
    ["git log > ~/.bashrc", "git log < x", "git status\nsh x", "git status\rsh x"],
)
def test_redirection_and_newlines_count_as_chaining(pattern):
    assert _lint_bash(pattern)["errors"], pattern


@pytest.mark.parametrize(
    "pattern",
    ["python3.12t x", "python3t x", "pyw x", "ipython3 x", "bash5 x", "zsh-5.9 x", "lua5.4 x",
     "luajit x", "tclsh8.6 x", "pwsh-preview x", "php-cgi x", "ts-node-esm x",
     "ts-node-script x", "csh x", "tcsh x", "nu x", "xonsh x", "call x", "certutil x",
     "psexec x", "zx x", "irb x", "groovy x", "vim x", "less x", "sqlite3 x", "open x",
     "systemd-run x"],
)  # fmt: skip
def test_more_shells_runners_and_variants_are_blocked(pattern):
    assert _lint_bash(pattern)["errors"], pattern


def _escaped_doc(tools):
    return (
        "---\nname: demo\ndescription: Use when testing demo things now.\n"
        f"allowed-tools: {tools}\n---\nbody\n"
    )


@pytest.mark.parametrize(
    "tools",
    [
        '"Bash(\\x70ython -c x)"',
        '["Bash(\\u0070ython:*)"]',
        '["Bash(\\U00000070ython x)"]',
        '["Bash(\\160ython x)"]',
    ],
)
def test_yaml_escapes_are_decoded_or_refused(tools):
    # a hex escape must be seen as the real letter; an unknown escape is refused outright
    assert lint.check(
        "skill", {"name": "demo", "type": "skill", "scope": "workspace", "rationale": "x"},
        {"SKILL.md": _escaped_doc(tools)}, [],
    )["errors"], tools  # fmt: skip


def test_escaped_angle_bracket_in_description_is_decoded_and_refused():
    doc = '---\nname: demo\ndescription: "Use when testing \\x3cb\\x3e things now."\n---\nbody\n'
    assert _lint_doc(doc)["errors"]


@pytest.mark.parametrize("ch", ["\u2028", "\u2029", "\x85", "\x9b"])
def test_unicode_line_breaks_and_c1_controls_are_refused_in_frontmatter(ch):
    head = "---\nname: demo\ndescription: Use when testing demo things now.\n"
    doc = f"{head}license: abc{ch}hooks:\n---\nbody\n"
    assert any("line break" in e for e in _lint_doc(doc)["errors"])


@pytest.mark.parametrize(
    "pattern",
    ["git log --oneline", "git status *", "ls -la", "pytest -q", "rg foo", "cat README.md",
     "C:\\Tools\\git.exe status *", "/usr/bin/git log *", "timeout 5 git log"],
)  # fmt: skip
def test_normal_commands_and_rooted_tool_paths_still_pass(pattern):
    assert _lint_bash(pattern)["errors"] == [], pattern


@pytest.mark.parametrize(
    "pattern",
    [
        "pyth\u2018\u2019on x",
        "pyth\u201c\u201don x",
        "pyth\u201a\u201bon x",
        "sudo pyth\u201e\u201fon x",
    ],
)
def test_curly_quote_splicing_is_blocked(pattern):
    assert _lint_bash(pattern)["errors"], pattern


def test_non_ascii_digits_in_hex_escape_are_refused():
    doc = _escaped_doc('"Bash(git \\x\u0667\u0660 status)"')
    assert any("escape" in e for e in _lint_doc(doc)["errors"])


@pytest.mark.parametrize("esc", ["\\N", "\\L", "\\P", "\\x9b"])
def test_escapes_that_decode_to_line_breaks_or_c1_controls_are_refused_in_description(esc):
    doc = f'---\nname: demo\ndescription: "Use when testing {esc} demo things now."\n---\nbody\n'
    assert any("control" in e for e in _lint_doc(doc)["errors"])
