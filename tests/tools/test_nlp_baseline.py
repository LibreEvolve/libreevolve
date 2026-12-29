import json
from types import SimpleNamespace

import pytest

from libreevolve.problems.examples.circle_packing import validate
from libreevolve.tools import nlp_baseline as baseline


def test_real_scipy_bounded_run():
    report = baseline.run_circle_packing(seed=17, budget_seconds=5, max_starts=1, maxiter=2)
    row = report['runs'][0]
    assert report['kind'] == 'nlp_baseline_report_v1'
    assert (row['arm'], row['seed'], row['budget_seconds']) == ('scipy_slsqp', 17, 5)
    assert row['starts'] == 1
    if row['status'] != 'budget_exhausted':
        result, = row['solver_results']
        assert row['status'] == ('completed' if result['success'] else 'solver_failed')
        assert isinstance(result['status'], int)
        assert result['message']
    assert row['best_public_score'] is not None and row['best_public_score'] > 0
    assert row['elapsed_seconds'] >= 0
    json.dumps(report, allow_nan=False)


def test_infeasible_solver_success_is_never_scored(monkeypatch):
    import scipy.optimize

    def fake_minimize(fun, x0, **kwargs):
        return SimpleNamespace(success=True, status=0, message='OK', x=[0.5, 0.5, 0.4] * 26)

    monkeypatch.setattr(scipy.optimize, 'minimize', fake_minimize)
    report = baseline.run_circle_packing(seed=1, budget_seconds=10, max_starts=1)
    row = report['runs'][0]
    assert row['best_public_score'] == pytest.approx(2.08)
    assert not validate.verify([(0.5, 0.5, 0.4)] * 26)['is_valid']


def test_deadline_during_optimization_and_between_starts(monkeypatch):
    import scipy.optimize

    class Clock:
        now = 0.0
        def __call__(self):
            return self.now

    clock = Clock()
    calls = []
    def fake_minimize(fun, x0, **kwargs):
        calls.append(1)
        clock.now = 2.0
        fun(x0)  # deadline must interrupt even before a callback
        pytest.fail('deadline did not interrupt solver')

    monkeypatch.setattr(scipy.optimize, 'minimize', fake_minimize)
    row = baseline.run_circle_packing(seed=3, budget_seconds=1, max_starts=4, clock=clock)['runs'][0]
    assert row['status'] == 'budget_exhausted'
    assert row['starts'] == 1 and len(calls) == 1
    assert row['elapsed_seconds'] == 2


