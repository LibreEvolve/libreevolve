"""Bounded random retuning of Python literals using a caller's training evaluator.

This module parses source but never executes it. The evaluator owns execution,
validation and isolation. Comparisons are meaningful only for scores produced
with the same objective, data and evaluation protocol. This random search is
not a reproduction of the paper's Bayesian optimization experiment.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
import io
import math
import random
import sys
import tokenize
from typing import Callable


@dataclass(frozen=True)
class Constant:
    """A finite real literal and its half-open UTF-8 byte span in the source."""
    start: int
    end: int
    value: int | float
    number_start: int | None = None
    number_end: int | None = None
    needs_grouping: bool = False


def _needs_grouping(node: ast.Constant, parent: ast.AST | None) -> bool:
    # A new unary minus binds less tightly than powers, primary expressions
    # and await. Existing parentheses are included in the parent's span only.
    if isinstance(parent, ast.Await):
        return (parent.end_lineno, parent.end_col_offset) == (node.end_lineno, node.end_col_offset)
    if isinstance(parent, (ast.Attribute, ast.Call, ast.Subscript)) or (
            isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.Pow)):
        return (parent.lineno, parent.col_offset) == (node.lineno, node.col_offset)
    return False


def _line_offsets(source: str) -> list[int]:
    offsets = [0]
    for line in source.encode('utf-8').splitlines(keepends=True):
        offsets.append(offsets[-1] + len(line))
    return offsets


def extract_constants(source: str) -> list[Constant]:
    """Find finite real literals outside patterns, including signed literals."""
    tree = ast.parse(source)
    offsets = _line_offsets(source)
    found: list[Constant] = []

    def add(node: ast.AST, value: int | float, sign: int,
            operand: ast.Constant | None = None, *, needs_grouping: bool = False) -> None:
        number = value * sign
        if isinstance(number, int) or math.isfinite(number):
            assert node.end_lineno is not None and node.end_col_offset is not None
            found.append(Constant(offsets[node.lineno - 1] + node.col_offset,
                                  offsets[node.end_lineno - 1] + node.end_col_offset,
                                  number,
                                  offsets[operand.lineno - 1] + operand.col_offset if operand else None,
                                  offsets[operand.end_lineno - 1] + operand.end_col_offset if operand else None,
                                  needs_grouping))

    stack: list[tuple[ast.AST, ast.AST | None]] = [(tree, None)]
    while stack:
        node, parent = stack.pop()
        # Pattern values and mapping keys have a restricted literal grammar.
        # Leave them unchanged while still visiting the mapping's subpatterns.
        if isinstance(node, ast.MatchValue):
            continue
        if isinstance(node, ast.MatchMapping):
            stack.extend((pattern, node) for pattern in node.patterns)
            continue
        if (isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub))
                and isinstance(node.operand, ast.Constant)
                and type(node.operand.value) in (int, float)):
            add(node, node.operand.value, -1 if isinstance(node.op, ast.USub) else 1, node.operand)
            continue
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            add(node, node.value, 1, needs_grouping=_needs_grouping(node, parent))
            continue
        stack.extend((child, node) for child in ast.iter_child_nodes(node))

    return sorted(found, key=lambda item: item.start)


@dataclass(frozen=True)
class RetuningResult:
    best_source: str | None
    best_score: int | float | None
    evaluations: int
    evolved_better: bool | None


def _score(value: object) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        score = float(value)
        return score if math.isfinite(score) else None
    return None


def _at_nesting_limit(source: str, constants: list[Constant]) -> set[int]:
    """Return byte offsets of numbers with no room for another delimiter pair."""
    # CPython counts all three delimiter types, excluding comments and strings.
    limit = 200
    if sum(source.count(c) for c in '([{') < limit:
        return set()
    unseen = {c.start: c.end for c in constants if c.needs_grouping}
    if not unseen:
        return set()
    offsets = _line_offsets(source)
    starts: set[int] = set()
    depth = 0
    for token in tokenize.generate_tokens(io.StringIO(source, newline=None).readline):
        if token.type == tokenize.OP:
            if token.string in '([{':
                depth += 1
            elif token.string in ')]}':
                depth -= 1
        elif token.type == tokenize.NUMBER:
            line, column = token.start
            start = offsets[line - 1] + len(token.line[:column].encode('utf-8'))
            unseen.pop(start, None)
            if depth == limit:
                starts.add(start)

    # Python 3.11 tokenizes a whole f-string as one string and parses each
    # replacement field in implicit parentheses. Probe grouping in context.
    if unseen:
        raw = source.encode('utf-8')
        for start, end in unseen.items():
            grouped = raw[:start] + b'(' + raw[start:end] + b')' + raw[end:]
            try:
                ast.parse(grouped.decode('utf-8'))
            except SyntaxError:
                starts.add(start)
    return starts


def _sample(original: int | float, rng: random.Random, *, nonnegative: bool = False) -> int | float:
    if isinstance(original, int):
        radius = 2 * max(1, abs(original))
        limit = int(sys.float_info.max)
        lower = max(0 if nonnegative else -limit, original - radius)
        return rng.randint(lower, min(limit, original + radius))

    radius = max(1.0, abs(original))
    multiplier = rng.uniform(-original / radius if nonnegative else -2.0, 2.0)
    # Combine before scaling so a large intermediate delta cannot
    # overflow when the final sum is still representable.
    factor = original / radius + multiplier
    limit = sys.float_info.max
    factor = max(-limit / radius, min(limit / radius, factor))
    value = factor * radius
    if not math.isfinite(value):
        value = math.copysign(limit, factor)
    return value


def retune(source: str, evaluator: Callable[[str], int | float], *, budget: int,
           seed: int = 0, maximize: bool = True,
           evolved_score: int | float | None = None) -> RetuningResult:
    """Evaluate the seed then random proposals up to ``budget`` calls.

    Each literal is sampled independently in a finite interval centered on its
    seed value, with radius twice max(1, abs(value)), clipped to finite floats.
    Integer proposals are sampled uniformly from the clipped integer bounds. Numeric
    literals in match patterns are left unchanged. Where a minus requires
    grouping at the parser nesting limit, sampling is restricted to nonnegative values.
    Evaluator exceptions and non-finite/non-numeric scores consume a call and
    cannot win. With no literals only the seed is evaluated. ``evolved_better``
    is a strict comparison, or None when either valid score is unavailable.
    """
    if type(budget) is not int or budget < 1 or type(maximize) is not bool:
        raise ValueError('budget must be a positive integer and maximize a bool')
    if evolved_score is not None:
        evolved_score = _score(evolved_score)
        if evolved_score is None:
            raise ValueError('evolved_score must be finite')
    constants = extract_constants(source)
    restricted = _at_nesting_limit(source, constants)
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
                value = _sample(item.value, rng,
                                nonnegative=item.needs_grouping and item.start in restricted)
                if item.number_start is None:
                    replacement = repr(value).encode('ascii')
                    if item.needs_grouping and replacement.startswith(b'-'):
                        replacement = b'(' + replacement + b')'
                    else:
                        # Keep return.5 and 0x1.imag separate after decimal rendering.
                        if item.start and raw[item.start - 1:item.start].isalpha():
                            replacement = b' ' + replacement
                        if isinstance(value, int) and raw[item.end:item.end + 1] == b'.':
                            replacement += b' '
                else:
                    sign = b'-' if math.copysign(1.0, value) < 0 else b'+'
                    replacement = (sign + raw[item.start + 1:item.number_start]
                                   + repr(abs(value)).encode('ascii')
                                   + raw[item.number_end:item.end])
                pieces.extend((raw[previous:item.start], replacement))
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
