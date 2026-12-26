"""PreToolUse guard: deny/ask/no-decision for governance paths and reusectl commands.

Threat model: tripwire plus human checkpoint against an over-eager or prompt-injected
model (design section 3), not a sandbox against a hostile local process.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shlex
import socket
import sys
import time
from pathlib import Path

from . import attest, models, paths

FILE_TOOLS = {
    "Write": "file_path",
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "NotebookEdit": "notebook_path",
}
SHELL_TOOLS = ("Bash", "PowerShell")
AGENT_TOOLS = ("Agent", "Task")
REVIEWER = "reuse-reviewer"
TESTER = "reuse-tester"
_CAND_ID = r"[0-9]{8}-[0-9a-f]{6}"
_REVIEW_PROMPT_RE = re.compile(rf"Review candidate {_CAND_ID}\.")
SUBS = "status|inventory|propose|review|decline|hash|trial-input|evidence-show|evidence"
ASK_SUBDIRS = ("skills", "agents", "rules", "commands")
ASK_NAMES = {"claude.md", "claude.local.md", "settings.json", "settings.local.json"}
# Argument characters that could chain, substitute, redirect or break lines are excluded.
_ARG = r"[^;&|`$<>()\x00-\x1f\x7f\x85  ]*"
_MENTION_RE = re.compile(r"reusect|claude-reuse|reuse_home")
_ASK_RE = re.compile(
    r"claude\.(local\.)?md|settings(\.local)?\.json"
    r"|(?<![\w-])\.claude(?![\w-])"
)
_CLAUDE_RE = re.compile(r"(?<![\w-])claude(?:\.exe|\.cmd)?(?![\w-])")
_TOKEN_RE = re.compile(r"[^\s\"'`;&|<>()=]+")
MAX_TOKENS = 200
BUDGET_SECONDS = 1.5
MAX_DEPTH = 40
BUDGET_ENTRIES = 2000
MAX_BRACE = 64
_CD_RE = re.compile(
    r"(?:^|[;&|(\s])(?:cd|chdir|pushd|set-location|sl)"
    r"(?:\s+-(?:path|literalpath|lp))?\s+(\"[^\"]+\"|'[^']+'|[^\s;&|)]+)",
    re.I,
)
GLOB_CHARS = "*?["
_LOOPBACK = {"localhost", "127.0.0.1", "::1", "[::1]", ".", "?"}


class _DevicePath(ValueError):
    """Path uses a Windows device/alias namespace that cannot be reasoned about."""


def _norm_text(s: str) -> str:
    """Lowercase, forward slashes, quoting/escaping characters removed (defeats r""eusectl)."""
    s = s.lower().replace("\\", "/")
    return re.sub(r"[\"'`^]", "", s)


def _ansi_decode(s: str) -> str:
    """Decode $'\x72'-style escapes so obfuscated names become visible."""
    s = re.sub(r"\\x([0-9a-fA-F]{1,2})", lambda m: chr(int(m.group(1), 16)), s)
    s = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), s)
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def _forms(s: str) -> list[str]:
    """Several normalisations: backslashes as slashes, backslashes deleted, globs removed."""
    out: list[str] = []
    for x in dict.fromkeys((s, _ansi_decode(s))):
        low = x.lower()
        out.append(_norm_text(x))
        f2 = re.sub(r"[\"'`^\\${}]", "", low)
        out.append(f2)
        out.append(re.sub(r"[*?\[\]]", "", f2))
    return out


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


_METER = None  # active _Meter while a budgeted scan runs (single-threaded hook process)


def _real(p: str) -> Path:
    if _METER is not None:
        _METER.tick()
    return Path(os.path.normcase(os.path.realpath(p)))


def _own_hosts() -> set[str]:
    hosts = set(_LOOPBACK)
    try:
        hosts.add(socket.gethostname().lower())
    except OSError:
        pass
    return hosts


def _abs(p: str, cwd: str) -> str:
    """Absolute path; strips Windows device prefixes, maps local admin shares to drives."""
    p = os.path.expanduser(p)
    if os.name == "nt":
        p = p.replace("/", "\\")
        for _ in range(4):
            low = p.lower()
            if low.startswith(("\\\\?\\unc\\", "\\\\.\\unc\\")):
                p = "\\\\" + p[8:]
            elif low.startswith(("\\\\?\\", "\\\\.\\", "\\??\\")):
                p = p[4:]
            else:
                break
        low = p.lower()
        if (
            low.startswith(("globalroot", "volume{", "harddiskvolume"))
            or "\\globalroot" in low
            or "volume{" in low
            or low.startswith("\\device")
        ):
            raise _DevicePath(p)
        if p.startswith("\\\\"):
            parts = p[2:].split("\\", 2)
            if len(parts) >= 2 and re.fullmatch(r"[A-Za-z]\$", parts[1]):
                if parts[0].lower() in _own_hosts():
                    p = parts[1][0] + ":\\" + (parts[2] if len(parts) > 2 else "")
                else:
                    raise _DevicePath(p)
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


def _same_walk(a: str, root: Path) -> bool:
    """True when any existing ancestor of `a` is the same filesystem object as `root`."""
    try:
        if not os.path.exists(root):
            return False
        cur = os.path.abspath(a)
        for _ in range(64):
            if _METER is not None:
                _METER.tick()
            if os.path.exists(cur) and os.path.samefile(cur, root):
                return True
            nxt = os.path.dirname(cur)
            if nxt == cur:
                return False
            cur = nxt
    except (OSError, ValueError):
        return False
    return False


def _hits(p: str, cwd: str, root: Path) -> bool:
    """Path (any alias spelling) lies in or is root; may raise _DevicePath."""
    if any(_under(v, root) for v in _variants(p, cwd)):
        return True
    return _same_walk(_abs(p, cwd), root)


def _tmp_exempt(v: Path) -> bool:
    rel = v.relative_to(_real(str(paths.home()))).parts
    return len(rel) > 1 and rel[0] == "tmp"


def _ask_roots(cwd: str) -> list[Path]:
    ghome = _real(str(Path.home() / ".claude"))
    roots = [ghome / d for d in ASK_SUBDIRS]
    if cwd:
        roots.append(_real(os.path.join(cwd, ".claude")))
    return roots


def _cstr(ctx: dict, key: str) -> str:
    v = ctx.get(key)
    return v if isinstance(v, str) else ""


def _is_reviewer(ctx: dict) -> bool:
    """Call made by the reuse-reviewer subagent (guard-visible agent_type and agent_id)."""
    return _cstr(ctx, "agent_type") == REVIEWER and bool(_cstr(ctx, "agent_id"))


def _is_tester(ctx: dict) -> bool:
    """Call made by the reuse-reviewer's sibling, the reuse-tester subagent."""
    return _cstr(ctx, "agent_type") == TESTER


