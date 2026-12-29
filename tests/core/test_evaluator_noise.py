"""Offline paired evaluator noise calibration."""
import math
import random

import pytest

from libreevolve.problems.benchmarks.evaluator_noise import calibrate_noise


def noisy(item, seed):
    return random.Random(seed).gauss(0, 4) + item


def test_paired_noise_constant_improvement_and_margin():
    report = calibrate_noise(2.0, 0.0, [9, 2, 4, 7], noisy, margin=1.0)
    assert [p.seed for p in report.pairs] == [9, 2, 4, 7]
    assert all(p.difference == pytest.approx(2) for p in report.pairs)
    assert report.variance == pytest.approx(0, abs=1e-25)
    assert report.lower_bound == pytest.approx(2)
    assert report.upper_bound == pytest.approx(2)
    assert report.promote
    assert not calibrate_noise(2, 0, [9, 2, 4, 7], noisy, margin=2).promote


@pytest.mark.parametrize(('direction', 'candidate_score'), [
    ('maximize', 3.14),
    ('minimize', -3.14),
])
def test_bootstrap_plateau_preserves_exact_promotion_threshold(direction, candidate_score):
    def trial(score, seed):
        return score

    tied = calibrate_noise(
        candidate_score, 0.0, [1, 2, 3], trial, direction=direction, margin=3.14,
    )
    assert tied.lower_bound == tied.upper_bound == 3.14
    assert tied.variance == 0.0
    assert not tied.promote
    assert tied.reasons == ('lower_bound_not_above_margin',)

    below = calibrate_noise(
        candidate_score, 0.0, [1, 2, 3], trial, direction=direction,
        margin=math.nextafter(3.14, -math.inf),
    )
    assert below.promote
    assert below.reasons == ()


def test_high_variance_and_minimize():
    def trial(item, seed):
        return 0.0 if item == 'base' else [11, -9, 11, -9][seed]

    result = calibrate_noise('candidate', 'base', range(4), trial)
    assert result.mean_difference == 1
    assert result.variance == pytest.approx(400 / 3)
    assert result.lower_bound < 0
    assert not result.promote
    result = calibrate_noise(-2, 0, range(5), noisy, direction='minimize', margin=1)
    assert result.mean_difference == pytest.approx(2)
    assert result.promote


def test_missing_and_nonfinite_pairs_are_recorded_and_block_promotion():
    calls = []

    def trial(item, seed):
        calls.append((item, seed))
        if seed == 1 and item == 'candidate':
            raise RuntimeError('failed')
        if seed == 2 and item == 'base':
            return math.nan
        return 5 if item == 'candidate' else 0

    report = calibrate_noise('candidate', 'base', range(6), trial, min_trials=3)
    assert len(calls) == 12
    assert len(report.pairs) == 6
    assert report.valid_trials == 4
    assert report.pairs[1].candidate.error.startswith('RuntimeError')
    assert report.pairs[2].baseline.error == 'nonfinite result'
    assert report.pairs[1].difference is None
    assert not report.promote
    assert 'invalid_pairs' in report.reasons


def test_insufficient_trials_and_reproducibility_without_global_randomness():
    random.seed(103)
    state = random.getstate()
    first = calibrate_noise(1, 0, range(8), noisy, bootstrap_seed=7)
    assert random.getstate() == state
    assert first == calibrate_noise(1, 0, range(8), noisy, bootstrap_seed=7)
    result = calibrate_noise(1, 0, [1, 2], noisy)
    assert not result.promote
    assert 'insufficient_trials' in result.reasons


@pytest.mark.parametrize('kwargs', [
    {'seeds': [1, 1]}, {'seeds': [True, 1]}, {'direction': 'up'},
    {'margin': -1}, {'margin': math.nan}, {'min_trials': 1},
    {'confidence': 1}, {'resamples': 0}, {'bootstrap_seed': True},
])
def test_invalid_configuration_is_rejected_before_calls(kwargs):
    calls = []
    options = {'seeds': [1, 2, 3], **kwargs}
    with pytest.raises(ValueError):
        calibrate_noise(1, 0, trial=lambda *args: calls.append(args), **options)
    assert not calls


def test_invalid_result_and_overflowed_difference_are_recorded():
    def trial(item, seed):
        if seed == 0:
            return None
        return 1e308 if item else -1e308

    report = calibrate_noise(True, False, range(3), trial)
    assert not report.promote
    assert report.valid_trials == 0
    assert report.pairs[0].candidate.error == 'invalid result'
    assert report.pairs[1].error == 'nonfinite difference'
    assert report.mean_difference is None


def test_bootstrap_reproducible_for_variable_differences():
    def trial(item, seed):
        return seed ** 2 if item else 0

    one = calibrate_noise(True, False, range(8), trial, resamples=127, bootstrap_seed=42)
    same = calibrate_noise(True, False, range(8), trial, resamples=127, bootstrap_seed=42)
    other = calibrate_noise(True, False, range(8), trial, resamples=127, bootstrap_seed=43)
    assert one == same
    assert (one.lower_bound, one.upper_bound) != (other.lower_bound, other.upper_bound)


def test_nonfinite_summary_blocks_promotion():
    result = calibrate_noise(True, False, range(3), lambda item, seed: 1e308 if item else 0)
    # Zero variance and finite means are still representable in this case.
    assert result.promote
    result = calibrate_noise(True, False, range(4),
                             lambda item, seed: (1e308 if seed % 2 else -1e308) if item else 0)
    assert not result.promote
    assert 'nonfinite_statistics' in result.reasons
