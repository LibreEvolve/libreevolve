"""Offline tests for metric polarity normalization and finite-score checks.

Every evaluator here is a local fixture run in a subprocess; no model requests.
"""

from __future__ import annotations

import math
import shutil
import tempfile
from pathlib import Path

import pytest

import libreevolve.core.evaluator as evaluator
from libreevolve.core.config import Config
from libreevolve.core.database import ProgramDatabase
from libreevolve.core.evaluator import (
    EVALUATE_CONTRACT_REASONS,
    METRIC_DIRECTIONS,
    CascadeEvaluator,
    EvaluateContractError,
    declared_evaluator_objectives,
    finite_metric_value,
    normalize_metric_score,
    oriented_metric_value,
    primary_metric_fitness,
    validate_metric_direction,
)
from libreevolve.population.map_elites import MAPElites
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem

# The validator reads the raw score from the candidate text ``RAW = <value>``.
_RAW_VALIDATOR = (
    "def evaluate(code):\n"
    "    raw = float(code.split('=', 1)[1])\n"
    "    return {'score': raw, 'is_valid': True}\n"
)
_NONFINITE = [float("nan"), float("inf"), float("-inf")]


@pytest.fixture
def make_problem():
    created: list[Path] = []

    def _make(
        metrics: list[dict] | None = None,
        validate_src: str = _RAW_VALIDATOR,
        primary: str = "score",
    ) -> Problem:
        root = Path(tempfile.mkdtemp(prefix="libreevolve-metric-contract-"))
        created.append(root)
        (root / "validate.py").write_text(validate_src, encoding="utf-8")
        schema = (
            metrics
            if metrics is not None
            else [{"name": "score", "primary": True, "bounds": [0.0, 1.0]}]
        )
        primary_record = next((m for m in schema if m.get("name") == primary), None)
        primary_bounds = tuple((primary_record or {}).get("bounds", (0.0, 1.0)))
        return Problem(
            name="metric_contract",
            task_description="metric contract fixture",
            metrics=schema,
            primary_metric=primary,
            primary_bounds=primary_bounds,
            validate_path=root / "validate.py",
            initial_programs=[],
            problem_dir=root,
        )

    yield _make
    for root in created:
        shutil.rmtree(root, ignore_errors=True)


def _with_schema(problem: Problem, metrics: list[dict]) -> Problem:
    """Replace a loaded problem's schema, bypassing load-time validation.

    ``Problem.__post_init__`` already rejects these schemas; the evaluator
    must still fail closed if the schema is replaced after loading.
    """
    problem.metrics = tuple(metrics)
    return problem


def _score(direction: str, bounds: list[float] | None = None) -> list[dict]:
    return [
        {
            "name": "score",
            "primary": True,
            "direction": direction,
            "bounds": bounds or [0.0, 1.0],
        }
    ]


def _reason(exc_info: pytest.ExceptionInfo) -> str:
    assert isinstance(exc_info.value, EvaluateContractError)
    assert exc_info.value.reason in EVALUATE_CONTRACT_REASONS
    return exc_info.value.reason


# --- polarity ------------------------------------------------------------


def test_metric_directions_are_exactly_maximize_and_minimize():
    assert METRIC_DIRECTIONS == ("maximize", "minimize")


@pytest.mark.parametrize("direction", ["maximize", "minimize"])
def test_valid_directions_are_returned(direction):
    assert validate_metric_direction("score", direction) == direction


@pytest.mark.parametrize(
    "direction",
    ["max", "min", "Minimize", "MAXIMIZE", " minimize", "minimize ", "", "lower", None, True, 1],
)
def test_wrong_polarity_fails_closed(direction):
    with pytest.raises(EvaluateContractError) as caught:
        validate_metric_direction("score", direction)
    assert _reason(caught) == "invalid_metric_direction"
    assert "'score'" in str(caught.value)


# --- finite values -------------------------------------------------------


@pytest.mark.parametrize("value", _NONFINITE + [10**400, -(10**400)])
def test_nonfinite_values_fail_closed(value):
    with pytest.raises(EvaluateContractError) as caught:
        finite_metric_value("score", value)
    assert _reason(caught) == "nonfinite_metric"


@pytest.mark.parametrize("value", [True, False, "0.5", None, [0.5], {"v": 0.5}])
def test_bool_and_non_numeric_values_fail_closed(value):
    with pytest.raises(EvaluateContractError) as caught:
        finite_metric_value("score", value)
    assert _reason(caught) == "invalid_metric_type"


@pytest.mark.parametrize(("value", "expected"), [(0, 0.0), (3, 3.0), (-2.5, -2.5), (1e308, 1e308)])
def test_finite_values_are_coerced_to_float(value, expected):
    result = finite_metric_value("score", value)
    assert type(result) is float
    assert result == expected


