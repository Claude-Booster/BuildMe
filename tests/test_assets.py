"""Static checks on the shipped assets (self-contained; stdlib only)."""

import re
from pathlib import Path

ASSETS = Path(__file__).resolve().parent.parent / "assets"
SKILL = ASSETS / "skills" / "reuse-candidate" / "SKILL.md"
AGENT = ASSETS / "agents" / "reuse-reviewer.md"
BLOCK = ASSETS / "claude-md-block.md"

SKILL_FIELDS = {
    "name",
    "description",
    "allowed-tools",
    "argument-hint",
    "disable-model-invocation",
    "user-invocable",
    "model",
    "effort",
}
AGENT_FIELDS = {"name", "description", "tools", "disallowedTools", "model", "effort"}
DEFAULTS = {"disable-model-invocation": "false", "user-invocable": "true"}


def parse(path):
    text = path.read_text(encoding="utf-8")
    m = re.match(r"---\n(.*?)\n---\n(.*)", text, re.S)
    assert m, "missing frontmatter"
    fm = {}
    for line in m.group(1).splitlines():
        k, _, v = line.partition(":")
        assert k.strip() not in fm, f"duplicate key {k}"
        fm[k.strip()] = v.strip()
    return fm, m.group(2)


def tools(value):
    return [t.strip() for t in re.split(r",\s*(?![^()]*\))", value)]


def check_tools(items, subs):
    bash = [t for t in items if t.startswith("Bash(")]
    assert sorted(bash) == sorted(f"Bash({{{{REUSECTL}}}} {s} *)" for s in subs)
    writes = [t for t in items if t.startswith("Write")]
    assert writes == ["Write(~/.claude-reuse/tmp/**)"]
    for t in items:
        assert t in ("Read", "Grep", "Glob") or t in bash or t in writes


def test_skill_frontmatter():
    fm, _ = parse(SKILL)
    assert set(fm) <= SKILL_FIELDS
    assert fm["name"] == "reuse-candidate"
    assert fm["description"]
    for k, v in DEFAULTS.items():
        assert k not in fm or fm[k] != v


def test_skill_tools():
    fm, _ = parse(SKILL)
    items = tools(fm["allowed-tools"])
    assert {"Read", "Grep", "Glob"} <= set(items)
    check_tools(items, ["inventory", "propose", "status", "decline"])


def test_agent_frontmatter_and_tools():
    fm, body = parse(AGENT)
    assert set(fm) <= AGENT_FIELDS
    assert fm["name"] == "reuse-reviewer"
    assert fm["model"] == "inherit" and fm["effort"] == "max"
    assert {"Read", "Grep", "Glob"} <= set(tools(fm["tools"]))
    check_tools(tools(fm["tools"]), ["inventory", "review", "status", "hash"])
    assert "hash <id>" in body
    assert "untrusted" in body.lower()
    assert "advice" in body.lower()


def test_no_forbidden_syntax():
    for p in (SKILL, AGENT, BLOCK):
        t = p.read_text(encoding="utf-8")
        assert "python3" not in t
        assert "python -c" not in t
        assert ":*)" not in t
        assert "~/.claude-reuse/bin" not in t


def test_skill_covers_decline_path_last():
    _, body = parse(SKILL)
    assert "decline" in body
    heads = re.findall(r"^## .*$", body, re.M)
    assert "decline" in heads[-1].lower()
    assert "no asset" in body.lower()


def test_claude_block():
    t = BLOCK.read_text(encoding="utf-8")
    assert len(t.strip().splitlines()) <= 15
    low = t.lower()
    for bad in ("count", "reaching 3", "track materially"):
        assert bad not in low
    assert "REUSE THRESHOLD" in t
    assert "reuse-candidate" in t


def test_inline_commands_have_no_shell_metachars():
    expected = {
        SKILL: {"inventory", "status", "propose", "decline"},
        AGENT: {"inventory", "hash", "review"},
    }
    for p in (SKILL, AGENT):
        _, body = parse(p)
        assert body.count("`") % 2 == 0, p
        seen = set()
        for cmd in re.findall(r"`([^`]*)`", body):
            if "reusectl" in cmd or "{{REUSECTL}}" in cmd:
                assert not set(";&|$<>") & set(re.sub(r"<[^<>]*>", "", cmd)), cmd
                seen.add(cmd.split()[1] if len(cmd.split()) > 1 else "")
        assert expected[p] <= seen, (p, seen)
