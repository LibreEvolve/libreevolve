"""Offline checks for row-bound Appendix B construction dispatch."""

from fractions import Fraction
from itertools import product

import numpy as np
import pytest

from libreevolve.problems.benchmarks.appendix_b_registry import load_appendix_b_registry
from libreevolve.problems.benchmarks.appendix_b_validators import (
    CircleWitness,
    DistanceRatioWitness,
    HeilbronnWitness,
    KissingWitness,
    coverage,
    verify_witness,
)
from libreevolve.problems.benchmarks.combinatorial_geometry import (
    baseline_heilbronn,
    verify_distance_ratio,
)
from libreevolve.problems.benchmarks.geometry_validators import (
    cross_polytope_kissing,
    grid_circle_packing,
)


def test_exhaustive_coverage_and_shortfall():
    registry = load_appendix_b_registry()
    report = coverage()
    assert (report.requested, report.rows, report.families, report.shortfall) == (19, 17, 13, 2)
    assert report.registry_digest == registry.digest
    assert set(report.supported_ids) == {
        "b8_n16_d2_ratio_sq", "b8_n14_d3_ratio_sq",
        "b9_n11_min_area", "b10_n13_min_area", "b10_n14_min_area",
        "b11_d11_lower", "b12_n26_sum_radii", "b12_n32_sum_radii",
    }
    assert set(report.supported_ids).isdisjoint(report.pending_ids)
    assert set(report.supported_ids) | set(report.pending_ids) == {r.row_id for r in registry.rows()}
    for row in registry.rows():
        result = verify_witness(row.row_id, None)
        assert result.status == "pending_evidence"
        assert result.value is None


@pytest.mark.parametrize("row_id", coverage().pending_ids)
def test_unsupported_witness_and_paper_values_are_pending(row_id):
    row = load_appendix_b_registry().row(row_id)
    result = verify_witness(row_id, row.reported.value)
    assert result.status == "pending_evidence" and result.value is None


def test_unknown_id_and_paper_value_are_not_verified():
    assert verify_witness("missing", None).status == "unknown_row"
    assert verify_witness("b12_n26_sum_radii", "2.635").status == "invalid_witness"
    assert verify_witness("b11_d11_lower", 593).status == "invalid_witness"


@pytest.mark.parametrize("row_id,points,expected", [
    # Square grid: squared distances range from 1 to 18.
    ("b8_n16_d2_ratio_sq", list(product(range(4), repeat=2)), Fraction(18)),
    # Cube corners plus six axis points: nearest corner-axis distance squared
    # is 3; opposite axis points are 4 units apart.
    ("b8_n14_d3_ratio_sq", list(product((-1, 1), repeat=3)) + [
        (2, 0, 0), (-2, 0, 0), (0, 2, 0), (0, -2, 0), (0, 0, 2), (0, 0, -2),
    ], Fraction(16, 3)),
])
def test_distance_ratio_checks_coordinates_not_paper_values(
    row_id: str, points: list[tuple[int, ...]], expected: Fraction,
) -> None:
    row = load_appendix_b_registry().row(row_id)
    result = verify_witness(row_id, DistanceRatioWitness(points))
    assert result.status == "valid_witness" and result.value == expected
    assert verify_witness(row_id, row.reported.value).status == "invalid_witness"

    # Both controls miss the rounded targets. A valid construction is not
    # evidence for either target, even when the count and dimension match.
    params = dict(row.parameters)
    assert verify_distance_ratio(points, claimed_bound=expected, **params).valid
    for target in (row.prior, row.reported):
        checked = verify_distance_ratio(points, claimed_bound=target.value, **params)
        assert not checked.valid and checked.exact_value == expected
        assert checked.claimed_bound == Fraction(target.value)
    for bad in (points[:-1], [p + (0,) for p in points], points[:-1] + [points[0]]):
        invalid = verify_witness(row_id, DistanceRatioWitness(bad))
        assert invalid.status == "invalid_witness" and invalid.value is None


def test_distance_ratio_scales_numpy_backed_fraction_exactly() -> None:
    row_id = "b8_n16_d2_ratio_sq"
    points = [(0, Fraction(i, 4)) for i in range(15)]
    y = Fraction(15, 4)
    native = verify_witness(row_id, DistanceRatioWitness([*points, (2**62, y)]))
    fixed_width = Fraction(np.int64(2**62))
    result = verify_witness(row_id, DistanceRatioWitness([*points, (fixed_width, y)]))

    # Scaling by four gives a farthest offset of (2**64, 15) and unit minimum.
    assert native.status == "valid_witness" and native.value == 2**128 + 225
    assert result == native


@pytest.mark.parametrize("row_id,n,domain", [
    ("b9_n11_min_area", 11, "triangle"),
    ("b10_n13_min_area", 13, "convex_hull"),
    ("b10_n14_min_area", 14, "convex_hull"),
])
def test_heilbronn_baselines_and_wrong_count(row_id, n, domain):
    result = verify_witness(row_id, HeilbronnWitness(baseline_heilbronn(n, domain)))
    assert result.status == "valid_witness" and result.value > 0
    assert verify_witness(row_id, HeilbronnWitness(baseline_heilbronn(n + 1, domain))).status == "invalid_witness"


