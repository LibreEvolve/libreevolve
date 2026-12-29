"""Fictional, fully accounted trajectories for the offline comparator."""
from dataclasses import replace

import pytest

from libreevolve.problems.benchmarks.scientific_report import (
    ArmRunRecord, ComparisonSpec, ComputeBudget, ComputeUsage, ScientificReportError,
    UnfairComparisonError,
)
from libreevolve.tools.sample_efficiency_compare import Sample, compare_sample_efficiency


SPEC = ComparisonSpec('baseline', 'evolution', min_replicates=3, bootstrap_resamples=100)


def run(arm, seed, direction='maximize'):
    return ArmRunRecord(
        arm=arm, seed=seed, model_id='fictional', request_parameters_sha256='a' * 64,
        evaluator_id='fictional', evaluator_version='1', evaluator_config_sha256='b' * 64,
        heldout_split_sha256='c' * 64, metric='score', metric_direction=direction,
        score=0, compute_budget=ComputeBudget(llm_calls=4),
        compute_usage=ComputeUsage(llm_calls=4),
    )


def fixture(direction='maximize'):
    runs = [run(arm, seed, direction) for arm in ('baseline', 'evolution') for seed in range(3)]
    values = {
        ('baseline', 0): [None, 1, 2, 3],
        ('baseline', 1): [0, 1, 1, 2],
        ('baseline', 2): [0, 0, 0, 0],
        ('evolution', 0): [1, 2, 3, 3],
        ('evolution', 1): [None, 2, 2, 3],
        ('evolution', 2): [0, 1, 2, 3],
    }
    if direction == 'minimize':
        values = {key: [None if x is None else -x for x in row] for key, row in values.items()}
    trajectories = {key: [Sample(i, value) for i, value in enumerate(row, 1)]
                    for key, row in values.items()}
    return runs, trajectories


def test_hits_censoring_curve_and_multiple_thresholds():
    runs, trajectories = fixture()
    report = compare_sample_efficiency(runs, SPEC, trajectories, [1, 2, 3, 4])
    first, second, third, never = report['targets']
    baseline, evolution = first['arms']['baseline'], first['arms']['evolution']
    assert baseline['target_hit_sample_index'] == {0: 2, 1: 2, 2: None}
    assert evolution['target_hit_sample_index'] == {0: 1, 1: 2, 2: 2}
    assert baseline['hit_rate'] == pytest.approx(2 / 3)
    assert baseline['survival_rate'] == pytest.approx(1 / 3)
    assert baseline['attainment_curve'] == pytest.approx([0, 2/3, 2/3, 2/3])
    assert baseline['area_under_attainment_curve'] == pytest.approx(0.5)
    assert first['sample_efficiency_ratio'] == 1
    assert second['arms']['baseline']['target_hit_sample_index'] == {0: 3, 1: 4, 2: None}
    assert second['sample_efficiency_ratio'] == pytest.approx(4 / 2)
    assert third['sample_efficiency_ratio'] is None
    assert never['sample_efficiency_ratio'] is None


def test_minimization_and_completion_order():
    runs, trajectories = fixture('minimize')
    expected = compare_sample_efficiency(runs, SPEC, trajectories, [-1, -2])
    shuffled = {key: list(reversed(samples)) for key, samples in trajectories.items()}
    assert compare_sample_efficiency(list(reversed(runs)), SPEC, shuffled, [-1, -2]) == expected
    assert expected['targets'][1]['arms']['evolution']['target_hit_sample_index'] == {0: 2, 1: 2, 2: 3}


@pytest.mark.parametrize('arm', ['baseline', 'evolution'])
@pytest.mark.parametrize(('seed', 'alias'), [(0, False), (1, 1.0)])
def test_trajectory_seed_aliases_are_rejected(arm, seed, alias):
    runs, trajectories = fixture()
    original = (arm, seed)
    samples = trajectories.pop(original)
    trajectories[(arm, alias)] = samples

    with pytest.raises(ScientificReportError):
        compare_sample_efficiency(runs, SPEC, trajectories, [1])