def _file_decision(tool: str, ti: dict, ctx: dict) -> tuple[str | None, str]:
    key = FILE_TOOLS[tool]
    raw = ti.get(key)
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        return "deny", f"malformed tool_input: {key}"
    cwd = ctx.get("cwd") if isinstance(ctx.get("cwd"), str) else ""
    home = _real(str(paths.home()))
    try:
        vs = _variants(raw, cwd)
        inside = [v for v in vs if _under(v, home)]
        if (inside and not all(_tmp_exempt(v) for v in inside)) or (
            not inside and _same_walk(_abs(raw, cwd), home)
        ):
            return "deny", "write to reuse governance state is not allowed (only tmp/)"
        is_verdict = any(fnmatch.fnmatchcase(v.name, "review-*.json") for v in inside)
        if is_verdict and not _is_reviewer(ctx):
            return "deny", "only the reuse-reviewer session may write review-*.json"
        ghome = _real(str(Path.home() / ".claude"))
        for v in vs:
            if v.name.lower() in ASK_NAMES:
                return "ask", f"write to protected file {v.name}"
            if ".claude" in v.parts and not _under(v, ghome):
                return "ask", "write to a .claude directory"
        if any(_hits(raw, cwd, r) for r in _ask_roots(cwd)):
            return "ask", "write to an active asset directory"
    except _DevicePath:
        return "deny", "device or alias path namespace is not allowed"
    except (OSError, ValueError):
        return "deny", "unresolvable path"
    return None, ""


class _Budget(Exception):
    """Glob expansion exceeded its time/entry budget: caller must deny."""


class _Meter:
    def __init__(self) -> None:
        self.deadline = time.monotonic() + BUDGET_SECONDS
        self.n = 0

    def tick(self) -> None:
        self.n += 1
        if self.n > BUDGET_ENTRIES or time.monotonic() > self.deadline:
            raise _Budget


def _has_glob(t: str) -> bool:
    return any(c in t for c in GLOB_CHARS)


