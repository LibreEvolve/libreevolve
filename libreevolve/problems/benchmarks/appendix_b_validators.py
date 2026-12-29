"""Row-bound construction checks for the checked-in Appendix B targets.

A valid witness establishes only its computed objective, not a paper result or
an independently certified MathOutcome. Paper values are never constructions.
The target table currently has 17 rows, not the 19 requested by the issue.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

from .appendix_b_registry import AppendixBRow, load_appendix_b_registry
from .combinatorial_geometry import verify_distance_ratio, verify_heilbronn
from .geometry_validators import verify_circle_packing, verify_kissing_configuration


@dataclass(frozen=True)
class DistanceRatioWitness:
    """B.8 coordinates only; the registry fixes count and dimension."""

    points: Iterable[Iterable[int | float | Fraction | str]]


@dataclass(frozen=True)
class HeilbronnWitness:
    points: object


@dataclass(frozen=True)
class KissingWitness:
    points: object


@dataclass(frozen=True)
class CircleWitness:
    circles: object


@dataclass(frozen=True)
class WitnessResult:
    row_id: str
    status: Literal["valid_witness", "invalid_witness", "pending_evidence", "unknown_row"]
    value: Fraction | int | None
    issues: tuple[str, ...]


@dataclass(frozen=True)
class Coverage:
    requested: int
    rows: int
    families: int
    shortfall: int
    registry_digest: str
    supported_ids: tuple[str, ...]
    pending_ids: tuple[str, ...]


# Pin the row identity as well as its parameters: a changed registry must not
# silently dispatch a different problem to an existing checker.
_BINDINGS = {
    "b8_n16_d2_ratio_sq": ("max_min_distance_ratio", (("dimension", 2), ("n", 16)), "distance_ratio"),
    "b8_n14_d3_ratio_sq": ("max_min_distance_ratio", (("dimension", 3), ("n", 14)), "distance_ratio"),
    "b9_n11_min_area": ("heilbronn_triangle", (("n", 11),), "heilbronn"),
    "b10_n13_min_area": ("heilbronn_convex", (("n", 13),), "heilbronn"),
    "b10_n14_min_area": ("heilbronn_convex", (("n", 14),), "heilbronn"),
    "b11_d11_lower": ("kissing_number_d11", (("dimension", 11),), "kissing"),
    "b12_n26_sum_radii": ("circle_packing_square", (("n", 26),), "circle"),
    "b12_n32_sum_radii": ("circle_packing_square", (("n", 32),), "circle"),
}


def _kind(row: AppendixBRow) -> str | None:
    binding = _BINDINGS.get(row.row_id)
    if binding is None or (row.family_id, row.parameters) != binding[:2]:
        return None
    return binding[2]


def coverage() -> Coverage:
    """Account for the actual target rows, without fabricating missing IDs."""
    registry = load_appendix_b_registry()
    rows = registry.rows()
    return Coverage(
        requested=19,
        rows=len(rows),
        families=len(registry.families),
        shortfall=max(0, 19 - len(rows)),
        registry_digest=registry.digest,
        supported_ids=tuple(row.row_id for row in rows if _kind(row) is not None),
        pending_ids=tuple(row.row_id for row in rows if _kind(row) is None),
    )


def verify_witness(row_id: str, witness: object = None) -> WitnessResult:
    """Check a typed construction against its row, with strict geometry.

    Unsupported rows and absent constructions are pending evidence. Invalid
    submissions to supported rows are distinct from missing evidence. The
    returned value is recomputed; it is not compared to a rounded paper value.
    """
    registry = load_appendix_b_registry()
    try:
        row = registry.row(row_id)
    except KeyError:
        return WitnessResult(row_id, "unknown_row", None, ("unknown registry row",))
    kind = _kind(row)
    if kind is None:
        return WitnessResult(row_id, "pending_evidence", None, ("no row-bound checker available",))
    if witness is None:
        return WitnessResult(row_id, "pending_evidence", None, ("construction required",))
    params = dict(row.parameters)
    try:
        if kind == "distance_ratio" and isinstance(witness, DistanceRatioWitness):
            checked = verify_distance_ratio(witness.points, params["dimension"], n=params["n"])
            value = checked.exact_value
        elif kind == "heilbronn" and isinstance(witness, HeilbronnWitness):
            domain = "triangle" if row.family_id == "heilbronn_triangle" else "convex_hull"
            checked = verify_heilbronn(witness.points, domain, n=params["n"])
            value = checked.exact_value
        elif kind == "kissing" and isinstance(witness, KissingWitness):
            checked = verify_kissing_configuration(witness.points, dimension=params["dimension"])
            value = checked.count
        elif kind == "circle" and isinstance(witness, CircleWitness):
            checked = verify_circle_packing(witness.circles, width=1, height=1, tolerance=0,
                                            expected_count=params["n"])
            value = checked.sum_of_radii
        else:
            return WitnessResult(row_id, "invalid_witness", None, ("wrong witness type",))
    except OverflowError:
        return WitnessResult(row_id, "invalid_witness", None, ("overflow checking witness",))
    except (TypeError, ValueError):
        return WitnessResult(row_id, "invalid_witness", None, ("cannot read witness data",))
    if not checked.valid:
        return WitnessResult(row_id, "invalid_witness", None, checked.issues)
    return WitnessResult(row_id, "valid_witness", value, ())
