"""Scale-safe diagnostics for the one-sided LCB gate."""

from __future__ import annotations

import json
import sys
from fractions import Fraction

import pytest

import libreevolve.core.cascade_stats as cascade_stats
from libreevolve.core.cascade_stats import CONTINUE, PROMOTE, REJECT, GateSpec, evaluate_gate, sequential_gate


def _spec(minimum: float) -> GateSpec:
    return GateSpec.from_config(
        "one_sided_lcb",
        {"min": minimum, "alpha": 0.1, "beta": 0.1},
        planned_samples=4,
    )


def test_lcb_decisions_are_scale_invariant_for_extreme_finite_samples(monkeypatch):
    monkeypatch.setattr(cascade_stats, "normal_quantile", lambda probability: 1.0)

    for scale in (1e-200, 1.0, 1e200):
        samples = [0.0, 2.0 * scale]
        assert evaluate_gate(_spec(0.0 * scale), samples, final=False).decision == PROMOTE
        assert evaluate_gate(_spec(2.0 * scale), samples, final=False).decision == REJECT
        assert evaluate_gate(_spec(1.5 * scale), samples, final=False).decision == CONTINUE


def test_lcb_diagnostics_are_strict_json_when_variance_is_outside_float_range(monkeypatch):
    monkeypatch.setattr(cascade_stats, "normal_quantile", lambda probability: 1.0)

    for scale in (1e-200, 1e200):
        decision = evaluate_gate(_spec(scale), [0.0, 2.0 * scale], final=False)
        json.dumps(decision.to_record(), allow_nan=False)
        assert decision.summary["standard_error"] == pytest.approx(scale)
        assert decision.summary["sample_variance"] is None


def test_lcb_sequential_prefixes_and_true_zero_variance_remain_valid(monkeypatch):
    monkeypatch.setattr(cascade_stats, "normal_quantile", lambda probability: 1.0)
    spec = _spec(0.5e-200)

    decision, trace = sequential_gate(spec, [0.0, 2e-200, 2e-200, 2e-200])
    assert [item.sample_count for item in trace] == [1, 2, 3]
    for item in trace:
        json.dumps(item.to_record(), allow_nan=False)
    assert decision.decision == PROMOTE

    flat = evaluate_gate(_spec(2e200), [2e200, 2e200], final=False)
    json.dumps(flat.to_record(), allow_nan=False)
    assert flat.decision == PROMOTE
    assert flat.summary["standard_error"] == 0.0
    assert flat.statistic is None


def test_lcb_ordinary_diagnostic_values_are_unchanged(monkeypatch):
    monkeypatch.setattr(cascade_stats, "normal_quantile", lambda probability: 1.0)
    result = evaluate_gate(_spec(0.0), [0.0, 2.0], final=False)

    assert result.decision == PROMOTE
    assert result.lower_bound == 0.0
    assert result.upper_bound == 2.0
    assert result.statistic == 1.0
    assert result.summary == {"mean": 1.0, "sample_variance": 2.0, "standard_error": 1.0}


@pytest.mark.parametrize("minimum", [1e-250, -1e-250])
def test_lcb_underflowed_z_score_has_half_tail_probability(minimum):
    result = evaluate_gate(_spec(minimum), [-1e100, 1e100], final=False)
    assert result.statistic is None
    assert result.p_value == 0.5
    assert result.decision == CONTINUE


@pytest.mark.parametrize("minimum, expected", [(1e100, 1.0), (-1e100, 0.0)])
def test_lcb_overflowed_z_score_keeps_extreme_tail(minimum, expected):
    result = evaluate_gate(_spec(minimum), [-1e-300, 1e-300], final=False)
    assert result.statistic is None
    assert result.p_value == expected


@pytest.mark.parametrize(
    "samples, lower, upper",
    [
        ([0.0, 0.0, 5e-324], None, 5e-324),
        ([0.0, 5e-324], -5e-324, 1e-323),
        ([0.0, 0.0, -5e-324], -5e-324, None),
        ([0.0, -5e-324], -1e-323, 5e-324),
    ],
)
def test_lcb_bounds_use_unrounded_subnormal_standard_error(samples, lower, upper):
    spec = GateSpec.from_config(
        "one_sided_lcb", {"min": 0.0, "alpha": 0.01, "beta": 0.01}, planned_samples=3
    )
    result = evaluate_gate(spec, samples, final=False)
    assert result.lower_bound == lower
    assert result.upper_bound == upper
    json.dumps(result.to_record(), allow_nan=False)


def test_lcb_unrepresentable_bounds_are_null():
    spec = GateSpec.from_config(
        "one_sided_lcb", {"min": 0.0, "alpha": 0.01, "beta": 0.01}, planned_samples=2
    )
    result = evaluate_gate(spec, [-1e308, 1e308], final=False)
    assert result.lower_bound is None
    assert result.upper_bound is None
    json.dumps(result.to_record(), allow_nan=False)


def test_lcb_exact_rational_margin_cancels_mean(monkeypatch):
    monkeypatch.setattr(cascade_stats, "normal_quantile", lambda probability: 1.0)
    result = evaluate_gate(_spec(0.0), [0.0, 0.0, 1.0], final=False)
    assert result.lower_bound == 0.0