# --- normalization -------------------------------------------------------


@pytest.mark.parametrize(
    ("direction", "value", "expected"),
    [
        ("maximize", 0.0, 0.0),
        ("maximize", 10.0, 1.0),
        ("maximize", 2.5, 0.25),
        ("minimize", 0.0, 1.0),
        ("minimize", 10.0, 0.0),
        ("minimize", 2.5, 0.75),
        ("maximize", -5.0, 0.0),
        ("maximize", 50.0, 1.0),
        ("minimize", -5.0, 1.0),
        ("minimize", 50.0, 0.0),
    ],
)
def test_normalization_maps_best_to_one_for_either_direction(direction, value, expected):
    score = normalize_metric_score("score", value, direction=direction, bounds=(0.0, 10.0))
    assert score == pytest.approx(expected)


def test_minimize_reverses_ranking_and_maximize_preserves_it():
    raws = [0.9, 0.1, 0.5]
    for direction, best_raw in (("maximize", 0.9), ("minimize", 0.1)):
        scores = {
            raw: normalize_metric_score("score", raw, direction=direction, bounds=(0.0, 1.0))
            for raw in raws
        }
        assert max(scores, key=scores.get) == best_raw
        oriented = {raw: oriented_metric_value("score", raw, direction) for raw in raws}
        assert max(oriented, key=oriented.get) == best_raw


def test_extreme_finite_values_clamp_without_overflow():
    for direction in METRIC_DIRECTIONS:
        low = normalize_metric_score(
            "score", -1.7e308, direction=direction, bounds=(-1e308, 1e308)
        )
        high = normalize_metric_score(
            "score", 1.7e308, direction=direction, bounds=(-1e308, 1e308)
        )
        assert math.isfinite(low) and math.isfinite(high)
        assert {low, high} == {0.0, 1.0}


@pytest.mark.parametrize("value", _NONFINITE + [True])
@pytest.mark.parametrize("direction", ["maximize", "minimize"])
def test_normalization_rejects_nonfinite_and_bool(direction, value):
    with pytest.raises(EvaluateContractError) as caught:
        normalize_metric_score("score", value, direction=direction, bounds=(0.0, 1.0))
    assert _reason(caught) in {"nonfinite_metric", "invalid_metric_type"}


@pytest.mark.parametrize("value", _NONFINITE + [True])
def test_orientation_rejects_nonfinite_and_bool(value):
    with pytest.raises(EvaluateContractError):
        oriented_metric_value("score", value, "minimize")


def test_normalization_rejects_wrong_polarity():
    with pytest.raises(EvaluateContractError) as caught:
        normalize_metric_score("score", 0.5, direction="Minimize", bounds=(0.0, 1.0))
    assert _reason(caught) == "invalid_metric_direction"


@pytest.mark.parametrize(
    "bounds",
    [(1.0, 1.0), (2.0, 1.0), (0.0, float("inf")), (float("nan"), 1.0), (True, 2.0), (0.0,), "01"],
)
def test_normalization_rejects_degenerate_bounds(bounds):
    with pytest.raises(EvaluateContractError) as caught:
        normalize_metric_score("score", 0.5, direction="maximize", bounds=bounds)
    assert _reason(caught) == "invalid_metric_bounds"


# --- declared objectives ---------------------------------------------------


@pytest.mark.parametrize("direction", ["Minimize", "max", None, True])
def test_problem_load_already_rejects_wrong_polarity(make_problem, direction):
    with pytest.raises(ValueError, match="direction must be 'maximize' or 'minimize'"):
        make_problem(_score(direction))


def test_declared_objectives_default_missing_direction_to_maximize(make_problem):
    problem = make_problem()
    assert declared_evaluator_objectives(problem) == {
        "score": {"direction": "maximize", "bounds": (0.0, 1.0)}
    }


def test_declared_objectives_keep_minimize_and_skip_final_fitness(make_problem):
    problem = make_problem(
        _score("minimize", [0.0, 4.0])
        + [{"name": "final", "source": "final_fitness", "direction": "maximize"}]
    )
    assert declared_evaluator_objectives(problem) == {
        "score": {"direction": "minimize", "bounds": (0.0, 4.0)}
    }


@pytest.mark.parametrize(
    "metrics",
    [
        [],
        [{"name": "final", "source": "final_fitness", "direction": "maximize"}],
    ],
)
def test_empty_objectives_fail_closed(make_problem, metrics):
    with pytest.raises(EvaluateContractError) as caught:
        declared_evaluator_objectives(_with_schema(make_problem(), metrics))
    assert _reason(caught) == "empty_objectives"


