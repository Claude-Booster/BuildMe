"""Static validation of a candidate payload before the reviewer sees it (stdlib only).

Documented key lists were taken from code.claude.com skills.md and sub-agents.md
frontmatter references (fetched DOCS_DATE). Update procedure: see the runbook.
"""

from __future__ import annotations

import json
import re
from typing import Any

LINT_VERSION = "1"
DOCS_DATE = "2026-12-26"

MAX_FRONTMATTER_BYTES = 8 * 1024
MAX_RULE_BYTES = 4 * 1024
MAX_SKILL_LINES = 500
MAX_LISTING_CHARS = 1536
MIN_DESCRIPTION_CHARS = 40
MAX_NAME_CHARS = 64
OVERLAP_NUM, OVERLAP_DEN = 3, 5  # 0.6
MAX_OVERLAP_WARNINGS = 3

SKILL_KEYS = frozenset(
    "name description when_to_use argument-hint arguments disable-model-invocation "
    "user-invocable allowed-tools disallowed-tools model effort context agent background "
    "hooks paths shell metadata license compatibility".split()
)
AGENT_KEYS = frozenset(
    "name description tools disallowedTools model permissionMode maxTurns autoCompactWindow "
    "skills mcpServers hooks memory background omitClaudeMd effort isolation color "
    "initialPrompt experimental".split()
)
FORBIDDEN_KEYS = frozenset(
    "hooks mcpServers permissionMode isolation shell context agent background "
    "initialPrompt memory skills experimental autoCompactWindow omitClaudeMd maxTurns".split()
)
EFFORTS = frozenset("low medium high xhigh max".split())
COLORS = frozenset("red blue green yellow purple orange pink cyan".split())
MODELS = frozenset("inherit sonnet opus haiku fable".split())
RESERVED = ("anthropic", "claude")
INTERPRETERS = frozenset(
    "node pwsh powershell bash sh zsh cmd env npx uvx curl wget eval ruby perl php deno bun "
    "ssh scp nc pythonw py iex invoke-expression invoke-command start-process & . source "
    "dash ksh fish busybox wsl cscript wscript mshta icm saps "
    "bunx pnpx "
    "start-job sajb start-threadjob foreach-object % foreach add-type invoke-item ii "
    "invoke-wmimethod iwmi register-scheduledtask set-alias sal new-alias nal "
    "invoke-webrequest invoke-restmethod iwr irm "
    "rundll32 regsvr32 msiexec msbuild installutil forfiles wmic schtasks conhost explorer "
    "powershell_ise wt "
    "lua awk gawk tclsh expect java jshell dotnet rscript julia ipython jupyter osascript "
    "gdb nodejs tsx ts-node "
    "csh tcsh ash mksh yash rbash hush nu xonsh elvish osh ysh toybox call "
    "scriptrunner pcalua hh cmstp regasm regsvcs msxsl odbcconf syncappvpublishingserver "
    "csc jsc cdb windbg ntsd psexec winrs certutil bitsadmin new-object import-module ipmo "
    "zx esno esrun babel-node vite-node jiti swc-node coffee electron qjs jrunscript gjs "
    "irb psysh jython graalpy groovy scala kotlin clojure bb elixir erl escript ghci runghc "
    "swift csi fsi dotnet-script r octave racket guile sbcl mawk nawk "
    "vi vim nvim ex emacs less more man ftp ed sqlite3 psql mysql lldb "
    "open xdg-open launchctl systemd-run at crontab".split()
)
_EXPANSION_RE = re.compile(r"[*?\[\]{}()$]")
_SUBST_RE = re.compile(r"[${}()]")
_SCRIPT_EXT_RE = re.compile(
    r"\.(sh|bash|zsh|ps1|psm1|py|pyw|pl|rb|php|js|mjs|cjs|ts|vbs|vbe|wsf|hta|bat|cmd|jar|lua|scr)$"
)


