"""Self-contained exact Golomb ruler and LABS checks for the two public stages."""

from collections.abc import Iterable
from dataclasses import dataclass
from fractions import Fraction
from typing import TypedDict


@dataclass(frozen=True)
class GolombVerification:
    length: int
    objective: int


@dataclass(frozen=True)
class LabsVerification:
    correlations: tuple[int, ...]  # Positive lags, in increasing order.
    energy: int
    merit_factor: Fraction


def _integers(values: Iterable[int], name: str) -> tuple[int, ...]:
    try:
        items = tuple(values)
    except TypeError as exc:
        raise ValueError(f"{name} must be an iterable of integers") from exc
    if any(type(value) is not int for value in items):
        raise ValueError(f"{name} must contain only integers (not bools)")
    return items


def verify_golomb_ruler(marks: Iterable[int], order: int) -> GolombVerification:
    """Check the requested order and distinct distances; maximize -length."""
    if type(order) is not int or order < 2:
        raise ValueError("order must be an integer of at least two")
    values = _integers(marks, "marks")
    if len(values) != order:
        raise ValueError("number of marks must match order")
    if values[0] != 0 or any(a >= b for a, b in zip(values, values[1:])):
        raise ValueError("marks must start at zero and strictly increase")
    differences: set[int] = set()
    for i, mark in enumerate(values):
        for earlier in values[:i]:
            difference = mark - earlier
            if difference in differences:
                raise ValueError("pairwise differences must be unique")
            differences.add(difference)
    length = values[-1]
    return GolombVerification(length=length, objective=-length)


def verify_labs_sequence(seq: Iterable[int]) -> LabsVerification:
    """Calculate aperiodic correlations, energy and exact merit factor."""
    values = _integers(seq, "sequence")
    n = len(values)
    if n < 2:
        raise ValueError("sequence must have at least two signs")
    if any(value not in (-1, 1) for value in values):
        raise ValueError("sequence entries must be -1 or 1")
    correlations = tuple(
        sum(values[i] * values[i + k] for i in range(n - k))
        for k in range(1, n)
    )
    energy = sum(c * c for c in correlations)
    return LabsVerification(correlations, energy, Fraction(n * n, 2 * energy))


class StageResult(TypedDict):
    is_valid: bool
    quality: float
    total_length: int
    merit_factor: float
    outputs: dict[str, object]


_CASES: dict[str, tuple[tuple[int, ...], int]] = {
    "smoke": ((4, 5), 5),
    "targets": ((8, 9, 10), 13),
}


def _invalid(case: str, reason: str) -> StageResult:
    return {
        "is_valid": False,
        "quality": 0.0,
        "total_length": 0,
        "merit_factor": 0.0,
        "outputs": {"case": case, "reason": reason},
    }


def _score_stage(code: str, orders: tuple[int, ...], n: int) -> StageResult:
    namespace: dict[str, object] = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
    except Exception as exc:
        return _invalid("load", type(exc).__name__)
    solve = namespace.get("solve")
    if not callable(solve):
        return _invalid("load", "missing_solve")

    def witness(kind: str, size: int) -> list[int]:
        try:
            values = solve(kind, size)
        except Exception as exc:
            raise ValueError(f"candidate_raised:{type(exc).__name__}") from exc
        if type(values) is not list or len(values) != size:
            raise ValueError("expected a list of the requested size")
        return values

    lengths: list[int] = []
    scores: list[Fraction] = []
    try:
        for order in orders:
            case = f"golomb_{order}"
            ruler = verify_golomb_ruler(witness("golomb", order), order)
            if ruler.length > 10**9:
                return _invalid(case, "ruler exceeds task length limit")
            lengths.append(ruler.length)
            # Every distinct positive distance needs a slot in 1..length.
            scores.append(Fraction(order * (order - 1) // 2, ruler.length))

        case = f"labs_{n}"
        labs = verify_labs_sequence(witness("labs", n))
        # Odd overlap lengths force at least one unit of energy each.
        scores.append(Fraction(n // 2, labs.energy))
    except ValueError as exc:
        return _invalid(case, str(exc))

    return {
        "is_valid": True,
        "quality": float(sum(scores) / len(scores)),
        "total_length": sum(lengths),
        "merit_factor": float(labs.merit_factor),
        "outputs": {
            "orders": list(orders),
            "lengths": lengths,
            "n": n,
            "energy": labs.energy,
            "merit_factor": str(labs.merit_factor),
        },
    }


def evaluate(
    code: str, workspace: str = "", stage: dict[str, object] | None = None
) -> StageResult:
    """Run a configured stage, or the whole cascade for a direct evaluation."""
    name = stage["name"] if stage is not None else "validate"
    if name == "validate":
        smoke = _score_stage(code, *_CASES["smoke"])
        if not smoke["is_valid"]:
            return smoke
        name = "targets"
    if not isinstance(name, str) or name not in _CASES:
        raise ValueError("unknown Golomb/LABS evaluation stage")
    return _score_stage(code, *_CASES[name])
