"""Bounded, pure numeric expression scoring on caller-supplied samples.

Expressions support finite numeric literals and variables; unary +/-, binary
+/-/*// and **; and one-argument sin, cos, tan, exp, log, sqrt and abs.
Variable names use Python's NFKC normalization and must be unique within
each sample after normalization. Exponent magnitude is limited to 100.
No attributes, indexing, keywords or other Python syntax are accepted.
Invalid expressions, samples, arithmetic, non-finite intermediate results
and domain errors raise ValueError.
Expressions must be plain strings and sample pairs plain tuples or lists.
Sample sequences must report a valid length and yield 1 to 10,000 pairs.

Simplicity is the inverse count of expression nodes: each literal, variable,
unary operation, binary operation and function call counts once. The outer
Expression wrapper, operator markers, function name and Load contexts do not
count. RMSE uses the supplied (variable mapping, target) pairs; this module
does not choose data splits, package a problem, or manage an archive.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
import math
import operator
from typing import Mapping, Sequence, Sized
import unicodedata

MAX_EXPRESSION_LENGTH = 4096
MAX_NODES = 256
MAX_DEPTH = 32
MAX_EXPONENT = 100
MAX_SAMPLES = 10000

_BINARY = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
           ast.Div: operator.truediv, ast.Pow: operator.pow}
_UNARY = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_FUNCTIONS = {"sin": math.sin, "cos": math.cos, "tan": math.tan,
              "exp": math.exp, "log": math.log, "sqrt": math.sqrt, "abs": abs}


@dataclass(frozen=True)
class ExpressionScore:
    neg_rmse: float
    simplicity: float


def _number(value: object) -> float:
    if type(value) not in (int, float):
        raise ValueError("expected a finite number")
    try:
        result = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError("expected a finite number") from exc
    if not math.isfinite(result):
        raise ValueError("expected a finite number")
    return result


def _length_in_range(value: Sized, minimum: int, maximum: int) -> bool:
    try:
        return minimum <= len(value) <= maximum
    except OverflowError:
        return False


def _parse(expression: str) -> tuple[ast.expr, int]:
    if type(expression) is not str or not _length_in_range(
        expression, 0, MAX_EXPRESSION_LENGTH
    ):
        raise ValueError("invalid expression length")
    try:
        root = ast.parse(expression, mode="eval").body
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        raise ValueError("invalid expression") from exc
    count = 0

    def visit(node: ast.expr, depth: int) -> None:
        nonlocal count
        count += 1
        if count > MAX_NODES or depth > MAX_DEPTH:
            raise ValueError("expression is too complex")
        if isinstance(node, ast.Constant):
            _number(node.value)
        elif isinstance(node, ast.Name):
            if node.id.startswith("__"):
                raise ValueError("invalid variable name")
        elif isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
            visit(node.left, depth + 1)
            visit(node.right, depth + 1)
        elif isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
            visit(node.operand, depth + 1)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id in _FUNCTIONS and len(node.args) == 1
              and not node.keywords):
            visit(node.args[0], depth + 1)
        else:
            raise ValueError("unsupported expression")

    visit(root, 1)
    return root, count


def _evaluate(root: ast.expr, variables: Mapping[str, float]) -> float:
    if not isinstance(variables, Mapping):
        raise ValueError("expected a variable mapping")
    values = {}
    for name, value in variables.items():
        if not isinstance(name, str):
            raise ValueError("invalid variable name")
        name = unicodedata.normalize("NFKC", name)
        if name in values:
            raise ValueError("duplicate variable name")
        if not name.isidentifier() or name.startswith("__"):
            raise ValueError("invalid variable name")
        values[name] = _number(value)

    def run(node: ast.expr) -> float:
        if isinstance(node, ast.Constant):
            return _number(node.value)
        if isinstance(node, ast.Name):
            if node.id not in values:
                raise ValueError("unknown variable")
            return values[node.id]
        try:
            if isinstance(node, ast.UnaryOp):
                result = _UNARY[type(node.op)](run(node.operand))
            elif isinstance(node, ast.BinOp):
                left, right = run(node.left), run(node.right)
                if isinstance(node.op, ast.Pow) and abs(right) > MAX_EXPONENT:
                    raise ValueError("exponent is too large")
                result = _BINARY[type(node.op)](left, right)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                result = _FUNCTIONS[node.func.id](run(node.args[0]))
            else:
                raise ValueError("unsupported expression")
            return _number(result)
        except (ArithmeticError, ValueError) as exc:
            raise ValueError("invalid arithmetic") from exc

    return run(root)


def evaluate_expression(expression: str, variables: Mapping[str, float]) -> float:
    """Evaluate one restricted expression with finite numeric variables."""
    root, _ = _parse(expression)
    return _evaluate(root, variables)


def score_expression(
    expression: str, samples: Sequence[tuple[Mapping[str, float], float]]
) -> ExpressionScore:
    """Return maximized negative RMSE and inverse expression-node count."""
    root, count = _parse(expression)
    if not isinstance(samples, Sequence) or not _length_in_range(samples, 1, MAX_SAMPLES):
        raise ValueError("expected a nonempty bounded sample sequence")
    errors = []
    for sample in samples:
        if len(errors) >= MAX_SAMPLES:
            raise ValueError("expected a nonempty bounded sample sequence")
        if type(sample) not in (tuple, list) or len(sample) != 2:
            raise ValueError("expected (variables, target) sample pairs")
        variables, target = sample
        errors.append(_number(_evaluate(root, variables) - _number(target)))
    if not errors:
        raise ValueError("expected a nonempty bounded sample sequence")
    # Normalize before squaring so even subnormal errors can contribute.
    scale = max(map(abs, errors))
    rmse = 0.0
    if scale:
        sum_squares = math.fsum((error / scale) ** 2 for error in errors)
        rmse = scale * math.sqrt(sum_squares / len(errors))
    return ExpressionScore(neg_rmse=-rmse, simplicity=1.0 / count)
