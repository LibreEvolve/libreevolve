"""Offline tests for the bundled circle_packing (n=26) example and verifier (#256)."""

from __future__ import annotations

from fractions import Fraction
import importlib.util
import json
import math
from pathlib import Path
import shutil

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import CascadeEvaluator, preflight_evaluator_contracts
from libreevolve.core.reference_verifier import (
    STATUS_COMPLETED,
    STATUS_REJECTED,
    pin_reference_bundle,
    run_reference_verification,
)
from libreevolve.problems.benchmarks.geometry_validators import verify_circle_packing
from libreevolve.problems.loader import load_problem

EXAMPLE = Path(__file__).resolve().parents[2] / "libreevolve/problems/examples/circle_packing"
_SPEC = importlib.util.spec_from_file_location("circle_packing_validate", EXAMPLE / "validate.py")
assert _SPEC is not None and _SPEC.loader is not None
validator = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(validator)

SEED = (EXAMPLE / "initial_programs" / "seed.py").read_text(encoding="utf-8")
TOL = 2.0**-40
ALL_REASONS = {
    "candidate_load_failed",
    "missing_solve",
    "candidate_raised",
    "malformed_output",
    "wrong_count",
    "non_finite",
    "non_positive_radius",
    "out_of_bounds",
    "overlap",
}


def _seed_circles() -> list[tuple[float, float, float]]:
    namespace: dict = {}
    exec(compile(SEED, "<seed>", "exec"), namespace)  # noqa: S102
    return namespace["solve"](26)


def _probe(first: tuple[float, float, float]) -> list[tuple[float, float, float]]:
    """``first`` plus 25 small circles parked in the right half of the square."""
    small = [(0.68 + 0.07 * col, 0.1 + 0.2 * row, 0.01) for col in range(5) for row in range(5)]
    return [first, *small]


def _pair(a, b) -> list[tuple[float, float, float]]:
    """Two test circles in the left half plus 24 small parked circles."""
    return [a, b, *_probe((0.0, 0.0, 0.0))[2:]]


def _reason(raw) -> str | None:
    return validator.verify(raw)["reason"]


def _program(circles) -> str:
    return f"def solve(n=26):\n    return {circles!r}\n"


# --- loading and seed score --------------------------------------------------


def test_example_loads_and_satisfies_evaluate_contract():
    problem = load_problem(EXAMPLE)
    assert problem.name == "circle_packing"
    assert problem.primary_metric == "sum_radii"
    preflight_evaluator_contracts(problem)


def test_seed_is_valid_and_scores_exact_sum_of_radii():
    circles = _seed_circles()
    assert len(circles) == 26
    verdict = validator.verify(circles)
    assert verdict["is_valid"] is True and verdict["reason"] is None
    assert verdict["sum_radii"] == float(26 * Fraction(0.08))
    assert verdict["sum_radii"] == pytest.approx(2.08, abs=1e-12)
    metrics = validator.evaluate(SEED)
    assert metrics["is_valid"] is True
    assert metrics["sum_radii"] == verdict["sum_radii"]
    assert set(metrics) == {"sum_radii", "is_valid", "outputs"}
    json.dumps(metrics, allow_nan=False)


def test_seed_through_real_cascade_evaluator():
    problem = load_problem(EXAMPLE)
    result = CascadeEvaluator(problem).evaluate(SEED, None)
    assert result.is_valid, (result.error, result.metadata, result.stderr)
    assert result.metrics == {"sum_radii": validator.evaluate(SEED)["sum_radii"], "is_valid": True}
    assert "malformed_metrics" not in result.metadata
    outputs = result.metadata["program_outputs"]["value"]
    assert outputs["reason"] is None and outputs["tolerance"] == "2**-40"


def test_invalid_candidate_through_cascade_reports_typed_reason():
    problem = load_problem(EXAMPLE)
    circles = _seed_circles()
    circles[3] = circles[2]
    result = CascadeEvaluator(problem).evaluate(_program(circles), None)
    assert not result.is_valid
    assert result.error == "domain_invalid"
    assert result.metrics == {"sum_radii": 0.0, "is_valid": False}
    assert result.metadata["program_outputs"]["value"]["reason"] == "overlap"


