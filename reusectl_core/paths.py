"""Path helpers: state home, allowlist containment, launcher command."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def home() -> Path:
    """State home. REUSE_HOME is a test-only override (passed through expanduser)."""
    override = os.environ.get("REUSE_HOME")
    if override:
        return Path(os.path.expanduser(override))
    return Path.home() / ".claude-reuse"


def sub(*parts: str, create: bool = True) -> Path:
    """Path under the state home; creates the directory when `create`."""
    p = home().joinpath(*parts)
    if create:
        p.mkdir(parents=True, exist_ok=True)
    return p


def _norm(p: Path) -> Path:
    return Path(os.path.normcase(str(Path(p).resolve())))


def is_within(p: Path, root: Path) -> bool:
    """True when p resolves to root or beneath it (case-insensitive on Windows)."""
    return _norm(p).is_relative_to(_norm(root))


def launcher() -> Path:
    """Installed launcher path."""
    return home() / "bin" / "reusectl.py"


def reusectl_cmd() -> str:
    """Quoted interpreter + installed launcher; single source for guard/skills/installer.

    Paths containing `"`, `$` or a backtick cannot be double-quoted safely in a shell
    command, so they are rejected (ValueError) rather than escaped.
    """
    for p in (sys.executable, str(launcher())):
        if any(c in p for c in '"$`'):
            raise ValueError(f"unsupported character in path: {p}")
    return f'"{sys.executable}" "{launcher()}"'
