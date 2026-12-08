"""Inventory of existing Claude Code assets (skills, agents, rules, commands, plugins)."""

from __future__ import annotations

import os
import re
from pathlib import Path

ASSET_DIRS = ("skills", "agents", "rules", "commands")
SKIP_DIRS = {"projects", "session-state", "logs", "file-history", "node_modules", ".git"}
EXTS = {".md", ".py", ".sh", ".ps1"}
MAX_ITEMS = 5000
HEAD_BYTES = 4096

_NAME = re.compile(r"^name:\s*(.+?)\s*$", re.M)
_DESC = re.compile(r"^description:\s*(.+?)\s*$", re.M)


def _unquote(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        return s[1:-1]
    return s


def _item(path: Path, kind: str, source: str) -> dict | None:
    try:
        with open(path, "rb") as f:
            text = f.read(HEAD_BYTES).decode("utf-8", "replace")
    except OSError:
        return None
    m = _NAME.search(text)
    d = _DESC.search(text)
    if m:
        name = _unquote(m.group(1))
    elif path.name.lower() == "skill.md":
        name = path.parent.name
    else:
        name = path.stem
    desc = _unquote(d.group(1)) if d else " ".join(text[:160].split())
    return {"path": str(path), "name": name, "description": desc, "kind": kind, "source": source}


def _accept(kind: str, filename: str) -> bool:
    if kind == "skills":
        return filename.lower() == "skill.md"
    return Path(filename).suffix.lower() in EXTS


def _scan(
    root: Path, kind: str, source: str, out: list, cap: int | None, kinds_by_part: bool = False
) -> None:
    """Walk `root`; with kinds_by_part (plugins) a file counts only under an asset dir."""
    if not root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        parts = Path(dirpath).relative_to(root).parts
        k = kind
        if kinds_by_part:
            k = next((p for p in parts if p in ASSET_DIRS), "")
            if not k:
                continue
        for fn in sorted(filenames):
            if cap is not None and len(out) >= cap:
                return
            if _accept(k, fn):
                it = _item(Path(dirpath) / fn, k, source)
                if it:
                    out.append(it)


def _add_file(path: Path, source: str, out: list) -> None:
    if path.is_file() and not path.is_symlink():
        it = _item(path, "claude-md", source)
        if it:
            out.append(it)


def inventory(ws: str | os.PathLike | None, limit: int | None = MAX_ITEMS) -> list[dict]:
    """Existing assets visible from workspace `ws` plus global and plugin assets.

    `limit=None` disables the item cap (needed for exhaustive collision checks).
    """
    out: list[dict] = []
    claude = Path.home() / ".claude"
    _add_file(claude / "CLAUDE.md", "global", out)
    for d in ASSET_DIRS:
        _scan(claude / d, d, "global", out, limit)
    _scan(claude / "plugins", "", "plugin", out, limit, kinds_by_part=True)
    if ws:
        w = Path(ws)
        _add_file(w / "CLAUDE.md", "workspace", out)
        _add_file(w / ".claude" / "CLAUDE.md", "workspace", out)
        for d in ASSET_DIRS:
            _scan(w / ".claude" / d, d, "workspace", out, limit)
        _scan(w / "scripts" / "reuse", "script", "workspace", out, limit)
    seen: set[str] = set()
    uniq = []
    for it in out:
        if it["path"] not in seen:
            seen.add(it["path"])
            uniq.append(it)
    return sorted(uniq, key=lambda i: i["path"])


def existing_names(ws: str | os.PathLike | None) -> set[str]:
    """Casefolded names of every existing asset: uncapped scan plus raw directory entries.

    Directory entries (not followed) catch symlinked or SKILL.md-less asset directories.
    """
    names: set[str] = set()
    for it in inventory(ws, limit=None):
        if it["kind"] == "claude-md":
            continue
        pth = Path(it["path"])
        stem = pth.parent.name if pth.name.lower() == "skill.md" else pth.stem
        names.update((it["name"].casefold(), stem.casefold()))
    claude = Path.home() / ".claude"
    dirs = [claude / d for d in ASSET_DIRS]
    if ws:
        w = Path(ws)
        dirs += [w / ".claude" / d for d in ASSET_DIRS] + [w / "scripts" / "reuse"]
    for d in dirs:
        try:
            entries = os.listdir(d)
        except OSError:
            continue
        for e in entries:
            names.update((e.casefold(), Path(e).stem.casefold()))
    return names
