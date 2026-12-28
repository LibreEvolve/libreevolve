"""Pure, opt-in selection of optional context blocks.

The caller supplies evidence: generations are zero-based, ``superseded`` marks
known obsolete details, and ``improved_generation`` is the latest improvement
attributable to that block. Missing evidence never implies supersession. IDs
are opaque caller-provided labels and must not contain sensitive text.

The optional budget counts Python string characters in selected blocks only;
required instructions and invariants are always retained outside that budget.
No separators, templates, or other rendering overhead are included. A caller
must reserve space for those separately. Selection does not mutate its inputs.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Literal

Kind = Literal["instruction", "invariant", "feedback", "history", "inspiration"]
_REQUIRED = frozenset({"instruction", "invariant"})
_KINDS = _REQUIRED | {"feedback", "history", "inspiration"}
_WORDS = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True)
class ContextBlock:
    identifier: str
    text: str
    kind: Kind
    generation: int
    superseded: bool = False
    improved_generation: int | None = None


@dataclass(frozen=True)
class ContextSelection:
    kept_ids: tuple[str, ...]
    reason_counts: dict[str, int]


def _shape(text: str) -> tuple[str, ...] | None:
    try:
        tree = ast.parse(text)
        nodes = tuple(type(node).__name__ for node in ast.walk(tree))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    # An empty module is not evidence of a structural match.
    return nodes if len(nodes) > 1 else None


def redundancy(parent: str, text: str) -> tuple[float, float | None]:
    """Return token Jaccard and Python AST node-sequence similarity.

    AST similarity ignores identifiers and literal values. If either input is
    malformed or empty, structural evidence is unavailable, not a match.
    """
    left, right = set(_WORDS.findall(parent.casefold())), set(_WORDS.findall(text.casefold()))
    union = left | right
    lexical = len(left & right) / len(union) if union else 0.0
    a, b = _shape(parent), _shape(text)
    structural = SequenceMatcher(None, a, b, autojunk=False).ratio() if a and b else None
    return lexical, structural


def _nonnegative_int(value: object) -> bool:
    return type(value) is int and value >= 0


def select_context(
    parent: str,
    blocks: Sequence[ContextBlock],
    *,
    generation: int,
    stale_after: int,
    optional_budget: int,
) -> ContextSelection:
    """Select blocks deterministically, returning IDs and aggregate omissions.

    An old feedback block is a stale repeat only if the same normalized text
    recurs later and it has no recent associated improvement. Explicitly
    superseded history/inspiration blocks follow the same age/evidence rule.
    Distinct feedback is never dropped for staleness alone. Eligible optional
    blocks are packed by recent feedback first, then low parent redundancy;
    ties retain input order. Output IDs always follow input order.
    """
    if not isinstance(parent, str):
        raise ValueError("parent must be text")
    if not _nonnegative_int(generation) or not _nonnegative_int(optional_budget):
        raise ValueError("generation and optional_budget must be nonnegative integers")
    if not _nonnegative_int(stale_after) or stale_after == 0:
        raise ValueError("stale_after must be a positive integer")
    seen: set[str] = set()
    for item in blocks:
        if not isinstance(item, ContextBlock):
            raise ValueError("expected context blocks")
        if not isinstance(item.identifier, str) or not item.identifier or item.identifier in seen:
            raise ValueError("block identifiers must be nonempty and unique")
        seen.add(item.identifier)
        if not isinstance(item.text, str) or item.kind not in _KINDS:
            raise ValueError("invalid block text or kind")
        if not _nonnegative_int(item.generation) or item.generation > generation:
            raise ValueError("invalid block generation")
        if type(item.superseded) is not bool:
            raise ValueError("superseded must be boolean")
        if item.improved_generation is not None and (
            not _nonnegative_int(item.improved_generation)
            or not item.generation <= item.improved_generation <= generation
        ):
            raise ValueError("invalid improvement generation")

    latest: dict[str, int] = {}
    for item in blocks:
        if item.kind == "feedback":
            key = " ".join(item.text.casefold().split())
            if key:
                latest[key] = max(latest.get(key, -1), item.generation)

    counts = {"stale_repeat": 0, "superseded": 0, "budget": 0}
    kept: set[int] = set()
    eligible: list[tuple[int, ContextBlock]] = []
    for index, item in enumerate(blocks):
        if item.kind in _REQUIRED:
            kept.add(index)
            continue
        last_evidence = max(item.generation, item.improved_generation or 0)
        stale = generation - last_evidence >= stale_after
        key = " ".join(item.text.casefold().split())
        if item.kind == "feedback" and stale and key and latest[key] > item.generation:
            counts["stale_repeat"] += 1
        elif item.kind in {"history", "inspiration"} and stale and item.superseded:
            counts["superseded"] += 1
        else:
            eligible.append((index, item))

    def priority(entry: tuple[int, ContextBlock]) -> tuple[int, float, int]:
        index, item = entry
        lexical, structural = redundancy(parent, item.text)
        similarity = max(lexical, structural if structural is not None else 0.0)
        recent_feedback = item.kind == "feedback" and generation - item.generation < stale_after
        return (0 if recent_feedback else 1, similarity, index)

    remaining = optional_budget
    for index, item in sorted(eligible, key=priority):
        if len(item.text) <= remaining:
            kept.add(index)
            remaining -= len(item.text)
        else:
            counts["budget"] += 1
    return ContextSelection(tuple(item.identifier for i, item in enumerate(blocks) if i in kept), counts)
