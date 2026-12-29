"""Score the first 16, 32 and 64 points of one candidate sequence."""

from __future__ import annotations

from fractions import Fraction
from typing import TypedDict

if __package__:
    from ._star_discrepancy import star_discrepancy
else:  # The cascade loads the scaffolded validator by file path.
    from _star_discrepancy import star_discrepancy

SIZES = (16, 32, 64)


class PrefixResult(TypedDict):
    size: int
    star_discrepancy: float
    halton_star_discrepancy: float
    beats_halton: bool


class Diagnostics(TypedDict):
    reason: str | None
    prefixes: list[PrefixResult]


class Verdict(TypedDict):
    is_valid: bool
    negative_star_discrepancy: float
    outputs: Diagnostics


def _radical_inverse(index: int, base: int) -> Fraction:
    value = Fraction(0)
    place = Fraction(1, base)
    while index:
        index, digit = divmod(index, base)
        value += digit * place
        place /= base
    return value


def _halton_discrepancies() -> tuple[Fraction, ...]:
    points = [(_radical_inverse(i, 2), _radical_inverse(i, 3))
              for i in range(1, SIZES[-1] + 1)]
    return tuple(star_discrepancy(points[:size]) for size in SIZES)


def _coordinate(value: object) -> Fraction:
    if type(value) is not int and type(value) is not float and type(value) is not Fraction:
        raise ValueError("invalid_coordinate")
    try:
        exact = Fraction(value)
    except (ValueError, OverflowError) as error:
        raise ValueError("invalid_coordinate") from error
    if not 0 <= exact < 1:
        raise ValueError("coordinate_out_of_range")
    return exact


def _parse_points(raw: object) -> list[tuple[Fraction, Fraction]]:
    if type(raw) is not list and type(raw) is not tuple:
        raise ValueError("malformed_sequence")
    if len(raw) != SIZES[-1]:
        raise ValueError("wrong_point_count")
    points = []
    for pair in raw:
        if (type(pair) is not list and type(pair) is not tuple) or len(pair) != 2:
            raise ValueError("malformed_point")
        x, y = pair
        points.append((_coordinate(x), _coordinate(y)))
    return points


def _invalid(reason: str) -> Verdict:
    return {
        "is_valid": False,
        "negative_star_discrepancy": -1.0,
        "outputs": {"reason": reason, "prefixes": []},
    }


def evaluate(code: str) -> Verdict:
    """Cascade entry point; calls trusted local candidate code once at n=64."""
    namespace: dict[str, object] = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
    except BaseException:
        return _invalid("candidate_load_failed")
    solve = namespace.get("solve")
    if not callable(solve):
        return _invalid("missing_solve")
    try:
        raw = solve(SIZES[-1])
    except BaseException:
        return _invalid("candidate_raised")
    try:
        points = _parse_points(raw)
    except ValueError as error:
        return _invalid(str(error))

    scores = tuple(star_discrepancy(points[:size]) for size in SIZES)
    prefixes: list[PrefixResult] = [
        {
            "size": size,
            "star_discrepancy": float(score),
            "halton_star_discrepancy": float(baseline),
            "beats_halton": score < baseline,
        }
        for size, score, baseline in zip(SIZES, scores, _halton_discrepancies(), strict=True)
    ]
    return {
        "is_valid": True,
        "negative_star_discrepancy": float(-sum(scores) / len(scores)),
        "outputs": {"reason": None, "prefixes": prefixes},
    }
