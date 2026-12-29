"""Tests for the exact Heilbronn, spherical-code and polygon-separation verifiers.

All configurations here are simple hand-built or baseline point sets. None of
them reproduces a published bound, and no test claims one.
"""
from __future__ import annotations

import ast
from fractions import Fraction
import json
import math
from pathlib import Path

import pytest

from libreevolve.problems.benchmarks import combinatorial_geometry as cg
from libreevolve.problems.benchmarks.combinatorial_geometry import (
    HEILBRONN_INSTANCES,
    REFERENCE_VALUES,
    UNIT_SQUARE,
    baseline_heilbronn,
    baseline_polygon_points,
    baseline_spherical_code,
    construction_record,
    convex_hull,
    polygon_area,
    verify_construction_record,
    verify_heilbronn,
    verify_polygon_separation,
    verify_spherical_code,
)

F = Fraction
SQUARE_CORNERS = [(0, 0), (1, 0), (1, 1), (0, 1)]


# --- Heilbronn ---------------------------------------------------------------


def test_square_corners_have_min_area_one_half() -> None:
    result = verify_heilbronn(SQUARE_CORNERS, "square", n=4)
    assert result.valid, result.issues
    assert result.exact_value == F(1, 2)
    assert result.approx_value == 0.5
    assert len(result.witness) == 3


def test_triangle_domain_normalizes_by_domain_area() -> None:
    # Vertices of the unit triangle: the only triangle has area 1/2 = domain area.
    result = verify_heilbronn([(0, 0), (1, 0), (0, 1)], "triangle")
    assert result.valid, result.issues
    assert result.exact_value == 1


def test_triangle_with_interior_point() -> None:
    points = [(0, 0), (1, 0), (0, 1), (F(1, 3), F(1, 3))]
    result = verify_heilbronn(points, "triangle")
    assert result.valid
    # Each sub-triangle with the centroid has area 1/6; domain area 1/2.
    assert result.exact_value == F(1, 3)


def test_convex_hull_domain_is_scale_invariant() -> None:
    small = [(0, 0), (1, 0), (1, 1), (0, 1), (F(1, 2), F(1, 3))]
    big = [(7 * x, 7 * y) for x, y in small]
    a = verify_heilbronn(small, "convex_hull")
    b = verify_heilbronn(big, "convex_hull")
    assert a.valid and b.valid
    # (0,0), (1,1), (1/2,1/3) spans area 1/12; the hull is the unit square.
    assert a.exact_value == b.exact_value == F(1, 12)


def test_collinear_triple_is_rejected_as_degenerate() -> None:
    points = [(0, 0), (F(1, 2), F(1, 2)), (1, 1), (1, 0)]
    result = verify_heilbronn(points, "square")
    assert not result.valid
    assert result.exact_value == 0
    assert sorted(result.witness) == [0, 1, 2]
    assert any("collinear" in issue for issue in result.issues)


def test_nearly_collinear_floats_are_not_rounded_to_degenerate() -> None:
    # 0.1 + 0.2 != 0.3 in binary; the exact float values are not collinear.
    points = [(0.0, 0.0), (0.1, 0.1), (0.3, 0.1 + 0.2), (1.0, 0.0)]
    result = verify_heilbronn(points, "square")
    assert result.valid, result.issues
    assert result.exact_value is not None and 0 < result.exact_value < F(1, 10**15)


def test_repeated_point_is_rejected() -> None:
    result = verify_heilbronn([(0, 0), (1, 0), (0, 1), (0, 0)], "square")
    assert not result.valid
    assert result.witness == (0, 3)
    assert any("coincide" in issue for issue in result.issues)


def test_all_collinear_convex_hull_is_degenerate() -> None:
    result = verify_heilbronn([(0, 0), (1, 1), (2, 2)], "convex_hull")
    assert not result.valid
    assert any("zero area" in issue for issue in result.issues)


@pytest.mark.parametrize(
    "point, domain",
    [
        ((F(-1, 10**9), F(1, 2)), "square"),
        ((F(1, 2), F(1) + F(1, 10**12)), "square"),
        ((F(1, 2), F(1, 2) + F(1, 10**12)), "triangle"),
        ((F(3, 4), F(3, 4)), "triangle"),
    ],
)
def test_out_of_domain_point_is_rejected(point: tuple[Fraction, Fraction], domain: str) -> None:
    points = [(0, 0), (1, 0), (0, 1), point]
    result = verify_heilbronn(points, domain)  # type: ignore[arg-type]
    assert not result.valid
    assert any("points[3] is outside" in issue for issue in result.issues)


