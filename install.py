#!/usr/bin/env python3
"""BuildMe installer: launcher, package, assets, CLAUDE.md block and hooks.

Usage: install.py [--dry-run] [--uninstall] [--home PATH] [--src PATH]

Package-swap window: the launcher is written first, then reusectl_core is swapped in; a
concurrent hook run in between may see the new launcher with the old package (hooks fail
open), and a crash there is repaired by simply re-running the installer.

Stdlib only. Idempotent; backs up before writing; refuses (writes nothing) on an
unparsable settings.json, a foreign same-named skill/agent or malformed CLAUDE.md markers.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

BEGIN = "<!-- BEGIN buildme reuse-governance (managed; do not edit) -->"
END = "<!-- END buildme reuse-governance -->"
MANAGED = "<!-- buildme:managed -->"
SKILL = "reuse-candidate"
AGENT = "reuse-reviewer"
TESTER = "reuse-tester"
DENY = f"Agent({AGENT})"  # written by v1 only; v1.1 removes it again on upgrade
GUARD_MATCHER = "Edit|Write|MultiEdit|NotebookEdit|Bash|PowerShell|Agent|Task"
ALLOW_SUBS = (
    "propose",
    "review",
    "hash",
    "status",
    "inventory",
    "decline",
    "evidence-show",
    "trial-input",
    "evidence",
)
MIN_CLAUDE = (2, 1, 345)  # hook input carries the subagent model from this version
# (event, subcommand, matcher or None); `timeout` is seconds per the hooks docs, set
# explicitly so a slow guard is cancelled quickly instead of waiting on the 600 s default.
HOOKS = [
    ("SessionStart", "session", None),
    ("PostModelSwitch", "session", None),
    ("UserPromptSubmit", "capture", None),
    ("Stop", "stop", None),
    ("PreToolUse", "guard", GUARD_MATCHER),
]
TIMEOUTS = {"guard": 5, "session": 10, "capture": 10, "stop": 10}


class Refusal(Exception):
    """Raised when the installer must refuse without writing anything."""


@dataclass
class Ctx:
    user: Path
    state: Path
    src: Path

    @property
    def claude(self) -> Path:
        return self.user / ".claude"

    @property
    def settings(self) -> Path:
        return self.claude / "settings.json"

    @property
    def claude_md(self) -> Path:
        return self.claude / "CLAUDE.md"

    @property
    def bin(self) -> Path:
        return self.state / "bin"

    @property
    def launcher(self) -> Path:
        return self.bin / "reusectl.py"

    @property
    def meta(self) -> Path:
        return self.state / "install"

    @property
    def skill_file(self) -> Path:
        return self.claude / "skills" / SKILL / "SKILL.md"

    @property
    def agent_file(self) -> Path:
        return self.claude / "agents" / f"{AGENT}.md"

    @property
    def tester_file(self) -> Path:
        return self.claude / "agents" / f"{TESTER}.md"


def make_ctx(home: str | None, src: str | None) -> Ctx:
    if home:
        user = Path(os.path.expanduser(home))
        state = user / ".claude-reuse"
    else:
        user = Path.home()
        override = os.environ.get("REUSE_HOME")
        state = Path(os.path.expanduser(override)) if override else user / ".claude-reuse"
    root = Path(src) if src else Path(__file__).resolve().parent
    return Ctx(user=user, state=state, src=root)


# ---------------------------------------------------------------- helpers
def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read(p: Path) -> bytes | None:
    try:
        return p.read_bytes()
    except FileNotFoundError:
        return None


def _write(p: Path, data: bytes) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp-buildme")
    tmp.write_bytes(data)
    _replace(tmp, p)


def _replace(src: Path, dst: Path, tries: int = 6) -> None:
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.2 * (i + 1))


def _backup(ctx: Ctx, p: Path) -> None:
    data = _read(p)
    if data is None:
        return
    d = ctx.state / "backups"
    d.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    n = 0
    while True:
        dest = d / f"{p.name}.{stamp}{'' if n == 0 else f'-{n}'}.bak"
        if not dest.exists():
            break
        n += 1
    dest.write_bytes(data)


def _decode(data: bytes | None, what: str) -> str:
    if data is None:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Refusal(f"{what} is not valid UTF-8; refusing to modify it") from exc


def _quoted_cmd(ctx: Ctx) -> str:
    for p in (sys.executable, str(ctx.launcher)):
        if any(c in p for c in '"$`'):
            raise Refusal(f"unsupported character in path: {p}")
    return f'"{sys.executable}" "{ctx.launcher}"'


def _render(text: str, cmd: str) -> str:
    return text.replace("{{REUSECTL}}", cmd)


def _tree(root: Path) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc":
            out[p.relative_to(root).as_posix()] = p.read_bytes()
    return out


def _load_manifest(ctx: Ctx) -> dict:
    raw = _read(ctx.meta / "manifest.json")
    if raw is None:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------- settings
def _dump(obj: dict) -> bytes:
    return (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _parse_settings(ctx: Ctx) -> tuple[dict, bytes | None]:
    raw = _read(ctx.settings)
    text = _decode(raw, "settings.json")
    if not text.strip():
        return {}, raw
    try:
        obj = json.loads(text)
    except ValueError as exc:
        raise Refusal(f"settings.json is not valid JSON ({exc}); refusing to modify it") from exc
    if not isinstance(obj, dict):
        raise Refusal("settings.json top level is not an object; refusing to modify it")
    return obj, raw


def _is_ours(hook: object, ctx: Ctx) -> bool:
    if not isinstance(hook, dict):
        return False
    args = hook.get("args")
    return (
        isinstance(args, list)
        and len(args) == 2
        and args[0] == str(ctx.launcher)
        and hook.get("type") == "command"
    )


def _group_hooks(group: object) -> list | None:
    if isinstance(group, dict) and isinstance(group.get("hooks"), list):
        return group["hooks"]
    return None


def _strip_ours(obj: dict, ctx: Ctx) -> None:
    """Remove our hooks (dedicated groups dropped, mixed groups trimmed). Mutates obj."""
    hooks = obj.get("hooks")
    if not isinstance(hooks, dict):
        return
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        kept = []
        for g in groups:
            hs = _group_hooks(g)
            if hs is None or not any(_is_ours(h, ctx) for h in hs):
                kept.append(g)
                continue
            rest = [h for h in hs if not _is_ours(h, ctx)]
            if rest:
                kept.append({**g, "hooks": rest})
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    if not hooks:
        del obj["hooks"]


def _validate_shapes(obj: dict) -> None:
    hooks = obj.get("hooks")
    if hooks is not None:
        if not isinstance(hooks, dict):
            raise Refusal("settings.json 'hooks' is not an object; refusing to modify it")
        for ev in (h[0] for h in HOOKS):
            if ev in hooks and not isinstance(hooks[ev], list):
                raise Refusal(f"settings.json hooks.{ev} is not a list; refusing to modify it")
    perms = obj.get("permissions")
    if perms is not None:
        if not isinstance(perms, dict):
            raise Refusal("settings.json 'permissions' is not an object; refusing")
        for key in ("deny", "allow"):
            if key in perms and not isinstance(perms[key], list):
                raise Refusal(f"settings.json permissions.{key} is not a list; refusing")


def _path_rule(p: Path) -> str:
    """Absolute path in permission-rule form: `//` anchor, POSIX separators (`C:\\x` -> `//c/x`)."""
    s = p.as_posix()
    if len(s) > 1 and s[1] == ":":
        return "//" + s[0].lower() + s[2:]
    return "/" + s if s.startswith("/") else "//" + s


def _allow_rules(ctx: Ctx, cmd: str) -> list[str]:
    """Rules for BuildMe's own safe commands; `cmd` is the string the guard allowlist matches."""
    rules = []
    for sub in ALLOW_SUBS:
        rules.append(f"Bash({cmd} {sub} *)")
        rules.append(f"PowerShell(& {cmd} {sub} *)")
    state = _path_rule(ctx.state)
    rules += [f"Read({state}/candidates/**)", f"Read({state}/tmp/**)", f"Write({state}/tmp/**)"]
    return rules


