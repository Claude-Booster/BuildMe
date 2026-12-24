"""Reviewer model capability ranking (v1.1 item 13): chosen by capability, not hardcoded."""

from __future__ import annotations

import json
import re

from . import paths

DEFAULT_RANKING = ("fable", "opus", "sonnet", "haiku")  # most to least capable
RANKING = DEFAULT_RANKING
FLOOR = "sonnet"  # a reviewer may never be less capable than this family
_SEG = re.compile(r"[a-z0-9]+")


def _valid(r: object) -> bool:
    return (
        isinstance(r, list)
        and bool(r)
        and all(isinstance(x, str) and _SEG.fullmatch(x) for x in r)
        and len(set(r)) == len(r)
        and FLOOR in r
    )


def load_ranking() -> tuple[str, ...]:
    """Ranking from ~/.claude-reuse/config.json `model_ranking`; any problem gives the default
    (a malformed file must never lower security)."""
    try:
        with open(paths.home() / "config.json", encoding="utf-8") as f:
            cfg = json.load(f)
        r = cfg.get("model_ranking") if isinstance(cfg, dict) else None
    except (OSError, ValueError):
        return DEFAULT_RANKING
    if not _valid(r):
        return DEFAULT_RANKING
    return tuple(r)


def rank(model_id, ranking: tuple[str, ...] | None = None) -> int | None:
    """Index of the model family in the ranking (0 = most capable), None when unknown or
    ambiguous. Family = whole alphanumeric segment of the id, case-insensitive."""
    if not isinstance(model_id, str):
        return None
    ranking = ranking or load_ranking()
    segs = set(_SEG.findall(model_id.lower()))
    hits = [i for i, fam in enumerate(ranking) if fam in segs]
    return hits[0] if len(hits) == 1 else None


def reviewer_ok(reviewer_model: str, creator_model: str | None) -> tuple[bool, str, bool]:
    """(ok, refusal reason, same_tier). Unknown creator means no creator bound (floor applies)."""
    ranking = load_ranking()
    r = rank(reviewer_model, ranking)
    if r is None:
        return False, f"reviewer model '{reviewer_model}' has an unknown capability tier", False
    if r > ranking.index(FLOOR):
        return (
            False,
            f"reviewer model '{reviewer_model}' is below the minimum tier ({FLOOR})",
            False,
        )
    c = rank(creator_model, ranking)
    if c is not None and r > c:
        return (
            False,
            f"reviewer model '{reviewer_model}' is less capable than the author's model",
            False,
        )
    return True, "", c is not None and r == c