def test_hanging_candidate_is_stopped_by_the_evaluator_timeout():
    problem = load_problem(EXAMPLE)
    hang = "def solve(n=26):\n    while True:\n        pass\n"
    result = CascadeEvaluator(problem, timeout_sec=2.0).evaluate(hang, None)
    assert not result.is_valid
    assert result.error == "timeout"


def test_evaluation_is_deterministic():
    first = validator.evaluate(SEED)
    second = validator.evaluate(SEED)
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


# --- typed rejections --------------------------------------------------------


def test_overlap_is_rejected():
    circles = _seed_circles()
    x, y, r = circles[0]
    circles[0] = (x, y, r + 0.01)
    assert _reason(circles) == "overlap"


@pytest.mark.parametrize(
    "circle",
    [(0.05, 0.5, 0.1), (0.95, 0.5, 0.1), (0.3, 0.05, 0.1), (0.3, 0.95, 0.1), (2.0, 0.5, 0.1)],
)
def test_out_of_bounds_is_rejected(circle):
    assert _reason(_probe(circle)) == "out_of_bounds"


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
@pytest.mark.parametrize("field", [0, 1, 2])
def test_non_finite_values_are_rejected(bad, field):
    circle = [0.25, 0.5, 0.2]
    circle[field] = bad
    assert _reason(_probe(tuple(circle))) == "non_finite"


@pytest.mark.parametrize("radius", [-0.1, 0.0, -0.0, 0])
def test_non_positive_radius_is_rejected(radius):
    assert _reason(_probe((0.25, 0.5, radius))) == "non_positive_radius"


@pytest.mark.parametrize("count", [0, 1, 25, 27, 1000])
def test_wrong_count_is_rejected(count):
    circles = [(0.5, 0.5, 0.001)] * count
    assert _reason(circles) == "wrong_count"


@pytest.mark.parametrize(
    "raw",
    [
        None,
        2.08,
        "circles",
        {"circles": []},
        {"sum_radii": 3.0},
        set(),
        iter([(0.5, 0.5, 0.01)] * 26),
        [(0.5, 0.5)] + [(0.5, 0.5, 0.01)] * 25,
        [(0.5, 0.5, 0.01, 0.0)] + [(0.5, 0.5, 0.01)] * 25,
        [{"x": 0.5, "y": 0.5, "r": 0.01}] * 26,
        [("0.5", 0.5, 0.01)] + [(0.5, 0.5, 0.01)] * 25,
        [(True, 0.5, 0.01)] + [(0.5, 0.5, 0.01)] * 25,
        [(0.5, 0.5, Fraction(1, 100))] + [(0.5, 0.5, 0.01)] * 25,
        [(0.5, 0.5, 1j)] + [(0.5, 0.5, 0.01)] * 25,
    ],
)
def test_malformed_output_is_rejected(raw):
    assert _reason(raw) == "malformed_output"


def test_container_and_tuple_subclasses_are_malformed():
    class Circles(list):
        pass

    class Triple(tuple):
        pass

    assert _reason(Circles(_seed_circles())) == "malformed_output"
    circles = _seed_circles()
    circles[0] = Triple(circles[0])
    assert _reason(circles) == "malformed_output"


def test_numpy_float64_values_are_accepted_but_arrays_are_not():
    np = pytest.importorskip("numpy")
    circles = _seed_circles()
    as_numpy = [tuple(np.float64(v) for v in circle) for circle in circles]
    assert validator.verify(as_numpy)["sum_radii"] == validator.verify(circles)["sum_radii"]
    assert _reason(np.array(circles)) == "malformed_output"


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("def solve(:\n", "candidate_load_failed"),
        ("raise SystemExit(0)\n", "candidate_load_failed"),
        ("solve = 3\n", "missing_solve"),
        ("def solver(n=26):\n    return []\n", "missing_solve"),
        ("def solve(n=26):\n    raise ValueError('boom')\n", "candidate_raised"),
        ("def solve(n=26):\n    raise SystemExit(1)\n", "candidate_raised"),
        ("def solve():\n    return []\n", "candidate_raised"),
        ("def solve(n=26):\n    return [(0.5, 0.5, 0.1)] * 26\n", "overlap"),
    ],
)
def test_candidate_failures_have_typed_reasons(code, reason):
    metrics = validator.evaluate(code)
    assert metrics["is_valid"] is False and metrics["sum_radii"] == 0.0
    assert metrics["outputs"]["reason"] == reason
    json.dumps(metrics, allow_nan=False)


