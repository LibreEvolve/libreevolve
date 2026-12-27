"""Offline replicate statistics for an ablation runner report.

Each completed run with a public score contributes one observation; failed,
invalid and scoreless runs are excluded, never imputed. Comparisons are
unpaired Mann--Whitney tests, not replacements for the runner's spend-matched
paired differences. Dependence between arms can make unpaired inference
inappropriate; interpretation requires an experimental design with independent
observations. These functions do not alter the input report.

IQM integrates the middle half of the empirical quantile function, assigning
fractional weight to boundary observations. Thus one observation has its own
value and two have their arithmetic mean. Bootstrap intervals are percentile
intervals for this IQM, with linear interpolation, using a local generator.
Inference requires at least two observations per sample. Mann--Whitney uses
average ranks for ties, tie-corrected asymptotic variance and a continuity
correction toward the null. All ties yield p=1. The Holm family contains all
computable pairwise comparisons; insufficient comparisons are reported but
excluded from that family. These asymptotic p-values can be inaccurate for
small samples and are not exact permutation tests.
"""
from __future__ import annotations

import hashlib
import itertools
import math
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np


def _values(values: Sequence[float]) -> np.ndarray:
    try:
        data = np.asarray(values, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError('values must be finite numbers') from exc
    if data.ndim != 1 or not np.all(np.isfinite(data)):
        raise ValueError('values must be a one-dimensional sequence of finite numbers')
    return np.sort(data)


def _iqm(data: np.ndarray) -> float:
    n = len(data)
    weights = np.maximum(0.0, np.minimum(np.arange(1, n + 1), 0.75 * n)
                         - np.maximum(np.arange(n), 0.25 * n))
    return float(np.dot(data, weights / (0.5 * n)))


def interquartile_mean(values: Sequence[float]) -> float | None:
    """Return the fractional-weight middle-half mean, or None for no data."""
    data = _values(values)
    return _iqm(data) if len(data) else None


def bootstrap_interval(values: Sequence[float], *, seed: int = 0,
                       n_resamples: int = 10000) -> tuple[float, float] | None:
    """Return a seeded 95% percentile bootstrap interval for IQM."""
    data = _values(values)
    if type(n_resamples) is not int or n_resamples < 1:
        raise ValueError('n_resamples must be a positive integer')
    if type(seed) is not int or seed < 0:
        raise ValueError('seed must be a non-negative integer')
    if len(data) < 2:
        return None
    rng = np.random.default_rng(seed)
    estimates = np.empty(n_resamples)
    for i in range(n_resamples):
        estimates[i] = _iqm(np.sort(rng.choice(data, size=len(data), replace=True)))
    bounds = np.quantile(estimates, [0.025, 0.975], method='linear')
    return float(bounds[0]), float(bounds[1])


def summarize_replicates(values: Sequence[float], *, seed: int = 0,
                         n_resamples: int = 10000) -> dict[str, Any]:
    """Summarize available replicate scores; sample standard deviation uses n-1."""
    data = _values(values)
    n = len(data)
    ci = bootstrap_interval(data, seed=seed, n_resamples=n_resamples)
    return {'n': n, 'mean': float(np.mean(data)) if n else None,
            'std': float(np.std(data, ddof=1)) if n >= 2 else None,
            'iqm': _iqm(data) if n else None,
            'iqm_ci95': ci, 'status': 'ok' if n >= 2 else 'insufficient_samples'}


def mann_whitney(first: Sequence[float], second: Sequence[float]) -> dict[str, Any]:
    """Return first-sample U and a two-sided tie-corrected normal p-value."""
    a, b = _values(first), _values(second)
    n, m = len(a), len(b)
    result: dict[str, Any] = {'n_first': n, 'n_second': m, 'u': None,
                              'p_value': None, 'status': 'insufficient_samples'}
    if n < 2 or m < 2:
        return result
    pooled = np.concatenate((a, b))
    order = np.argsort(pooled, kind='stable')
    sorted_values = pooled[order]
    _, starts, counts = np.unique(sorted_values, return_index=True, return_counts=True)
    ranks = np.empty(n + m, dtype=float)
    for start, count in zip(starts, counts):
        ranks[order[start:start + count]] = start + (count + 1) / 2
    u = float(np.sum(ranks[:n]) - n * (n + 1) / 2)
    total = n + m
    tie_term = sum(int(t) ** 3 - int(t) for t in counts)
    variance = n * m / 12 * (total + 1 - tie_term / (total * (total - 1)))
    if variance <= 0:
        p = 1.0
    else:
        z = max(0.0, abs(u - n * m / 2) - 0.5) / math.sqrt(variance)
        p = math.erfc(z / math.sqrt(2))
    result.update(u=u, p_value=p, status='ok')
    return result


def holm_adjust(probabilities: Sequence[float | None]) -> list[float | None]:
    """Holm step-down adjusted p-values, retaining None for untested pairs."""
    tested = []
    for index, value in enumerate(probabilities):
        if value is not None:
            if not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError('probabilities must be finite and in [0, 1]')
            tested.append((float(value), index))
    tested.sort()
    adjusted: list[float | None] = [None] * len(probabilities)
    previous = 0.0
    for rank, (value, index) in enumerate(tested):
        previous = max(previous, min(1.0, (len(tested) - rank) * value))
        adjusted[index] = previous
    return adjusted


def analyze_report(report: Mapping[str, Any], *, seed: int = 0,
                   n_resamples: int = 10000) -> dict[str, Any]:
    """Analyze all arm pairs in a runner report without modifying that report.

    Only public final scores are analyzed. The seed and resample count should be
    recorded with results; per-arm streams depend on the arm name and seed, not
    report order. Arm/seed duplicates are refused.
    """
    if report.get('kind') != 'ablation_runner_report_v1':
        raise ValueError('expected an ablation runner report')
    arms = report['arms']
    scores: dict[str, list[float]] = {name: [] for name in sorted(arms)}
    seen = set()
    for run in report['runs']:
        arm, run_seed = run['arm'], run['seed']
        if arm not in scores or type(run_seed) is not int:
            raise ValueError('unknown arm or invalid seed')
        key = (arm, run_seed)
        if key in seen:
            raise ValueError('duplicate arm and seed')
        seen.add(key)
        score = run['best_public_score']
        if score is not None:
            _values([score])
        if run['status'] not in ('completed', 'failed', 'invalid'):
            raise ValueError('unknown run status')
        if run['status'] == 'completed' and score is not None:
            scores[arm].append(float(score))
    summaries = {}
    for arm, values in scores.items():
        if type(seed) is not int or seed < 0:
            raise ValueError('seed must be a non-negative integer')
        digest = hashlib.sha256(f'{seed}:{arm}'.encode('utf-8')).digest()
        arm_seed = int.from_bytes(digest, 'big')
        summaries[arm] = summarize_replicates(values, seed=arm_seed, n_resamples=n_resamples)
    comparisons = []
    for a, b in itertools.combinations(scores, 2):
        comparisons.append({'first': a, 'second': b, **mann_whitney(scores[a], scores[b])})
    adjusted = holm_adjust([row['p_value'] for row in comparisons])
    for row, p in zip(comparisons, adjusted):
        row['p_holm'] = p
    return {'kind': 'ablation_replicate_stats_v1', 'bootstrap_seed': seed,
            'bootstrap_resamples': n_resamples, 'arms': summaries,
            'comparisons': comparisons}
