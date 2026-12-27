import multiprocessing
import time

import pytest

from libreevolve.core.generalizer_eval import evaluate_parametric_sweep


def curve(candidate, size):
    return size != candidate, size / 10


def raises(candidate, size):
    raise RuntimeError('failed')


def slow(candidate, size):
    time.sleep(2)
    candidate.write_text('late')
    return True, 1.0


def malformed(candidate, size):
    return True, candidate


@pytest.mark.parametrize('sizes', [[], [1, 1], [1, 0], [1, -1], [1, True], [1, 2.0], '12'])
def test_invalid_sizes_rejected_before_dispatch(sizes, tmp_path):
    marker = tmp_path / 'marker'
    with pytest.raises(ValueError):
        evaluate_parametric_sweep(marker, sizes, slow)
    assert not marker.exists()


@pytest.mark.parametrize('timeout', [0, -1, True, float('nan'), float('inf'), '1'])
def test_invalid_deadline_rejected_before_dispatch(timeout, tmp_path):
    marker = tmp_path / 'marker'
    with pytest.raises(ValueError):
        evaluate_parametric_sweep(marker, [1], slow, timeout)
    assert not marker.exists()


def test_failure_at_seven_invalidates_and_preserves_order():
    result = evaluate_parametric_sweep(7, [8, 4, 7, 6], curve)
    assert not result.valid
    assert [x.size for x in result.outcomes] == [8, 4, 7, 6]
    assert [x.valid for x in result.outcomes] == [True, True, False, True]
    assert (result.min_valid_size, result.max_valid_size) == (4, 8)
    assert result.worst_case_ratio == 0.8
    assert result.size_pass_fraction == 0.75


def test_all_valid_repeatable_curve():
    first = evaluate_parametric_sweep(None, [4, 5, 6], curve)
    assert first == evaluate_parametric_sweep(None, [4, 5, 6], curve)
    assert first.valid
    assert (first.min_valid_size, first.max_valid_size, first.worst_case_ratio, first.size_pass_fraction) == (4, 6, 0.6, 1.0)


def test_exception_and_no_successes():
    result = evaluate_parametric_sweep(None, [1, 2], raises)
    assert not result.valid
    assert result.min_valid_size is None and result.max_valid_size is None
    assert result.worst_case_ratio is None and result.size_pass_fraction == 0
    assert all(x.error == 'exception' for x in result.outcomes)


@pytest.mark.parametrize('ratio', [float('nan'), float('inf'), -1, True, None, '1'])
def test_malformed_ratio_rejected(ratio):
    result = evaluate_parametric_sweep(ratio, [1], malformed)
    assert not result.valid
    assert result.outcomes[0].error == 'invalid_result'
    assert result.worst_case_ratio is None


def test_timeout_terminates_worker(tmp_path):
    marker = tmp_path / 'late'
    before = {p.pid for p in multiprocessing.active_children()}
    result = evaluate_parametric_sweep(marker, [1], slow, 0.2)
    assert result.outcomes[0].error == 'timeout'
    time.sleep(2.1)
    assert not marker.exists()
    assert {p.pid for p in multiprocessing.active_children()} <= before


def exits(candidate, size):
    import os
    os._exit(3)


def test_abrupt_exit_and_unpickleable_callable_fail_closed():
    assert evaluate_parametric_sweep(None, [1], exits).outcomes[0].error == 'exception'
    assert evaluate_parametric_sweep(None, [1], lambda c, n: (True, 1)).outcomes[0].error == 'exception'


def test_concurrent_sweeps_are_independent():
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(evaluate_parametric_sweep, 7, [6, 7], curve)
        second = pool.submit(evaluate_parametric_sweep, None, [6, 7], curve)
        assert not first.result().valid
        assert second.result().valid
