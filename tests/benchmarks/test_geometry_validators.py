"""Tests for the exact circle packing and kissing configuration verifiers.

The valid fixtures are classical constructions (square grids, the cross
polytope, the D_n and E_8 root systems) or deliberately corrupted copies of
them. No new packing or kissing result is claimed.
"""
from __future__ import annotations

import ast
from fractions import Fraction
from itertools import product
import json
import math
from pathlib import Path

import pytest

from libreevolve.problems.benchmarks import geometry_validators as gv
from libreevolve.problems.benchmarks.geometry_validators import (
    CIRCLE_PACKING_BENCHMARKS,
    CIRCLE_PACKING_SCHEMA,
    GEOMETRY_VERSION,
    KISSING_BENCHMARKS,
    KISSING_SCHEMA,
    Circle,
    cross_polytope_kissing,
    grid_circle_packing,
    root_system_kissing,
    verify_circle_packing,
    verify_circle_packing_benchmark,
    verify_circle_packing_record,
    verify_kissing_benchmark,
    verify_kissing_configuration,
    verify_kissing_record,
)


def e8_roots_scaled() -> list[list[int]]:
    """The 240 E_8 roots scaled by 2 so every coordinate is an integer."""

    points: list[list[int]] = []
    for i in range(8):
        for j in range(i + 1, 8):
            for si, sj in product((2, -2), repeat=2):
                point = [0] * 8
                point[i], point[j] = si, sj
                points.append(point)
    for signs in product((1, -1), repeat=8):
        if signs.count(-1) % 2 == 0:
            points.append(list(signs))
    return points


# ---------------------------------------------------------------- circles


@pytest.mark.parametrize("name", sorted(CIRCLE_PACKING_BENCHMARKS))
def test_grid_seed_is_valid_for_each_benchmark(name: str) -> None:
    benchmark = CIRCLE_PACKING_BENCHMARKS[name]
    seed = grid_circle_packing(benchmark.count)
    result = verify_circle_packing_benchmark(name, seed)
    assert result.valid, result.issues
    assert result.count == benchmark.count
    assert result.sum_of_radii == Fraction(benchmark.count, 12)
    assert result.score is not None
    assert result.score < benchmark.prior_best_sum_of_radii
    assert result.score < benchmark.alphaevolve_sum_of_radii


def test_registered_benchmarks_are_n26_and_n32_unit_square() -> None:
    counts = {b.count for b in CIRCLE_PACKING_BENCHMARKS.values()}
    assert counts == {26, 32}
    for benchmark in CIRCLE_PACKING_BENCHMARKS.values():
        assert (benchmark.width, benchmark.height) == (1, 1)
        assert "not reproduced" in benchmark.reference


def test_touching_circles_pass_exactly_with_zero_tolerance() -> None:
    circles = [(Fraction(1, 4), Fraction(1, 4), Fraction(1, 4)), ("3/4", "1/4", "1/4")]
    result = verify_circle_packing(circles)
    assert result.valid
    assert result.sum_of_radii == Fraction(1, 2)


@pytest.mark.parametrize(
    "radius, expected_score",
    [
        pytest.param(10**309, None, id="overflowing-score"),
        pytest.param(Fraction(1, 2), 0.5, id="finite-score"),
    ],
)
def test_tangent_circle_preserves_exact_total_in_json(
    radius: int | Fraction, expected_score: float | None
) -> None:
    result = verify_circle_packing(
        [(radius, radius, radius)], width=2 * radius, height=2 * radius
    )
    assert result.valid, result.issues
    assert result.sum_of_radii == Fraction(radius)
    assert result.score == expected_score

    record = json.loads(json.dumps(result.to_record(), allow_nan=False))
    assert record["valid"] is True
    assert record["count"] == 1
    assert record["sum_of_radii"] == str(radius)
    assert record["score"] == expected_score
    assert record["tolerance"] == "0"
    assert record["containment_violations"] == []
    assert record["overlapping_pairs"] == []
    assert record["issues"] == []