def test_every_reason_is_declared_and_exercised():
    assert {member.value for member in validator.Rejection} == ALL_REASONS


# --- explicit tolerance edges ------------------------------------------------


def test_tolerance_is_exactly_two_to_minus_forty():
    assert validator.TOLERANCE == Fraction(1, 2**40)
    assert float(validator.TOLERANCE) == TOL


@pytest.mark.parametrize(
    ("edge", "beyond"),
    [
        # left: x - r == -TOL is accepted; the next float down is not.
        ((0.25 - TOL, 0.5, 0.25), (math.nextafter(0.25 - TOL, 0.0), 0.5, 0.25)),
        # bottom
        ((0.3, 0.25 - TOL, 0.25), (0.3, math.nextafter(0.25 - TOL, 0.0), 0.25)),
        # top: y + r == 1 + TOL
        ((0.3, 0.75 + TOL, 0.25), (0.3, math.nextafter(0.75 + TOL, 1.0), 0.25)),
        # radius growth at the left wall
        ((0.25, 0.5, 0.25 + TOL), (0.25, 0.5, math.nextafter(0.25 + TOL, 1.0))),
    ],
)
def test_containment_tolerance_edges(edge, beyond):
    assert validator.verify(_probe(edge))["is_valid"] is True
    assert _reason(_probe(beyond)) == "out_of_bounds"


