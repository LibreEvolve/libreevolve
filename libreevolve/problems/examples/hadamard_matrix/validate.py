"""Bounded, exact verification of supplied Hadamard matrices.

The input is a built-in list or tuple of built-in list or tuple rows of integer signs.  The
penalty counts both triangles of the Gram matrix. Invalid inputs have no
penalty; skew reports the additional matrix condition even for a near miss.
"""

from dataclasses import dataclass
from typing import NotRequired, TypedDict

import numpy as np

MAX_ORDER = 256
_NUMPY_INTEGER_TYPES = tuple(np.dtype(code).type for code in np.typecodes["AllInteger"])


@dataclass(frozen=True)
class HadamardResult:
    """Structural validity and independent exact properties of a matrix."""

    valid: bool
    orthogonal: bool
    penalty: int | None
    skew: bool

    @property
    def hadamard(self) -> bool:
        return self.valid and self.orthogonal

    @property
    def skew_hadamard(self) -> bool:
        return self.hadamard and self.skew


def verify_hadamard(matrix: object, order: int) -> HadamardResult:
    """Check an order-``order`` matrix, with orders bounded by MAX_ORDER.

    Entries must be -1 or 1, stored as Python integers (excluding booleans)
    or built-in NumPy signed or unsigned integer scalars. All arithmetic uses
    Python integers. Invalid orders or matrices return an invalid result.
    """
    invalid = HadamardResult(False, False, None, False)
    if type(order) is not int or not 1 <= order <= MAX_ORDER:
        return invalid
    if (type(matrix) is not list and type(matrix) is not tuple) or len(matrix) != order:
        return invalid
    rows: list[list[int]] = []
    for row in matrix:
        if (type(row) is not list and type(row) is not tuple) or len(row) != order:
            return invalid
        normalized = []
        for x in row:
            # Read the stored integer without calling subclass conversion hooks.
            kind = type(x)
            if kind is not bool and issubclass(kind, int):
                value = int.__index__(x)
            elif any(kind is scalar for scalar in _NUMPY_INTEGER_TYPES):
                value = int(x)
            else:
                return invalid
            if value not in (-1, 1):
                return invalid
            normalized.append(value)
        rows.append(normalized)

    penalty = 2 * sum(
        abs(sum(a * b for a, b in zip(rows[i], rows[j])))
        for i in range(order) for j in range(i + 1, order)
    )
    skew = all(
        rows[i][j] + rows[j][i] == (2 if i == j else 0)
        for i in range(order) for j in range(i, order)
    )
    return HadamardResult(True, penalty == 0, penalty, skew)


_STAGE_ORDERS: dict[str, tuple[int, ...]] = {"stage_1": (8, 12), "stage_2": (20, 28)}


class CaseResult(TypedDict):
    order: int
    penalty: int
    hadamard: bool
    skew_hadamard: bool


class Diagnostics(TypedDict):
    reason: str | None
    order: NotRequired[int | None]
    cases: NotRequired[list[CaseResult]]


class StageScore(TypedDict):
    is_valid: bool
    quality: float
    hadamard_fraction: float
    skew_hadamard_fraction: float
    outputs: Diagnostics


def _invalid(reason: str, order: int | None = None) -> StageScore:
    return {
        "is_valid": False,
        "quality": 0.0,
        "hadamard_fraction": 0.0,
        "skew_hadamard_fraction": 0.0,
        "outputs": {"reason": reason, "order": order},
    }


def evaluate(
    code: str, workspace: str = "", stage: dict[str, object] | None = None
) -> StageScore:
    """Score one configured stage, or all four orders in a default evaluation."""
    del workspace
    name = stage.get("name") if stage is not None else "validate"
    if name == "validate":
        orders = _STAGE_ORDERS["stage_1"] + _STAGE_ORDERS["stage_2"]
    elif isinstance(name, str) and name in _STAGE_ORDERS:
        orders = _STAGE_ORDERS[name]
    else:
        return _invalid("unknown_stage")

    namespace: dict[str, object] = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
    except Exception:
        return _invalid("candidate_load_failed")
    solve = namespace.get("solve")
    if not callable(solve):
        return _invalid("missing_solve")

    cases: list[CaseResult] = []
    quality = 0.0
    exact = skew_exact = 0
    for n in orders:
        try:
            matrix = solve(n)
        except Exception:
            return _invalid("candidate_raised", n)
        result = verify_hadamard(matrix, n)
        if result.penalty is None:
            return _invalid("invalid_matrix", n)
        # n(n-1) ordered row pairs, each with absolute inner product at most n.
        quality += 1.0 - result.penalty / (n * n * (n - 1))
        exact += result.hadamard
        skew_exact += result.skew_hadamard
        cases.append({
            "order": n,
            "penalty": result.penalty,
            "hadamard": result.hadamard,
            "skew_hadamard": result.skew_hadamard,
        })
    return {
        "is_valid": True,
        "quality": quality / len(orders),
        "hadamard_fraction": exact / len(orders),
        "skew_hadamard_fraction": skew_exact / len(orders),
        "outputs": {"reason": None, "cases": cases},
    }
