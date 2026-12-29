"""Offline tests for exact, bounded point-configuration verification."""
from itertools import permutations
import importlib.util
import json
from pathlib import Path
from typing import get_type_hints, is_typeddict

import pytest
from click.testing import CliRunner

from libreevolve.cli import cli
from libreevolve.cli_benchmarks import scaffold_problem
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.examples.erdos_szekeres_points import validate
from libreevolve.problems.examples.erdos_szekeres_points.initial_programs.seed import solve
from libreevolve.problems.examples.erdos_szekeres_points.validate import (
    MAX_COORDINATE, MAX_POINTS, verify_points,
)
from libreevolve.problems.loader import load_problem

BENCHMARK = "erdos_szekeres_points"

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
    points = solve({"k": 5, "empty_only": False})
    assert len(points) == 8
    for ordering in (points, points[::-1], points[3:] + points[:3]):
        assert verify_points(ordering, k=5)["is_valid"]
        assert verify_points(ordering, k=5, empty_only=True)["is_valid"]


def test_coordinate_limit_inclusive():
    assert verify_points([(-MAX_COORDINATE, 0), (MAX_COORDINATE, 1)])['is_valid']


def test_work_limit_precedes_combinations(monkeypatch):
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


def test_reference_scores_all_three_cases_with_their_own_rules():
    cases = validate.reference_cases("")
    assert cases == [{"k": 5, "empty_only": False}, {"k": 5, "empty_only": True},
                     {"k": 6, "empty_only": False}]
    outputs = [solve(cases[0]), PENTAGON + [(3, 3)], PENTAGON]
    assert validate.reference_score("", cases, outputs) == {
        "is_valid": True, "score": 19 / 3, "reason": None,
    }
    assert validate.reference_score("", cases, [outputs[0], PENTAGON, PENTAGON]) == {
        "is_valid": False, "score": 0.0, "reason": "convex polygon",
    }
    assert not validate.reference_score("", cases, outputs[:-1])["is_valid"]
    assert not validate.reference_score("", cases[::-1], outputs)["is_valid"]
    assert not validate.reference_score(
        "", [{"k": 5.0, "empty_only": 0}, *cases[1:]], outputs
    )["is_valid"]


def test_hexagon_search_accepts_sixteen_points_for_checking():
    # An invalid construction at the target size must reach the geometry
    # checks, rather than failing the pre-enumeration work limit.
    result = verify_points([(i, i * i) for i in range(16)], k=6)
    assert result == {"is_valid": False, "reason": "convex polygon", "witness": tuple(range(6))}


@pytest.mark.parametrize(("points", "reason", "witness"), [
    (PENTAGON, "convex polygon", tuple(range(5))),
    ([(0, 0), (1, 1), (2, 2)], "collinear triple", (0, 1, 2)),
    ([], "empty construction", None),
])
def test_training_rejects_invalid_output_against_original_case(points, reason, witness):
    source = f"def solve(case):\n    case.update(k=6, empty_only=False)\n    return {points!r}\n"
    assert validate.evaluate(source) == {
        "is_valid": False, "mean_points": 0.0,
        "outputs": {"reason": reason, "failed_case": 0, "witness": witness},
    }


def test_scaffolded_seed_runs_with_cascade(tmp_path):
    task = tmp_path / BENCHMARK
    report = scaffold_problem(BENCHMARK, task)
    assert report.seed_count == report.evaluator_contracts == 1
    assert (task / "README.md").is_file()
    problem = load_problem(task)
    seed = problem.initial_programs[0]
    assert "# EVOLVE-BLOCK-START" in seed and "# EVOLVE-BLOCK-END" in seed
    result = CascadeEvaluator(problem).evaluate(seed, None)
    assert result.is_valid, result.error
    assert result.metrics["mean_points"] == 8.0


@pytest.mark.parametrize(("candidate", "valid", "accepted", "score"), [
    (None, True, True, 8.0),
    ([(0, 0)], True, False, 1.0),
    (PENTAGON, False, False, 0.0),
])
def test_cli_verifies_validity_and_quality(tmp_path, candidate, valid, accepted, score):
    command = ["benchmark", "verify", BENCHMARK, "--json"]
    if candidate is not None:
        source = tmp_path / "candidate.py"
        source.write_text(f"def solve(case):\n    return {candidate!r}\n", encoding="utf-8")
        command += ["--candidate", str(source)]
    result = CliRunner().invoke(cli, command)
    assert (result.exit_code == 0) is accepted, result.output
    verdict = json.loads(result.output)
    assert verdict["accepted"] is accepted
    assert verdict["validity"]["passed"] is valid
    assert verdict["validity"]["case_count"] == 3
    assert verdict["quality"]["observed"] == score


@pytest.mark.parametrize(("expression", "expected_score"), [
    ("[Point(x, y) for x, y in points]", 8.0),
    ("tuple(Point(Coordinate(x), Coordinate(y)) for x, y in points)", 8.0),
    ("[Point(True, y) for _, y in points]", 0.0),
])
def test_training_and_cli_share_the_candidate_output_contract(tmp_path, expression, expected_score):
    points = solve({"k": 5, "empty_only": False})
    source = (
        "from collections import namedtuple\n"
        "Point = namedtuple('Point', 'x y')\n"
        "class Coordinate(int):\n"
        "    def __int__(self):\n"
        "        raise AssertionError('use the underlying integer value')\n"
        f"def solve(case):\n    points = {points!r}\n    return {expression}\n"
    )
    candidate = tmp_path / "candidate.py"
    candidate.write_text(source, encoding="utf-8")
    training = validate.evaluate(source)
    result = CliRunner().invoke(
        cli, ["benchmark", "verify", BENCHMARK, "--candidate", str(candidate), "--json"]
    )
    verified = json.loads(result.output)
    expected_valid = expected_score > 0
    assert training["is_valid"] is verified["validity"]["passed"] is expected_valid
    assert training["mean_points"] == verified["quality"]["observed"] == expected_score
    assert (result.exit_code == 0) is expected_valid, result.output