def test_containment_tolerance_is_explicit_distance() -> None:
    eps = F(1, 10**12)
    points = [(0, 0), (1, 0), (0, 1), (F(1, 2), F(1, 2) + eps)]
    assert not verify_heilbronn(points, "triangle").valid
    # Distance outside x + y <= 1 is eps / sqrt(2).
    assert verify_heilbronn(points, "triangle", containment_tolerance=eps).valid
    assert not verify_heilbronn(points, "triangle", containment_tolerance=eps / 2).valid


def test_boundary_points_are_in_domain() -> None:
    points = [(0, 0), (1, 0), (0, 1), (F(1, 2), F(1, 2))]
    result = verify_heilbronn(points, "triangle")
    # (1/2, 1/2) is on the hypotenuse, so it is collinear with (1,0),(0,1).
    assert not result.valid
    assert all("outside" not in issue for issue in result.issues)


def test_claimed_bound_is_checked_exactly() -> None:
    assert verify_heilbronn(SQUARE_CORNERS, "square", claimed_bound="1/2").valid
    result = verify_heilbronn(SQUARE_CORNERS, "square", claimed_bound=F(1, 2) + F(1, 10**30))
    assert not result.valid
    assert result.exact_value == F(1, 2)


@pytest.mark.parametrize(
    "points, message",
    [
        ([(0, 0), (1, 0)], "at least 3"),
        ([(0, 0), (1, 0), (0, 1, 2)], "expected 2"),
        ([(0, 0), (1, 0), (0, float("nan"))], "not finite"),
        ([(0, 0), (1, 0), (0, float("inf"))], "not finite"),
        ([(0, 0), (1, 0), (0, True)], "booleans"),
        ([(0, 0), (1, 0), (0, "1e-3")], "exact rational"),
        ([(0, 0), (1, 0), (0, None)], "unsupported"),
        ("not points", "sequence"),
        ([(0, 0)] * (cg.MAX_HEILBRONN_POINTS + 1), "at most"),
    ],
)
def test_malformed_heilbronn_input_fails_closed(points: object, message: str) -> None:
    result = verify_heilbronn(points, "square")
    assert not result.valid
    assert any(message in issue for issue in result.issues), result.issues


def test_wrong_size_and_unknown_domain() -> None:
    result = verify_heilbronn(SQUARE_CORNERS, "square", n=11)
    assert not result.valid and "expected 11 points, got 4" in result.issues
    bad = verify_heilbronn(SQUARE_CORNERS, "disk")  # type: ignore[arg-type]
    assert not bad.valid and bad.domain == "disk"


def test_accepts_numpy_arrays_exactly() -> None:
    np = pytest.importorskip("numpy")
    result = verify_heilbronn(np.array(SQUARE_CORNERS, dtype=np.float64), "square")
    assert result.valid and result.exact_value == F(1, 2)


@pytest.mark.parametrize("instance", HEILBRONN_INSTANCES, ids=lambda i: i.name)
def test_baselines_are_valid_for_every_instance(instance: cg.HeilbronnInstance) -> None:
    points = baseline_heilbronn(instance.n, instance.domain)
    result = verify_heilbronn(points, instance.domain, n=instance.n)
    assert result.valid, result.issues
    assert result.exact_value is not None and result.exact_value > 0


@pytest.mark.parametrize("n,domain", [(11, "triangle"), (13, "convex_hull"), (14, "convex_hull")])
def test_heilbronn_target_minimum_is_the_last_triple(n: int, domain: cg.HeilbronnDomain) -> None:
    # On y=(1-x)^2 twice the area is the product of the three x differences.
    # Only the last three points have two consecutive unit gaps before scaling.
    scale = 2 * (n - 2)
    xs = [F(i, scale) for i in (*range(0, scale, 2), scale - 1, scale)]
    points = [(x, (1 - x) ** 2) for x in xs]
    # All points are on the hull. Sum the trapezoids between the curve's
    # chords and the line x+y=1 independently of the verifier's hull routine.
    gaps = [1 - x - y for x, y in points]
    area = F(1, 2) if domain == "triangle" else sum(
        (xs[i + 1] - xs[i]) * (gaps[i] + gaps[i + 1]) / 2 for i in range(n - 1)
    )
    expected = F(1, scale**3) / area
    result = verify_heilbronn(points, domain, n=n, claimed_bound=expected)
    assert result.valid, result.issues
    assert result.witness == (n - 3, n - 2, n - 1)
    assert result.exact_value == expected
    assert not verify_heilbronn(points, domain, n=n, claimed_bound=expected + F(1, 10**30)).valid


