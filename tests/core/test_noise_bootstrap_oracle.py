"""Exact finite-population oracle for the paired bootstrap gate."""

from fractions import Fraction
from itertools import product
import math

import pytest

from libreevolve.problems.benchmarks import evaluator_noise


def test_paired_bootstrap_against_exhaustive_rational_oracle(monkeypatch):
    # These asymmetric differences give interpolated, non-integral endpoints.
    differences = (1, 4, 10)
    indices = tuple(product(range(3), repeat=3))
    rational_differences = tuple(map(Fraction, differences))
    mean = sum(rational_differences) / 3
    variance = sum((value - mean) ** 2 for value in rational_differences) / 2
    resampled_means = sorted(
        sum(rational_differences[index] for index in draw) / 3
        for draw in indices
    )

    def percentile(probability):
        position = (len(resampled_means) - 1) * probability
        lower = position.numerator // position.denominator
        fraction = position - lower
        return (resampled_means[lower] * (1 - fraction)
                + resampled_means[lower + 1] * fraction)

    lower = percentile(Fraction(1, 4))
    upper = percentile(Fraction(3, 4))
    assert (mean, variance, lower, upper) == (
        Fraction(5), Fraction(21), Fraction(7, 2), Fraction(13, 2)
    )

    seeds = (19, 3, 11)
    offsets = (100_000, -200_000, 400_000)
    high = dict(zip(seeds, (offset + difference for offset, difference in
                            zip(offsets, differences))))
    low = dict(zip(seeds, offsets))
    scores = {'high': high, 'low': low}
    random_instances = []

    class EnumeratingRandom:
        def __init__(self, seed):
            assert seed == 37
            self.draws = iter(indices)
            self.calls = 0
            random_instances.append(self)

        def choices(self, population, *, k):
            assert tuple(population) == differences
            assert k == 3
            self.calls += 1
            return [population[index] for index in next(self.draws)]

    monkeypatch.setattr(evaluator_noise.random, 'Random', EnumeratingRandom)

    for candidate, baseline, direction in (
        ('high', 'low', 'maximize'), ('low', 'high', 'minimize')
    ):
        for margin, promote in ((float(lower), False),
                                (math.nextafter(float(lower), -math.inf), True)):
            calls = []

            def trial(item, seed):
                calls.append((item, seed))
                return scores[item][seed]

            report = evaluator_noise.calibrate_noise(
                candidate, baseline, seeds, trial, direction=direction,
                margin=margin, confidence=0.5, resamples=len(indices),
                bootstrap_seed=37,
            )
            assert calls == [(item, seed) for seed in seeds
                             for item in (baseline, candidate)]
            assert tuple(pair.seed for pair in report.pairs) == seeds
            assert tuple(pair.difference for pair in report.pairs) == differences
            assert report.valid_trials == 3
            assert report.mean_difference == pytest.approx(float(mean))
            assert report.variance == pytest.approx(float(variance))
            assert report.lower_bound == float(lower)
            assert report.upper_bound == pytest.approx(float(upper))
            assert report.promote is promote
            assert report.reasons == (() if promote else ('lower_bound_not_above_margin',))
            assert random_instances[-1].calls == len(indices)
            assert next(random_instances[-1].draws, None) is None

    assert len(random_instances) == 4
