"""Deterministic tree hash; symlinks rejected."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path


def _is_link(p: Path) -> bool:
    if p.is_symlink():
        return True
    attrs = getattr(os.lstat(p), "st_file_attributes", 0)
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _feed(h, rel: str, data: bytes) -> None:
    r = rel.encode("utf-8")
    h.update(f"{len(r)}|".encode() + r + f"|{len(data)}|".encode() + data)


def tree_hash(p: Path) -> str:
    """sha256 over len|posix-relpath|len|bytes per file; ValueError on any symlink."""
    p = Path(p)
    if _is_link(p):
        raise ValueError(f"symlink not allowed: {p}")
    h = hashlib.sha256()
    if p.is_file():
        _feed(h, p.name, p.read_bytes())
        return h.hexdigest()
    entries: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(p, followlinks=False):
        for name in dirnames + filenames:
            full = Path(dirpath) / name
            if _is_link(full):
                raise ValueError(f"symlink not allowed: {full}")
        for name in filenames:
            full = Path(dirpath) / name
            entries.append((full.relative_to(p).as_posix(), full))
    for rel, full in sorted(entries):
        _feed(h, rel, full.read_bytes())
    return h.hexdigest()