def _merge_settings(obj: dict, ctx: Ctx, manifest: dict, cmd: str) -> tuple[dict, list[str], bool]:
    """Return (new settings, allow rules that are ours, whether our v1 deny was dropped).

    Existing dedicated groups of ours update in place. Rules of ours recorded in the manifest
    but no longer wanted (the launcher moved) are removed; a rule the user already had is
    never recorded as ours.
    """
    _validate_shapes(obj)
    new = json.loads(json.dumps(obj))
    hooks = new.setdefault("hooks", {})
    for event, sub, matcher in HOOKS:
        groups = hooks.setdefault(event, [])
        entry = {
            "type": "command",
            "command": sys.executable,
            "args": [str(ctx.launcher), sub],
            "timeout": TIMEOUTS[sub],
        }
        if sub == "guard":
            # fail closed on timeout/crash/missing interpreter (Claude Code >= v2.1.295)
            entry["onFailure"] = "block"
        group: dict = {}
        if matcher:
            group["matcher"] = matcher
        group["hooks"] = [entry]
        pos = None
        out = []
        for g in groups:
            hs = _group_hooks(g)
            if hs is not None and any(_is_ours(h, ctx) for h in hs):
                if pos is None:
                    pos = len(out)
                rest = [h for h in hs if not _is_ours(h, ctx)]
                if rest:
                    out.append({**g, "hooks": rest})
                    if pos == len(out) - 1:
                        pos = len(out)
                continue
            out.append(g)
        out.insert(len(out) if pos is None else pos, group)
        hooks[event] = out
    perms = new.setdefault("permissions", {})
    # v1 wrote an Agent(reuse-reviewer) deny; drop it only if the manifest says we wrote it
    deny_dropped = False
    deny = perms.get("deny")
    if manifest.get("deny_added") and isinstance(deny, list) and DENY in deny:
        deny[:] = [d for d in deny if d != DENY]
        deny_dropped = True
        if not deny:
            del perms["deny"]
    prev = set(manifest.get("allow_rules") or [])
    want = _allow_rules(ctx, cmd)
    allow = perms.setdefault("allow", [])
    allow[:] = [r for r in allow if r not in prev or r in want]
    ours = []
    for r in want:
        if r not in allow:
            allow.append(r)
            ours.append(r)
        elif r in prev:
            ours.append(r)
    return new, ours, deny_dropped