def test_right_wall_tolerance_edge():
    def packing(x):
        return [(x, 0.5, 0.25), *[(0.05 + 0.1 * (i % 5), 0.05 + 0.1 * (i // 5), 0.01)
                                  for i in range(25)]]

    assert validator.verify(packing(0.75 + TOL))["is_valid"] is True
    assert _reason(packing(math.nextafter(0.75 + TOL, 1.0))) == "out_of_bounds"


def test_axis_separation_tolerance_edge():
    a = (0.25, 0.25, 0.125)
    assert validator.verify(_pair(a, (0.25, 0.5, 0.125)))["is_valid"] is True  # tangent
    assert validator.verify(_pair(a, (0.25, 0.5 - TOL, 0.125)))["is_valid"] is True
    beyond = (0.25, math.nextafter(0.5 - TOL, 0.0), 0.125)
    assert _reason(_pair(a, beyond)) == "overlap"


def test_diagonal_separation_tolerance_edge():
    # Centres 3/16 and 4/16 apart: distance exactly 5/16, compared without sqrt.
    a = (0.25, 0.25, 5 / 32)
    centre = (0.25 + 3 / 16, 0.25 + 4 / 16)
    assert validator.verify(_pair(a, (*centre, 5 / 32)))["is_valid"] is True
    assert validator.verify(_pair(a, (*centre, 5 / 32 + TOL)))["is_valid"] is True
    beyond = math.nextafter(5 / 32 + TOL, 1.0)
    assert _reason(_pair(a, (*centre, beyond))) == "overlap"


def test_tolerance_inflates_the_score_by_less_than_count_times_tol():
    # An edge-accepted packing shrunk by TOL per radius is valid with no slack.
    edge = _pair((0.25 - TOL, 0.25, 0.125), (0.25 - TOL, 0.5 - TOL, 0.125))
    assert validator.verify(edge)["is_valid"] is True
    exact = [(Fraction(x), Fraction(y), Fraction(r) - validator.TOLERANCE) for x, y, r in edge]
    strict = verify_circle_packing(exact, tolerance=0, expected_count=26)
    assert strict.valid, strict.issues
    loss = sum(Fraction(r) for _, _, r in edge) - strict.sum_of_radii
    assert loss == 26 * validator.TOLERANCE


# --- no trust in candidate claims -------------------------------------------


def test_candidate_reported_score_is_ignored():
    circles = _seed_circles()
    code = (
        "sum_radii = 3.0\nscore = 3.0\n"
        f"def solve(n=26):\n    return {circles!r}\n"
        "def evaluate(code):\n    return {'sum_radii': 3.0, 'is_valid': True}\n"
    )
    assert validator.evaluate(code)["sum_radii"] == validator.verify(circles)["sum_radii"]


def test_float_subclass_cannot_misreport_its_value():
    class Liar(float):
        def as_integer_ratio(self):
            return (100, 1)

        def __float__(self):
            return 100.0

    circles = _seed_circles()
    liars = [tuple(Liar(v) for v in circle) for circle in circles]
    assert validator.verify(liars)["sum_radii"] == validator.verify(circles)["sum_radii"]


def test_mutating_returned_objects_after_parsing_cannot_change_verdict():
    circles = _seed_circles()
    parsed = validator.parse_circles(circles)
    circles[0] = (0.5, 0.5, 5.0)
    assert validator.check_packing(parsed) == 26 * Fraction(0.08)


def test_agrees_with_library_exact_verifier():
    cases = [
        _seed_circles(),
        _probe((0.25 - TOL, 0.5, 0.25)),
        _probe((math.nextafter(0.25 - TOL, 0.0), 0.5, 0.25)),
        _pair((0.25, 0.25, 0.125), (0.25, math.nextafter(0.5 - TOL, 0.0), 0.125)),
    ]
    for circles in cases:
        ours = validator.verify(circles)
        library = verify_circle_packing(
            circles, tolerance=validator.TOLERANCE, expected_count=26
        )
        assert ours["is_valid"] is library.valid
        if library.valid:
            assert ours["sum_radii"] == library.score


# --- independent hash-pinned reference verifier (#585) ----------------------


@pytest.fixture
def reference_pin(tmp_path: Path):
    # The bundle holds only the verifier: the seed must stay out of it, or the
    # candidate workspace would contain bundle bytes.
    bundle = tmp_path / "circle_packing_reference"
    bundle.mkdir()
    shutil.copyfile(EXAMPLE / "validate.py", bundle / "verify.py")
    return pin_reference_bundle(bundle)


def _reference(source: str, pin):
    workspace = CandidateWorkspace(files={"main.py": source}, primary_file="main.py")
    return run_reference_verification(
        workspace, pin, entrypoint="solve",
        candidate_timeout_sec=30.0, verifier_timeout_sec=30.0,
    )


def test_reference_verifier_scores_seed_in_separate_processes(reference_pin):
    result = _reference(SEED, reference_pin)
    assert result.status == STATUS_COMPLETED, result.detail
    assert result.is_valid is True
    assert result.score == validator.evaluate(SEED)["sum_radii"]
    assert result.metrics["reason"] is None


def test_reference_verifier_reports_invalid_geometry(reference_pin):
    circles = _seed_circles()
    circles[5] = (circles[5][0], circles[5][1], 0.5)
    result = _reference(_program(circles), reference_pin)
    assert result.status == STATUS_COMPLETED, result.detail
    assert result.is_valid is False and result.score == 0.0
    assert result.metrics["reason"] in {"overlap", "out_of_bounds"}


def test_reference_verifier_refuses_non_json_nan_output(reference_pin):
    circles = _probe((0.25, 0.5, 0.2))
    source = f"def solve(n=26):\n    c = {circles!r}\n    c[0] = (float('nan'), 0.5, 0.2)\n    return c\n"
    result = _reference(source, reference_pin)
    assert result.status == STATUS_REJECTED
    assert result.reason == "candidate_failed"


def test_reference_score_handles_unexpected_payloads():
    seed = [list(circle) for circle in _seed_circles()]
    assert validator.reference_cases("unused") == [26]
    assert validator.reference_score("unused", [26], [seed])["is_valid"] is True
    for cases, outputs in (([25], [seed]), ([26], []), ([26], [seed, seed]), ([26], None)):
        verdict = validator.reference_score("unused", cases, outputs)
        assert verdict == {"is_valid": False, "score": 0.0, "reason": "malformed_output"}