def _braces(tok: str) -> list[str]:
    """Exact comma-brace expansion (bounded); other braces become '*' (superset)."""
    m = re.search(r"\{([^{}]*)\}", tok)
    if not m:
        return [tok]
    inner = m.group(1)
    alts = inner.split(",") if "," in inner else ["*"]
    out: list[str] = []
    for alt in alts:
        out += _braces(tok[: m.start()] + alt + tok[m.end() :])
        if len(out) > MAX_BRACE:
            return [re.sub(r"\{[^{}]*\}", "*", tok)]
    return out


def _name_match(name: str, pat: str) -> bool:
    if os.name == "nt":
        name, pat = name.lower(), pat.lower()
    return fnmatch.fnmatchcase(name, pat)


def _relevant(real: Path, roots: list[Path]) -> bool:
    return any(_under(real, r) or _under(r, real) for r in roots)


def _glob_decision(tok: str, base: str, meter: _Meter) -> str | None:
    """Walk a wildcard path component by component (dot entries included, as PowerShell
    does); 'deny' if it can reach REUSE_HOME, 'ask' if it can reach an asset dir.
    Only directories that lead towards governance paths are descended."""
    home = _real(str(paths.home()))
    asks = _ask_roots(base)
    roots = [home, *asks]
    parts = Path(_abs(tok, base)).parts
    if len(parts) > 40:
        return "deny"
    found: list[str | None] = [None]

    def check(cur: str, i: int, lead: bool) -> bool:
        cand = Path(os.path.normcase(str(_real(cur).joinpath(*parts[i:]))))
        if _under(cand, home) and not (cand == home and lead):
            return True
        if any(_under(cand, r) for r in asks):
            found[0] = "ask"
        return False

    def walk(cur: str, i: int, lead: bool) -> bool:
        if check(cur, i, lead):
            return True
        if i >= len(parts):
            return False
        comp = parts[i]
        if not _has_glob(comp):
            return walk(os.path.join(cur, comp), i + 1, False)
        try:
            with os.scandir(cur) as it:
                names = []
                for e in it:
                    meter.tick()
                    if _name_match(e.name, comp):
                        names.append(e.name)
        except OSError:
            return False
        start_wild = comp[0] in GLOB_CHARS
        for n in names:
            child = os.path.join(cur, n)
            if _relevant(_real(child), roots) and walk(child, i + 1, start_wild):
                return True
        return False

    return "deny" if walk(parts[0], 1, False) else found[0]


def _bases(command: str, cwd: str) -> list[str]:
    """Payload cwd plus the target of every cd/pushd/Set-Location in the command."""
    base = cwd or os.getcwd()
    out = [base]
    for m in _CD_RE.findall(command)[:8]:
        t = m.strip("\"'")
        if not t or t.startswith("-") or _has_glob(t) or "{" in t:
            continue
        out.append(_abs(os.path.expandvars(t), base))
    return list(dict.fromkeys(out))


def _path_scan(command: str, cwd: str) -> str | None:
    """'deny' if a token reaches REUSE_HOME (or cannot be analysed in budget), 'ask' if a
    wildcard reaches an asset dir, else None."""
    global _METER
    meter = _Meter()
    seen = 0
    verdict = None
    _METER = meter
    try:
        root = _real(str(paths.home()))
        bases = _bases(command, cwd)
        toks = [
            t for t in _TOKEN_RE.findall(command) if any(c in t for c in "*?[{/\\~") or ".." in t
        ]
        # 8.3 short names are the likeliest alias of the state dir: check them first
        toks.sort(key=lambda t: 0 if re.search(r"~\d", t) else 1)
        for tok in toks:
            seen += 1
            if seen > MAX_TOKENS or len(re.split(r"[\\/]", tok)) > MAX_DEPTH:
                return "deny"
            _abs(os.path.expandvars(tok), bases[0])  # raises _DevicePath for device aliases
            for alt in dict.fromkeys(_braces(os.path.expandvars(tok))):
                for base in bases:
                    meter.tick()
                    if _has_glob(alt):
                        g = _glob_decision(alt, base, meter)
                        if g == "deny":
                            return "deny"
                        verdict = verdict or g
                    else:
                        try:
                            if _hits(alt, base, root):
                                return "deny"
                            if any(_hits(alt, base, r) for r in _ask_roots(base)):
                                verdict = verdict or "ask"
                        except (OSError, ValueError) as exc:
                            if isinstance(exc, _DevicePath):
                                return "deny"
    except (_Budget, _DevicePath, RecursionError):
        return "deny"
    except (OSError, ValueError):
        return "deny"
    finally:
        _METER = None
    return verdict