def test_instances_cover_n_11_to_14_for_each_domain() -> None:
    assert {(i.domain, i.n) for i in HEILBRONN_INSTANCES} == {
        (d, n) for d in cg.HEILBRONN_DOMAINS for n in range(11, 15)
    }


def test_baselines_are_far_from_reference_values() -> None:
    # Baselines are simple controls, never presented as published results.
    for ref in REFERENCE_VALUES:
        assert ref.reproduced is False
        value = verify_heilbronn(baseline_heilbronn(ref.n, ref.domain), ref.domain).exact_value  # type: ignore[arg-type]
        assert value is not None and value < F(1, 100)


def test_baseline_rejects_bad_arguments() -> None:
    with pytest.raises(ValueError):
        baseline_heilbronn(2, "square")
    with pytest.raises(ValueError):
        baseline_heilbronn(5, "disk")  # type: ignore[arg-type]


def test_convex_hull_and_area_helpers() -> None:
    pts = [(F(x), F(y)) for x, y in [(0, 0), (2, 0), (1, 1), (2, 2), (0, 2), (1, 0)]]
    hull = convex_hull(pts)
    assert hull == [(0, 0), (2, 0), (2, 2), (0, 2)]
    assert polygon_area(hull) == 4
    assert polygon_area(hull[::-1]) == -4


# --- spherical codes ---------------------------------------------------------


def test_octahedron_is_a_valid_spherical_code() -> None:
    points = [(1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1)]
    result = verify_spherical_code(points, 3, n=6, claimed_bound=0)
    assert result.valid, result.issues
    assert result.exact_value == 0
    assert result.approx_value == pytest.approx(90.0)


def test_square_on_circle_claims() -> None:
    points = [(1, 0), (0, 1), (-1, 0), (0, -1)]
    assert verify_spherical_code(points, 2, claimed_bound=0).valid
    result = verify_spherical_code(points, 2, claimed_bound=F(-1, 10**20))
    assert not result.valid
    assert any("exceeds claimed_bound" in issue for issue in result.issues)


def test_negative_claim_compares_signed_squares() -> None:
    # An antipodal pair has cosine exactly -1, so claims below -1 are impossible
    # and the claim -1 is met with equality.
    points = [(1, 0), (-1, 0)]
    assert verify_spherical_code(points, 2, claimed_bound=-1).valid
    result = verify_spherical_code(points, 2)
    assert result.exact_value == -1
    assert result.approx_value == pytest.approx(180.0)


def test_float_points_within_norm_tolerance() -> None:
    s = math.sqrt(0.5)
    points = [(s, s), (-s, s), (-s, -s), (s, -s)]
    result = verify_spherical_code(points, 2)
    assert result.valid, result.issues
    assert result.approx_value == pytest.approx(90.0)
    # Exact value is the signed squared cosine of the actual float vectors.
    assert abs(result.exact_value) < F(1, 10**30)  # type: ignore[arg-type]


def test_off_sphere_and_zero_vectors_are_rejected() -> None:
    result = verify_spherical_code([(1, 0, 0), (0, 2, 0), (0, 0, 0)], 3)
    assert not result.valid
    assert any("points[1] is off the unit sphere" in i for i in result.issues)
    assert any("points[2] is the zero vector" in i for i in result.issues)


def test_norm_tolerance_is_explicit() -> None:
    near = (F(1) + F(1, 10**6), F(0))
    points = [near, (0, 1)]
    assert not verify_spherical_code(points, 2).valid
    assert verify_spherical_code(points, 2, norm_tolerance=F(1, 10**5)).valid


def test_duplicate_direction_is_degenerate() -> None:
    result = verify_spherical_code([(1, 0, 0), (0, 1, 0), (1, 0, 0)], 3)
    assert not result.valid
    assert result.exact_value == 1
    assert result.witness == (0, 2)


@pytest.mark.parametrize(
    "points, dimension, kwargs, message",
    [
        ([(1, 0)], 2, {}, "at least 2"),
        ([(1, 0), (0, 1)], 1, {}, "dimension"),
        ([(1, 0), (0, 1)], True, {}, "dimension"),
        ([(1, 0), (0, 1, 0)], 2, {}, "expected 2"),
        ([(1, 0), (0, 1)], 2, {"claimed_bound": 2}, "[-1, 1]"),
        ([(1, 0), (0, 1)], 2, {"norm_tolerance": -1}, "non-negative"),
        ([(1, 0), (0, 1)], 2, {"n": 3}, "expected 3 points"),
    ],
)
def test_malformed_spherical_input_fails_closed(
    points: object, dimension: object, kwargs: dict, message: str
) -> None:
    result = verify_spherical_code(points, dimension, **kwargs)  # type: ignore[arg-type]
    assert not result.valid
    assert any(message in issue for issue in result.issues), result.issues


