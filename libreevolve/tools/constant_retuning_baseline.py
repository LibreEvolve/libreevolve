"""Bounded random retuning of Python literals using a caller's training evaluator.

This module parses source but never executes it. The evaluator owns execution,
validation and isolation. Comparisons are meaningful only for scores produced
with the same objective, data and evaluation protocol. This random search is
not a reproduction of the paper's Bayesian optimization experiment.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
import math
import random
from typing import Callable


@dataclass(frozen=True)
class Constant:
    """A finite real literal and its half-open UTF-8 byte span in the source."""
    start: int
    end: int
    value: float


def extract_constants(source: str) -> list[Constant]:
    """Find finite real numeric literals, including directly signed literals."""
    tree = ast.parse(source)
    lines = source.encode('utf-8').splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    found: list[Constant] = []

    def visit(node: ast.AST) -> None:
        if (isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub))
                and isinstance(node.operand, ast.Constant)
                and type(node.operand.value) in (int, float)):
            add(node, node.operand.value, -1 if isinstance(node.op, ast.USub) else 1)
            return
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            add(node, node.value, 1)
            return
        for child in ast.iter_child_nodes(node):
            visit(child)

    def add(node: ast.AST, value: int | float, sign: int) -> None:
        try:
            number = float(value) * sign
        except OverflowError:
            return
        if math.isfinite(number):
            assert node.end_lineno is not None and node.end_col_offset is not None
            found.append(Constant(offsets[node.lineno - 1] + node.col_offset,
                                  offsets[node.end_lineno - 1] + node.end_col_offset,
                                  number))

    visit(tree)
    return sorted(found, key=lambda item: item.start)


@dataclass(frozen=True)
class RetuningResult:
    best_source: str | None
    best_score: float | None
    evaluations: int
    evolved_better: bool | None


def _score(value: object) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def retune(source: str, evaluator: Callable[[str], float], *, budget: int,
           seed: int = 0, maximize: bool = True,
           evolved_score: float | None = None) -> RetuningResult:
    """Evaluate the seed then random proposals up to ``budget`` calls.

    Each literal is sampled independently in a finite interval centered on its
    seed value, with radius twice max(1, abs(value)), clipped to finite floats.
    Evaluator exceptions and non-finite/non-numeric scores consume a call and
    cannot win. With no literals only the seed is evaluated. ``evolved_better``
    is a strict comparison, or None when either valid score is unavailable.
    """
    if type(budget) is not int or budget < 1 or type(maximize) is not bool:
        raise ValueError('budget must be a positive integer and maximize a bool')
    if evolved_score is not None and _score(evolved_score) is None:
        raise ValueError('evolved_score must be finite')
    constants = extract_constants(source)
    rng = random.Random(seed)
    raw = source.encode('utf-8')
    best_source = None
    best_score = None
    evaluations = 0
    for attempt in range(budget if constants else 1):
        if attempt == 0:
            candidate = source
        else:
            pieces = []
            previous = 0
            for item in constants:
                # Multiplication before addition avoids overflowing endpoints.
                radius = max(1.0, abs(item.value))
                delta = rng.uniform(-2.0, 2.0) * radius
                value = item.value + delta
                if not math.isfinite(value):
                    value = math.copysign(float.fromhex('0x1.fffffffffffffp+1023'), value)
                pieces.extend((raw[previous:item.start], repr(value).encode('ascii')))
                previous = item.end
            pieces.append(raw[previous:])
            candidate = b''.join(pieces).decode('utf-8')
        evaluations += 1
        try:
            score = _score(evaluator(candidate))
        except Exception:
            score = None
        if score is not None and (best_score is None or
                                  (score > best_score if maximize else score < best_score)):
            best_source, best_score = candidate, score
    comparison = None
    if best_score is not None and evolved_score is not None:
        comparison = evolved_score > best_score if maximize else evolved_score < best_score
    return RetuningResult(best_source, best_score, evaluations, comparison)