def _mentions_home_text(forms: list[str]) -> bool:
    for h in _forms(str(paths.home())):
        if h and any(h in f for f in forms):
            return True
    return False


def _allow_re(tool: str) -> re.Pattern[str] | None:
    try:
        cmd = paths.reusectl_cmd()
    except ValueError:
        return None
    prefix = r"(?:& )?" if tool == "PowerShell" else ""
    return re.compile(
        prefix + re.escape(cmd) + rf" (?P<sub>{SUBS}|approve|reject|rollback)(?P<args>(?: {_ARG})?)"
    )


def _shell_decision(tool: str, ti: dict, ctx: dict) -> tuple[str | None, str]:
    cmd = ti.get("command")
    if not isinstance(cmd, str) or not cmd.strip() or "\x00" in cmd:
        return "deny", "malformed tool_input: command"
    cwd = ctx.get("cwd") if isinstance(ctx.get("cwd"), str) else ""
    forms = _forms(cmd)
    if any(_CLAUDE_RE.search(f) and "reuse-rev" in f for f in forms):
        return "deny", "launching the reuse-reviewer via a shell is not allowed"
    if any(_CLAUDE_RE.search(f) and "reuse-tes" in f for f in forms):
        return "deny", "launching the reuse-tester via a shell is not allowed"
    # Cheap text check first: never reaches the (budgeted) filesystem scan when it hits.
    if any(_MENTION_RE.search(f) for f in forms) or _mentions_home_text(forms):
        rx = _allow_re(tool)
        m = rx.fullmatch(cmd) if rx else None
        if m is None:
            return "deny", "command touches reusectl or its state outside the allowlist"
        return _allowed_reusectl(m.group("sub"), cmd, m.start("sub"), ctx)
    scan = _path_scan(cmd, cwd)
    if scan == "deny":
        return "deny", "command reaches reuse state (or could not be analysed in budget)"
    if scan == "ask" or any(_ASK_RE.search(f) for f in forms):
        return "ask", "command mentions an active asset or settings path"
    return None, ""


def _holder(rec: dict) -> tuple:
    return (rec.get("session_id"), rec.get("agent_id"))


# command -> candidate statuses it may start from (mirrors lifecycle.ALLOWED)
_ASK_STATES = {
    "approve": {"reviewed"},
    "reject": {"inactive", "needs-revision", "reviewed", "approved"},
    "rollback": {"promoted"},
}