# ---------------------------------------------------------------- CLAUDE.md
def _split_marked(text: str) -> tuple[int, int] | None:
    nb, ne = text.count(BEGIN), text.count(END)
    if nb == 0 and ne == 0:
        return None
    if nb != 1 or ne != 1 or text.index(BEGIN) > text.index(END):
        raise Refusal("CLAUDE.md has mismatched buildme markers; refusing to modify it")
    return text.index(BEGIN), text.index(END) + len(END) + (
        1 if text[text.index(END) + len(END) :].startswith("\n") else 0
    )


def _md_has_block(ctx: Ctx) -> bool:
    return BEGIN in _decode(_read(ctx.claude_md), "CLAUDE.md")


def _has_ours(obj: dict, ctx: Ctx) -> bool:
    hooks = obj.get("hooks")
    if not isinstance(hooks, dict):
        return False
    return any(
        _is_ours(h, ctx)
        for groups in hooks.values()
        if isinstance(groups, list)
        for g in groups
        for h in (_group_hooks(g) or [])
    )


def _plan_claude_md(ctx: Ctx, cmd: str, manifest: dict) -> tuple[str, str, bool]:
    """Return (new text, prefix we added, existed)."""
    raw = _read(ctx.claude_md)
    existed = raw is not None
    text = _decode(raw, "CLAUDE.md")
    block = _render((ctx.src / "assets" / "claude-md-block.md").read_text(encoding="utf-8"), cmd)
    region = f"{BEGIN}\n{block.rstrip()}\n{END}\n"
    span = _split_marked(text)
    if span:
        prefix = manifest.get("claude_md_prefix", "")
        return (
            text[: span[0]] + region + text[span[1] :],
            prefix,
            manifest.get("claude_md_existed", existed),
        )
    prefix = ""
    if text:
        prefix = ("" if text.endswith("\n") else "\n") + "\n"
    return text + prefix + region, prefix, existed


