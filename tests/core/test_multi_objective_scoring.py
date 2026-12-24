"""Offline tests for metrics.yaml constraints and explicit fitness scalarization.

Every evaluator here is a local fixture run in a subprocess; no model requests.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import tempfile
from pathlib import Path

import pytest
import yaml

from libreevolve.core.evaluator import (
    CONSTRAINT_VIOLATION_ERROR,
    CONSTRAINT_VIOLATION_FITNESS,
    CascadeEvaluator,
    ConstraintReport,
    check_constraints,
    primary_metric_fitness,
    scalarize_fitness,
)
from libreevolve.problems.loader import (
    FITNESS_AGGREGATION_METHODS,
    ConstraintSpec,
    FitnessAggregation,
    Problem,
    lexicographic_levels,
    load_problem,
)

# Reads ``name = value`` lines from the candidate and reports them as metrics.
_LINE_VALIDATOR = (
    "def evaluate(code):\n"
    "    out = {'is_valid': True}\n"
    "    for line in code.splitlines():\n"
    "        if '=' in line:\n"
    "            key, value = line.split('=', 1)\n"
    "            out[key.strip()] = float(value)\n"
    "    return out\n"
)

_TWO_METRICS = [
    {"name": "quality", "primary": True, "bounds": [0.0, 1.0]},
    {"name": "cost", "direction": "minimize", "bounds": [0.0, 10.0]},
]


@pytest.fixture
def make_problem():
    created: list[Path] = []

    def _make(
        metrics: list[dict] | None = None,
        *,
        constraints: object = (),
        fitness_aggregation: object = None,
    ) -> Problem:
        root = Path(tempfile.mkdtemp(prefix="libreevolve-multi-objective-"))
        created.append(root)
        (root / "validate.py").write_text(_LINE_VALIDATOR, encoding="utf-8")
        schema = metrics if metrics is not None else _TWO_METRICS
        primary = next(
            (m["name"] for m in schema if m.get("primary")), schema[0]["name"]
        )
        primary_record = next(m for m in schema if m["name"] == primary)
        return Problem(
            name="multi_objective",
            task_description="multi-objective scoring fixture",
            metrics=[dict(m) for m in schema],
            primary_metric=primary,
            primary_bounds=tuple(primary_record.get("bounds", (0.0, 1.0))),
            validate_path=root / "validate.py",
            initial_programs=[],
            problem_dir=root,
            constraints=constraints,  # type: ignore[arg-type]
            fitness_aggregation=fitness_aggregation,  # type: ignore[arg-type]
        )

    yield _make
    for root in created:
        shutil.rmtree(root, ignore_errors=True)


def _write_problem_dir(root: Path, metrics_doc: dict) -> Path:
    (root / "initial_programs").mkdir(parents=True)
    (root / "initial_programs" / "seed.py").write_text("quality = 0.5\n", encoding="utf-8")
    (root / "task_description.txt").write_text("fixture task\n", encoding="utf-8")
    (root / "validate.py").write_text(_LINE_VALIDATOR, encoding="utf-8")
    (root / "metrics.yaml").write_text(yaml.safe_dump(metrics_doc), encoding="utf-8")
    return root


# --- schema -----------------------------------------------------------------


def test_methods_are_exactly_the_four_declared_aggregations():
    assert FITNESS_AGGREGATION_METHODS == ("mean", "weighted", "chebyshev", "lexicographic")


def test_metrics_yaml_loads_constraints_and_aggregation(tmp_path):
    problem = load_problem(
        _write_problem_dir(
            tmp_path / "p",
            {
                "metrics": _TWO_METRICS,
                "constraints": [{"metric": "cost", "max": 8}],
                "fitness_aggregation": {"method": "chebyshev"},
            },
        )
    )
    assert problem.constraints == (
        ConstraintSpec(name="cost", metric="cost", minimum=None, maximum=8.0),
    )
    assert isinstance(problem.fitness_aggregation, FitnessAggregation)
    assert problem.fitness_aggregation.method == "chebyshev"
    assert problem.fitness_aggregation.objectives == ("quality", "cost")
    assert problem.scoring_policy() == {
        "fitness_aggregation": {
            "method": "chebyshev",
            "objectives": ["quality", "cost"],
            "weights": [1.0, 1.0],
        },
        "constraints": [{"name": "cost", "metric": "cost", "max": 8.0}],
    }
    json.dumps(problem.scoring_policy(), allow_nan=False)


@pytest.mark.parametrize(
    "metrics",
    [
        [{"name": "score", "bounds": [0.0, 1.0]}],
        _TWO_METRICS,
    ],
)
def test_existing_metrics_yaml_stays_primary_only(tmp_path, metrics):
    problem = load_problem(_write_problem_dir(tmp_path / "p", {"metrics": metrics}))
    assert problem.constraints == ()
    assert problem.fitness_aggregation is None
    assert problem.scoring_policy()["fitness_aggregation"] == {
        "method": "primary",
        "metric": problem.primary_metric,
    }
    # The objective schema handed to the database is unchanged.
    assert set(problem.objective_schema()) == {
        "metrics",
        "primary_metric",
        "primary_bounds",
        "metric_count",
    }


def test_string_shorthand_equals_mapping(make_problem):
    short = make_problem(fitness_aggregation="weighted")
    mapping = make_problem(fitness_aggregation={"method": "weighted"})
    assert short.fitness_aggregation == mapping.fitness_aggregation


@pytest.mark.parametrize(
    ("doc", "message"),
    [
        ({"fitness_aggregation": "sum"}, "method must be one of"),
        ({"fitness_aggregation": "Weighted"}, "method must be one of"),
        ({"fitness_aggregation": 3}, "method name or a mapping"),
        ({"fitness_aggregation": {"method": "mean", "extra": 1}}, "unsupported fields"),
        ({"fitness_aggregation": {"method": "mean", "order": ["quality"]}}, "only to"),
        ({"fitness_aggregation": {"method": "lexicographic", "order": []}}, "non-empty"),
        (
            {"fitness_aggregation": {"method": "lexicographic", "order": ["nope"]}},
            "declared evaluator metrics",
        ),
        (
            {
                "fitness_aggregation": {
                    "method": "lexicographic",
                    "order": ["quality", "quality"],
                }
            },
            "repeat",
        ),
        (
            {"fitness_aggregation": {"method": "lexicographic", "resolution": 0.3}},
            "whole steps",
        ),
        (
            {"fitness_aggregation": {"method": "lexicographic", "resolution": 0}},
            "(0, 1]",
        ),
        (
            {"fitness_aggregation": {"method": "lexicographic", "resolution": 1e-9}},
            "2**52",
        ),
        ({"constraints": {"metric": "cost"}}, "must be a list"),
        ({"constraints": [{"metric": "cost"}]}, "min or max"),
        ({"constraints": [{"metric": "missing", "max": 1}]}, "declared metric"),
        ({"constraints": [{"metric": "cost", "max": float("nan")}]}, "finite"),
        ({"constraints": [{"metric": "cost", "max": True}]}, "finite"),
        ({"constraints": [{"metric": "cost", "min": 5, "max": 1}]}, "must not exceed"),
        ({"constraints": [{"metric": "cost", "limit": 1}]}, "unsupported fields"),
        (
            {"constraints": [{"metric": "cost", "max": 1}, {"metric": "cost", "min": 0}]},
            "duplicate constraint",
        ),
        ({"constraints": [{"metric": "cost", "name": "bad name", "max": 1}]}, "safe name"),
    ],
)
def test_invalid_scoring_policy_fails_closed_at_load(tmp_path, doc, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        load_problem(_write_problem_dir(tmp_path / "p", {"metrics": _TWO_METRICS, **doc}))


def test_constraint_on_final_fitness_metric_is_rejected(make_problem):
    metrics = _TWO_METRICS + [{"name": "held", "source": "final_fitness"}]
    with pytest.raises(ValueError, match="source 'evaluator'"):
        make_problem(metrics, constraints=[{"metric": "held", "max": 1.0}])


def test_all_zero_weights_cannot_be_aggregated(make_problem):
    metrics = [
        {"name": "quality", "primary": True, "weight": 0},
        {"name": "cost", "direction": "minimize", "bounds": [0.0, 10.0], "weight": 0},
    ]
    with pytest.raises(ValueError, match="positive weight"):
        make_problem(metrics, fitness_aggregation="weighted")


def test_typed_policy_is_revalidated_against_the_schema(make_problem):
    other = FitnessAggregation(method="mean", objectives=("ghost",), weights=(1.0,))
    with pytest.raises(ValueError):
        make_problem(fitness_aggregation=FitnessAggregation(
            method="lexicographic", objectives=("ghost",), weights=(1.0,), resolution=0.5
        ))
    # Non-lexicographic declarations are rederived from the metric schema.
    problem = make_problem(fitness_aggregation=other)
    assert problem.fitness_aggregation.objectives == ("quality", "cost")


def test_lexicographic_levels():
    assert lexicographic_levels(0.001) == 1000
    assert lexicographic_levels(1) == 1
    assert lexicographic_levels(0.25) == 4
    for bad in (0.3, 0, -0.1, 2, float("inf"), True, "0.1"):
        with pytest.raises(ValueError):
            lexicographic_levels(bad)


# --- scalarization -----------------------------------------------------------


def test_default_scalarization_matches_primary_fitness(make_problem):
    problem = make_problem()
    metrics = {"quality": 0.7, "cost": 2.0, "is_valid": True}
    result = scalarize_fitness(problem, metrics)
    assert result.method == "primary"
    assert result.fitness == primary_metric_fitness(problem, metrics)
    assert result.to_record()["objectives"] == [
        {"metric": "quality", "weight": 1.0, "normalized": 0.7}
    ]


def test_mean_weighted_and_chebyshev_values(make_problem):
    metrics = [
        {"name": "quality", "primary": True, "bounds": [0.0, 1.0], "weight": 3.0},
        {"name": "cost", "direction": "minimize", "bounds": [0.0, 10.0], "weight": 1.0},
    ]
    values = {"quality": 0.8, "cost": 6.0, "is_valid": True}  # cost normalizes to 0.4
    mean = scalarize_fitness(make_problem(metrics, fitness_aggregation="mean"), values)
    weighted = scalarize_fitness(make_problem(metrics, fitness_aggregation="weighted"), values)
    cheb = scalarize_fitness(make_problem(metrics, fitness_aggregation="chebyshev"), values)
    assert mean.fitness == pytest.approx((0.8 + 0.4) / 2)
    assert mean.weights == (1.0, 1.0)
    assert weighted.fitness == pytest.approx((3 * 0.8 + 1 * 0.4) / 4)
    # 1 - max(1.0 * 0.2, (1/3) * 0.6) = 0.8
    assert cheb.fitness == pytest.approx(0.8)
    assert cheb.scores == pytest.approx((0.8, 0.4))


def test_chebyshev_rewards_balance_over_weighted_sum(make_problem):
    problem = make_problem(fitness_aggregation="chebyshev")
    balanced = scalarize_fitness(problem, {"quality": 0.6, "cost": 4.0, "is_valid": True})
    lopsided = scalarize_fitness(problem, {"quality": 1.0, "cost": 8.0, "is_valid": True})
    assert balanced.fitness > lopsided.fitness
    mean = make_problem(fitness_aggregation="mean")
    assert scalarize_fitness(mean, {"quality": 0.6, "cost": 4.0, "is_valid": True}).fitness == (
        pytest.approx(scalarize_fitness(mean, {"quality": 1.0, "cost": 8.0, "is_valid": True}).fitness)
    )


def test_zero_weight_metric_does_not_take_part(make_problem):
    metrics = _TWO_METRICS + [{"name": "size", "bounds": [0.0, 100.0], "weight": 0}]
    problem = make_problem(metrics, fitness_aggregation="mean")
    assert problem.fitness_aggregation.objectives == ("quality", "cost")
    a = scalarize_fitness(problem, {"quality": 0.5, "cost": 5.0, "size": 0.0, "is_valid": True})
    b = scalarize_fitness(problem, {"quality": 0.5, "cost": 5.0, "size": 99.0, "is_valid": True})
    assert a.fitness == b.fitness


def test_lexicographic_first_key_dominates_and_later_keys_break_ties(make_problem):
    problem = make_problem(
        fitness_aggregation={"method": "lexicographic", "order": ["quality", "cost"]}
    )

    def fit(quality: float, cost: float) -> float:
        return scalarize_fitness(
            problem, {"quality": quality, "cost": cost, "is_valid": True}
        ).fitness

    # A tiny gain on the first key beats any gain on the second.
    assert fit(0.501, 10.0) > fit(0.5, 0.0)
    # Equal first key: lower cost (minimize) wins the tie.
    assert fit(0.5, 1.0) > fit(0.5, 2.0)
    assert fit(0.0, 10.0) == 0.0
    assert fit(1.0, 0.0) == 1.0
    record = scalarize_fitness(problem, {"quality": 0.5, "cost": 1.0, "is_valid": True})
    assert record.lexicographic_key == (500, 900)
    assert record.to_record()["resolution"] == 0.001


def test_lexicographic_default_order_puts_primary_first(make_problem):
    metrics = [
        {"name": "cost", "direction": "minimize", "bounds": [0.0, 10.0]},
        {"name": "quality", "primary": True},
    ]
    problem = make_problem(metrics, fitness_aggregation="lexicographic")
    assert problem.fitness_aggregation.objectives == ("quality", "cost")


def test_lexicographic_keys_stay_strictly_ordered_at_max_key_space(make_problem):
    metrics = [{"name": f"m{i}", "primary": i == 0} for i in range(4)]
    # (4096 + 1) ** 4 is below the 2 ** 52 key-space cap.
    problem = make_problem(
        metrics,
        fitness_aggregation={"method": "lexicographic", "resolution": 1 / 4096},
    )
    step = 1 / 4096
    low = {"m0": 0.5, "m1": 0.5, "m2": 0.5, "m3": 0.5, "is_valid": True}
    high = dict(low, m3=0.5 + step)
    assert scalarize_fitness(problem, high).fitness > scalarize_fitness(problem, low).fitness


# --- constraints --------------------------------------------------------------


def test_constraint_margins_are_signed_slack(make_problem):
    problem = make_problem(
        constraints=[
            {"metric": "cost", "max": 5.0},
            {"name": "quality_floor", "metric": "quality", "min": 0.2, "max": 0.9},
        ]
    )
    report = check_constraints(problem, {"quality": 0.95, "cost": 7.0, "is_valid": True})
    assert isinstance(report, ConstraintReport)
    assert report.feasible is False
    assert report.violated == ("cost", "quality_floor")
    records = report.to_record()["checks"]
    assert records[0] == {
        "constraint": "cost",
        "metric": "cost",
        "bound": "max",
        "limit": 5.0,
        "value": 7.0,
        "margin": -2.0,
        "violation": 2.0,
        "satisfied": False,
    }
    assert records[1]["bound"] == "min" and records[1]["satisfied"] is True
    assert records[1]["margin"] == pytest.approx(0.75)
    assert records[2]["bound"] == "max" and records[2]["margin"] == pytest.approx(-0.05)
    ok = check_constraints(problem, {"quality": 0.5, "cost": 5.0, "is_valid": True})
    assert ok.feasible and ok.violated == ()


def test_evaluator_marks_constraint_violation_invalid_with_margins(make_problem):
    problem = make_problem(
        constraints=[{"metric": "cost", "max": 5.0}], fitness_aggregation="mean"
    )
    result = CascadeEvaluator(problem).evaluate("quality = 0.9\ncost = 6.5\n", None)
    assert result.is_valid is False
    assert result.error == CONSTRAINT_VIOLATION_ERROR
    assert result.fitness == CONSTRAINT_VIOLATION_FITNESS
    assert result.metrics["is_valid"] is False
    # Raw metric values are reported untouched; the score carries no margin.
    assert result.metrics["cost"] == 6.5
    assert result.metadata["evaluator_reported_is_valid"] is True
    checks = result.metadata["constraint_checks"]
    assert checks["feasible"] is False
    assert checks["violated"] == ["cost"]
    assert checks["checks"][0]["margin"] == pytest.approx(-1.5)
    assert "scalarization" not in result.metadata
    json.dumps(result.to_dict(), allow_nan=False)


def test_evaluator_scores_feasible_candidate_with_recorded_scalarization(make_problem):
    problem = make_problem(
        constraints=[{"metric": "cost", "max": 5.0}], fitness_aggregation="weighted"
    )
    result = CascadeEvaluator(problem).evaluate("quality = 0.9\ncost = 3.0\n", None)
    assert result.is_valid is True
    assert result.fitness == pytest.approx((0.9 + 0.7) / 2)
    assert result.metadata["constraint_checks"]["feasible"] is True
    scalarization = result.metadata["scalarization"]
    assert scalarization["method"] == "weighted"
    assert scalarization["fitness"] == result.fitness
    assert [o["metric"] for o in scalarization["objectives"]] == ["quality", "cost"]


def test_evaluator_without_policy_keeps_primary_fitness(make_problem):
    problem = make_problem()
    result = CascadeEvaluator(problem).evaluate("quality = 0.25\ncost = 9.0\n", None)
    assert result.is_valid is True
    assert result.fitness == pytest.approx(0.25)
    assert "constraint_checks" not in result.metadata
    assert result.metadata["scalarization"]["method"] == "primary"


def test_domain_invalid_takes_precedence_over_constraints(make_problem):
    problem = make_problem(constraints=[{"metric": "cost", "max": 5.0}])
    src = _LINE_VALIDATOR.replace("'is_valid': True", "'is_valid': False")
    problem.validate_path.write_text(src, encoding="utf-8")
    result = CascadeEvaluator(problem).evaluate("quality = 0.9\ncost = 6.5\n", None)
    assert result.is_valid is False
    assert result.error == "domain_invalid"


def test_sampled_stage_reports_constraint_violation(make_problem):
    problem = make_problem(constraints=[{"metric": "cost", "max": 5.0}])
    evaluator = CascadeEvaluator(problem, stages=[{"name": "sampled", "samples": 2}])
    bad = evaluator.evaluate("quality = 0.9\ncost = 6.5\n", None)
    assert bad.is_valid is False
    assert bad.error == CONSTRAINT_VIOLATION_ERROR
    good = evaluator.evaluate("quality = 0.9\ncost = 1.0\n", None)
    assert good.is_valid is True
    assert math.isclose(good.fitness, 0.9)


def test_sampled_stage_checks_constraints_on_aggregate(make_problem):
    # A three-argument validator; the stage aggregate is scored and checked.
    problem = make_problem(
        constraints=[{"metric": "cost", "max": 5.0}], fitness_aggregation="mean"
    )
    problem.validate_path.write_text(
        "def evaluate(code, workspace, stage):\n"
        "    return {'quality': 0.5, 'cost': 2.0, 'is_valid': True}\n",
        encoding="utf-8",
    )
    result = CascadeEvaluator(
        problem, stages=[{"name": "sampled", "samples": 2}]
    ).evaluate("x = 1\n", None)
    assert result.is_valid is True
    assert result.metadata["constraint_checks"]["feasible"] is True
    assert result.metadata["scalarization"]["method"] == "mean"
    assert result.fitness == pytest.approx((0.5 + 0.8) / 2)