def _is_path_or_script(token: str) -> bool:
    """A relative or home path (./x, ../x, ~/x, bin/x) or a script file runs local code.
    A rooted absolute path (/usr/bin/git, C:\\Tools\\git.exe) is allowed: it cannot be told
    apart from a normal tool by name, and the interpreter check still applies to it."""
    if _SCRIPT_EXT_RE.search(token.lower()):
        return True
    if "/" in token or "\\" in token:
        return not (token[0] in "/\\" or _DRIVE_RE.match(token))
    return False


_PYTHON_RE = re.compile(
    r"^(python|pythonw|pyw|pypy|ipython|node|nodejs|ts-node|perl|wperl|ruby|rubyw|php|lua|luajit"
    r"|tclsh|bash|zsh|pwsh|sh)(-?\d+(\.\d+)*[a-z]?)?(-(dbg|preview|cgi|esm|script))?$"
)
_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_CHAIN_RE = re.compile(r"\$\(|`|;|\||&|<|>|\n|\r")
# Command wrappers skipped (with their flags/numeric args) before the real command is judged.
WRAPPERS = frozenset(
    "sudo timeout nice nohup xargs command exec start start-process saps time "
    "watch stdbuf ionice chroot strace doas su runas pkexec setsid nsenter unshare flock "
    "taskset numactl chrt ltrace firejail sg parallel script tmux screen".split()
)
WRITE_TOOLS = frozenset("Write Edit MultiEdit NotebookEdit".split())
# Monitor runs arbitrary shell commands, so it is gated exactly like Bash/PowerShell.
SHELL_TOOLS = frozenset(("Bash", "PowerShell", "Monitor"))
# Documented Claude Code tool names (code.claude.com tools reference, fetched 2026-12-26).
# Any other bare tool name is an error unless the manifest rationale names it. mcp__* is
# handled separately. Update this list when Claude Code documents a new built-in tool.
KNOWN_TOOLS = frozenset(
    "Read Grep Glob Edit Write MultiEdit NotebookEdit Bash PowerShell WebFetch WebSearch "
    "TodoWrite Skill Agent Task Monitor SendMessage".split()
)
BANNED_TOOLS = frozenset(("*", "Agent", "Task"))

_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_KEY_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*):(?:[ ](.*))?$")
_TOOL_RE = re.compile(r"^([A-Za-z0-9_.*-]+)(?:\((.*)\))?$", re.S)
_SCRIPT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_INT_RE = re.compile(r"^[+-]?\d+$")
_FLOAT_RE = re.compile(r"^[+-]?(\d+\.\d*|\.\d+|\d+)([eE][+-]?\d+)?$")
_CUE_RE = re.compile(
    r"\b(use when|use this|use for|use to|when|whenever|if the user|if you|trigger)\b", re.I
)
_PLAIN_BAD_START = "*&!%@`[{>|'\"#"


class _YesNo(str):
    """Unquoted yes/no/on/off: YAML would read a boolean, so a string field must quote it."""


def _has_control(s: str) -> bool:
    return any(ord(c) < 32 or 127 <= ord(c) <= 159 or c in "\u2028\u2029" for c in s)


# YAML 1.2 double-quoted escapes, decoded fully so the checks see what a YAML parser sees.
_SIMPLE_ESCAPES = {
    "0": "\0", "a": "\a", "b": "\b", "t": "\t", "\t": "\t", "n": "\n", "v": "\v",
    "f": "\f", "r": "\r", "e": "\x1b", " ": " ", '"': '"', "/": "/", "\\": "\\",
    "N": "\x85", "_": "\xa0", "L": "\u2028", "P": "\u2029",
}  # fmt: skip
_HEX_ESCAPES = {"x": 2, "u": 4, "U": 8}