# ---------------------------------------------------------------- assets
def _plan_assets(ctx: Ctx, cmd: str) -> dict[Path, bytes]:
    skill_src = ctx.src / "assets" / "skills" / SKILL / "SKILL.md"
    agent_src = ctx.src / "assets" / "agents" / f"{AGENT}.md"
    tester_src = ctx.src / "assets" / "agents" / f"{TESTER}.md"
    out: dict[Path, bytes] = {}
    for dest, src in (
        (ctx.skill_file, skill_src),
        (ctx.agent_file, agent_src),
        (ctx.tester_file, tester_src),
    ):
        target = dest.parent if dest == ctx.skill_file else dest
        if target.exists() or target.is_symlink():
            cur = _read(dest) if dest.is_file() else None
            if cur is None or MANAGED not in cur.decode("utf-8", "replace"):
                raise Refusal(f"{target} exists and is not managed by buildme; refusing")
        body = _render(src.read_text(encoding="utf-8"), cmd).rstrip("\n")
        out[dest] = f"{body}\n\n{MANAGED}\n".encode()
    return out


# ---------------------------------------------------------------- package
def _swap_package(ctx: Ctx) -> None:
    src_pkg = ctx.src / "reusectl_core"
    dst = ctx.bin / "reusectl_core"
    new = ctx.bin / "reusectl_core.new"
    old = ctx.bin / "reusectl_core.old"
    ctx.bin.mkdir(parents=True, exist_ok=True)
    for stale in (new, old):
        if stale.exists():
            shutil.rmtree(stale, ignore_errors=True)
    shutil.copytree(src_pkg, new, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    if dst.exists():
        _replace(dst, old)
    _replace(new, dst)
    shutil.rmtree(old, ignore_errors=True)


def _remove_tree(path: Path, attempts: int = 5) -> None:
    """Remove a directory tree, retrying briefly (Windows can hold deleted folders open).

    Warns on stderr when something is still left so the user is never told it was removed
    when it was not.
    """
    for i in range(attempts):
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return
        time.sleep(0.2 * (i + 1))
    print(f"warning: could not fully remove {path}; delete it by hand", file=sys.stderr)


# ---------------------------------------------------------------- install
def _claude_version() -> str | None:
    """Output of `claude --version`, or None when the CLI is absent or fails."""
    exe = shutil.which("claude")
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _warn_old_claude() -> None:
    out = _claude_version()
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", out or "")
    if m and tuple(int(x) for x in m.groups()) < MIN_CLAUDE:
        want = ".".join(map(str, MIN_CLAUDE))
        print(
            f"warning: Claude Code {m.group(0)} found; BuildMe's in-session review needs {want} "
            "or later (older versions do not report the subagent model, so reviews are refused)",
            file=sys.stderr,
        )


def install(ctx: Ctx, dry: bool) -> list[str]:
    for need in (ctx.src / "reusectl.py", ctx.src / "reusectl_core"):
        if not need.exists():
            raise Refusal(f"source missing: {need}")
    manifest = _load_manifest(ctx)
    cmd = _quoted_cmd(ctx)
    settings_obj, settings_raw = _parse_settings(ctx)
    new_settings, allow_ours, deny_dropped = _merge_settings(settings_obj, ctx, manifest, cmd)
    new_settings_b = _dump(new_settings)
    md_text, md_prefix, md_existed = _plan_claude_md(ctx, cmd, manifest)
    assets = _plan_assets(ctx, cmd)

    actions: list[str] = []
    launcher_src = (ctx.src / "reusectl.py").read_bytes()
    if _read(ctx.launcher) != launcher_src:
        actions.append(f"write launcher {ctx.launcher}")
    if _tree(ctx.src / "reusectl_core") != (
        _tree(ctx.bin / "reusectl_core") if (ctx.bin / "reusectl_core").is_dir() else None
    ):
        actions.append(f"swap package {ctx.bin / 'reusectl_core'}")
    for p, data in assets.items():
        if _read(p) != data:
            actions.append(f"write {p}")
    md_bytes = md_text.encode("utf-8")
    md_raw = _read(ctx.claude_md)
    if _read(ctx.claude_md) != md_bytes:
        actions.append(f"update {ctx.claude_md}")
    if settings_raw != new_settings_b:
        actions.append(f"update {ctx.settings}")
    if dry or not actions:
        return actions

    # ---- apply
    ctx.meta.mkdir(parents=True, exist_ok=True)
    orig_sha = _sha(settings_raw) if settings_raw is not None else None
    if not manifest:
        ours_present = _md_has_block(ctx) or _has_ours(settings_obj, ctx)
        manifest = {
            "settings_existed": settings_raw is not None,
            "settings_orig_sha": orig_sha,
            "deny_added": False,
            "claude_md_existed": md_existed,
            "claude_md_prefix": "" if ours_present else md_prefix,
            "restorable": not ours_present,
        }
        if manifest["restorable"] and settings_raw is not None:
            (ctx.meta / "settings.orig").write_bytes(settings_raw)
    elif manifest.get("restorable", True):
        known = {manifest.get("settings_written_sha"), manifest.get("settings_orig_sha")}
        if orig_sha not in known and not (
            settings_raw is None and manifest.get("settings_existed") is False
        ):
            # user changed settings.json since we last wrote it: byte-restore is unsafe
            manifest["restorable"] = False
            (ctx.meta / "settings.orig").unlink(missing_ok=True)
    # persist intent BEFORE changing anything so a crash leaves a usable manifest
    manifest.pop("settings_written_sha", None)
    if deny_dropped:
        manifest["deny_added"] = False
    manifest["allow_rules"] = allow_ours
    manifest["reviewer_agent_sha256"] = _sha(assets[ctx.agent_file])
    manifest["tester_agent_sha256"] = _sha(assets[ctx.tester_file])
    _write(ctx.meta / "manifest.json", _dump(manifest))
    if _read(ctx.launcher) != launcher_src:
        _write(ctx.launcher, launcher_src)
    if any(a.startswith("swap package") for a in actions):
        _swap_package(ctx)
    for p, data in assets.items():
        if _read(p) != data:
            _write(p, data)
    if _read(ctx.claude_md) != md_bytes:
        _backup(ctx, ctx.claude_md)
        if _read(ctx.claude_md) != md_raw:
            raise Refusal("CLAUDE.md changed during install; refusing to overwrite")
        _write(ctx.claude_md, md_bytes)
    if settings_raw != new_settings_b:
        _backup(ctx, ctx.settings)
        if _read(ctx.settings) != settings_raw:
            raise Refusal("settings.json changed during install; refusing to overwrite")
        _write(ctx.settings, new_settings_b)
    manifest["settings_written_sha"] = _sha(new_settings_b)
    _write(ctx.meta / "manifest.json", _dump(manifest))
    _warn_old_claude()
    return actions


# ---------------------------------------------------------------- uninstall
def _drop(perms: dict, key: str, rules: set[str]) -> None:
    lst = perms.get(key)
    if isinstance(lst, list) and any(r in rules for r in lst):
        lst[:] = [r for r in lst if r not in rules]
        if not lst:
            del perms[key]


def _our_allow(ctx: Ctx, manifest: dict) -> set[str]:
    """Allow rules we wrote: the recorded ones, or (no manifest) what we would write now."""
    rules = set(manifest.get("allow_rules") or [])
    if not manifest:
        try:
            rules |= set(_allow_rules(ctx, _quoted_cmd(ctx)))
        except Refusal:
            pass
    return rules


def uninstall(ctx: Ctx, dry: bool) -> list[str]:
    manifest = _load_manifest(ctx)
    cmd_actions: list[str] = []
    # settings
    raw = _read(ctx.settings)
    new_settings_b: bytes | None = raw
    delete_settings = False
    if raw is not None:
        obj, _ = _parse_settings(ctx)
        orig = _read(ctx.meta / "settings.orig")
        if (
            manifest
            and manifest.get("restorable", True)
            and (_sha(raw) == manifest.get("settings_orig_sha"))
        ):
            new_settings_b = raw  # never modified by us (crashed before the write)
        elif (
            manifest
            and manifest.get("restorable", True)
            and (_sha(raw) == manifest.get("settings_written_sha"))
            and (orig is not None or not manifest.get("settings_existed", True))
        ):
            if orig is None:
                delete_settings = True
            new_settings_b = orig
        else:
            _validate_shapes(obj)
            _strip_ours(obj, ctx)
            perms = obj.get("permissions")
            if isinstance(perms, dict):
                if manifest.get("deny_added", False):
                    _drop(perms, "deny", {DENY})
                _drop(perms, "allow", _our_allow(ctx, manifest))
                if not perms:
                    del obj["permissions"]
            new_settings_b = _dump(obj)
        if new_settings_b != raw or delete_settings:
            cmd_actions.append(f"restore {ctx.settings}")
    # CLAUDE.md
    md_raw = _read(ctx.claude_md)
    new_md: str | None = None
    md_delete = False
    if md_raw is not None:
        text = _decode(md_raw, "CLAUDE.md")
        span = _split_marked(text)
        if span:
            start = span[0]
            prefix = manifest.get("claude_md_prefix", "")
            if prefix and text[:start].endswith(prefix):
                start -= len(prefix)
            new_md = text[:start] + text[span[1] :]
            md_delete = not new_md and not manifest.get("claude_md_existed", True)
            cmd_actions.append(f"restore {ctx.claude_md}")
    # assets (only if managed)
    to_remove: list[Path] = []
    for dest in (ctx.skill_file, ctx.agent_file, ctx.tester_file):
        cur = _read(dest) if dest.is_file() else None
        if cur is not None and MANAGED in cur.decode("utf-8", "replace"):
            to_remove.append(dest)
    cmd_actions += [f"remove {p}" for p in to_remove]
    if ctx.bin.exists():
        cmd_actions.append(f"remove {ctx.bin}")
    if ctx.meta.exists():
        cmd_actions.append(f"remove {ctx.meta}")
    if dry:
        return cmd_actions

    if raw is not None and (new_settings_b != raw or delete_settings):
        _backup(ctx, ctx.settings)
        if delete_settings:
            ctx.settings.unlink()
        else:
            _write(ctx.settings, new_settings_b or b"")
    if new_md is not None:
        _backup(ctx, ctx.claude_md)
        if md_delete:
            ctx.claude_md.unlink()
        else:
            _write(ctx.claude_md, new_md.encode("utf-8"))
    for p in to_remove:
        p.unlink(missing_ok=True)
        if p == ctx.skill_file:
            try:
                p.parent.rmdir()  # only if empty; foreign files stay
            except OSError:
                pass
    _remove_tree(ctx.bin)
    _remove_tree(ctx.meta)
    return cmd_actions


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Install or remove BuildMe reuse governance.")
    ap.add_argument("--dry-run", action="store_true", help="show actions; write nothing")
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--home", help="user home to install into (default: real home)")
    ap.add_argument("--src", help="source tree (default: this script's directory)")
    ns = ap.parse_args(argv)
    ctx = make_ctx(ns.home, ns.src)
    try:
        actions = (uninstall if ns.uninstall else install)(ctx, ns.dry_run)
    except Refusal as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    prefix = "would " if ns.dry_run else ""
    for a in actions:
        print(prefix + a)
    if not actions:
        print("nothing to do")
    return 0


if __name__ == "__main__":
    sys.exit(main())
