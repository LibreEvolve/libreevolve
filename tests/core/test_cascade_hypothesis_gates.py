"""Statistical promotion gates for multi-sample cascade stages (offline)."""

from __future__ import annotations

import json
import shutil
import tempfile
from fractions import Fraction
from pathlib import Path

import pytest

import libreevolve.core.cascade_stats as cascade_stats
from libreevolve.core.cascade_stats import (
    CONTINUE,
    GATE_POLICIES,
    PROMOTE,
    REJECT,
    GateConfigError,
    GateSpec,
    binomial_upper_tail,
    evaluate_gate,
    exact_fraction,
    gate_record,
    sequential_gate,
)
from libreevolve.core.config import ConfigError, _validate_eval_stages
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.loader import Problem

SEED_SCORE_VALIDATOR = (
    "def evaluate(code, workspace, stage):\n"
    "    seed = stage['seed']\n"
    "    return {'score': max(seed, 0.0), 'is_valid': seed >= 0}\n"
)


def _spec(policy: str, samples: int = 10, **params) -> GateSpec:
    return GateSpec.from_config(policy, params, planned_samples=samples)


def _unit_z(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make both normal quantiles exactly 1 so boundaries are rational."""

    monkeypatch.setattr(cascade_stats, "normal_quantile", lambda probability: 1.0)


# --- configuration -----------------------------------------------------------


def test_supported_gate_policies_are_exactly_the_four_documented():
    assert set(GATE_POLICIES) == {"threshold", "one_sided_lcb", "wilson_binomial", "sprt"}


def test_configured_numbers_convert_to_exact_decimal_fractions():
    assert exact_fraction("x", 0.05) == Fraction(1, 20)
    assert exact_fraction("x", 0.1) + exact_fraction("x", 0.2) == Fraction(3, 10)
    assert exact_fraction("x", 3) == Fraction(3)
    for bad in (True, float("nan"), float("inf"), "0.1", None):
        with pytest.raises(GateConfigError):
            exact_fraction("x", bad)


@pytest.mark.parametrize(
    ("policy", "params", "match"),
    [
        ("bayes", {}, "gate_policy must be one of"),
        ("one_sided_lcb", {"min": 0.5, "alpha": 0.05}, "beta is required"),
        ("one_sided_lcb", {"min": 0.5, "alpha": 0.5, "beta": 0.1}, "alpha must be > 0 and < 0.5"),
        ("one_sided_lcb", {"min": 0.5, "alpha": 0.05, "beta": 0.1, "min_samples": 1}, "min_samples"),
        ("one_sided_lcb", {"min": 0.5, "alpha": 0.05, "beta": 0.1, "p0": 0.2}, "unsupported fields"),
        ("one_sided_lcb", {"metric": "is_valid", "min": 0.5, "alpha": 0.05, "beta": 0.1}, "numeric"),
        ("wilson_binomial", {"min_success_rate": 1.0, "alpha": 0.05, "beta": 0.1}, "min_success_rate"),
        ("wilson_binomial", {"metric": "score", "min_success_rate": 0.5, "alpha": 0.05, "beta": 0.1}, "success_threshold is required"),
        ("sprt", {"p0": 0.5, "p1": 0.5, "alpha": 0.05, "beta": 0.1}, "p1 must be > p0"),
        ("sprt", {"p0": 0.2, "p1": 0.5, "alpha": 0.6, "beta": 0.4}, "alpha \\+ beta must be < 1"),
        ("threshold", {"min": 0.5, "early_stopping": True}, "early_stopping is not supported"),
        ("threshold", {"min": 0.5, "min_samples": 11}, "samples must be >= gate.min_samples"),
    ],
)
def test_invalid_gate_configs_are_refused(policy, params, match):
    with pytest.raises(GateConfigError, match=match):
        _spec(policy, **params)


def _stage(**overrides) -> dict:
    stage = {
        "name": "noisy",
        "samples": 4,
        "gate_policy": "one_sided_lcb",
        "gate": {"metric": "score", "min": 0.5, "alpha": 0.05, "beta": 0.1},
    }
    stage.update(overrides)
    return stage


def test_eval_stage_config_validates_gate_fields():
    _validate_eval_stages([_stage()])
    with pytest.raises(ConfigError, match="gate requires"):
        _validate_eval_stages([{k: v for k, v in _stage().items() if k != "gate_policy"}])
    with pytest.raises(ConfigError, match="cannot both be configured"):
        _validate_eval_stages(
            [
                _stage(
                    hypothesis_test={
                        "type": "one_sided_lower_confidence_bound",
                        "metric": "score",
                        "min": 0.5,
                    }
                )
            ]
        )
    with pytest.raises(ConfigError, match="alpha must be"):
        _validate_eval_stages(
            [_stage(gate={"metric": "score", "min": 0.5, "alpha": 0.0, "beta": 0.1})]
        )
    with pytest.raises(ConfigError, match="manifest-safe"):
        _validate_eval_stages(
            [_stage(gate={"metric": "bad metric!", "min": 0.5, "alpha": 0.05, "beta": 0.1})]
        )


# --- threshold ---------------------------------------------------------------


def test_threshold_gate_decides_only_on_the_planned_sample_and_tie_promotes():
    spec = _spec("threshold", samples=2, metric="score", min=0.4)
    assert evaluate_gate(spec, [0.7], final=False).decision == CONTINUE
    # In floats (0.7 + 0.1) / 2 < 0.4; the exact mean equals the threshold.
    assert (0.7 + 0.1) / 2 < 0.4
    tie = evaluate_gate(spec, [0.7, 0.1], final=True)
    assert tie.decision == PROMOTE
    assert tie.reason == "mean_at_or_above_threshold"
    below = evaluate_gate(spec, [0.7, 0.0999], final=True)
    assert below.decision == REJECT
    assert below.reason == "mean_below_threshold"


def test_threshold_gate_rejects_when_minimum_samples_are_missing():
    spec = _spec("threshold", samples=3, min=0.0, min_samples=3)
    decision, trace = sequential_gate(spec, [1.0, 1.0])
    assert decision.decision == CONTINUE
    final = evaluate_gate(spec, [1.0, 1.0], final=True)
    assert final.decision == REJECT
    assert final.reason == "insufficient_samples"
    assert len(trace) == 2


# --- one-sided LCB -----------------------------------------------------------


def test_lcb_zero_variance_at_threshold_promotes_and_below_rejects():
    spec = _spec("one_sided_lcb", min=0.5, alpha=0.05, beta=0.05)
    at = evaluate_gate(spec, [0.5, 0.5], final=False)
    assert at.decision == PROMOTE
    assert at.lower_bound == at.upper_bound == 0.5
    assert at.p_value == 0.0
    assert at.statistic is None
    below = evaluate_gate(spec, [0.25, 0.25], final=False)
    assert below.decision == REJECT
    assert below.reason == "upper_confidence_bound_at_or_below_min"
    assert below.p_value == 1.0


def test_lcb_waits_for_minimum_samples_before_deciding():
    spec = _spec("one_sided_lcb", min=0.5, alpha=0.05, beta=0.05, min_samples=4)
    decision, trace = sequential_gate(spec, [0.9, 0.9, 0.9, 0.9, 0.9])
    assert [step.decision for step in trace] == [CONTINUE, CONTINUE, CONTINUE, PROMOTE]
    assert trace[0].reason == "insufficient_samples"
    assert decision.sample_count == 4


def test_lcb_promotes_and_rejects_exactly_at_the_bounds(monkeypatch):
    _unit_z(monkeypatch)
    # mean 1, sample variance 2, n 2 -> se 1: LCB = 0 and UCB = 2.
    assert evaluate_gate(_spec("one_sided_lcb", min=0.0, alpha=0.1, beta=0.1), [0.0, 2.0], final=False).decision == PROMOTE
    assert evaluate_gate(_spec("one_sided_lcb", min=1e-12, alpha=0.1, beta=0.1), [0.0, 2.0], final=False).decision == CONTINUE
    assert evaluate_gate(_spec("one_sided_lcb", min=2.0, alpha=0.1, beta=0.1), [0.0, 2.0], final=False).decision == REJECT
    still_open = evaluate_gate(_spec("one_sided_lcb", min=1.999999, alpha=0.1, beta=0.1), [0.0, 2.0], final=False)
    assert still_open.decision == CONTINUE
    final = evaluate_gate(_spec("one_sided_lcb", min=1.999999, alpha=0.1, beta=0.1), [0.0, 2.0], final=True)
    assert final.decision == REJECT
    assert final.reason == "lower_confidence_bound_below_min"


def test_lcb_without_early_stopping_waits_for_the_planned_samples():
    spec = _spec("one_sided_lcb", samples=3, min=0.5, alpha=0.05, beta=0.05, early_stopping=False)
    decision, trace = sequential_gate(spec, [0.9, 0.9, 0.9])
    assert [step.decision for step in trace] == [CONTINUE, CONTINUE, PROMOTE]
    assert decision.final is True


# --- Wilson binomial ---------------------------------------------------------


def test_wilson_score_test_decides_exactly_at_the_bounds(monkeypatch):
    _unit_z(monkeypatch)
    spec = _spec("wilson_binomial", min_success_rate=0.5, alpha=0.1, beta=0.1)
    # (k - n p0)**2 >= z**2 n p0 (1 - p0) = 1 for n = 4.
    outcomes = {
        k: evaluate_gate(spec, [True] * k + [False] * (4 - k), final=False).decision
        for k in range(5)
    }
    assert outcomes == {0: REJECT, 1: REJECT, 2: CONTINUE, 3: PROMOTE, 4: PROMOTE}


@pytest.mark.parametrize("trials", range(1, 13))
def test_wilson_exact_decision_agrees_with_the_reported_float_bounds(trials):
    spec = _spec("wilson_binomial", samples=12, min_success_rate=0.3, alpha=0.05, beta=0.2)
    for successes in range(trials + 1):
        decision = evaluate_gate(spec, [True] * successes + [False] * (trials - successes), final=False)
        assert (decision.decision == PROMOTE) == (decision.lower_bound >= 0.3)
        if decision.decision != PROMOTE:
            assert (decision.decision == REJECT) == (decision.upper_bound <= 0.3)
        assert 0.0 <= decision.lower_bound <= decision.upper_bound <= 1.0


def test_wilson_p_value_is_the_exact_binomial_tail():
    spec = _spec("wilson_binomial", min_success_rate=0.5, alpha=0.05, beta=0.05)
    decision = evaluate_gate(spec, [True, True, True], final=False)
    assert binomial_upper_tail(3, 3, Fraction(1, 2)) == Fraction(1, 8)
    assert decision.p_value == 0.125
    assert decision.summary == {"successes": 3, "failures": 0}


# --- SPRT --------------------------------------------------------------------


def test_sprt_promotes_exactly_at_the_upper_boundary():
    # Success ratio 2, failure ratio 2/3, A = (1 - 0.2) / 0.1 = 8 = 2**3.
    spec = _spec("sprt", p0=0.25, p1=0.5, alpha=0.1, beta=0.2)
    decision, trace = sequential_gate(spec, [True, True, True, True])
    assert [step.decision for step in trace] == [CONTINUE, CONTINUE, PROMOTE]
    assert decision.reason == "sprt_accepted_h1"
    assert decision.statistic == pytest.approx(decision.critical_values["log_accept_h1"])


def test_sprt_rejects_exactly_at_the_lower_boundary():
    # B = 0.4 / 0.9 = 4/9 = (2/3)**2, reached after two failures.
    spec = _spec("sprt", p0=0.25, p1=0.5, alpha=0.1, beta=0.4)
    decision, trace = sequential_gate(spec, [False, False, False])
    assert [step.decision for step in trace] == [CONTINUE, REJECT]
    assert decision.reason == "sprt_accepted_h0"
    assert decision.sample_count == 2


def test_sprt_truncates_to_reject_when_undecided_at_planned_samples():
    spec = _spec("sprt", samples=4, p0=0.25, p1=0.5, alpha=0.05, beta=0.05)
    decision, _ = sequential_gate(spec, [True, False, True, False])
    assert decision.decision == REJECT
    assert decision.final is True
    assert decision.reason == "sprt_truncated_undecided"


# --- records and determinism -------------------------------------------------


def test_gate_record_is_deterministic_and_json_safe():
    spec = _spec("wilson_binomial", samples=8, min_success_rate=0.5, alpha=0.1, beta=0.1)
    observations = [False, False, True, False, False, False, False, False]
    records = []
    for _ in range(2):
        decision, trace = sequential_gate(spec, observations)
        records.append(
            gate_record(spec, decision, trace, executed_samples=len(trace), seeds=list(range(8)))
        )
    assert records[0] == records[1]
    record = records[0]
    json.dumps(record, allow_nan=False)
    assert record["gate_policy"] == "wilson_binomial"
    assert record["decision"] == REJECT
    assert record["passed"] is False
    assert record["sample_count"] == len(record["trace"]) == len(record["seeds"])
    assert record["stopped_early"] is True
    assert record["pruning_reason"] == "wilson_upper_bound_at_or_below_min_success_rate"
    for key in ("lower_bound", "upper_bound", "p_value"):
        assert isinstance(record[key], float)


# --- CascadeEvaluator integration --------------------------------------------


@pytest.fixture
def problem():
    d = Path(tempfile.mkdtemp())
    (d / "validate.py").write_text(SEED_SCORE_VALIDATOR, encoding="utf-8")
    yield Problem(
        name="t",
        task_description="t",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=d / "validate.py",
        initial_programs=[],
        problem_dir=d,
    )
    shutil.rmtree(d, ignore_errors=True)


def _evaluate(problem: Problem, **stage):
    stage.setdefault("name", "noisy")
    stage.setdefault("samples", len(stage.get("seeds", [])))
    result = CascadeEvaluator(problem, stages=[stage]).evaluate("x=1", None)
    return result, result.metadata["configured_stage_results"][0]


def test_cascade_lcb_gate_promotes_early_and_records_statistics(problem):
    result, stage = _evaluate(
        problem,
        seeds=[0.9] * 6,
        gate_policy="one_sided_lcb",
        gate={"metric": "score", "min": 0.5, "alpha": 0.05, "beta": 0.1},
    )
    assert result.is_valid is True
    gate = stage["statistical_gate"]
    assert gate["decision"] == PROMOTE
    assert gate["sample_count"] == gate["executed_samples"] == 2
    assert gate["planned_samples"] == 6
    assert gate["stopped_early"] is True
    assert gate["lower_bound"] == gate["upper_bound"] == 0.9
    assert gate["p_value"] == 0.0
    assert gate["seeds"] == [0.9, 0.9]
    assert stage["pruning_reason"] is None
    assert result.metadata["sample_execution"]["completed_samples"] == 2


def test_cascade_lcb_gate_prunes_weak_candidate_early(problem):
    result, stage = _evaluate(
        problem,
        seeds=[0.1, 0.12, 0.9, 0.9, 0.9],
        gate_policy="one_sided_lcb",
        gate={"metric": "score", "min": 0.5, "alpha": 0.05, "beta": 0.2},
    )
    assert result.is_valid is False
    assert result.error == "statistical_gate_rejected"
    assert stage["stop_reason"] == "statistical_gate_rejected"
    assert stage["passed"] is False
    gate = stage["statistical_gate"]
    assert gate["decision"] == REJECT
    assert gate["executed_samples"] == 2
    assert gate["upper_bound"] < 0.5
    assert stage["pruning_reason"] == "upper_confidence_bound_at_or_below_min"


def test_cascade_sprt_gate_promotes_on_success_threshold(problem):
    result, stage = _evaluate(
        problem,
        seeds=[1.0, 0.8, 0.6, 0.0, 0.0, 0.0],
        gate_policy="sprt",
        gate={"metric": "score", "success_threshold": 0.5, "p0": 0.25, "p1": 0.5, "alpha": 0.1, "beta": 0.2},
    )
    assert result.is_valid is True
    gate = stage["statistical_gate"]
    assert gate["decision"] == PROMOTE
    assert gate["sample_count"] == 3
    assert gate["reason"] == "sprt_accepted_h1"


def test_cascade_wilson_gate_rejects_failing_success_rate(problem):
    result, stage = _evaluate(
        problem,
        seeds=[0.1, 0.2, 0.9, 0.9],
        gate_policy="wilson_binomial",
        gate={"metric": "score", "success_threshold": 0.5, "min_success_rate": 0.5, "alpha": 0.1, "beta": 0.1},
    )
    assert result.error == "statistical_gate_rejected"
    gate = stage["statistical_gate"]
    assert gate["sample_count"] == 2
    assert gate["pruning_reason"] == "wilson_upper_bound_at_or_below_min_success_rate"


def test_cascade_threshold_gate_uses_exact_mean_on_all_samples(problem):
    result, stage = _evaluate(
        problem,
        seeds=[0.7, 0.1],
        gate_policy="threshold",
        gate={"metric": "score", "min": 0.4},
    )
    gate = stage["statistical_gate"]
    assert gate["decision"] == PROMOTE
    assert gate["sample_count"] == 2
    assert gate["stopped_early"] is False
    assert stage["passed"] is True


def test_cascade_invalid_sample_prunes_the_stage(problem):
    result, stage = _evaluate(
        problem,
        seeds=[0.9, -1.0, 0.9, 0.9],
        gate_policy="one_sided_lcb",
        gate={"metric": "score", "min": 0.5, "alpha": 0.05, "beta": 0.1, "min_samples": 3},
    )
    assert result.is_valid is False
    gate = stage["statistical_gate"]
    assert gate["decision"] == REJECT
    assert gate["executed_samples"] == 2
    assert gate["pruning_reason"] == "invalid_sample"
    assert gate["trace"][-1]["summary"]["pruned_sample_index"] == 1


def test_cascade_gate_decision_is_the_same_with_parallel_samples(problem):
    stage = {
        "seeds": [0.6, 0.2, 0.3, 0.1, 0.2, 0.9],
        "gate_policy": "one_sided_lcb",
        "gate": {"metric": "score", "min": 0.5, "alpha": 0.05, "beta": 0.2, "min_samples": 3},
    }
    _, sequential = _evaluate(problem, **stage)
    _, parallel = _evaluate(problem, sample_workers=3, **stage)
    seq_gate = sequential["statistical_gate"]
    par_gate = parallel["statistical_gate"]
    assert par_gate["executed_samples"] == 6
    assert seq_gate["executed_samples"] == seq_gate["sample_count"]
    for key in ("decision", "sample_count", "lower_bound", "upper_bound", "p_value", "trace", "seeds", "pruning_reason"):
        assert seq_gate[key] == par_gate[key], key


def test_gate_rejects_runs_that_stop_before_planned_samples_undecided():
    from libreevolve.core.evaluator import EvaluationResult, _statistical_gate_record

    spec = _spec("one_sided_lcb", samples=5, metric="score", min=0.5, alpha=0.05, beta=0.05)
    results = [
        EvaluationResult(fitness=value, metrics={"score": value}, is_valid=True)
        for value in (0.4, 0.6, 0.5)
    ]
    record = _statistical_gate_record(spec, results, [1, 2, 3, 4, 5])
    assert record["decision"] == REJECT
    assert record["reason"] == "samples_incomplete"
    assert record["sample_count"] == record["executed_samples"] == 3
    assert record["seeds"] == [1, 2, 3]
