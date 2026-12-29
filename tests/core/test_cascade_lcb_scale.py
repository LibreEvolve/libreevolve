"""Scale-safe diagnostics for the one-sided LCB gate."""

from __future__ import annotations

import json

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
