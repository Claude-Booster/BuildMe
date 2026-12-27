"""Facts about the installed BuildMe reviewer and tester agents (read-only; stdlib only)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import paths

AGENT_NAME = "reuse-reviewer"
TESTER_NAME = "reuse-tester"


def _mentions_reviewer(path: Path, name: str = AGENT_NAME) -> bool:
    """True when the leading `---` block of the file mentions the agent's name at all.

    Deliberately no YAML parsing: comments, block scalars, nested keys, quoted keys and flow
    mappings all hide a `name:` from a line parser, so any mention in the block counts. This
    can only refuse more, never less. Leading blank lines and a BOM are tolerated.
    """
    try:
        with path.open("rb") as f:
            text = f.read(65536).decode("utf-8", "replace")
    except (OSError, ValueError):
        return False
    lines = text.lstrip("\ufeff \t\r\n").splitlines()
    if not lines or lines[0].strip() != "---":
        return False
    block: list[str] = []
    for line in lines[1:]:
        if line.strip() == "---":
            break
        block.append(line)
    return name in "\n".join(block).casefold()


def _duplicates(folder: Path, skip: Path | None = None, name: str = AGENT_NAME) -> Path | None:
    """First agent file under folder (recursive, any `.md` case) that mentions `name`."""
    try:
        files = sorted(p for p in folder.rglob("*") if p.suffix.lower() == ".md")
    except (OSError, ValueError):
        return None
    for f in files:
        if skip is not None and f == skip:
            continue
        if _mentions_reviewer(f, name):
            return f
    return None


def _agent_ok(cwd: str, name: str, key: str) -> tuple[bool, str]:
    if cwd:
        try:
            shadow = Path(cwd) / ".claude" / "agents" / f"{name}.md"
            if shadow.exists() or shadow.is_symlink():
                return False, f"a project-level {name} agent shadows the installed one"
            dup = _duplicates(Path(cwd) / ".claude" / "agents", name=name)
            if dup is not None:
                return False, f"project agent file {dup} is also named {name}"
        except (OSError, ValueError):
            return False, "cannot inspect the project agents folder"
    user_agents = Path.home() / ".claude" / "agents"
    dup = _duplicates(user_agents, skip=user_agents / f"{name}.md", name=name)
    if dup is not None:
        return False, f"user agent file {dup} is also named {name}"
    try:
        manifest = json.loads((paths.home() / "install" / "manifest.json").read_text("utf-8"))
    except (OSError, ValueError):
        return False, "install manifest is missing or unreadable (run install.py)"
    want = manifest.get(key) if isinstance(manifest, dict) else None
    if not isinstance(want, str) or not want:
        return False, f"install manifest has no {key} (run install.py)"
    try:
        data = (user_agents / f"{name}.md").read_bytes()
    except OSError:
        return False, f"installed {name} agent is missing"
    if hashlib.sha256(data).hexdigest() != want:
        return False, f"installed {name} agent differs from what the installer wrote"
    return True, ""


def reviewer_agent_ok(cwd: str) -> tuple[bool, str]:
    """(True, "") when the reviewer definition in force is the one the installer wrote.

    False with a reason when another agent file (project or user folder, any file name)
    declares the same `name`, a project-level definition shadows it, the installed file's
    sha256 differs from `reviewer_agent_sha256` in the install manifest, or the manifest
    or the agent file is missing or unreadable.
    """
    return _agent_ok(cwd, AGENT_NAME, "reviewer_agent_sha256")


def tester_agent_ok(cwd: str) -> tuple[bool, str]:
    """Same checks for the reuse-tester agent (`tester_agent_sha256` in the manifest)."""
    return _agent_ok(cwd, TESTER_NAME, "tester_agent_sha256")