def _unquote(v: str) -> tuple[str | None, str | None]:
    """Parse a fully quoted scalar. Returns (value, error)."""
    q = v[0]
    out: list[str] = []
    i = 1
    n = len(v)
    while i < n:
        c = v[i]
        if q == '"' and c == "\\":
            if i + 1 >= n:
                return None, "unterminated escape in double-quoted value"
            e = v[i + 1]
            if e in _HEX_ESCAPES:
                digits = v[i + 2 : i + 2 + _HEX_ESCAPES[e]]
                try:
                    if len(digits) != _HEX_ESCAPES[e] or any(
                        c not in "0123456789abcdefABCDEF" for c in digits
                    ):
                        raise ValueError
                    out.append(chr(int(digits, 16)))
                except (ValueError, OverflowError):
                    return None, f"invalid \\{e} escape in double-quoted value"
                i += 2 + _HEX_ESCAPES[e]
                continue
            if e not in _SIMPLE_ESCAPES:
                return None, f"unsupported escape \\{e} in double-quoted value"
            out.append(_SIMPLE_ESCAPES[e])
            i += 2
            continue
        if c == q:
            if q == "'" and i + 1 < n and v[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            if i + 1 != n:
                return None, "unexpected text after closing quote"
            return "".join(out), None
        out.append(c)
        i += 1
    return None, "unterminated quoted value"


def _split_top(s: str, whitespace: bool) -> tuple[list[str], str | None]:
    """Split on commas (and optionally whitespace) outside parentheses and quotes."""
    items: list[str] = []
    cur: list[str] = []
    depth = 0
    quote = ""
    for c in s:
        if quote:
            cur.append(c)
            if c == quote:
                quote = ""
            continue
        if c in "\"'" and depth == 0 and not cur:
            quote = c
            cur.append(c)
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth < 0:
                return [], "unbalanced parentheses"
        if depth == 0 and (c == "," or (whitespace and c.isspace())):
            if cur:
                items.append("".join(cur))
                cur = []
            continue
        cur.append(c)
    if depth != 0:
        return [], "unbalanced parentheses"
    if quote:
        return [], "unterminated quote"
    if cur:
        items.append("".join(cur))
    return items, None


def _plain_problem(v: str) -> str | None:
    if ": " in v or v.endswith(":"):
        return "plain value contains ': ' (quote it)"
    if " #" in v:
        return "plain value contains ' #' (quote it)"
    return None


def _parse_value(raw: str) -> tuple[Any, str | None]:
    v = raw.strip()
    if not v:
        return "", None
    c = v[0]
    if c in "'\"":
        return _unquote(v)
    if c == "[":
        if not v.endswith("]"):
            return None, "unterminated inline list"
        inner = v[1:-1]
        parts, err = _split_top(inner, whitespace=False)
        if err:
            return None, f"inline list: {err}"
        items: list[str] = []
        for p in parts:
            p = p.strip()
            if not p:
                return None, "inline list has an empty item"
            if p[0] in "'\"":
                val, e = _unquote(p)
                if e:
                    return None, f"inline list: {e}"
                items.append(val or "")
                continue
            if p[0] in "[{&*!|>%@`#":
                return None, "inline list items must be plain or quoted strings"
            bad = _plain_problem(p)
            if bad:
                return None, f"inline list item: {bad}"
            items.append(p)
        return items, None
    if c in "&!":
        return None, "anchors and tags are not allowed"
    if c in "|>":
        return None, "block scalars are not allowed"
    if c == "{":
        return None, "inline maps are not allowed"
    if c in _PLAIN_BAD_START:
        return None, f"plain value may not start with {c!r} (quote it)"
    bad = _plain_problem(v)
    if bad:
        return None, bad
    low = v.lower()
    if low == "true":
        return True, None
    if low == "false":
        return False, None
    if low in ("null", "~"):
        return None, None
    if low in ("yes", "no", "on", "off", "y", "n"):
        return _YesNo(v), None
    if _INT_RE.match(v):
        return int(v), None
    if _FLOAT_RE.match(v):
        return float(v), None
    return v, None


def parse_frontmatter(text: str) -> tuple[dict | None, list[str]]:
    """Strict single-line `key: value` frontmatter parser. (fields | None, errors)."""
    if not isinstance(text, str):
        return None, ["content is not text"]
    t = text.replace("\r\n", "\n").replace("\r", "\n")
    if t.startswith("\ufeff"):
        t = t[1:]
    lines = t.split("\n")
    if not lines or lines[0] != "---":
        return None, ["frontmatter must start with '---' on line 1"]
    end = None
    for i in range(1, len(lines)):
        if lines[i] == "---":
            end = i
            break
    if end is None:
        return None, ["frontmatter has no closing '---'"]
    body = lines[1:end]
    block = "\n".join(body)
    errors: list[str] = []
    if len(block.encode("utf-8")) > MAX_FRONTMATTER_BYTES:
        return None, [f"frontmatter exceeds {MAX_FRONTMATTER_BYTES // 1024} KiB"]
    if "\t" in block:
        errors.append("frontmatter contains a tab character")
    if any(0x80 <= ord(c) <= 0x9F or c in "\u2028\u2029" for c in block):
        errors.append("frontmatter contains a Unicode line break or C1 control character")
    fields: dict[str, Any] = {}
    for off, line in enumerate(body, start=2):
        if not line.strip():
            continue
        if "\t" in line:
            continue
        if line[0] in " -#":
            what = (
                "block list item"
                if line.lstrip().startswith("-")
                else "comment"
                if line.lstrip().startswith("#")
                else "indented line (nested maps and block values are not allowed)"
            )
            errors.append(f"line {off}: {what}")
            continue
        m = _KEY_RE.match(line.rstrip())
        if not m:
            errors.append(f"line {off}: expected 'key: value'")
            continue
        key, raw = m.group(1), m.group(2) or ""
        if key in fields:
            errors.append(f"line {off}: duplicate key {key!r}")
            continue
        val, err = _parse_value(raw)
        if err:
            errors.append(f"line {off}: {key}: {err}")
            continue
        fields[key] = val
    # A bare `key:` followed by indented lines was already reported as an indented line.
    if errors:
        return None, errors
    return fields, []


def _split_tools(value: Any) -> tuple[list[str], str | None]:
    if isinstance(value, list):
        return [str(x) for x in value], None
    if isinstance(value, str) and not isinstance(value, _YesNo):
        items, err = _split_top(value, whitespace=True)
        return [i.strip() for i in items], err
    return [], "must be a comma/space separated string or an inline list"


def _names(rationale: str, token: str) -> bool:
    """Whole-token match: not embedded in a longer [A-Za-z0-9_-] run (case-sensitive)."""
    if not token:
        return False
    pat = r"(?<![A-Za-z0-9_-])" + re.escape(token) + r"(?![A-Za-z0-9_-])"
    return re.search(pat, rationale) is not None


# ASCII quotes plus the curly quotes PowerShell also treats as quote characters
_QUOTE_CHARS = {ord(c): None for c in "\"'\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u201f"}


def _command_tokens(pattern: str) -> list[str]:
    """Command token(s) of a shell pattern after quotes, assignments and wrappers.

    The first element is the real command. Once a wrapper (sudo, timeout, ...) was skipped, the
    remaining plain tokens are also returned, because a flag argument ("sudo -u bob python")
    cannot be told apart from the command, so each must pass the interpreter check.
    """
    out: list[str] = []
    wrapped = False
    for raw in pattern.split():
        # quote characters anywhere in a token are splicing ("p""ython"), so drop them all
        t = raw.translate(_QUOTE_CHARS)
        if _DRIVE_RE.match(t):
            t = re.sub(r":\*?$", "", t)  # keep the drive letter; only a trailing prefix rule
        else:
            t = t.split(":")[0]  # prefix-rule form (cmd:*)
        if not t or t.startswith("-") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t):
            continue
        if wrapped and re.match(r"^\d+[smhd]?$", t):
            continue
        bases = _bases(t)
        is_wrapper = bool(bases & WRAPPERS)
        if is_wrapper:
            wrapped = True
            if not any(_is_interpreter(b) for b in bases):
                continue  # plain wrapper: judge the token after it
        out.append(t)
        if not wrapped:
            break
    return out or [""]


