"""Offline tests for the controlled repeated-sampling baseline runner.

All samplers are deterministic fakes seeded from the run-local sample seed;
no model request is made.
"""
from __future__ import annotations

import copy
import json
import random

import pytest

from libreevolve.problems.benchmarks import repeated_sampling as rs
from libreevolve.problems.benchmarks.repeated_sampling import (
    CONTRACT_FIELDS,
    DISABLED_CONTROLS,
    DRIFT_CODES,
    ComparatorContract,
    GenerateSamplerAdapter,
    RepeatedSamplingConfig,
    RepeatedSamplingError,
    compare_runs,
    evolutionary_run_record,
    run_repeated_sampling,
)

TEMPLATE = "Improve this program:\n{program}\nReturn one fenced code block."
INITIAL = "def f():\n    return 0\n"


def make_config(**overrides: object) -> RepeatedSamplingConfig:
    values: dict[str, object] = {
        "prompt_template": TEMPLATE,
        "initial_program": INITIAL,
        "evaluator_id": "fake.constant_value",
        "target_metric": "value",
        "metric_direction": "maximize",
        "seed": 1234,
        "llm_call_budget": 8,
        "model_id": "fake-model",
        "evaluator_config": {"cases": 3},
        "request_parameters": {"temperature": 0.7},
    }
    values.update(overrides)
    return RepeatedSamplingConfig(**values)  # type: ignore[arg-type]


class SeededFakeSampler:
    """Returns a program whose constant comes from the per-sample seed."""

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.indices: list[int] = []

    def sample(self, prompt: str, *, sample_index: int, sample_seed: int) -> str:
        self.prompts.append(prompt)
        self.indices.append(sample_index)
        value = random.Random(sample_seed).randint(0, 100)
        return f"Here you go:\n```python\ndef f():\n    return {value}\n```\n"


def value_evaluator(program: str) -> dict[str, object]:
    namespace: dict[str, object] = {}
    exec(compile(program, "<candidate>", "exec"), namespace)  # noqa: S102 - fake
    func = namespace["f"]
    assert callable(func)
    return {"value": func()}


def test_runner_spends_exact_budget_on_one_fixed_prompt() -> None:
    sampler = SeededFakeSampler()
    run = run_repeated_sampling(make_config(), sampler, value_evaluator)

    assert run.llm_calls_used == 8
    assert sampler.indices == list(range(8))
    expected_prompt = TEMPLATE.replace("{program}", INITIAL)
    assert set(sampler.prompts) == {expected_prompt}
    record = run.to_record()
    assert record["controls"] == {name: False for name in DISABLED_CONTROLS}
    assert {s["prompt_sha256"] for s in record["samples"]} == {
        rs.sha256_text(expected_prompt)
    }


def test_runner_is_reproducible_and_seed_sensitive() -> None:
    first = run_repeated_sampling(make_config(), SeededFakeSampler(), value_evaluator)
    second = run_repeated_sampling(make_config(), SeededFakeSampler(), value_evaluator)
    other = run_repeated_sampling(
        make_config(seed=99), SeededFakeSampler(), value_evaluator
    )

    assert json.dumps(first.to_record(), sort_keys=True) == json.dumps(
        second.to_record(), sort_keys=True
    )
    assert first.best_score_by_call != other.best_score_by_call


def test_runner_does_not_touch_global_random_state() -> None:
    random.seed(7)
    expected = random.random()
    random.seed(7)
    run_repeated_sampling(make_config(), SeededFakeSampler(), value_evaluator)
    assert random.random() == expected


def test_best_so_far_curve_is_monotone_and_tracks_best_candidate() -> None:
    run = run_repeated_sampling(make_config(), SeededFakeSampler(), value_evaluator)
    curve = run.best_score_by_call
    assert all(b is not None for b in curve)
    assert curve == sorted(curve)  # type: ignore[type-var]
    best = max(s.oriented_score for s in run.samples if s.oriented_score is not None)
    assert run.best_oriented_score == best
    assert run.best_candidate is not None
    assert value_evaluator(run.best_candidate)["value"] == best