def test_primary_metric_must_be_a_declared_evaluator_objective(make_problem):
    problem = _with_schema(make_problem(), [{"name": "other", "bounds": [0.0, 1.0]}])
    with pytest.raises(EvaluateContractError) as caught:
        declared_evaluator_objectives(problem)
    assert _reason(caught) == "empty_objectives"


def test_wrong_polarity_on_secondary_objective_fails_closed(make_problem):
    problem = _with_schema(
        make_problem(),
        _score("maximize") + [{"name": "latency", "direction": "lower_is_better"}],
    )
    with pytest.raises(EvaluateContractError) as caught:
        declared_evaluator_objectives(problem)
    assert _reason(caught) == "invalid_metric_direction"


def test_primary_metric_fitness_uses_declared_direction(make_problem):
    maximize = make_problem(_score("maximize", [0.0, 4.0]))
    minimize = make_problem(_score("minimize", [0.0, 4.0]))
    metrics = {"score": 1.0, "is_valid": True}
    assert primary_metric_fitness(maximize, metrics) == pytest.approx(0.25)
    assert primary_metric_fitness(minimize, metrics) == pytest.approx(0.75)


@pytest.mark.parametrize("value", _NONFINITE)
def test_primary_metric_fitness_rejects_nonfinite(make_problem, value):
    with pytest.raises(EvaluateContractError) as caught:
        primary_metric_fitness(make_problem(), {"score": value, "is_valid": True})
    assert _reason(caught) == "nonfinite_metric"


# --- evaluator output validation -----------------------------------------


@pytest.mark.parametrize("value", _NONFINITE)
def test_validate_metrics_rejects_nonfinite_outputs(make_problem, value):
    with pytest.raises(EvaluateContractError) as caught:
        evaluator._validate_metrics({"score": value, "is_valid": True}, make_problem())
    assert _reason(caught) == "nonfinite_metric"


@pytest.mark.parametrize("value", [True, False])
def test_validate_metrics_rejects_bool_outputs(make_problem, value):
    with pytest.raises(EvaluateContractError) as caught:
        evaluator._validate_metrics({"score": value, "is_valid": True}, make_problem())
    assert _reason(caught) == "invalid_metric_type"


def test_validate_metrics_rejects_wrong_polarity_schema(make_problem):
    with pytest.raises(EvaluateContractError) as caught:
        evaluator._validate_metrics(
            {"score": 0.5, "is_valid": True},
            _with_schema(make_problem(), _score("descending")),
        )
    assert _reason(caught) == "invalid_metric_direction"


def test_validate_metrics_rejects_empty_objective_schema(make_problem):
    with pytest.raises(EvaluateContractError) as caught:
        evaluator._validate_metrics({"is_valid": True}, _with_schema(make_problem(), []))
    assert _reason(caught) == "empty_objectives"


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_result_reader_rejects_nonfinite_json_constants(tmp_path, token):
    path = tmp_path / "result.json"
    path.write_text(
        '{"ok": true, "result": {"score": ' + token + ', "is_valid": true}}',
        encoding="utf-8",
    )
    with pytest.raises(EvaluateContractError) as caught:
        evaluator._read_evaluator_result(path)
    assert _reason(caught) == "nonfinite_metric"


# --- end to end through CascadeEvaluator ---------------------------------


@pytest.mark.parametrize(
    ("direction", "raw", "expected"),
    [
        ("maximize", 0.2, 0.2),
        ("minimize", 0.2, 0.8),
        ("minimize", 3.0, 0.0),
        ("minimize", -1.0, 1.0),
    ],
)
def test_evaluator_fitness_is_direction_normalized(make_problem, direction, raw, expected):
    problem = make_problem(_score(direction))
    result = CascadeEvaluator(problem).evaluate(f"RAW = {raw}\n", None)
    assert result.is_valid is True, result.metadata.get("malformed_metrics")
    assert result.fitness == pytest.approx(expected)
    # Raw metric values are preserved; only fitness is normalized.
    assert result.metrics == {"score": raw, "is_valid": True}


@pytest.mark.parametrize(
    ("metrics", "reason"),
    [
        (_score("Minimize"), "invalid_metric_direction"),
        (_score("min"), "invalid_metric_direction"),
        ([], "empty_objectives"),
        (_score("maximize", [1.0, 1.0]), "invalid_metric_bounds"),
    ],
)
def test_evaluator_fails_closed_on_bad_objective_schema(make_problem, metrics, reason):
    problem = _with_schema(make_problem(), metrics)
    result = CascadeEvaluator(problem).evaluate("RAW = 0.5\n", None)
    assert result.is_valid is False
    # Below VALID_THRESHOLD (0.0), so it can never reach ProgramDatabase.admit().
    assert result.fitness < 0.0
    assert result.error == "malformed_metrics"
    assert result.metadata["malformed_metrics"]["reason"] == reason


