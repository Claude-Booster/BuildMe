"""PreToolUse guard: deny/ask/no-decision for governance paths and reusectl commands.

Threat model: tripwire plus human checkpoint against an over-eager or prompt-injected
model (design section 3), not a sandbox against a hostile local process.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

from . import attest, paths

FILE_TOOLS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path",
              "NotebookEdit": "notebook_path"}
SHELL_TOOLS = ("Bash", "PowerShell")
SUBS = "status|inventory|propose|review|decline|hash"
ASK_SUBDIRS = ("skills", "agents", "rules", "commands")
ASK_NAMES = {"claude.md", "claude.local.md", "settings.json", "settings.local.json"}
# Argument characters that could chain, substitute, redirect or break lines are excluded.
_ARG = r"[^;&|`$<>()\x00-\x1f\x7f\x85  ]*"
_MENTION_RE = re.compile(r"reusectl|claude-reuse|reuse_home")
_ASK_RE = re.compile(
    r"claude\.(local\.)?md|settings(\.local)?\.json"
    r"|(?<![\w-])\.claude(?![\w-])"
)
_CLAUDE_RE = re.compile(r"(?<![\w-])claude(?:\.exe|\.cmd)?(?![\w-])")
_TOKEN_RE = re.compile(r"[^\s\"'`;&|<>()=,]+")
MAX_TOKENS = 200


def _norm_text(s: str) -> str:
    """Lowercase, forward slashes, quoting/escaping characters removed (defeats r""eusectl)."""
    s = s.lower().replace("\\", "/")
    return re.sub(r"[\"'`^]", "", s)


def _canon(p: str) -> str:
    """Windows ignores trailing dots/spaces per component and `:stream` suffixes."""
    if os.name != "nt":
        return p
    parts = re.split(r"[\\/]", p)
    out = []
    for i, c in enumerate(parts):
        if i == len(parts) - 1 and ":" in c and not re.fullmatch(r"[A-Za-z]:", c):
            c = c.split(":", 1)[0]
        if c not in ("", ".", ".."):
            c = c.rstrip(" .") or c
        out.append(c)
    return "/".join(out)


def _real(p: str) -> Path:
    return Path(os.path.normcase(os.path.realpath(p)))


def _abs(p: str, cwd: str) -> str:
    p = os.path.expanduser(p)
    if p.startswith("\\\\?\\"):
        p = p[4:]
    if not os.path.isabs(p):
        p = os.path.join(cwd or os.getcwd(), p)
    return p


def _variants(p: str, cwd: str) -> list[Path]:
    a = _abs(p, cwd)
    out = [_real(a)]
    c = _canon(a)
    if c != a:
        out.append(_real(c))
    return out


def _under(p: Path, root: Path) -> bool:
    return p == root or p.is_relative_to(root)


def _home_rel(p: Path) -> tuple[str, ...] | None:
    root = _real(str(paths.home()))
    return p.relative_to(root).parts if _under(p, root) else None


def _file_decision(tool: str, ti: dict, ctx: dict) -> tuple[str | None, str]:
    key = FILE_TOOLS[tool]
    raw = ti.get(key)
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        return "deny", f"malformed tool_input: {key}"
    cwd = ctx.get("cwd") if isinstance(ctx.get("cwd"), str) else ""
    vs = _variants(raw, cwd)
    for v in vs:
        rel = _home_rel(v)
        if rel is not None and not (len(rel) > 1 and rel[0] == "tmp"):
            return "deny", "write to reuse governance state is not allowed (only tmp/)"
    ghome = _real(str(Path.home() / ".claude"))
    wsc = _real(os.path.join(cwd, ".claude")) if cwd else None
    for v in vs:
        if v.name in ASK_NAMES:
            return "ask", f"write to protected file {v.name}"
        if any(_under(v, ghome / d) for d in ASK_SUBDIRS):
            return "ask", "write to an active asset directory"
        if wsc is not None and _under(v, wsc):
            return "ask", "write to workspace .claude"
        if ".claude" in v.parts and not _under(v, ghome):
            return "ask", "write to a .claude directory"
    return None, ""


def _mentions_home_path(command: str, cwd: str) -> bool:
    home_txt = _norm_text(str(paths.home()))
    if home_txt and home_txt in _norm_text(command):
        return True
    root = _real(str(paths.home()))
    for i, tok in enumerate(_TOKEN_RE.findall(command)):
        if i >= MAX_TOKENS:
            break
        if not any(c in tok for c in "/\\~") and ".." not in tok:
            continue
        try:
            vs = _variants(tok, cwd)
        except (OSError, ValueError):
            continue
        if any(_under(v, root) for v in vs):
            return True
    return False


def _allow_re(tool: str) -> re.Pattern[str] | None:
    try:
        cmd = paths.reusectl_cmd()
    except ValueError:
        return None
    prefix = r"(?:& )?" if tool == "PowerShell" else ""
    return re.compile(prefix + re.escape(cmd) + rf" (?P<sub>{SUBS})(?P<args>(?: {_ARG})?)")


def _shell_decision(tool: str, ti: dict, ctx: dict) -> tuple[str | None, str]:
    cmd = ti.get("command")
    if not isinstance(cmd, str) or not cmd.strip() or "\x00" in cmd:
        return "deny", "malformed tool_input: command"
    cwd = ctx.get("cwd") if isinstance(ctx.get("cwd"), str) else ""
    t = _norm_text(cmd)
    if _CLAUDE_RE.search(t) and "reuse-reviewer" in t:
        return "deny", "launching the reuse-reviewer via a shell is not allowed"
    if _MENTION_RE.search(t) or _mentions_home_path(cmd, cwd):
        rx = _allow_re(tool)
        m = rx.fullmatch(cmd) if rx else None
        if m is None:
            return "deny", "command touches reusectl or its state outside the allowlist"
        return _allowed_reusectl(m.group("sub"), cmd, ctx)
    if _ASK_RE.search(t):
        return "ask", "command mentions an active asset or settings path"
    return None, ""


def _allowed_reusectl(sub: str, cmd: str, ctx: dict) -> tuple[str | None, str]:
    if sub not in ("propose", "review"):
        return None, ""
    try:
        argv = attest.argv_from_command(cmd)
    except ValueError:
        return "deny", "unparsable reusectl command"
    if not argv or argv[0] != sub:
        return "deny", "unparsable reusectl command"
    key = attest.key_for(sub, argv[1] if len(argv) > 1 else "")
    sid = ctx.get("session_id") if isinstance(ctx.get("session_id"), str) else ""
    existing = attest.peek_fresh(key)
    if existing is not None and existing.get("session_id") != sid:
        return "deny", f"another session holds a fresh {sub} attestation for this target"
    rec = {
        "session_id": sid,
        "agent_type": ctx.get("agent_type") if isinstance(ctx.get("agent_type"), str) else "",
        "agent_id": ctx.get("agent_id") if isinstance(ctx.get("agent_id"), str) else "",
        "command_sha": attest.command_sha(argv),
    }
    try:
        attest.write(key, rec)
    except OSError:
        return "deny", "could not record attestation"
    return None, ""


def decide(tool: str, tool_input, ctx: dict) -> tuple[str | None, str]:
    """Return ("deny"|"ask"|None, reason). None means no decision (native flow)."""
    ctx = ctx if isinstance(ctx, dict) else {}
    if tool not in FILE_TOOLS and tool not in SHELL_TOOLS:
        return None, ""
    if not isinstance(tool_input, dict):
        return "deny", "malformed tool_input"
    if tool in FILE_TOOLS:
        return _file_decision(tool, tool_input, ctx)
    return _shell_decision(tool, tool_input, ctx)


def _mentions_governance(text: str) -> bool:
    t = _norm_text(text)
    # JSON escaping doubles backslashes; fold them so Windows paths still match.
    t = t.replace("//", "/")
    try:
        home_txt = _norm_text(str(paths.home())).replace("//", "/")
    except Exception:
        home_txt = ""
    return bool(
        _MENTION_RE.search(t) or _ASK_RE.search(t) or (home_txt and home_txt in t)
    )


def _emit(decision: str, reason: str) -> None:
    out = {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": decision,
        "permissionDecisionReason": reason,
    }}
    sys.stdout.write(json.dumps(out, ensure_ascii=True))
    sys.stdout.flush()


def main() -> None:
    """Hook entry: read JSON from stdin, print a decision (or nothing); never raises."""
    raw = ""
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", "replace")
        data = json.loads(raw.lstrip("﻿"))
        if not isinstance(data, dict):
            raise ValueError("payload is not an object")
        tool = data.get("tool_name")
        ctx = {k: data.get(k) for k in ("session_id", "agent_type", "agent_id", "cwd")}
        name = tool if isinstance(tool, str) else ""
        decision, reason = decide(name, data.get("tool_input"), ctx)
    except Exception as exc:  # noqa: BLE001 - fail closed when governance is involved
        try:
            gov = _mentions_governance(raw)
        except Exception:  # noqa: BLE001
            gov = True
        if gov:
            _emit("deny", f"guard internal error ({type(exc).__name__}); failing closed")
        return
    if decision:
        _emit(decision, reason)