def test_minimize_direction_orients_scores() -> None:
    run = run_repeated_sampling(
        make_config(metric_direction="minimize"), SeededFakeSampler(), value_evaluator
    )
    raw = [s.target_value for s in run.samples]
    assert run.best_oriented_score == -min(v for v in raw if v is not None)
    for sample in run.samples:
        assert sample.oriented_score == -sample.target_value  # type: ignore[operator]


def test_failures_count_against_budget_and_are_not_fed_back() -> None:
    class FlakySampler(SeededFakeSampler):
        def sample(self, prompt: str, *, sample_index: int, sample_seed: int) -> str:
            text = super().sample(
                prompt, sample_index=sample_index, sample_seed=sample_seed
            )
            if sample_index % 3 == 0:
                raise RuntimeError("fake provider failure")
            if sample_index % 3 == 1:
                return "```python\ndef f():\n    return float('nan')\n```"
            return text

    sampler = FlakySampler()
    run = run_repeated_sampling(make_config(llm_call_budget=6), sampler, value_evaluator)

    assert run.llm_calls_used == 6
    assert [s.valid for s in run.samples] == [False, False, True] * 2
    assert run.samples[0].error is not None and "RuntimeError" in run.samples[0].error
    assert run.samples[1].error is not None and "must be finite" in run.samples[1].error
    assert len(set(sampler.prompts)) == 1
    assert run.samples[0].best_oriented_score is None


def test_missing_target_metric_is_invalid_sample() -> None:
    run = run_repeated_sampling(
        make_config(llm_call_budget=2), SeededFakeSampler(), lambda _p: {"other": 1.0}
    )
    assert not any(s.valid for s in run.samples)
    assert run.best_candidate is None


def test_generate_adapter_wraps_ensemble_shape() -> None:
    class FakeEnsemble:
        def __init__(self) -> None:
            self.roles: list[str] = []

        def generate(self, prompt: str, role: str = "mutation") -> tuple[str, int]:
            self.roles.append(role)
            return "```python\ndef f():\n    return 5\n```", len(self.roles) % 2

    ensemble = FakeEnsemble()
    adapter = GenerateSamplerAdapter(ensemble)
    run = run_repeated_sampling(make_config(llm_call_budget=3), adapter, value_evaluator)

    assert ensemble.roles == ["mutation"] * 3
    assert adapter.backend_indices == [1, 0, 1]
    assert run.best_oriented_score == 5.0


@pytest.mark.parametrize(
    "overrides",
    [
        {"prompt_template": "no placeholder"},
        {"metric_direction": "max"},
        {"seed": -1},
        {"seed": True},
        {"llm_call_budget": 0},
        {"evaluator_id": " "},
        {"request_parameters": {"temperature": float("nan")}},
    ],
)
def test_config_rejects_invalid_inputs(overrides: dict[str, object]) -> None:
    with pytest.raises(RepeatedSamplingError):
        make_config(**overrides)


def _matched_pair(
    **evo_overrides: object,
) -> tuple[rs.RepeatedSamplingRun, dict[str, object]]:
    config = make_config()
    baseline = run_repeated_sampling(config, SeededFakeSampler(), value_evaluator)
    evo_config = make_config(**evo_overrides) if evo_overrides else config
    curve = [float(i) for i in range(config.llm_call_budget)]
    evolutionary = evolutionary_run_record(
        evo_config.contract(),
        llm_calls_used=config.llm_call_budget,
        best_score_by_call=curve,
    )
    return baseline, evolutionary


