import copy
import random

import numpy as np
import pytest

from libreevolve.tools.ablation_stats import (
    analyze_report, bootstrap_interval, holm_adjust, interquartile_mean,
    mann_whitney, summarize_replicates,
)


def test_iqm_fractional_quartile_weights_and_small_samples():
    assert interquartile_mean([1, 2, 3, 10]) == pytest.approx(2.5)
    assert interquartile_mean([0, 2, 4]) == pytest.approx(2)
    assert interquartile_mean([1, 9]) == pytest.approx(5)
    assert interquartile_mean([7]) == 7
    assert interquartile_mean([]) is None
    assert interquartile_mean([0, 1, 2, 3, 20]) == pytest.approx(2)


def test_mann_whitney_ranks_ties_and_insufficient():
    result = mann_whitney([1, 2, 2], [2, 3, 4])
    assert result['u'] == 1.0
    # tie-corrected asymptotic normal, with continuity correction
    assert result['p_value'] == pytest.approx(0.16415972847851523)
    assert mann_whitney([1, 1], [1, 1])['p_value'] == 1
    assert mann_whitney([1], [2, 3])['p_value'] is None


def test_holm_stepdown_and_missing():
    assert holm_adjust([0.01, 0.04, 0.03, None]) == pytest.approx([0.03, 0.06, 0.06, None])


def test_seeded_bootstrap_and_global_random_state():
    np.random.seed(123)
    random.seed(123)
    np_state = np.random.get_state()
    py_state = random.getstate()
    x = bootstrap_interval([1, 2, 5, 9], seed=17, n_resamples=300)
    assert x == bootstrap_interval([9, 2, 1, 5], seed=17, n_resamples=300)
    assert np.array_equal(np.random.get_state()[1], np_state[1])
    assert np.random.get_state()[2:] == np_state[2:]
    assert random.getstate() == py_state
    assert bootstrap_interval([1], seed=17) is None


@pytest.mark.parametrize('values', [[1, float('nan')], [float('inf')], [-float('inf')]])
def test_nonfinite_refused(values):
    with pytest.raises(ValueError, match='finite'):
        summarize_replicates(values)
    with pytest.raises(ValueError, match='finite'):
        mann_whitney(values, [1, 2])


def test_runner_report_excludes_missing_preserves_input_and_is_order_independent():
    report = {'kind': 'ablation_runner_report_v1', 'arms': {'a': {}, 'b': {}, 'gap': {}},
              'comparisons': {'vs_a': {'b': {'mean': 42}}},
              'runs': [
                  {'arm': 'a', 'seed': 1, 'status': 'completed', 'best_public_score': 1},
                  {'arm': 'a', 'seed': 2, 'status': 'completed', 'best_public_score': 3},
                  {'arm': 'a', 'seed': 3, 'status': 'failed', 'best_public_score': None},
                  {'arm': 'b', 'seed': 1, 'status': 'completed', 'best_public_score': 2},
                  {'arm': 'b', 'seed': 2, 'status': 'completed', 'best_public_score': None},
              ]}
    before = copy.deepcopy(report)
    result = analyze_report(report, seed=7, n_resamples=100)
    assert report == before
    assert result['arms']['a']['n'] == 2
    assert result['arms']['a']['mean'] == 2
    assert result['arms']['b']['n'] == 1
    assert result['arms']['gap']['n'] == 0
    assert result['comparisons'][0]['p_value'] is None
    report['runs'].reverse()
    assert analyze_report(report, seed=7, n_resamples=100) == result


def test_report_excludes_failed_scores_and_rejects_duplicates():
    report = {'kind': 'ablation_runner_report_v1', 'arms': {'a': {}}, 'runs': [
        {'arm': 'a', 'seed': 1, 'status': 'failed', 'best_public_score': float('nan')}]}
    assert analyze_report(report)['arms']['a']['n'] == 0
    report['runs'].append(dict(report['runs'][0]))
    with pytest.raises(ValueError, match='duplicate'):
        analyze_report(report)
    report['runs'].pop()
    report['runs'][0]['status'] = 'completed'
    with pytest.raises(ValueError, match='finite'):
        analyze_report(report)
    report['runs'][0]['status'] = 'unknown'
    with pytest.raises(ValueError, match='status'):
        analyze_report(report)


def test_runner_report_excludes_invalid_malformed_score():
    from libreevolve.tools import ablation_runner as runner

    spec = runner.AblationSpec(base_config={'meta_prompt_interval': 1}, seeds=(1, 2, 3),
                               max_llm_calls=1, max_evaluations=2, arms=('full',))
    plans = runner.plan_arms(spec)
    plan = plans[0]
    labels = [runner.backend_label(b) for b in runner._plan_backends(plan)]
    records = [runner.RunRecord(
        arm=plan.name, seed=seed, status='completed', provider_models=labels,
        best_public_score=score, best_so_far=[score], evaluations_used=1,
        config_sha256=plan.config_sha256())
        for seed, score in [(1, 1.0), (2, 3.0), (3, 'bad')]]
    report = runner.build_report(spec, plans, records, budget={}, providers={})
    invalid = next(run for run in report['runs'] if run['seed'] == 3)
    assert invalid['status'] == 'invalid'
    assert invalid['invalid_reason'] == runner.REASON_INVALID_FIELD
    assert invalid['best_public_score'] == 'bad'
    summary = analyze_report(report, n_resamples=100)['arms']['full']
    assert summary['n'] == 2
    assert summary['mean'] == 2
    assert summary['status'] == 'ok'


def test_analysis_of_actual_runner_report_preserves_paired_summary():
    from libreevolve.tools import ablation_runner as runner

    spec = runner.AblationSpec(base_config={'meta_prompt_interval': 1}, seeds=(1, 2, 3),
                               max_llm_calls=1, max_evaluations=2,
                               arms=('full', 'no_meta_prompt'))
    plans = runner.plan_arms(spec)
    records = []
    for plan in plans:
        labels = [runner.backend_label(b) for b in runner._plan_backends(plan)]
        for seed in spec.seeds:
            score = float(seed + (plan.name == 'full'))
            records.append(runner.RunRecord(
                arm=plan.name, seed=seed, status='completed', provider_models=labels,
                best_public_score=score, best_so_far=[score], evaluations_used=1,
                config_sha256=plan.config_sha256()))
    report = runner.build_report(spec, plans, records, budget={}, providers={})
    paired = copy.deepcopy(report['comparisons'])
    stats = analyze_report(report, seed=22, n_resamples=100)
    assert report['comparisons'] == paired
    assert paired['vs_full']['no_meta_prompt']['mean'] == -1
    assert stats['arms']['full']['mean'] == 3
    assert stats['arms']['full']['std'] == 1
    assert stats['comparisons'][0]['status'] == 'ok'
    assert stats['comparisons'][0]['p_holm'] == stats['comparisons'][0]['p_value']
