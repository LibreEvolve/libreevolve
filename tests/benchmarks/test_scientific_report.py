"""Offline tests for the comparator fairness audit and effect-size report.

All run records are synthetic: scores come from a seeded ``random.Random``
and no model, evaluator or network call is made.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import random
import statistics

import pytest

from libreevolve.problems.benchmarks import scientific_report as sr
from libreevolve.problems.benchmarks.scientific_report import (
    ArmRunRecord,
    ComparisonSpec,
    ComputeBudget,
    ComputeUsage,
    FairnessIssue,
    ScientificReportError,
    UnfairComparisonError,
    audit_fairness,
    bootstrap_mean_ci,
    build_scientific_report,
    cliffs_delta,
    exact_sign_flip_p_value,
    paired_effect_size,
    percentile,
    require_fair_comparison,
    summarize_variability,
)


def digest(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


SEEDS = (11, 12, 13, 14, 15, 16)
BUDGET = ComputeBudget(llm_calls=40, evaluations=40, wall_clock_seconds=600.0)


def make_run(arm: str, seed: int, score: float, **overrides: object) -> ArmRunRecord:
    values: dict[str, object] = {
        "arm": arm,
        "seed": seed,
        "model_id": "fake-model-a",
        "request_parameters_sha256": digest("temperature=0.7"),
        "evaluator_id": "fake.binpacking_waste",
        "evaluator_version": "1.0.0",
        "evaluator_config_sha256": digest("cases=8"),
        "heldout_split_sha256": digest("heldout-v1"),
        "metric": "waste",
        "metric_direction": "minimize",
        "score": score,
        "compute_budget": BUDGET,
        "compute_usage": ComputeUsage(llm_calls=40, evaluations=38, wall_clock_seconds=120.0),
    }
    values.update(overrides)
    return ArmRunRecord(**values)  # type: ignore[arg-type]


def synthetic_runs(shift: float = 1.5, noise: float = 0.4, rng_seed: int = 7) -> list[ArmRunRecord]:
    """Baseline waste ~10 per seed; treatment lowers waste by ``shift``."""
    rng = random.Random(rng_seed)
    runs: list[ArmRunRecord] = []
    for seed in SEEDS:
        difficulty = rng.uniform(-1.0, 1.0)
        runs.append(make_run("baseline", seed, 10.0 + difficulty + rng.gauss(0, noise)))
        runs.append(
            make_run("treatment", seed, 10.0 - shift + difficulty + rng.gauss(0, noise))
        )
    return runs


SPEC = ComparisonSpec(
    baseline_arm="baseline", treatment_arm="treatment", bootstrap_resamples=1_000, bootstrap_seed=3
)


def replace_arm(runs: list[ArmRunRecord], arm: str, **changes: object) -> list[ArmRunRecord]:
    return [dataclasses.replace(run, **changes) if run.arm == arm else run for run in runs]


def count_budget_records(budget: ComputeBudget) -> list[dict[str, object]]:
    return [
        dataclasses.replace(
            run, compute_budget=budget, compute_usage=ComputeUsage(llm_calls=5, evaluations=5)
        ).to_record()
        for run in synthetic_runs()
    ]


# Fair comparisons -----------------------------------------------------------


def test_fair_comparison_reports_effect_ci_and_variability() -> None:
    report = build_scientific_report(synthetic_runs(), SPEC)
    assert report.valid
    assert report.issues == ()
    assert report.seeds == SEEDS
    assert report.metric == "waste"
    assert report.metric_direction == "minimize"
    effect = report.effect
    assert effect is not None
    # Minimize metric: oriented (negated) scores make the treatment better.
    assert effect.mean_difference > 0
    assert effect.ci_low <= effect.mean_difference <= effect.ci_high
    assert effect.ci_excludes_zero
    assert effect.wins == len(SEEDS)
    assert effect.cliffs_delta > 0
    assert effect.exact_sign_flip_p_value == pytest.approx(2 / 2 ** len(SEEDS))
    assert report.baseline_variability is not None
    assert report.baseline_variability.replicates == len(SEEDS)
    assert report.baseline_variability.sample_std > 0


def test_report_is_deterministic_under_bootstrap_seed() -> None:
    first = build_scientific_report(synthetic_runs(), SPEC).to_record()
    second = build_scientific_report(list(reversed(synthetic_runs())), SPEC).to_record()
    assert first == second
    other = build_scientific_report(
        synthetic_runs(), dataclasses.replace(SPEC, bootstrap_seed=4)
    ).to_record()
    assert other["effect"]["mean_difference"] == first["effect"]["mean_difference"]
    assert (other["effect"]["ci_low"], other["effect"]["ci_high"]) != (
        first["effect"]["ci_low"],
        first["effect"]["ci_high"],
    )


def test_bootstrap_does_not_touch_global_random_state() -> None:
    random.seed(99)
    expected = random.random()
    random.seed(99)
    build_scientific_report(synthetic_runs(), SPEC)
    assert random.random() == expected


def test_record_is_json_serialisable_and_marks_scope() -> None:
    record = build_scientific_report(synthetic_runs(), SPEC).to_record()
    text = json.dumps(record, allow_nan=False, sort_keys=True)
    assert json.loads(text) == record
    assert record["schema"] == sr.SCIENTIFIC_COMPARISON_SCHEMA
    assert record["evidence_scope"] == "offline_run_records"
    assert record["published_result_reproduced"] is False
    assert record["effect"]["ci_method"] == "percentile_bootstrap"


def test_no_effect_ci_covers_zero() -> None:
    report = build_scientific_report(synthetic_runs(shift=0.0, noise=1.0), SPEC)
    assert report.valid and report.effect is not None
    assert report.effect.ci_low < 0 < report.effect.ci_high
    assert not report.effect.ci_excludes_zero


def test_runs_of_other_arms_are_ignored() -> None:
    runs = synthetic_runs() + [make_run("ablation", 99, 3.0, model_id="other")]
    assert build_scientific_report(runs, SPEC).valid


@pytest.mark.parametrize(
    "usage",
    [{"llm_calls": 5, "evaluations": 0}, {"evaluations": 5}],
    ids=["explicit-zero", "unbounded-count-omitted"],
)
def test_count_budget_accepts_reported_usage(usage: dict[str, int]) -> None:
    records = count_budget_records(ComputeBudget(evaluations=5))
    records[1]["compute_usage"] = usage
    runs = [ArmRunRecord.from_record(record) for record in json.loads(json.dumps(records))]

    assert build_scientific_report(runs, SPEC).valid
    round_trip = ArmRunRecord.from_record(json.loads(json.dumps(runs[1].to_record())))
    assert round_trip.compute_usage == runs[1].compute_usage == ComputeUsage(
        llm_calls=usage.get("llm_calls"), evaluations=usage["evaluations"]
    )


# Refusals -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"model_id": "fake-model-b"}, sr.MODEL_MISMATCH),
        ({"request_parameters_sha256": digest("temperature=1.0")}, sr.REQUEST_PARAMETERS_MISMATCH),
        ({"evaluator_id": "fake.other"}, sr.EVALUATOR_MISMATCH),
        ({"evaluator_version": "1.1.0"}, sr.EVALUATOR_VERSION_MISMATCH),
        ({"evaluator_config_sha256": digest("cases=9")}, sr.EVALUATOR_CONFIG_MISMATCH),
        ({"heldout_split_sha256": digest("heldout-v2")}, sr.HELDOUT_SPLIT_MISMATCH),
        ({"metric": "bins"}, sr.METRIC_MISMATCH),
        ({"metric_direction": "maximize"}, sr.METRIC_MISMATCH),
        ({"compute_budget": ComputeBudget(llm_calls=80, evaluations=40, wall_clock_seconds=600.0)},
         sr.COMPUTE_BUDGET_MISMATCH),
        ({"compute_budget": ComputeBudget(llm_calls=40, evaluations=40)},
         sr.COMPUTE_BUDGET_MISMATCH),
    ],
)
def test_misaligned_field_invalidates_comparison(changes: dict[str, object], code: str) -> None:
    runs = replace_arm(synthetic_runs(), "treatment", **changes)
    report = build_scientific_report(runs, SPEC)
    assert not report.valid
    assert code in report.codes
    assert report.effect is None
    assert report.baseline_variability is None
    record = report.to_record()
    assert record["valid"] is False
    assert record["effect"] is None
    assert any(issue["code"] == code for issue in record["issues"])


def test_misaligned_seeds_invalidate_comparison() -> None:
    runs = [
        dataclasses.replace(run, seed=run.seed + 100) if run.arm == "treatment" and run.seed == 16 else run
        for run in synthetic_runs()
    ]
    report = build_scientific_report(runs, SPEC)
    assert report.codes == {sr.SEED_MISMATCH}
    (issue,) = report.issues
    assert "[16]" in issue.detail and "[116]" in issue.detail


def test_missing_replicate_is_a_seed_mismatch() -> None:
    runs = [r for r in synthetic_runs() if not (r.arm == "treatment" and r.seed == 11)]
    assert sr.SEED_MISMATCH in build_scientific_report(runs, SPEC).codes


def test_budget_overrun_invalidates_comparison() -> None:
    runs = synthetic_runs()
    runs[1] = dataclasses.replace(runs[1], compute_usage=ComputeUsage(llm_calls=41, evaluations=38))
    report = build_scientific_report(runs, SPEC)
    assert sr.BUDGET_OVERRUN in report.codes
    details = " ".join(issue.detail for issue in report.issues)
    assert "llm_calls" in details
    assert "wall_clock_seconds_unreported" in details
    assert "exceeded llm_calls; unreported usage: wall_clock_seconds_unreported" in details


@pytest.mark.parametrize(
    ("usage", "detail"),
    [
        (ComputeUsage(), "unreported usage: llm_calls_unreported, evaluations_unreported, wall_clock_seconds_unreported"),
        (ComputeUsage(llm_calls=41, evaluations=41, wall_clock_seconds=601),
         "exceeded llm_calls, evaluations, wall_clock_seconds"),
        (ComputeUsage(llm_calls=41, evaluations=None, wall_clock_seconds=601),
         "exceeded llm_calls, wall_clock_seconds; unreported usage: evaluations_unreported"),
    ],
)
def test_budget_issue_distinguishes_missing_usage_from_overruns(
    usage: ComputeUsage, detail: str
) -> None:
    runs = synthetic_runs()
    runs[1] = dataclasses.replace(runs[1], compute_usage=usage)
    report = build_scientific_report(runs, SPEC)
    (issue,) = report.issues
    assert issue.code == sr.BUDGET_OVERRUN
    assert issue.detail == f"arm {runs[1].arm!r} seed {runs[1].seed} {detail}"
    assert not report.valid
    assert report.effect is None


@pytest.mark.parametrize(
    ("budget", "usage", "reason"),
    [
        (ComputeBudget(evaluations=5), None, "evaluations_unreported"),
        (ComputeBudget(evaluations=5), {"llm_calls": 5}, "evaluations_unreported"),
        (ComputeBudget(llm_calls=5, evaluations=5), {"evaluations": 5}, "llm_calls_unreported"),
        (ComputeBudget(evaluations=5), {"llm_calls": 5, "evaluations": 6}, "evaluations"),
    ],
    ids=["missing-usage", "missing-evaluations", "missing-llm-calls", "reported-overrun"],
)
def test_count_budget_refuses_missing_or_excess_usage(
    budget: ComputeBudget, usage: dict[str, int] | None, reason: str
) -> None:
    records = count_budget_records(budget)
    if usage is None:
        del records[1]["compute_usage"]
    else:
        records[1]["compute_usage"] = usage
    runs = [ArmRunRecord.from_record(record) for record in json.loads(json.dumps(records))]

    report = build_scientific_report(runs, SPEC)
    assert not report.valid
    (issue,) = report.issues
    assert issue.code == sr.BUDGET_OVERRUN
    assert issue.field == "compute_usage"
    assert reason in issue.detail.split()
    assert report.effect is None
    assert report.baseline_variability is None
    assert report.treatment_variability is None

    run = runs[1]
    round_trip = ArmRunRecord.from_record(json.loads(json.dumps(run.to_record())))
    reported = usage or {}
    assert round_trip.compute_usage == run.compute_usage == ComputeUsage(
        llm_calls=reported.get("llm_calls"), evaluations=reported.get("evaluations")
    )
    runs[1] = round_trip
    assert build_scientific_report(runs, SPEC) == report


def test_inconsistent_values_within_an_arm_are_refused() -> None:
    runs = synthetic_runs()
    runs[2] = dataclasses.replace(runs[2], evaluator_version="0.9.0")
    report = build_scientific_report(runs, SPEC)
    assert sr.INCONSISTENT_ARM in report.codes


def test_duplicate_seed_and_insufficient_replicates() -> None:
    runs = [make_run(arm, 11, 1.0) for arm in ("baseline", "treatment")]
    runs += [make_run(arm, 12, 2.0) for arm in ("baseline", "treatment")]
    runs.append(make_run("baseline", 11, 1.5))
    report = build_scientific_report(runs, SPEC)
    assert {sr.DUPLICATE_SEED, sr.INSUFFICIENT_REPLICATES} <= report.codes


def test_empty_and_same_arm() -> None:
    runs = [r for r in synthetic_runs() if r.arm == "baseline"]
    assert build_scientific_report(runs, SPEC).codes == {sr.EMPTY_ARM}
    same = ComparisonSpec(baseline_arm="baseline", treatment_arm="baseline")
    assert audit_fairness(synthetic_runs(), same)[0].code == sr.SAME_ARM


def test_multiple_misalignments_are_all_reported() -> None:
    runs = replace_arm(synthetic_runs(), "treatment", model_id="m2", evaluator_version="2", seed=0)
    codes = build_scientific_report(runs, SPEC).codes
    assert {sr.MODEL_MISMATCH, sr.EVALUATOR_VERSION_MISMATCH, sr.SEED_MISMATCH} <= codes


def test_require_fair_comparison_raises_typed_error() -> None:
    assert require_fair_comparison(synthetic_runs(), SPEC).valid
    runs = replace_arm(synthetic_runs(), "treatment", model_id="fake-model-b")
    with pytest.raises(UnfairComparisonError) as excinfo:
        require_fair_comparison(runs, SPEC)
    assert excinfo.value.codes == {sr.MODEL_MISMATCH}
    assert isinstance(excinfo.value, ScientificReportError)


# Statistics helpers -----------------------------------------------------------


def test_cliffs_delta_exact_values() -> None:
    assert cliffs_delta([3, 4], [1, 2]) == 1.0
    assert cliffs_delta([1, 2], [3, 4]) == -1.0
    assert cliffs_delta([1, 3], [2, 2]) == 0.0
    assert cliffs_delta([2, 3], [2, 1]) == pytest.approx(0.75)


def test_exact_sign_flip_p_value() -> None:
    assert exact_sign_flip_p_value([1.0, 1.0, 1.0]) == pytest.approx(2 / 8)
    assert exact_sign_flip_p_value([1.0, -1.0]) == 1.0
    with pytest.raises(ScientificReportError):
        exact_sign_flip_p_value([1.0] * (sr.EXACT_PERMUTATION_MAX_PAIRS + 1))


def test_large_design_skips_exact_permutation() -> None:
    n = sr.EXACT_PERMUTATION_MAX_PAIRS + 1
    effect = paired_effect_size([float(i + 1) for i in range(n)], [float(i) for i in range(n)], resamples=200)
    assert effect.exact_sign_flip_p_value is None
    assert effect.cohens_dz is None  # constant differences: zero variance
    assert effect.mean_difference == pytest.approx(1.0)
    assert effect.ci_low == pytest.approx(1.0) and effect.ci_high == pytest.approx(1.0)


def test_paired_effect_standardised_values() -> None:
    treatment = [2.0, 4.0, 6.0, 9.0]
    baseline = [1.0, 2.0, 3.0, 4.0]
    effect = paired_effect_size(treatment, baseline, resamples=500, seed=1)
    diffs = [1.0, 2.0, 3.0, 5.0]
    assert effect.mean_difference == pytest.approx(statistics.fmean(diffs))
    assert effect.cohens_dz == pytest.approx(statistics.fmean(diffs) / statistics.stdev(diffs))
    sd_av = (statistics.stdev(treatment) + statistics.stdev(baseline)) / 2
    assert effect.hedges_g_av == pytest.approx(
        statistics.fmean(diffs) / sd_av * (1 - 3 / (4 * 3 - 1))
    )


def test_percentile_and_bootstrap_helpers() -> None:
    assert percentile([0.0, 10.0], 0.25) == pytest.approx(2.5)
    assert percentile([5.0], 0.9) == 5.0
    low, high = bootstrap_mean_ci([1.0, 2.0, 3.0, 4.0], resamples=500, seed=0)
    assert 1.0 <= low <= 2.5 <= high <= 4.0
    assert bootstrap_mean_ci([1.0, 2.0, 3.0], seed=5) == bootstrap_mean_ci([1.0, 2.0, 3.0], seed=5)
    with pytest.raises(ScientificReportError):
        bootstrap_mean_ci([1.0])


def test_variability_summary() -> None:
    summary = summarize_variability("a", [1.0, 2.0, 3.0, 6.0])
    assert summary.mean == pytest.approx(3.0)
    assert summary.median == pytest.approx(2.5)
    assert summary.range == pytest.approx(5.0)
    assert summary.standard_error == pytest.approx(statistics.stdev([1, 2, 3, 6]) / 2)
    assert summary.coefficient_of_variation == pytest.approx(summary.sample_std / 3.0)
    assert summarize_variability("z", [-1.0, 1.0]).coefficient_of_variation is None


# Record validation -------------------------------------------------------------


def test_arm_run_record_round_trip() -> None:
    run = make_run("baseline", 11, 9.5)
    record = run.to_record()
    assert json.loads(json.dumps(record)) == record
    assert ArmRunRecord.from_record(record) == run
    assert run.oriented_score == -9.5


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r.update(schema="other"),
        lambda r: r.update(extra=1),
        lambda r: r.pop("seed"),
        lambda r: r.update(score=float("nan")),
        lambda r: r.update(score=True),
        lambda r: r.update(metric_direction="min"),
        lambda r: r.update(heldout_split_sha256="ABC"),
        lambda r: r.update(seed=-1),
        lambda r: r.update(model_id=" padded"),
        lambda r: r.update(compute_budget={}),
        lambda r: r.update(compute_budget={"llm_calls": 1, "gpus": 2}),
        lambda r: r.update(compute_usage={"llm_calls": -1}),
    ],
)
def test_arm_run_record_rejects_malformed(mutate) -> None:  # type: ignore[no-untyped-def]
    record = make_run("baseline", 11, 9.5).to_record()
    mutate(record)
    with pytest.raises(ScientificReportError):
        ArmRunRecord.from_record(record)


@pytest.mark.parametrize(
    "changes",
    [
        {"confidence_level": 1.0},
        {"confidence_level": 0.4},
        {"bootstrap_resamples": 10},
        {"bootstrap_seed": -1},
        {"min_replicates": 1},
        {"baseline_arm": ""},
    ],
)
def test_comparison_spec_rejects_invalid(changes: dict[str, object]) -> None:
    values: dict[str, object] = {"baseline_arm": "a", "treatment_arm": "b"}
    values.update(changes)
    with pytest.raises(ScientificReportError):
        ComparisonSpec(**values)  # type: ignore[arg-type]


def test_fairness_issue_rejects_unknown_code() -> None:
    with pytest.raises(ScientificReportError):
        FairnessIssue("looks_fine", "x", "y")
    assert set(sr.MATCHED_FIELDS.values()) <= set(sr.FAIRNESS_CODES)


def test_wall_clock_usage_overrun_detected() -> None:
    usage = ComputeUsage(llm_calls=1, evaluations=1, wall_clock_seconds=601.0)
    assert usage.overruns(BUDGET) == ("wall_clock_seconds",)
    assert ComputeUsage(llm_calls=1).overruns(ComputeBudget(llm_calls=1)) == ()
    assert math.isfinite(BUDGET.wall_clock_seconds or 0.0)