_EXEC_EXTS = (".exe", ".cmd", ".bat", ".com")


def _strip_ext(name: str) -> str:
    """Drop a Windows launcher extension (npx.cmd, node.bat, python.exe)."""
    for ext in _EXEC_EXTS:
        if name.endswith(ext):
            return name[: -len(ext)]
    return name


def _bases(token: str) -> set[str]:
    """Candidate command names of a token: backslash as a path separator, and backslash as an
    escape (`pyth\\on` is `python` to a shell). Quotes are already removed."""
    low = token.lower()
    as_path = low.replace("\\", "/").rsplit("/", 1)[-1]
    as_escape = low.rsplit("/", 1)[-1].replace("\\", "")
    return {_strip_ext(b) for b in (as_path, as_escape)}


def _is_interpreter(base: str) -> bool:
    return base in INTERPRETERS or _PYTHON_RE.match(base) is not None


def _check_tools(
    key: str, value: Any, kind: str, rationale: str, errors: list[str], gate: bool
) -> None:
    items, err = _split_tools(value)
    if err:
        errors.append(f"{key}: {err}")
        return
    if gate and not items:
        errors.append(f"{key}: must list at least one tool")
    for item in items:
        m = _TOOL_RE.match(item)
        if not m:
            errors.append(f"{key}: invalid entry {item!r} (use Tool or Tool(pattern))")
            continue
        tool, pat = m.group(1), m.group(2)
        if not gate:
            continue  # disallowed lists only need to parse
        if tool in BANNED_TOOLS:
            errors.append(f"{key}: {tool} is not allowed")
            continue
        if tool in SHELL_TOOLS:
            if pat is None:
                errors.append(f"{key}: bare {tool} is not allowed (use {tool}(pattern))")
                continue
            p = pat.strip()
            cands = _command_tokens(p)
            first = cands[0]
            bad = next((b for c in cands for b in sorted(_bases(c)) if _is_interpreter(b)), "")
            if not p:
                errors.append(f"{key}: {tool}() has an empty pattern")
            elif _CHAIN_RE.search(p):
                errors.append(
                    f"{key}: {item}: command chaining or substitution "
                    "($(, backtick, ;, |, &, <, >, newline) is not allowed"
                )
            elif first[:1] in "*?[" or not first:
                errors.append(f"{key}: {item}: first token may not be a wildcard")
            elif _EXPANSION_RE.search(first) or any(_SUBST_RE.search(c) for c in cands):
                errors.append(
                    f"{key}: {item}: the command name may not contain wildcard or shell "
                    "expansion characters"
                )
            elif any(_is_path_or_script(c) for c in cands):
                errors.append(
                    f"{key}: {item}: a command given as a path or script file is not allowed"
                )
            elif bad:
                errors.append(f"{key}: {item}: interpreter/shell {bad!r} is not allowed")
            elif kind == "agent" and not (_names(rationale, item) or _names(rationale, p)):
                errors.append(f"{key}: {item}: rationale must name this pattern verbatim")
            continue
        if tool in WRITE_TOOLS:
            if kind == "skill":
                if pat is None or not pat.strip():
                    errors.append(f"{key}: {tool} needs a path pattern in a skill")
            elif not _names(rationale, tool):
                errors.append(f"{key}: {tool} requires the rationale to name it")
            continue
        if tool.startswith("mcp__"):
            if kind == "agent" and not _names(rationale, tool):
                errors.append(f"{key}: {tool} requires the rationale to name it")
            continue
        if tool not in KNOWN_TOOLS:
            if not _names(rationale, tool):
                errors.append(f"{key}: unknown tool {tool!r} requires the rationale to name it")
            continue
        if kind == "agent" and tool in ("WebFetch", "WebSearch"):
            if not _names(rationale, tool):
                errors.append(f"{key}: {tool} requires the rationale to name it")