@pytest.mark.parametrize("n, dimension", [(2, 2), (5, 2), (12, 3), (24, 4), (64, 8)])
def test_spherical_baseline_is_exact_and_valid(n: int, dimension: int) -> None:
    points = baseline_spherical_code(n, dimension)
    for point in points:
        assert sum(c * c for c in point) == 1
    result = verify_spherical_code(points, dimension, n=n, norm_tolerance=0)
    assert result.valid, result.issues
    assert result.approx_value == pytest.approx(360.0 / n if n > 2 else 180.0, rel=1e-3)


# --- polygon separation ------------------------------------------------------


def test_square_grid_separation() -> None:
    points = baseline_polygon_points(9)
    result = verify_polygon_separation(points, n=9, claimed_bound=F(1, 4))
    assert result.valid, result.issues
    assert result.exact_value == F(1, 4)
    assert result.approx_value == pytest.approx(0.5)


def test_custom_polygon_and_orientation() -> None:
    hexagon_cw = [(2, 0), (1, -2), (-1, -2), (-2, 0), (-1, 2), (1, 2)]
    points = baseline_polygon_points(7, hexagon_cw)
    result = verify_polygon_separation(points, hexagon_cw, n=7)
    assert result.valid, result.issues


def test_point_outside_polygon_is_rejected() -> None:
    result = verify_polygon_separation([(0, 0), (F(1, 2), F(-1, 10**9))])
    assert not result.valid
    assert any("points[1] is outside edge 0" in i for i in result.issues)
    tolerant = verify_polygon_separation(
        [(0, 0), (F(1, 2), F(-1, 10**9))], containment_tolerance=F(1, 10**9)
    )
    assert tolerant.valid


def test_coincident_points_are_degenerate() -> None:
    result = verify_polygon_separation([(0, 0), (1, 1), (0, 0)])
    assert not result.valid
    assert result.exact_value == 0
    assert result.witness == (0, 2)


@pytest.mark.parametrize(
    "polygon, message",
    [
        ([(0, 0), (1, 0)], "at least 3"),
        ([(0, 0), (1, 0), (1, 0), (0, 1)], "repeated vertex"),
        ([(0, 0), (1, 0), (2, 0), (0, 1)], "strictly convex"),
        ([(0, 0), (2, 0), (1, 1), (2, 2), (0, 2)], "strictly convex"),
        # A pentagram winds twice but every turn is a left turn.
        ([(0, 10), (6, -8), (-10, 3), (10, 3), (-6, -8)], "not simple"),
    ],
)
def test_invalid_polygons_fail_closed(polygon: list, message: str) -> None:
    result = verify_polygon_separation([(0, 0), (1, 1)], polygon)
    assert not result.valid
    assert any(message in issue for issue in result.issues), result.issues


def test_polygon_claim_below_exact_value_fails() -> None:
    result = verify_polygon_separation(SQUARE_CORNERS, claimed_bound="1.000001")
    assert not result.valid
    assert result.exact_value == 1


# --- records and determinism -------------------------------------------------


def test_records_round_trip_through_json() -> None:
    cases = [
        construction_record("heilbronn", baseline_heilbronn(11, "triangle"), domain="triangle"),
        construction_record(
            "spherical_code", baseline_spherical_code(12, 3), dimension=3, norm_tolerance=0
        ),
        construction_record(
            "polygon_separation", baseline_polygon_points(5), polygon=UNIT_SQUARE,
            claimed_bound=F(1, 4),
        ),
    ]
    for record in cases:
        loaded = json.loads(json.dumps(record))
        result = verify_construction_record(loaded)
        assert result.valid, result.issues
        summary = json.loads(json.dumps(result.to_record()))
        assert summary["schema"] == cg.VERIFICATION_SCHEMA
        assert F(summary["exact_value"]) == result.exact_value


def test_verification_is_deterministic() -> None:
    record = construction_record("heilbronn", baseline_heilbronn(13, "convex_hull"), domain="convex_hull")
    first = json.dumps(verify_construction_record(record).to_record(), sort_keys=True)
    second = json.dumps(verify_construction_record(record).to_record(), sort_keys=True)
    assert first == second