def test_matched_runs_pass_parity() -> None:
    baseline, evolutionary = _matched_pair()
    report = compare_runs(baseline, evolutionary)

    assert report.ok, report.to_record()
    record = report.to_record()
    assert record["schema"] == rs.PARITY_REPORT_SCHEMA
    assert record["llm_call_budget"] == 8
    assert record["aligned_call_count"] == 8
    assert record["evolutionary_best_at_aligned_call"] == 7.0
    assert record["baseline_best_at_aligned_call"] == baseline.best_oriented_score
    assert "not evidence" in str(record["claim_boundary"])
    # Round-trips through JSON as a plain record.
    assert compare_runs(json.loads(json.dumps(baseline.to_record())), evolutionary).ok


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"prompt_template": TEMPLATE + "\nThink step by step."}, "prompt_drift"),
        ({"initial_program": "def f():\n    return 1\n"}, "prompt_drift"),
        ({"evaluator_id": "fake.other_evaluator"}, "evaluator_drift"),
        ({"evaluator_config": {"cases": 4}}, "evaluator_drift"),
        ({"target_metric": "runtime"}, "metric_drift"),
        ({"metric_direction": "minimize"}, "metric_drift"),
        ({"seed": 4321}, "seed_drift"),
        ({"llm_call_budget": 16}, "llm_budget_drift"),
        ({"model_id": "fake-model-2"}, "model_drift"),
        ({"request_parameters": {"temperature": 1.0}}, "request_parameter_drift"),
    ],
)
def test_comparator_rejects_drift(overrides: dict[str, object], code: str) -> None:
    baseline, evolutionary = _matched_pair(**overrides)
    report = compare_runs(baseline, evolutionary)
    assert not report.ok
    assert code in report.codes


def test_every_contract_field_has_a_drift_code() -> None:
    assert set(DRIFT_CODES) == set(CONTRACT_FIELDS)
    assert {"prompt_drift", "evaluator_drift", "metric_drift", "seed_drift",
            "llm_budget_drift"} <= set(DRIFT_CODES.values())


def test_comparator_rejects_llm_usage_over_budget_or_unequal() -> None:
    baseline, evolutionary = _matched_pair()
    over = dict(evolutionary, llm_calls_used=9)
    report = compare_runs(baseline, over)
    assert {"llm_budget_exceeded", "llm_calls_used_mismatch"} <= report.codes

    under = dict(evolutionary, llm_calls_used=5)
    assert "llm_calls_used_mismatch" in compare_runs(baseline, under).codes


def test_comparator_rejects_baseline_with_search_feedback() -> None:
    baseline, evolutionary = _matched_pair()
    tampered = copy.deepcopy(baseline.to_record())
    tampered["controls"]["archive"] = True  # type: ignore[index]
    tampered["samples"][3]["prompt_sha256"] = "0" * 64  # type: ignore[index]
    codes = compare_runs(tampered, evolutionary).codes
    assert {"baseline_control_enabled", "baseline_prompt_varied"} <= codes


def test_comparator_rejects_sample_index_gap_and_count_mismatch() -> None:
    baseline, evolutionary = _matched_pair()
    tampered = copy.deepcopy(baseline.to_record())
    del tampered["samples"][2]  # type: ignore[attr-defined]
    codes = compare_runs(tampered, evolutionary).codes
    assert {"sample_index_gap", "sample_count_mismatch"} <= codes


def test_comparator_rejects_swapped_kinds_bad_schema_and_contract() -> None:
    baseline, evolutionary = _matched_pair()
    codes = compare_runs(evolutionary, baseline.to_record()).codes
    assert "invalid_run_kind" in codes

    bad = dict(evolutionary, schema="other.v1")
    assert "invalid_schema" in compare_runs(baseline, bad).codes

    contract = dict(evolutionary["contract"])  # type: ignore[arg-type]
    contract["seed"] = "1234"
    bad_contract = dict(evolutionary, contract=contract)
    assert "invalid_contract" in compare_runs(baseline, bad_contract).codes


def test_comparator_rejects_non_monotone_curve() -> None:
    baseline, evolutionary = _matched_pair()
    bad = dict(evolutionary, best_score_by_call=[1.0, 0.5])
    assert "invalid_best_score_curve" in compare_runs(baseline, bad).codes


def test_contract_record_round_trips_and_rejects_unknown_fields() -> None:
    contract = make_config().contract()
    record = contract.to_record()
    assert ComparatorContract.from_record(record) == contract
    with pytest.raises(RepeatedSamplingError):
        ComparatorContract.from_record(dict(record, extra=1))
    with pytest.raises(RepeatedSamplingError):
        ComparatorContract.from_record(dict(record, evaluator_config_sha256="xyz"))


def test_extract_fenced_code() -> None:
    assert rs.extract_fenced_code("a\n```py\nx = 1\n```\nb") == "x = 1\n"
    assert rs.extract_fenced_code("plain text") == "plain text"
    assert rs.extract_fenced_code("```unterminated\nx") == "```unterminated\nx"
