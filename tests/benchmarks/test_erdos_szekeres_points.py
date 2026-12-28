"""Offline tests for exact, bounded point-configuration verification."""
from itertools import permutations
import importlib.util
from pathlib import Path
from typing import get_type_hints, is_typeddict

import pytest

from libreevolve.problems.examples.erdos_szekeres_points.validate import (
    MAX_COORDINATE, MAX_POINTS, verify_points,
)

SQUARE = [(0, 0), (6, 0), (6, 6), (0, 6)]
CONCAVE = [(0, 0), (8, 0), (0, 8), (1, 2)]
PENTAGON = [(0, 0), (6, 0), (9, 4), (4, 9), (-2, 5)]
HEXAGON = [(0, 0), (5, 0), (9, 3), (8, 8), (3, 10), (-2, 5)]


def test_quadrilaterals_are_order_independent():
    for points in permutations(SQUARE):
        assert not verify_points(points, k=4)["is_valid"]
    for points in permutations(CONCAVE):
        assert verify_points(points, k=4)["is_valid"]


def test_pentagon_empty_and_nonempty_modes():
    assert not verify_points(PENTAGON, k=5, empty_only=True)["is_valid"]
    points = PENTAGON + [(3, 3)]
    assert verify_points(points, k=5, empty_only=True)["is_valid"]
    result = verify_points(points, k=5)
    assert not result["is_valid"] and len(result["witness"]) == 5
    assert not verify_points(points[::-1], k=5)["is_valid"]


def test_six_vertices_and_shuffling():
    assert not verify_points(HEXAGON, k=6)["is_valid"]
    assert not verify_points(HEXAGON[::2] + HEXAGON[1::2], k=6)["is_valid"]
    assert verify_points(CONCAVE, k=6)["is_valid"]


@pytest.mark.parametrize("points,reason", [
    ([(0, 0), (0, 0)], "duplicate"),
    ([(0, 0), (1, 1), (2, 2)], "collinear"),
    ([(0, 0), (1.0, 2)], "integer"),
    ([(0, 0), (True, 2)], "integer"),
    ([(0, 0), (1,)], "coordinate"),
    ([(0, MAX_COORDINATE + 1)], "coordinate bound"),
    ([(0, 0)] * (MAX_POINTS + 1), "point limit"),
    ("invalid", "points"),
])
def test_bad_points(points, reason):
    result = verify_points(points)
    assert not result["is_valid"] and reason in result["reason"]


def test_invalid_options_and_bounded_work():
    for k in (3, 7, True, 5.0):
        assert not verify_points([], k=k)["is_valid"]
    assert not verify_points([], k=6, empty_only=True)["is_valid"]
    assert not verify_points([], empty_only=1)["is_valid"]
    # Valid distinct coordinates, rejected before any triple or subset enumeration.
    points = [(i, i * i) for i in range(MAX_POINTS)]
    assert "work limit" in verify_points(points, k=6)["reason"]


def test_preflight_before_subset_search():
    result = verify_points(PENTAGON + [(0, 0)])
    assert result["reason"] == "duplicate points"
    result = verify_points(PENTAGON + [(3, 0)])
    assert result["reason"] == "collinear triple"


def test_independent_import(tmp_path):
    source = Path(__file__).parents[2] / "libreevolve/problems/examples/erdos_szekeres_points/validate.py"
    copy = tmp_path / "validate.py"
    copy.write_text(source.read_text())
    spec = importlib.util.spec_from_file_location("isolated_validator", copy)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert not module.verify_points(PENTAGON)["is_valid"]


def test_eight_point_no_pentagon_construction():
    points = [(61, 89), (70, 65), (11, 0), (17, 81),
              (83, 40), (29, 23), (99, 11), (0, 99)]
    for ordering in (points, points[::-1], points[3:] + points[:3]):
        assert verify_points(ordering, k=5)["is_valid"]
        assert verify_points(ordering, k=5, empty_only=True)["is_valid"]


def test_coordinate_limit_inclusive():
    assert verify_points([(-MAX_COORDINATE, 0), (MAX_COORDINATE, 1)])['is_valid']


def test_work_limit_precedes_combinations(monkeypatch):
    from libreevolve.problems.examples.erdos_szekeres_points import validate

    def unexpected(*args):
        raise AssertionError("enumeration began before work limit")

    monkeypatch.setattr(validate, "combinations", unexpected)
    assert "work limit" in validate.verify_points([(i, i * i) for i in range(MAX_POINTS)], k=6)["reason"]


def test_verdict_contract():
    verdict = get_type_hints(verify_points)["return"]
    assert is_typeddict(verdict)
    assert verdict.__required_keys__ == {"is_valid", "reason", "witness"}
    assert get_type_hints(verdict) == {
        "is_valid": bool,
        "reason": str | None,
        "witness": tuple[int, ...] | None,
    }
    assert verify_points(CONCAVE, k=4) == {
        "is_valid": True, "reason": None, "witness": None,
    }
    assert verify_points(SQUARE, k=4) == {
        "is_valid": False, "reason": "convex polygon", "witness": (0, 1, 2, 3),
    }
    assert verify_points([(0, 0)] * 2) == {
        "is_valid": False, "reason": "duplicate points", "witness": None,
    }