def test_rejected_large_packing_preserves_diagnostics_in_json() -> None:
    radius = 10**309
    result = verify_circle_packing(
        [(radius, radius, radius), (0, radius, radius)],
        width=2 * radius,
        height=2 * radius,
    )
    assert not result.valid
    assert result.sum_of_radii == Fraction(2 * radius)
    assert result.score is None
    assert result.containment_violations == (1,)
    assert result.overlapping_pairs == ((0, 1),)
    assert len(result.issues) == 2

    record = json.loads(json.dumps(result.to_record(), allow_nan=False))
    assert record["valid"] is False
    assert record["count"] == 2
    assert record["sum_of_radii"] == str(2 * radius)
    assert record["score"] is None
    assert record["tolerance"] == "0"
    assert record["containment_violations"] == [1]
    assert record["overlapping_pairs"] == [[0, 1]]
    assert record["issues"] == list(result.issues)


def test_smallest_overlap_is_rejected_exactly() -> None:
    eps = Fraction(1, 10**30)
    circles = [(Fraction(1, 4), Fraction(1, 4), Fraction(1, 4) + eps), ("3/4", "1/4", "1/4")]
    result = verify_circle_packing(circles, width=2)
    assert not result.valid
    assert result.overlapping_pairs == ((0, 1),)


def test_circle_poking_out_of_container_is_rejected() -> None:
    result = verify_circle_packing([(0.5, 0.5, 0.5), (0.9, 0.1, 0.2)])
    assert not result.valid
    assert result.containment_violations == (1,)
    assert result.score is None


def test_float_rounding_needs_explicit_tolerance() -> None:
    r = 0.25
    circles = [(0.25, r, r), (0.75, r, r), (0.5, r + math.sqrt(3) / 4, r)]
    exact = verify_circle_packing(circles)
    tolerant = verify_circle_packing(circles, tolerance=1e-12)
    assert tolerant.valid, tolerant.issues
    # The float sqrt(3)/4 sits a hair off the true value, so zero tolerance
    # gives a deterministic verdict that depends only on that rounding.
    assert exact.valid == (Fraction(math.sqrt(3) / 4) ** 2 + Fraction(1, 16) >= Fraction(1, 4))


def test_tolerance_cannot_hide_a_real_overlap() -> None:
    circles = [(0.25, 0.25, 0.25), (0.7499, 0.25, 0.25)]
    assert not verify_circle_packing(circles, tolerance=1e-6).valid
    loose = verify_circle_packing(circles, tolerance=1e-3)
    assert not loose.valid
    assert "tolerance" in loose.issues[0]


def test_rectangle_container_and_mapping_input() -> None:
    circles = [{"x": 0.5, "y": 0.5, "r": 0.5}, Circle(1.5, 0.5, 0.5)]
    assert verify_circle_packing(circles, width=2, height=1).valid
    assert not verify_circle_packing(circles, width=1, height=2).valid


def test_grid_seed_handles_rectangles() -> None:
    seed = grid_circle_packing(8, width=2, height=1)
    assert verify_circle_packing(seed, width=2, height=1).valid
    assert seed[0].r == Fraction(1, 4)


@pytest.mark.parametrize(
    "circles, fragment",
    [
        ([], "circle count"),
        ("abc", "must be a list"),
        ([(0.5, 0.5)], "(x, y, r)"),
        ([(0.5, 0.5, 0.0)], "positive"),
        ([(0.5, 0.5, -0.1)], "positive"),
        ([(math.nan, 0.5, 0.1)], "finite"),
        ([(math.inf, 0.5, 0.1)], "finite"),
        ([(True, 0.5, 0.1)], "boolean"),
        ([("0.5", 0.5, 0.1)], "exact rational"),
        ([{"x": 0.5, "y": 0.5}], "exactly keys"),
        ([(None, 0.5, 0.1)], "int, Fraction"),
    ],
)
def test_malformed_circles_fail_closed(circles: object, fragment: str) -> None:
    result = verify_circle_packing(circles)  # type: ignore[arg-type]
    assert not result.valid
    assert fragment in result.issues[0]