@pytest.mark.parametrize(
    "record, message",
    [
        ([], "mapping"),
        ({"schema": "other"}, "schema"),
        ({"schema": cg.CONSTRUCTION_SCHEMA, "version": 2}, "version"),
        ({"schema": cg.CONSTRUCTION_SCHEMA, "version": 1, "problem": "kissing"}, "problem"),
        ({"schema": cg.CONSTRUCTION_SCHEMA, "version": 1, "problem": "heilbronn", "n": -1}, "n must"),
        ({"schema": cg.CONSTRUCTION_SCHEMA, "version": 1, "problem": "heilbronn", "domain": "square"}, "sequence"),
    ],
)
def test_malformed_records_fail_closed(record: object, message: str) -> None:
    result = verify_construction_record(record)  # type: ignore[arg-type]
    assert not result.valid
    assert any(message in issue for issue in result.issues), result.issues


def test_module_imports_no_search_or_llm_code() -> None:
    source = Path(cg.__file__).read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    assert not any(name.startswith("libreevolve") for name in imported), imported


# --- maximum/minimum distance ratio -----------------------------------------


def test_distance_ratio_exact_extremes_ties_and_claim() -> None:
    points = [(0, 0), (1, 0), (0, 1), (1, 1), (3, 0)]
    result = cg.verify_distance_ratio(points, 2, n=5, claimed_bound=10)
    assert result.valid, result.issues
    assert result.exact_value == 10
    assert result.witness == (0, 1)
    assert result.max_witness == (2, 4)
    assert result.to_record()["max_witness"] == [2, 4]
    assert not cg.verify_distance_ratio(points, 2, claimed_bound=F(10) - F(1, 10**30)).valid



def test_distance_ratio_rational_coordinates_and_tied_extremes() -> None:
    points = [("1/3", "0"), ("5/6", "0"), ("5/6", "1/2"), ("1/3", "1/2")]
    result = cg.verify_distance_ratio(points, 2, claimed_bound="2")
    assert result.valid and result.exact_value == 2
    assert result.witness == (0, 1)
    assert result.max_witness == (0, 2)


def test_distance_ratio_translation_and_scale_invariance() -> None:
    points = [(0, 0, 0), (1, 0, 0), (0, 2, 0), (0, 0, 3)]
    transformed = [tuple(F(-7, 3) * c + offset for c, offset in zip(p, (4, -2, 9))) for p in points]
    a = cg.verify_distance_ratio(points, 3)
    b = cg.verify_distance_ratio(transformed, 3)
    assert a.valid and b.valid
    assert a.exact_value == b.exact_value == 13
    assert a.witness == b.witness == (0, 1)
    assert a.max_witness == b.max_witness == (2, 3)


@pytest.mark.parametrize("n, dimension", [(16, 2), (14, 3)])
def test_distance_ratio_target_instances_and_records(n: int, dimension: int) -> None:
    points = [(i,) + (0,) * (dimension - 1) for i in range(n)]
    record = construction_record("distance_ratio", points, dimension=dimension, claimed_bound=(n - 1) ** 2)
    result = verify_construction_record(json.loads(json.dumps(record)))
    assert result.valid, result.issues
    assert result.exact_value == (n - 1) ** 2
    assert result.witness == (0, 1)
    assert result.max_witness == (0, n - 1)
    assert not cg.verify_distance_ratio(points[:-1], dimension, n=n).valid


@pytest.mark.parametrize("points, dimension, kwargs, message", [
    ([(0, 0), (0, 0)], 2, {}, "coincide"),
    ([(0, 0), (1, 0, 0)], 2, {}, "expected 2"),
    ([(0, 0), (1, float('inf'))], 2, {}, "not finite"),
    ([(0, 0), (1, float('nan'))], 2, {}, "not finite"),
    ([(0, 0), (1, 0)], 4, {}, "dimension"),
    ([(0, 0), (1, 0)], True, {}, "dimension"),
    ([(0, 0)], 2, {}, "at least 2"),
    ([(0, 0), (1, 0)], 2, {"n": True}, "n must"),
    ([(0, 0), (1, 0)], 2, {"claimed_bound": float('nan')}, "not finite"),
])
def test_distance_ratio_rejects_invalid_input(points: object, dimension: object, kwargs: dict, message: str) -> None:
    result = cg.verify_distance_ratio(points, dimension, **kwargs)
    assert not result.valid
    assert any(message in issue for issue in result.issues), result.issues
    if "coincide" in message:
        assert result.exact_value is None