@pytest.mark.parametrize("literal", ["float('nan')", "float('inf')", "float('-inf')"])
def test_evaluator_rejects_nonfinite_validator_score(make_problem, literal):
    validator = f"def evaluate(code):\n    return {{'score': {literal}, 'is_valid': True}}\n"
    for direction in METRIC_DIRECTIONS:
        problem = make_problem(_score(direction), validate_src=validator)
        result = CascadeEvaluator(problem).evaluate("x = 1\n", None)
        assert result.is_valid is False
        assert result.fitness < 0.0
        assert math.isfinite(result.fitness)
        assert result.error == "malformed_metrics"


# --- admission and MAP-Elites retention ------------------------------------


def _program(result, code: str) -> Program:
    return Program(
        code=code,
        fitness=result.fitness,
        metrics=dict(result.metrics),
        evaluation={"is_valid": result.is_valid},
    )


def test_rejected_nonfinite_score_is_not_admitted(make_problem, tmp_path):
    validator = "def evaluate(code):\n    return {'score': float('nan'), 'is_valid': True}\n"
    problem = make_problem(_score("minimize"), validate_src=validator)
    result = CascadeEvaluator(problem).evaluate("x = 1\n", None)
    db = ProgramDatabase(
        Config(log_dir=str(tmp_path), problem_name="t"),
        objective_schema=problem.objective_schema(),
    )
    event = db.admit(_program(result, "x = 1\n"))
    assert event["admitted"] is False
    assert event["reason"] == "invalid_evaluation"
    assert event["sampling_eligible"] is False


def test_wrong_polarity_candidate_is_not_admitted(make_problem, tmp_path):
    problem = _with_schema(make_problem(), _score("MINIMIZE"))
    result = CascadeEvaluator(problem).evaluate("RAW = 0.1\n", None)
    assert result.metadata["malformed_metrics"]["reason"] == "invalid_metric_direction"
    db = ProgramDatabase(
        Config(log_dir=str(tmp_path), problem_name="t"),
        objective_schema=make_problem(_score("minimize")).objective_schema(),
    )
    event = db.admit(_program(result, "RAW = 0.1\n"))
    assert event["admitted"] is False
    assert event["reason"] == "invalid_evaluation"


def test_minimize_candidate_with_lower_raw_score_is_admitted(make_problem, tmp_path):
    problem = make_problem(_score("minimize"))
    result = CascadeEvaluator(problem).evaluate("RAW = 0.1\n", None)
    db = ProgramDatabase(
        Config(log_dir=str(tmp_path), problem_name="t"),
        objective_schema=problem.objective_schema(),
    )
    event = db.admit(_program(result, "RAW = 0.1\n"))
    assert result.fitness == pytest.approx(0.9)
    assert event["admitted"] is True
    assert event["sampling_eligible"] is True


def test_map_elites_retention_follows_minimize_direction(make_problem):
    problem = make_problem(_score("minimize"))
    evaluate = CascadeEvaluator(problem).evaluate
    archive = MAPElites(bins=1, elite_archive_size=1)

    first = _program(evaluate("RAW = 0.3\n", None), "RAW = 0.3\n")
    better = _program(evaluate("RAW = 0.1\n", None), "RAW = 0.1\n")
    worse = _program(evaluate("RAW = 0.5\n", None), "RAW = 0.5\n")

    assert archive.add(first)["reason"] == "empty_cell"
    replaced = archive.add(better)
    assert replaced["cell_replaced"] is True
    assert replaced["previous_occupant_id"] == first.id
    rejected = archive.add(worse)
    assert rejected["admitted"] is False
    assert rejected["reason"] == "not_improving_cell"
    assert archive.best().id == better.id
    assert archive.best().metrics["score"] == pytest.approx(0.1)


def test_map_elites_retention_follows_maximize_direction(make_problem):
    problem = make_problem(_score("maximize"))
    evaluate = CascadeEvaluator(problem).evaluate
    archive = MAPElites(bins=1, elite_archive_size=1)

    first = _program(evaluate("RAW = 0.3\n", None), "RAW = 0.3\n")
    lower = _program(evaluate("RAW = 0.1\n", None), "RAW = 0.1\n")

    archive.add(first)
    rejected = archive.add(lower)
    assert rejected["admitted"] is False
    assert rejected["reason"] == "not_improving_cell"
    assert archive.best().id == first.id