def test_domain_and_malformed_construction_are_rejected():
    points = baseline_heilbronn(11, "triangle")
    points[0] = (2, 2)
    assert verify_witness("b9_n11_min_area", HeilbronnWitness(points)).status == "invalid_witness"
    assert verify_witness("b9_n11_min_area", HeilbronnWitness([[0]])).status == "invalid_witness"
    assert verify_witness("b9_n11_min_area", CircleWitness(grid_circle_packing(11))).status == "invalid_witness"


def test_heilbronn_out_of_domain_numeric_overflow_is_rejected():
    points = [(i * 1e160, i * i * 1e160) for i in range(11)]
    result = verify_witness("b9_n11_min_area", HeilbronnWitness(points))
    assert result.status == "invalid_witness"
    assert result.value is None
    assert result.issues and "overflow" in result.issues[0].lower()


@pytest.mark.parametrize("row_id,witness", [
    ("b11_d11_lower", KissingWitness([range(10**30)])),
    ("b12_n26_sum_radii", CircleWitness(range(10**30))),
    ("b12_n32_sum_radii", CircleWitness(range(10**30))),
])
def test_oversized_sequences_are_rejected(row_id, witness):
    result = verify_witness(row_id, witness)
    assert result.status == "invalid_witness"
    assert result.value is None
    assert result.issues and "overflow" in result.issues[0].lower()


def test_circle_counts_and_strict_square():
    for n, other in ((26, 32), (32, 26)):
        row = f"b12_n{n}_sum_radii"
        result = verify_witness(row, CircleWitness(grid_circle_packing(n)))
        assert result.status == "valid_witness" and result.value > 0
        assert verify_witness(row, CircleWitness(grid_circle_packing(other))).status == "invalid_witness"
        assert verify_witness(row, CircleWitness(grid_circle_packing(n, width=2))).status == "invalid_witness"


@pytest.mark.parametrize("n", [26, 32])
def test_circle_rows_preserve_exact_sum_and_reject_tiny_overlaps(n: int) -> None:
    from fractions import Fraction

    row = f"b12_n{n}_sum_radii"
    # A line of tangent circles. Vary one interior radius by less than a float ulp.
    radius = Fraction(1, 80)
    delta = Fraction(1, 10**30)
    circles = [((2 * i + 1) * radius, Fraction(1, 2), radius) for i in range(n)]
    x, y, _ = circles[1]
    circles[1] = (x, y, radius - delta)
    valid = verify_witness(row, CircleWitness(circles))
    assert valid.status == "valid_witness"
    assert valid.value == n * radius - delta

    circles[1] = (x, y, radius + delta)
    invalid = verify_witness(row, CircleWitness(circles))
    assert invalid.status == "invalid_witness" and invalid.value is None
    assert any("overlap" in issue for issue in invalid.issues)


def test_kissing_dimension_and_count_is_computed():
    row = "b11_d11_lower"
    result = verify_witness(row, KissingWitness(cross_polytope_kissing(11)))
    assert result.status == "valid_witness" and result.value == 22
    assert verify_witness(row, KissingWitness(cross_polytope_kissing(10))).status == "invalid_witness"
    duplicate = cross_polytope_kissing(11)
    duplicate[1] = duplicate[0]
    assert verify_witness(row, KissingWitness(duplicate)).status == "invalid_witness"


def _guarded_items(item, limit):
    for _ in range(limit):
        yield item
    pytest.fail("read past the first excess item")


@pytest.mark.parametrize("row_id,n,d", [("b8_n16_d2_ratio_sq", 16, 2), ("b8_n14_d3_ratio_sq", 14, 3)])
def test_distance_ratio_bounds_iterable_reads(row_id: str, n: int, d: int) -> None:
    oversized = DistanceRatioWitness(_guarded_items((0,) * d, n + 1))
    result = verify_witness(row_id, oversized)
    assert result.status == "invalid_witness" and result.value is None
    assert any(f"at most {n} points" in issue for issue in result.issues)


@pytest.mark.parametrize("points", [
    _guarded_items((0, 0), 12),
    [_guarded_items(0, 3)] + [(0, 0)] * 10,
])
def test_heilbronn_bounds_iterable_reads(points):
    result = verify_witness("b9_n11_min_area", HeilbronnWitness(points))
    assert result.status == "invalid_witness"
    assert result.value is None and result.issues


@pytest.mark.parametrize("shape", [(12, 2), (11, 3), (11, 2, 100), (3,)])
def test_heilbronn_checks_shape_before_conversion(shape):
    class GuardedArray:
        def __init__(self, shape):
            self.shape = shape

        def tolist(self):
            pytest.fail("converted oversized array")

    points = GuardedArray(shape)
    if len(shape) == 1:
        points = [points] + [(0, 0)] * 10
    result = verify_witness("b9_n11_min_area", HeilbronnWitness(points))
    assert result.status == "invalid_witness"
    assert result.value is None and result.issues


def test_heilbronn_numpy_and_iterator_values_agree():
    import numpy as np

    points = baseline_heilbronn(11, "triangle")
    expected = verify_witness("b9_n11_min_area", HeilbronnWitness(points))
    for data in (np.array(points), (iter(row) for row in points)):
        assert verify_witness("b9_n11_min_area", HeilbronnWitness(data)) == expected


@pytest.mark.parametrize("points", [
    zip(range(11), range(10), strict=True),
    [zip(range(2), range(1), strict=True)] + [(0, 0)] * 10,
])
def test_heilbronn_mismatched_columns(points):
    result = verify_witness("b9_n11_min_area", HeilbronnWitness(points))
    assert result.status == "invalid_witness"
    assert result.value is None and result.issues