def test_benchmark_rejects_wrong_count_and_unknown_name() -> None:
    wrong = verify_circle_packing_benchmark("circle_packing_square_n26", grid_circle_packing(25))
    assert not wrong.valid and "expected 26" in wrong.issues[0]
    unknown = verify_circle_packing_benchmark("nope", grid_circle_packing(3))
    assert not unknown.valid and "unknown" in unknown.issues[0]


def test_duplicate_circle_is_an_overlap() -> None:
    seed = grid_circle_packing(26)
    corrupted = seed[:-1] + [seed[0]]
    result = verify_circle_packing_benchmark("circle_packing_square_n26", corrupted)
    assert not result.valid
    assert result.overlapping_pairs == ((0, 25),)


def test_circle_record_round_trips_through_json() -> None:
    seed = grid_circle_packing(32)
    record = {
        "schema": CIRCLE_PACKING_SCHEMA,
        "version": GEOMETRY_VERSION,
        "benchmark": "circle_packing_square_n32",
        "circles": [[str(c.x), str(c.y), str(c.r)] for c in seed],
    }
    result = verify_circle_packing_record(json.loads(json.dumps(record)))
    assert result.valid, result.issues
    summary = json.loads(json.dumps(result.to_record()))
    assert summary["sum_of_radii"] == "8/3"
    assert summary["valid"] is True

    box = {"schema": CIRCLE_PACKING_SCHEMA, "version": 1, "width": 1, "height": 1,
           "circles": [[0.5, 0.5, 0.5]]}
    assert verify_circle_packing_record(box).valid


@pytest.mark.parametrize(
    "mutate, fragment",
    [
        (lambda r: r.update(schema="x"), "schema"),
        (lambda r: r.update(version=2), "version"),
        (lambda r: r.update(extra=1), "unknown keys"),
        (lambda r: r.pop("circles"), "missing keys"),
        (lambda r: r.update(width=1), "not both"),
        (lambda r: r.update(benchmark=7), "must be a string"),
        (lambda r: r.pop("benchmark"), "width and height"),
    ],
)
def test_bad_circle_records_fail_closed(mutate, fragment: str) -> None:
    record = {
        "schema": CIRCLE_PACKING_SCHEMA,
        "version": GEOMETRY_VERSION,
        "benchmark": "circle_packing_square_n26",
        "circles": [[0.5, 0.5, 0.5]],
    }
    mutate(record)
    result = verify_circle_packing_record(record)
    assert not result.valid
    assert fragment in result.issues[0]
    assert not verify_circle_packing_record([1, 2]).valid


# ---------------------------------------------------------------- kissing


def test_d11_root_seed_is_valid_and_below_targets() -> None:
    seed = root_system_kissing(11)
    result = verify_kissing_benchmark("kissing_number_d11", seed)
    assert result.valid, result.issues
    assert result.count == 220
    benchmark = KISSING_BENCHMARKS["kissing_number_d11"]
    assert result.count < benchmark.prior_best_count < benchmark.alphaevolve_count
    assert "not reproduced" in benchmark.reference


def test_cross_polytope_seed_is_valid() -> None:
    result = verify_kissing_configuration(cross_polytope_kissing(11))
    assert result.valid
    assert result.count == 22
    assert result.dimension == 11


def test_known_optimal_configurations_pass() -> None:
    # D3 roots: the 12-sphere cuboctahedral configuration in R^3.
    assert verify_kissing_configuration(root_system_kissing(3)).count == 12
    assert verify_kissing_configuration(root_system_kissing(3)).valid
    e8 = verify_kissing_configuration(e8_roots_scaled())
    assert e8.valid, e8.issues
    assert e8.count == 240