@pytest.mark.parametrize('bad_key', [
    (), ('baseline',), ('baseline', 0, 'extra'), (None, 0), ('baseline', '0'),
])
def test_malformed_trajectory_key_shape_is_rejected(bad_key):
    runs, trajectories = fixture()
    trajectories.pop(('baseline', 0))
    trajectories[bad_key] = [Sample(i, 0) for i in range(1, 5)]

    with pytest.raises(ScientificReportError):
        compare_sample_efficiency(runs, SPEC, trajectories, [1])


def test_fairness_error_precedes_malformed_trajectory_keys():
    runs, _ = fixture()
    runs = [replace(r, evaluator_id='different') if r.arm == 'evolution' else r for r in runs]

    with pytest.raises(UnfairComparisonError):
        compare_sample_efficiency(runs, SPEC, {('baseline', False): []}, [1])


def test_valid_reversed_trajectory_inputs_preserve_accounting():
    runs, trajectories = fixture()
    reversed_inputs = dict(reversed(list(trajectories.items())))
    report = compare_sample_efficiency(list(reversed(runs)), SPEC, reversed_inputs, [1])
    baseline = report['targets'][0]['arms']['baseline']

    assert baseline['target_hit_sample_index'] == {0: 2, 1: 2, 2: None}
    assert baseline['area_under_attainment_curve'] == pytest.approx(0.5)


def test_large_finite_scores_do_not_require_summary_statistics():
    runs = [replace(run(arm, seed), score=1e308,
                    compute_budget=ComputeBudget(llm_calls=1),
                    compute_usage=ComputeUsage(llm_calls=1))
            for arm in ('baseline', 'evolution') for seed in range(3)]
    trajectories = {(r.arm, r.seed): [Sample(1, 1e308)] for r in runs}
    target = compare_sample_efficiency(runs, SPEC, trajectories, [1e308])['targets'][0]
    assert target['arms']['baseline']['median_samples'] == 1
    assert target['arms']['evolution']['median_samples'] == 1
    assert target['sample_efficiency_ratio'] == 1


@pytest.mark.parametrize('field, replacement, code', [
    ('evaluator_id', 'different', 'evaluator_mismatch'),
    ('compute_budget', ComputeBudget(llm_calls=5), 'compute_budget_mismatch'),
])
def test_fairness_rejected_before_trajectory_processing(field, replacement, code):
    runs, trajectories = fixture()
    runs = [replace(r, **{field: replacement}) if r.arm == 'evolution' else r for r in runs]
    with pytest.raises(UnfairComparisonError) as exc:
        compare_sample_efficiency(runs, SPEC, {}, [1])
    assert code in exc.value.codes


@pytest.mark.parametrize('mutation', ['missing', 'duplicate', 'extra', 'nan', 'short_usage', 'no_budget'])
def test_incomplete_or_invalid_accounting_is_refused(mutation):
    runs, trajectories = fixture()
    key = ('baseline', 0)
    if mutation == 'missing':
        trajectories[key].pop()
    elif mutation == 'duplicate':
        trajectories[key][-1] = Sample(1, 3)
    elif mutation == 'extra':
        trajectories[('other', 0)] = []
    elif mutation == 'nan':
        trajectories[key][0] = Sample(1, float('nan'))
    elif mutation == 'short_usage':
        runs[0] = replace(runs[0], compute_usage=ComputeUsage(llm_calls=3))
    else:
        runs = [replace(r, compute_budget=ComputeBudget(evaluations=4)) for r in runs]
    with pytest.raises(ValueError):
        compare_sample_efficiency(runs, SPEC, trajectories, [1])


@pytest.mark.parametrize('targets', [[], [float('nan')], [True], [1, 1]])
def test_invalid_targets_refused(targets):
    runs, trajectories = fixture()
    with pytest.raises(ValueError):
        compare_sample_efficiency(runs, SPEC, trajectories, targets)


def test_even_replicates_median_requires_both_middle_hits():
    runs, trajectories = fixture()
    for arm in ('baseline', 'evolution'):
        runs.append(run(arm, 3))
        trajectories[(arm, 3)] = [Sample(i, 0) for i in range(1, 5)]
    target = compare_sample_efficiency(runs, SPEC, trajectories, [1])['targets'][0]
    assert target['arms']['baseline']['median_samples'] is None
    assert target['arms']['evolution']['median_samples'] == 2
    assert target['sample_efficiency_ratio'] is None