def test_late_solver_return_does_not_verify_or_score_improvement(monkeypatch):
    import scipy.optimize

    now = [0.0]
    original_verify = validate.verify
    verified = []

    def record_verify(circles):
        verified.append(circles)
        return original_verify(circles)

    def fake_minimize(fun, x0, **kwargs):
        now[0] = 2.0
        circles = [(0.083 + (i % 6) / 6, 0.083 + (i // 6) / 6, 0.083)
                   for i in range(26)]
        return SimpleNamespace(success=True, status=0, message='OK', x=[v for circle in circles for v in circle])

    monkeypatch.setattr(validate, 'verify', record_verify)
    monkeypatch.setattr(scipy.optimize, 'minimize', fake_minimize)
    row = baseline.run_circle_packing(seed=3, budget_seconds=1, max_starts=1,
                                      clock=lambda: now[0])['runs'][0]
    assert row['status'] == 'budget_exhausted'
    assert row['best_public_score'] == pytest.approx(2.08)
    assert row['solver_results'] == [{'success': True, 'status': 0, 'message': 'OK'}]
    assert len(verified) == 1


@pytest.mark.parametrize('stage', ['seed', 'callback', 'result'])
def test_verification_crossing_deadline_cannot_update_score(monkeypatch, stage):
    import scipy.optimize

    now = 0.0
    verify = validate.verify

    def timed_verify(circles):
        nonlocal now
        verdict = verify(circles)
        if stage == 'seed' or now > 0:
            now = 2.0
        return verdict

    def fake_minimize(fun, x0, **kwargs):
        nonlocal now
        now = 0.99
        improved = [(0.083 + (i % 6) / 6, 0.083 + (i // 6) / 6, 0.083)
                    for i in range(26)]
        vector = [v for circle in improved for v in circle]
        if stage == 'callback':
            kwargs['callback'](vector)
            pytest.fail('late verification did not interrupt the solver')
        return SimpleNamespace(success=True, status=0, message='OK', x=vector)

    monkeypatch.setattr(validate, 'verify', timed_verify)
    monkeypatch.setattr(scipy.optimize, 'minimize', fake_minimize)
    row = baseline.run_circle_packing(seed=3, budget_seconds=1, max_starts=1,
                                      clock=lambda: now)['runs'][0]
    assert row['status'] == 'budget_exhausted'
    assert row['elapsed_seconds'] == 2.0
    if stage == 'seed':
        assert row['best_public_score'] is None
    else:
        assert row['best_public_score'] == pytest.approx(2.08)


def test_seed_preparation_expiring_budget_does_not_verify(monkeypatch):
    import scipy.optimize

    now = [0.0]
    original_solve = baseline.solve
    original_verify = validate.verify
    verified = []
    solver_calls = []

    def late_seed():
        circles = original_solve()
        now[0] = 2.0
        return circles

    def record_verify(circles):
        verified.append(circles)
        return original_verify(circles)

    monkeypatch.setattr(baseline, 'solve', late_seed)
    monkeypatch.setattr(validate, 'verify', record_verify)
    monkeypatch.setattr(scipy.optimize, 'minimize', lambda *args, **kwargs: solver_calls.append(1))
    row = baseline.run_circle_packing(seed=3, budget_seconds=1, max_starts=1,
                                      clock=lambda: now[0])['runs'][0]
    assert row['status'] == 'budget_exhausted'
    assert row['best_public_score'] is None
    assert verified == []
    assert solver_calls == []


def test_expired_before_first_start_and_absent_scip(monkeypatch):
    monkeypatch.setattr(baseline, '_scip_available', lambda: False)
    ticks = iter([0, 1, 1])
    report = baseline.run_circle_packing(seed=4, budget_seconds=1, max_starts=2,
                                         clock=lambda: next(ticks))
    row = report['runs'][0]
    assert row['starts'] == 0 and row['best_public_score'] is None
    assert row['status'] == 'budget_exhausted'
    assert report['optional_scip']['status'] == 'unavailable'


@pytest.mark.parametrize('kwargs', [
    {'budget_seconds': 0}, {'budget_seconds': float('nan')},
    {'max_starts': 0}, {'maxiter': 0}, {'seed': -1},
])
def test_reject_invalid_inputs(kwargs):
    args = dict(seed=1, budget_seconds=1, max_starts=1, maxiter=1)
    args.update(kwargs)
    with pytest.raises(ValueError):
        baseline.run_circle_packing(**args)


@pytest.mark.parametrize('successes', [(False,), (True, False), (False, True)])
def test_unsuccessful_result_keeps_verified_improvement(monkeypatch, successes):
    import scipy.optimize

    outcomes = iter(successes)
    improved = [(0.083 + (i % 6) / 6, 0.083 + (i // 6) / 6, 0.083)
                for i in range(26)]

    def fake_minimize(fun, x0, **kwargs):
        if next(outcomes):
            return scipy.optimize.OptimizeResult(x=x0, success=True, status=0, message='OK')
        return scipy.optimize.OptimizeResult(
            x=[v for circle in improved for v in circle], success=False,
            status=9, message='Iteration limit reached')

    monkeypatch.setattr(scipy.optimize, 'minimize', fake_minimize)
    row = baseline.run_circle_packing(seed=1, budget_seconds=10, max_starts=len(successes))['runs'][0]
    assert row['status'] == 'solver_failed'
    assert row['starts'] == len(successes)
    assert row['solver_results'] == [
        {'success': True, 'status': 0, 'message': 'OK'} if success else
        {'success': False, 'status': 9, 'message': 'Iteration limit reached'}
        for success in successes
    ]
    assert row['best_public_score'] == pytest.approx(26 * 0.083)


@pytest.mark.parametrize('failure_time, expected_status', [
    (0.5, 'solver_failed'),
    (1.0, 'budget_exhausted'),
    (2.0, 'budget_exhausted'),
])
def test_solver_failure_keeps_verified_incumbent(monkeypatch, failure_time, expected_status):
    import scipy.optimize

    now = 0.0

    def fail(*args, **kwargs):
        nonlocal now
        now = failure_time
        raise RuntimeError('solver failed')

    monkeypatch.setattr(scipy.optimize, 'minimize', fail)
    row = baseline.run_circle_packing(seed=1, budget_seconds=1, max_starts=2,
                                      clock=lambda: now)['runs'][0]
    assert row['status'] == expected_status
    assert row['elapsed_seconds'] == failure_time
    assert row['starts'] == 1
    assert row['solver_results'] == []
    assert row['best_public_score'] == pytest.approx(2.08)


def test_starts_are_seeded_and_different(monkeypatch):
    import scipy.optimize
    seen = []

    def fake(fun, x0, **kwargs):
        seen.append(x0.copy())
        return SimpleNamespace(success=True, status=0, message='OK', x=x0)

    monkeypatch.setattr(scipy.optimize, 'minimize', fake)
    for seed in (5, 5, 6):
        baseline.run_circle_packing(seed=seed, budget_seconds=10, max_starts=2)
    import numpy as np
    assert np.array_equal(seen[0], seen[2]) and np.array_equal(seen[1], seen[3])
    assert not np.array_equal(seen[0], seen[1])
    assert not np.array_equal(seen[1], seen[5])


def test_matched_budget_comparator_pairs_sorted_seeds_and_keeps_missing_incumbent(monkeypatch):
    calls = []
    outcomes = {
        2: {'elapsed_seconds': 0.8, 'status': 'completed', 'best_public_score': 2.0},
        9: {'elapsed_seconds': 1.7, 'status': 'budget_exhausted', 'best_public_score': None},
    }

    def fake_run(*, seed, budget_seconds, max_starts):
        calls.append((seed, budget_seconds, max_starts))
        return {'runs': [outcomes[seed]]}

    monkeypatch.setattr(baseline, 'run_circle_packing', fake_run)
    rows = baseline._compare_matched_budget_circle_packing([
        {'arm': 'synthetic', 'seed': 9, 'status': 'completed',
         'best_public_score': 1.9 / 3, 'elapsed_sec': 3.5},
        {'arm': 'synthetic', 'seed': 2, 'status': 'completed',
         'best_public_score': 2.25 / 3, 'elapsed_sec': 1.25},
    ])

    assert calls == [(2, 1.25, 1), (9, 3.5, 1)]
    assert rows[0] == {
        'arm': 'synthetic', 'seed': 2, 'requested_budget_seconds': 1.25,
        'actual_solver_seconds': 0.8, 'status': 'completed',
        'comparison_public_score': 2.25 / 3, 'baseline_public_score': pytest.approx(2.0 / 3),
        'comparison_minus_baseline': pytest.approx(0.25 / 3),
    }
    assert rows[1] == {
        'arm': 'synthetic', 'seed': 9, 'requested_budget_seconds': 3.5,
        'actual_solver_seconds': 1.7, 'status': 'budget_exhausted',
        'comparison_public_score': 1.9 / 3, 'baseline_public_score': None,
        'comparison_minus_baseline': None,
    }


def test_matched_budget_comparator_validates_all_rows_before_running(monkeypatch):
    calls = []
    monkeypatch.setattr(baseline, 'run_circle_packing', lambda **kwargs: calls.append(kwargs))
    rows = [
        {'arm': 'synthetic', 'seed': 1, 'status': 'completed',
         'best_public_score': 2.0, 'elapsed_sec': 1.0},
        {'arm': 'synthetic', 'seed': 2, 'status': 'completed',
         'best_public_score': True, 'elapsed_sec': 1.0},
    ]

    with pytest.raises(ValueError):
        baseline._compare_matched_budget_circle_packing(rows)
    assert calls == []


@pytest.mark.parametrize('baseline_score', [2.0, None])
def test_matched_budget_comparator_keeps_missing_comparison_incumbent(monkeypatch, baseline_score):
    calls = []

    def fake_run(**kwargs):
        calls.append(kwargs)
        return {'runs': [{'elapsed_seconds': 0.8, 'status': 'completed',
                          'best_public_score': baseline_score}]}

    monkeypatch.setattr(baseline, 'run_circle_packing', fake_run)
    rows = baseline._compare_matched_budget_circle_packing([
        {'arm': 'synthetic', 'seed': 1, 'status': 'completed',
         'best_public_score': None, 'elapsed_sec': 1.0},
    ])

    assert calls == [{'seed': 1, 'budget_seconds': 1.0, 'max_starts': 1}]
    assert rows[0]['comparison_public_score'] is None
    assert rows[0]['baseline_public_score'] == (pytest.approx(baseline_score / 3)
                                                 if baseline_score is not None else None)
    assert rows[0]['comparison_minus_baseline'] is None


def test_matched_budget_comparator_equal_raw_packing_scores_tie(monkeypatch):
    monkeypatch.setattr(baseline, 'run_circle_packing', lambda **kwargs: {'runs': [{
        'elapsed_seconds': 0.5, 'status': 'completed', 'best_public_score': 2.08,
    }]})
    row, = baseline._compare_matched_budget_circle_packing([{
        'arm': 'synthetic', 'seed': 1, 'status': 'completed',
        'best_public_score': 2.08 / 3, 'elapsed_sec': 1.0,
    }])
    assert row['baseline_public_score'] == pytest.approx(2.08 / 3)
    assert row['comparison_minus_baseline'] == pytest.approx(0.0)


def test_matched_budget_comparator_rejects_missing_score_field(monkeypatch):
    calls = []
    monkeypatch.setattr(baseline, 'run_circle_packing', lambda **kwargs: calls.append(kwargs))
    with pytest.raises(ValueError, match='best_public_score'):
        baseline._compare_matched_budget_circle_packing([
            {'arm': 'synthetic', 'seed': 1, 'status': 'completed', 'elapsed_sec': 1.0},
        ])
    assert calls == []