def test_mixed_norms_use_the_exact_angle_criterion() -> None:
    # 45 and ~54.7 degree pairs fail; exactly 60 degrees with unequal norms passes.
    assert verify_kissing_configuration([[2, 0], [1, "1"]]).valid is False
    assert verify_kissing_configuration([[2, 0, 0], [3, 3, 3]]).valid is False
    assert verify_kissing_configuration([[4, 0, 0, 0], [1, 1, 1, 1]]).valid
    assert verify_kissing_configuration([[2, 0], [Fraction(1, 2), "1/2"]]).valid is False


def test_extra_point_too_close_is_rejected() -> None:
    seed = root_system_kissing(11)
    crowded = seed + [[2, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0]]
    result = verify_kissing_benchmark("kissing_number_d11", crowded)
    assert not result.valid
    assert result.conflicting_pairs > 0
    assert result.first_conflict is not None and result.first_conflict[1] == 220
    assert result.score is None


def test_duplicate_and_parallel_points_are_rejected() -> None:
    seed = cross_polytope_kissing(4)
    assert not verify_kissing_configuration(seed + [seed[0]]).valid
    assert not verify_kissing_configuration(seed + [[3, 0, 0, 0]]).valid


@pytest.mark.parametrize(
    "points, dimension, fragment",
    [
        ([], None, "point count"),
        ("abc", None, "coordinate lists"),
        ([[0, 0, 0]], None, "zero vector"),
        ([[1.0, 0.0]], None, "float"),
        ([[True, 0]], None, "boolean"),
        ([[1, 0], [1, 0, 0]], None, "expected 2"),
        ([[1, 0]], 3, "expected 3"),
        ([[1, 0]], 0, "dimension"),
        ([[1] * 33], None, "dimension"),
        ([[1, "1/0"]], None, "zero denominator"),
        ([[1, "x"]], None, "exact rational"),
        ([5], None, "coordinate list"),
    ],
)
def test_malformed_kissing_input_fails_closed(points, dimension, fragment: str) -> None:
    result = verify_kissing_configuration(points, dimension)
    assert not result.valid
    assert fragment in result.issues[0]


def test_wrong_dimension_for_benchmark_is_rejected() -> None:
    result = verify_kissing_benchmark("kissing_number_d11", root_system_kissing(10))
    assert not result.valid
    assert "expected 11" in result.issues[0]
    assert not verify_kissing_benchmark("nope", root_system_kissing(3)).valid


def test_kissing_record_round_trips_through_json() -> None:
    record = {
        "schema": KISSING_SCHEMA,
        "version": GEOMETRY_VERSION,
        "benchmark": "kissing_number_d11",
        "points": root_system_kissing(11),
    }
    result = verify_kissing_record(json.loads(json.dumps(record)))
    assert result.valid
    assert json.loads(json.dumps(result.to_record()))["score"] == 220

    explicit = {"schema": KISSING_SCHEMA, "version": 1, "dimension": 8,
                "points": e8_roots_scaled()}
    assert verify_kissing_record(explicit).count == 240
    for bad in (
        {**record, "dimension": 11},
        {**record, "benchmark": 3},
        {k: v for k, v in record.items() if k != "benchmark"},
        {**record, "schema": "x"},
        {**record, "junk": 1},
        "record",
    ):
        assert not verify_kissing_record(bad).valid


def test_verification_is_deterministic() -> None:
    seed = grid_circle_packing(26)
    first = verify_circle_packing(seed, tolerance=1e-9).to_record()
    assert all(verify_circle_packing(seed, tolerance=1e-9).to_record() == first for _ in range(3))
    k = root_system_kissing(11)
    assert verify_kissing_configuration(k) == verify_kissing_configuration(list(k))


def test_seed_constructors_reject_bad_arguments() -> None:
    for bad in (0, True, 2.0, gv.MAX_CIRCLES + 1):
        with pytest.raises(ValueError):
            grid_circle_packing(bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        grid_circle_packing(3, width=0)
    with pytest.raises(ValueError):
        cross_polytope_kissing(0)
    with pytest.raises(ValueError):
        root_system_kissing(1)


def test_verifier_imports_no_search_code() -> None:
    tree = ast.parse(Path(gv.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported <= {"__future__", "dataclasses", "fractions", "math", "re", "typing"}