def _is_str(v: Any) -> bool:
    return isinstance(v, str) and not isinstance(v, _YesNo)


def _check_fields(
    kind: str, fields: dict, manifest_name: str, rationale: str, errors: list[str]
) -> None:
    allowed = SKILL_KEYS if kind == "skill" else AGENT_KEYS
    for k in sorted(fields):
        if k not in allowed:
            errors.append(f"unknown {kind} frontmatter key {k!r}")
        elif k in FORBIDDEN_KEYS:
            errors.append(f"frontmatter key {k!r} is forbidden by BuildMe policy")
    if "paths" in fields:
        errors.append("frontmatter key 'paths' is forbidden by BuildMe policy")
    if fields.get("disable-model-invocation") is True:
        errors.append("disable-model-invocation: true is forbidden by BuildMe policy")
    elif "disable-model-invocation" in fields and fields["disable-model-invocation"] is not False:
        errors.append("disable-model-invocation must be true/false")
    if "user-invocable" in fields:
        errors.append("user-invocable is forbidden by BuildMe policy")

    for req in ("name", "description"):
        if req not in fields:
            errors.append(f"missing required key {req!r}")

    # name
    name = fields.get("name")
    if "name" in fields:
        if not _is_str(name):
            errors.append("name must be a string (quote it if it looks like a boolean or number)")
        else:
            if not _NAME_RE.match(name) or len(name) > MAX_NAME_CHARS:
                errors.append(
                    f"name must match ^[a-z0-9]+(-[a-z0-9]+)*$ and be <= {MAX_NAME_CHARS} chars"
                )
            for word in RESERVED:
                if word in name:
                    errors.append(f"name may not contain the reserved word {word!r}")
            if name != manifest_name:
                errors.append("frontmatter name does not match the manifest name")

    # description
    if "description" in fields:
        d = fields["description"]
        if not _is_str(d):
            errors.append("description must be a string (quote it)")
        elif not d.strip():
            errors.append("description must not be empty")
        else:
            if _has_control(d):
                errors.append("description contains control characters")
            if "<" in d or ">" in d:
                errors.append("description may not contain '<' or '>'")

    # other string fields
    for k in ("when_to_use", "argument-hint", "license", "compatibility"):
        if k in fields and not _is_str(fields[k]):
            errors.append(f"{k} must be a string (quote it)")
    if "arguments" in fields and not (
        _is_str(fields["arguments"]) or isinstance(fields["arguments"], list)
    ):
        errors.append("arguments must be a string or inline list")

    # enums
    if "effort" in fields and not (_is_str(fields["effort"]) and fields["effort"] in EFFORTS):
        errors.append(f"effort must be one of {', '.join(sorted(EFFORTS))}")
    if "color" in fields and not (_is_str(fields["color"]) and fields["color"] in COLORS):
        errors.append(f"color must be one of {', '.join(sorted(COLORS))}")
    if "model" in fields and not (_is_str(fields["model"]) and fields["model"] in MODELS):
        errors.append(f"model must be one of {', '.join(sorted(MODELS))}")

    # tools
    if kind == "agent":
        if "tools" not in fields:
            errors.append("agents must declare 'tools' (otherwise they inherit every tool)")
        else:
            _check_tools("tools", fields["tools"], kind, rationale, errors, True)
        if "disallowedTools" in fields:
            _check_tools(
                "disallowedTools", fields["disallowedTools"], kind, rationale, errors, False
            )
    else:
        if "allowed-tools" in fields:
            _check_tools("allowed-tools", fields["allowed-tools"], kind, rationale, errors, True)
        if "disallowed-tools" in fields:
            _check_tools(
                "disallowed-tools", fields["disallowed-tools"], kind, rationale, errors, False
            )