@pytest.mark.parametrize("extra", [0, 2**100])
@pytest.mark.parametrize("sign", [1, -1])
def test_lcb_nonsquare_margin_nearly_cancels_mean(extra, sign):
    spec = _spec(0.0)
    z = cascade_stats.normal_quantile(1 - spec.alpha)
    scale = 2**300 + extra
    mean = int(Fraction(z) * scale)
    assert Fraction(mean) == Fraction(z) * scale
    samples = [sign * x for x in (mean - scale - 1, mean - scale + 1, mean - scale, mean + 3 * scale)]

    result = evaluate_gate(spec, samples, final=False)
    expected = float(Fraction(z) / (12 * scale))
    assert result.decision == CONTINUE
    if sign > 0:
        assert result.lower_bound == pytest.approx(-expected, rel=1e-14, abs=0)
    else:
        assert result.upper_bound == pytest.approx(expected, rel=1e-14, abs=0)
    json.dumps(result.to_record(), allow_nan=False)


@pytest.mark.parametrize("minimum", [-5e-324, 5e-324])
def test_lcb_smallest_subnormal_z_score_in_record_and_trace(minimum):
    spec = _spec(minimum)
    decision, trace = sequential_gate(spec, [-2.024022533073106, 2.024022533073106])
    record = cascade_stats.gate_record(spec, decision, trace, executed_samples=2)

    assert record["statistic"] == -minimum
    assert record["trace"][-1]["statistic"] == -minimum
    assert record["p_value"] == 0.5
    assert record["decision"] == CONTINUE


@pytest.mark.parametrize(
    "lower, offset, expected",
    [
        (0, 0, None),
        (1, -1, 5e-324),
        (1, 0, 1e-323),
        (2, 0, 1e-323),
        (2, 1, 1.5e-323),
        (2**52 - 1, 0, 2.0**-1022),
    ],
)
def test_subnormal_root_rounds_once_at_midpoints(lower, offset, expected):
    midpoint = Fraction(2 * lower + 1, 2**1075)
    squared = midpoint**2 + Fraction(offset, 2**2250)
    assert cascade_stats._sqrt_fraction(squared) == expected


@pytest.mark.parametrize("sign", [1, -1])
def test_lcb_z_score_overflow_near_midpoint_in_record_and_trace(sign):
    spec = _spec(-sign * 1.9774624483485474e306)
    decision, trace = sequential_gate(spec, [0.0, sign * 0.022])
    record = cascade_stats.gate_record(spec, decision, trace, executed_samples=2)

    assert record["statistic"] is None
    assert record["trace"][-1]["statistic"] is None
    assert record["decision"] == (PROMOTE if sign > 0 else REJECT)
    assert record["p_value"] == (0.0 if sign > 0 else 1.0)
    json.dumps(record, allow_nan=False)


def test_root_overflow_at_binary64_midpoint():
    midpoint_squared = Fraction(2**1024 - 2**970) ** 2
    assert cascade_stats._sqrt_fraction(midpoint_squared - 1) == sys.float_info.max
    assert cascade_stats._sqrt_fraction(midpoint_squared) is None


@pytest.mark.parametrize("sign, field", [(1, "upper_bound"), (-1, "lower_bound")])
@pytest.mark.parametrize("perturbation", [2**510, 2**520], ids=["finite", "overflow"])
def test_lcb_bound_overflow_in_record_and_trace(sign, field, perturbation):
    spec = GateSpec.from_config(
        "one_sided_lcb",
        {"min": 0, "alpha": 0.001, "beta": 0.001, "min_samples": 4},
        planned_samples=4,
    )
    z = Fraction(cascade_stats.normal_quantile(Fraction(999, 1000)))
    midpoint = 2**1024 - 2**970
    scale = 2**1020
    mean = midpoint - int(z * scale) - 1
    offsets = (-scale - perturbation, -scale + perturbation, -scale, 3 * scale)
    samples = [sign * (mean + offset) for offset in offsets]

    # Both roots truncate to scale, but only the larger perturbation
    # pushes the exact bound past the overflow midpoint.
    se_squared = scale**2 + Fraction(perturbation**2, 6)
    overflows = z**2 * se_squared >= (midpoint - mean) ** 2
    assert overflows == (perturbation == 2**520)
    expected = None if overflows else sign * sys.float_info.max

    decision, trace = sequential_gate(spec, samples)
    record = cascade_stats.gate_record(spec, decision, trace, executed_samples=4)
    assert record[field] == expected
    assert record["trace"][-1][field] == expected
    json.dumps(record, allow_nan=False)


@pytest.mark.parametrize("upper", [True, False])
def test_bound_opposing_mean_just_below_overflow(upper):
    sign = 1 if upper else -1
    mean = Fraction(-sign * 2**1020)
    distance = 2**1024 - 2**970 + abs(mean)
    bound = cascade_stats._confidence_bound(mean, distance**2 - 1, 1.0, upper=upper)
    assert bound == sign * sys.float_info.max
    assert cascade_stats._confidence_bound(mean, distance**2, 1.0, upper=upper) is None