def _read_json(path: Path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _file_count(payload: Path) -> str:
    try:
        n = sum(len(fs) for _, _, fs in os.walk(payload))
    except OSError:
        return "unknown"
    return str(n) if payload.is_dir() else "unknown (payload removed)"


def _who(rec) -> str:
    rec = rec if isinstance(rec, dict) else {}
    return (
        f"session={rec.get('session_id') or '?'} agent_id={rec.get('agent_id') or '-'} "
        f"model={rec.get('model') or '?'}"
    )


def _precheck_summary(rec: dict) -> str:
    """Read-only pre-review summary (spec 5.6) for the approve dialog; never raises."""
    try:
        from . import evidence

        lines = [str(x).strip() for x in evidence.summary(rec)]
        return " | ".join(x for x in lines if x) or "pre-review summary unavailable"
    except Exception:
        return "pre-review summary unavailable"


def _dialog_reason(sub: str, cid: str, argv: list[str]) -> str | None:
    """Rich text for the permission dialog, read from the candidate record; None means the
    id is unknown, the record is unreadable or its state does not allow `sub` (guard denies)."""
    data = _read_json(paths.home() / "state" / "candidates.json")
    rec = data.get(cid) if isinstance(data, dict) else None
    if not isinstance(rec, dict):
        return None
    name, target = rec.get("name"), rec.get("target")
    if not all(isinstance(x, str) and x for x in (name, target)):
        return None
    if rec.get("status") not in _ASK_STATES[sub]:
        return None
    if sub == "rollback":
        return f"rollback asset '{name}' (removes {target}); candidate {cid}"
    review = _read_json(paths.home() / "candidates" / cid / "review.json")
    review = review if isinstance(review, dict) else {}
    reviewer = rec.get("reviewer") or review.get("reviewer")
    ph = str(rec.get("payload_hash") or "")[:12] or "?"
    parts = [
        f"{sub} candidate {cid}: asset '{name}' (type {rec.get('type')})",
        f"target {target}",
        f"files {_file_count(paths.home() / 'candidates' / cid / 'payload')}",
        f"payload {ph}",
        f"reviewer verdict {review.get('verdict') or '?'}",
        f"reviewer {_who(reviewer)}",
        f"creator {_who(rec.get('creator'))}",
    ]
    if sub == "approve":
        parts.insert(1, "approve AND INSTALL")
        parts.append(_precheck_summary(rec))
    else:
        parts.append(f"reason: {argv[2]}")
    return "; ".join(parts)


def _allowed_reusectl(sub: str, cmd: str, start: int, ctx: dict) -> tuple[str | None, str]:
    if sub not in ("propose", "review", "trial-input", "evidence", *_ASK_STATES):
        return None, ""
    try:
        argv = shlex.split(cmd[start:], posix=True)  # same argv reusectl sees
    except ValueError:
        return "deny", "unparsable reusectl command"
    if not argv or argv[0] != sub:
        return "deny", "unparsable reusectl command"
    reviewer = _cstr(ctx, "agent_type") == REVIEWER
    ask_reason = ""
    if sub == "propose" and reviewer:
        return "deny", "the reuse-reviewer must not propose candidates"
    if (
        sub == "propose"
        and len(argv) > 3
        and not (len(argv) == 5 and argv[3] == "--samples" and bool(argv[4]))
    ):
        return "deny", "propose: expected <manifest> <payload> [--samples <file>]"
    if sub in ("trial-input", "evidence"):
        if reviewer or _is_tester(ctx):
            return "deny", f"{sub} may not be run by the {REVIEWER} or {TESTER} subagent"
        want = 4 if sub == "trial-input" else 5
        if len(argv) != want or argv[2] not in ("trigger", "dryrun") or not argv[3].isdigit():
            return "deny", f"{sub}: unexpected arguments"
        if sub == "evidence" and not argv[4]:
            return "deny", f"{sub}: unexpected arguments"
    if sub == "review" and not (_is_reviewer(ctx) and _cstr(ctx, "model")):
        return "deny", "review may only be run by the reuse-reviewer subagent (agent id and model)"
    if sub in _ASK_STATES:
        cid = argv[1] if len(argv) > 1 else ""
        shape_ok = {
            "rollback": len(argv) == 2,
            "approve": len(argv) == 2 or (len(argv) == 4 and argv[2] == "--by" and bool(argv[3])),
            "reject": len(argv) == 3 and bool(argv[2].strip()),
        }[sub]
        if not shape_ok:
            return "deny", f"{sub}: unexpected arguments"
        if reviewer or _cstr(ctx, "permission_mode") != "default":
            shown = " ".join(shlex.quote(a) for a in argv)
            return "deny", f"run `reusectl {shown}` in your own terminal"
        ask_reason = _dialog_reason(sub, cid, argv)
        if ask_reason is None:
            return "deny", f"unknown candidate or state does not allow {sub}; refused"
    key = attest.key_for(sub, argv[1] if len(argv) > 1 else "")
    verdict_sha = None
    if sub == "review":
        if len(argv) < 3:
            return "deny", "review needs a verdict file"
        cwd = ctx.get("cwd") if isinstance(ctx.get("cwd"), str) else ""
        try:
            with open(_abs(argv[2], cwd), "rb") as f:
                verdict_sha = hashlib.sha256(f.read()).hexdigest()
        except (OSError, ValueError, _DevicePath):
            return "deny", "verdict file unreadable"
    rec = {
        "session_id": _cstr(ctx, "session_id"),
        "agent_type": _cstr(ctx, "agent_type"),
        "agent_id": _cstr(ctx, "agent_id"),
        "model": _cstr(ctx, "model"),
        "command_sha": attest.command_sha(argv),
    }
    existing = attest.peek_fresh(key)
    if existing is not None and _holder(existing) != _holder(rec):
        return "deny", f"another session holds a fresh {sub} attestation for this target"
    if verdict_sha is not None:
        rec["verdict_sha"] = verdict_sha
        rec["cwd"] = _cstr(ctx, "cwd")
    try:
        attest.write(key, rec)
    except OSError:
        return "deny", "could not record attestation"
    if ask_reason:
        return "ask", ask_reason
    return None, ""


def _tester_launch(ti: dict, ctx: dict) -> tuple[str | None, str]:
    """Launch gate for the reuse-tester: BuildMe-built prompt (ticket), inherited model,
    installed definition intact. The ticket is consumed last (single use)."""
    prompt = ti.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return (
            "deny",
            f"the {TESTER} prompt must be the exact text printed by `reusectl trial-input`",
        )
    if ti.get("model") not in (None, ""):
        return "deny", f"the {TESTER} must be launched without a model argument"
    cwd = _cstr(ctx, "cwd")
    try:
        from . import installinfo

        ok, why = installinfo.tester_agent_ok(cwd)
    except Exception as exc:  # noqa: BLE001 - fail closed
        return "deny", f"the {TESTER} agent could not be verified ({type(exc).__name__})"
    if not ok:
        return "deny", f"the {TESTER} agent is not trusted: {why}"
    try:
        from . import evidence

        ticket = evidence.consume_ticket(prompt)
    except Exception as exc:  # noqa: BLE001 - fail closed
        return "deny", f"the {TESTER} prompt could not be checked ({type(exc).__name__})"
    if not ticket:
        return "deny", (
            f"the {TESTER} prompt does not match a fresh `reusectl trial-input` ticket "
            "(use its output verbatim, once)"
        )
    return None, ""


def _agent_decision(ti, ctx: dict) -> tuple[str | None, str]:
    """Gate the launch of the reuse-reviewer / reuse-tester subagents; others are ignored."""
    if not isinstance(ti, dict):
        return "deny", "malformed tool_input"
    st = ti.get("subagent_type")
    if not isinstance(st, str):
        return None, ""
    if st.strip().casefold() == TESTER:
        if st != TESTER:
            return "deny", f"the {TESTER} subagent_type must be exactly '{TESTER}'"
        return _tester_launch(ti, ctx)
    if st.strip().casefold() != REVIEWER:
        return None, ""
    prompt = ti.get("prompt")
    if st != REVIEWER or not isinstance(prompt, str) or not _REVIEW_PROMPT_RE.fullmatch(prompt):
        return "deny", f"the {REVIEWER} prompt must be exactly 'Review candidate <id>.'"
    if "model" in ti:
        m = ti["model"]
        if not isinstance(m, str):
            return "deny", f"the {REVIEWER} model argument must be a model name"
        ok, why, _ = models.reviewer_ok(m, _cstr(ctx, "model") or None)
        if not ok:
            return "deny", f"the {REVIEWER} model argument refused: {why}"
    return None, ""


def decide(tool: str, tool_input, ctx: dict) -> tuple[str | None, str]:
    """Return ("deny"|"ask"|None, reason). None means no decision (native flow)."""
    ctx = ctx if isinstance(ctx, dict) else {}
    if _is_tester(ctx) and (tool in AGENT_TOOLS or tool in FILE_TOOLS or tool in SHELL_TOOLS):
        return "deny", f"the {TESTER} subagent must not use tools"
    if tool in AGENT_TOOLS:
        return _agent_decision(tool_input, ctx)
    if tool not in FILE_TOOLS and tool not in SHELL_TOOLS:
        return None, ""
    if not isinstance(tool_input, dict):
        return "deny", "malformed tool_input"
    if tool in FILE_TOOLS:
        return _file_decision(tool, tool_input, ctx)
    return _shell_decision(tool, tool_input, ctx)


def _mentions_governance(text: str) -> bool:
    fs = _forms(text)
    # JSON escaping doubles backslashes; fold them so Windows paths still match.
    fs += [f.replace("//", "/") for f in fs]
    return any(_MENTION_RE.search(f) or _ASK_RE.search(f) for f in fs) or _mentions_home_text(fs)


def _emit(decision: str, reason: str) -> None:
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": reason,
        }
    }
    sys.stdout.write(json.dumps(out, ensure_ascii=True))
    sys.stdout.flush()


def main() -> None:
    """Hook entry: read JSON from stdin, print a decision (or nothing); never raises."""
    raw = ""
    parsed = None
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", "replace")
        data = parsed = json.loads(raw.lstrip("﻿"))
        if not isinstance(data, dict):
            raise ValueError("payload is not an object")
        tool = data.get("tool_name")
        ctx = {
            k: data.get(k)
            for k in ("session_id", "agent_type", "agent_id", "cwd", "model", "permission_mode")
        }
        name = tool if isinstance(tool, str) else ""
        decision, reason = decide(name, data.get("tool_input"), ctx)
    except Exception as exc:  # noqa: BLE001 - fail closed when governance is involved
        try:
            gov = _mentions_governance(raw)
            if not gov and parsed is not None:
                gov = _mentions_governance(json.dumps(parsed, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            gov = True
        if gov:
            _emit("deny", f"guard internal error ({type(exc).__name__}); failing closed")
        return
    if decision:
        _emit(decision, reason)
