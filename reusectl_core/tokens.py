"""Prompt -> salted token-hash signature, and Jaccard similarity."""

from __future__ import annotations

import hashlib
import hmac
import re

from .io import salt

MIN_TOKENS = 4
SIMILARITY_NUM, SIMILARITY_DEN = 3, 5  # 0.6, compared in integers to avoid float error
MAX_CHARS = 50_000  # bound work on huge prompts
MAX_TOKENS = 64  # distinct tokens kept per signature
STOPLIST = frozenset("continue yes ok go ahead proceed retry again thanks".split())
GOVERNANCE = ("reusectl", "claude-reuse", "reuse-reviewer", "reuse-tester", "reuse threshold")

_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://\S+|\bwww\.\S+", re.IGNORECASE)
_WORD = re.compile(r"\w+", re.UNICODE)


def signature(text: str) -> list[str] | None:
    """Sorted salted hashes of distinct content tokens; None when ineligible."""
    if not isinstance(text, str):
        return None
    low = text[:MAX_CHARS].strip().lower()
    if not low or low.startswith("/") or any(g in low for g in GOVERNANCE):
        return None
    words: dict[str, None] = {}
    for w in _WORD.findall(_URL.sub(" ", low)):
        if w not in STOPLIST and not w.isdigit():
            words.setdefault(w)
    if len(words) < MIN_TOKENS:
        return None
    key = salt()
    return sorted(
        hmac.new(key, w.encode("utf-8"), hashlib.sha256).hexdigest()[:16]
        for w in list(words)[:MAX_TOKENS]
    )


def similarity(a: list[str], b: list[str]) -> float:
    sa, sb = set(a), set(b)
    union = len(sa | sb)
    return len(sa & sb) / union if union else 0.0


def similar(a: list[str], b: list[str]) -> bool:
    """Jaccard >= 0.6, exact (integer) comparison."""
    sa, sb = set(a), set(b)
    union = len(sa | sb)
    return bool(union) and len(sa & sb) * SIMILARITY_DEN >= union * SIMILARITY_NUM
