"""Range and exactness regressions for polygon separation display values."""
from __future__ import annotations

from fractions import Fraction
import json
import math

import pytest

from libreevolve.problems.benchmarks.combinatorial_geometry import (
    construction_record,
    verify_construction_record,
    verify_polygon_separation,
)

F = Fraction


@pytest.mark.parametrize("scale", [F(10**200), F(1, 10**200)])
def test_scaled_rational_polygon_distance_is_displayed_when_representable(scale: Fraction) -> None:
    polygon = [(0, 0), (scale, 0), (scale, scale), (0, scale)]
    points = [(0, 0), (scale, 0), (scale, scale), (0, scale)]

    result = verify_polygon_separation(points, polygon, claimed_bound=scale * scale)

    assert result.valid, result.issues
    assert result.exact_value == scale * scale
    assert result.approx_value == float(scale)
    assert result.witness == (0, 1)


@pytest.mark.parametrize("reverse", [False, True])
def test_tied_pairs_and_claim_above_exact_minimum_stay_exact(reverse: bool) -> None:
    polygon = [(0, 0), (2, 0), (2, 2), (0, 2)]
    if reverse:
        polygon.reverse()
    points = [(0, 0), (1, 0), (2, 0), (1, 2)]

    exact = verify_polygon_separation(points, polygon, claimed_bound=1)
    too_high = verify_polygon_separation(points, polygon, claimed_bound=F(1) + F(1, 10**100))

    assert exact.valid and exact.exact_value == 1
    assert exact.witness == (0, 1)
    assert exact.approx_value == 1.0
    assert not too_high.valid
    assert too_high.exact_value == 1
    assert too_high.witness == (0, 1)


@pytest.mark.parametrize("scale", [F(10**400), F(1, 10**400)])
def test_unrepresentable_distance_uses_absent_approximation(scale: Fraction) -> None:
    polygon = [(0, 0), (scale, 0), (scale, scale), (0, scale)]
    result = verify_polygon_separation([(0, 0), (scale, 0)], polygon)

    assert result.valid
    assert result.exact_value == scale * scale
    assert result.approx_value is None


@pytest.mark.parametrize("scale", [F(10**60), F(1, 10**60)])
def test_json_construction_and_strict_summary_keep_exact_value(scale: Fraction) -> None:
    polygon = [(0, 0), (scale, 0), (scale, scale), (0, scale)]
    record = construction_record(
        "polygon_separation", [(0, 0), (scale, 0), (scale, scale), (0, scale)], polygon=polygon
    )
    loaded = json.loads(json.dumps(record))

    result = verify_construction_record(loaded)
    summary = result.to_record()
    serialized = json.dumps(summary, allow_nan=False, sort_keys=True)
    decoded = json.loads(serialized)

    assert result.valid, result.issues
    assert F(decoded["exact_value"]) == scale * scale
    assert result.witness == (0, 1)
    assert decoded["approx_value"] is not None and math.isfinite(decoded["approx_value"])