def _overlap_warnings(desc: str, inventory: Any) -> list[str]:
    if not isinstance(inventory, list) or not desc:
        return []
    try:
        from . import tokens

        mine = tokens.signature(desc)
        if not mine:
            return []
        hits: list[tuple[float, str]] = []
        for item in inventory:
            if not isinstance(item, dict):
                continue
            other = item.get("description")
            if not isinstance(other, str):
                continue
            sig = tokens.signature(other)
            if sig and tokens.similarity(mine, sig) * OVERLAP_DEN >= OVERLAP_NUM - 1e-9:
                hits.append((tokens.similarity(mine, sig), str(item.get("name", "?"))))
        hits.sort(key=lambda h: (-h[0], h[1]))
        return [
            f"description is similar ({s:.2f}) to existing asset {n!r}"
            for s, n in hits[:MAX_OVERLAP_WARNINGS]
        ]
    except Exception:  # similarity is advisory only
        return []


def _check_doc(
    kind: str, manifest: dict, files: dict, inventory: Any, errors: list[str], warnings: list[str]
) -> dict:
    name = manifest.get("name")
    mname = name if isinstance(name, str) else ""
    rat = manifest.get("rationale")
    rationale = rat if isinstance(rat, str) else ""
    path = "SKILL.md" if kind == "skill" else f"{mname}.md"
    if kind == "skill":
        if path not in files:
            errors.append("skill payload must contain SKILL.md at its root")
    elif set(files) != {path}:
        errors.append(f"agent payload must be exactly one file named {path!r}")
    text = files.get(path)
    if not isinstance(text, str):
        return {}
    fields, perrs = parse_frontmatter(text)
    errors.extend(perrs)
    if fields is None:
        return {}
    _check_fields(kind, fields, mname, rationale, errors)

    desc = fields.get("description")
    if _is_str(desc) and desc.strip():
        wtu = fields.get("when_to_use")
        wtu = wtu if _is_str(wtu) else ""
        if len(desc) + len(wtu) > MAX_LISTING_CHARS:
            warnings.append(
                f"description + when_to_use exceed {MAX_LISTING_CHARS} characters "
                "(truncated in the listing)"
            )
        if len(desc.strip()) < MIN_DESCRIPTION_CHARS:
            warnings.append(f"description is shorter than {MIN_DESCRIPTION_CHARS} characters")
        if not _CUE_RE.search(desc + " " + wtu):
            warnings.append("description has no when-to-use cue")
        warnings.extend(_overlap_warnings(desc, inventory))
    if kind == "skill" and len(text.replace("\r\n", "\n").split("\n")) > MAX_SKILL_LINES:
        warnings.append(f"SKILL.md is over {MAX_SKILL_LINES} lines")
    return json.loads(json.dumps(fields, default=str))


def _check_rule(manifest: dict, files: dict, errors: list[str]) -> None:
    name = manifest.get("name")
    path = f"{name}.md" if isinstance(name, str) else ""
    if len(files) != 1 or path not in files:
        errors.append(f"rule payload must be exactly one file named {path!r}")
        return
    text = files[path]
    if not isinstance(text, str) or not text.strip():
        errors.append("rule must be non-empty Markdown")
    elif len(text.encode("utf-8")) > MAX_RULE_BYTES:
        errors.append(f"rule exceeds {MAX_RULE_BYTES // 1024} KiB")


def _check_script(files: dict, errors: list[str]) -> None:
    for p in sorted(files):
        for part in p.split("/"):
            if not _SCRIPT_RE.match(part) or part in (".", ".."):
                errors.append(f"script file name {p!r} must match ^[A-Za-z0-9._-]+$")
                break


def check(kind: str, manifest: dict, files: dict, inventory: list) -> dict:
    """Validate a candidate. Never raises; every problem becomes an error string."""
    errors: list[str] = []
    warnings: list[str] = []
    fields: dict = {}
    try:
        if not isinstance(manifest, dict):
            errors.append("manifest is not a mapping")
            manifest = {}
        if not isinstance(files, dict) or not files:
            errors.append("payload has no files")
        elif not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items()):
            errors.append("payload files must map names to decoded text")
        elif kind in ("skill", "agent"):
            fields = _check_doc(kind, manifest, files, inventory, errors, warnings)
        elif kind == "rule":
            _check_rule(manifest, files, errors)
        elif kind == "script":
            _check_script(files, errors)
        else:
            errors.append(f"unknown asset type {kind!r}")
    except Exception as exc:  # lint must never take propose down
        errors.append(f"internal lint error: {type(exc).__name__}")
    return {"errors": errors, "warnings": warnings, "fields": fields}
