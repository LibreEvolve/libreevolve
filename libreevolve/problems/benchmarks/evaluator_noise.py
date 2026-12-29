"""Offline paired-seed evaluator noise calibration.

The interval is a two-sided percentile bootstrap of the mean oriented paired
improvement, resampling complete pairs with replacement. Its nominal coverage
assumes the supplied seeds represent independent, identically distributed
trials; fixed or selected seeds and small samples do not guarantee coverage.
This helper does not change evaluator stages or archive admission.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
import math
import random
import statistics
from typing import TypeVar

T = TypeVar("T")


@dataclass(frozen=True)
class TrialResult:
    value: float | None
    error: str | None = None


@dataclass(frozen=True)
class PairedResult:
    seed: int
    baseline: TrialResult
    candidate: TrialResult
    difference: float | None
    error: str | None = None


@dataclass(frozen=True)
class NoiseCalibration:
    pairs: tuple[PairedResult, ...]
    valid_trials: int
    mean_difference: float | None
    variance: float | None
    lower_bound: float | None
    upper_bound: float | None
    promote: bool
    reasons: tuple[str, ...]
    direction: str
    margin: float
    min_trials: int
    confidence: float
    resamples: int
    bootstrap_seed: int


def _trial(trial: Callable[[T, int], float], item: T, seed: int) -> TrialResult:
    try:
        result = trial(item, seed)
    except Exception as exc:
        return TrialResult(None, f"{type(exc).__name__}: {exc}"[:500])
    if isinstance(result, bool) or not isinstance(result, (int, float)):
        return TrialResult(None, "invalid result")
    try:
        value = float(result)
    except OverflowError:
        return TrialResult(None, "nonfinite result")
    if not math.isfinite(value):
        return TrialResult(None, "nonfinite result")
    return TrialResult(value)


def _integer(name: str, value: object, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _number(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be finite")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be finite") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def calibrate_noise(
    candidate: T,
    baseline: T,
    seeds: Iterable[int],
    trial: Callable[[T, int], float],
    *,
    direction: str = "maximize",
    margin: float = 0.0,
    min_trials: int = 3,
    confidence: float = 0.95,
    resamples: int = 2000,
    bootstrap_seed: int = 0,
) -> NoiseCalibration:
    """Evaluate both inputs per seed, in input order, and report paired noise.

    ``trial(item, seed)`` returns a finite numeric score or raises an exception.
    Each seed is passed to baseline then candidate even if one fails. Differences
    are candidate minus baseline for maximization, reversed for minimization.
    Variance is the sample variance (n-1 denominator). Bootstrap endpoints use
    linearly interpolated empirical quantiles. The local RNG is independent of
    the evaluator and global random state. A promotion requires all pairs valid,
    at least ``min_trials`` pairs, and a lower bound strictly above ``margin``.
    Invalid pairs remain visible and block promotion even when enough others pass.
    Caller is responsible for supplying representative independent seeds and a
    trial callable that actually uses each seed consistently for both inputs.
    """
    seed_list = tuple(seeds)
    for seed in seed_list:
        _integer("seed", seed, 0)
    if len(set(seed_list)) != len(seed_list):
        raise ValueError("seeds must be distinct")
    if not callable(trial):
        raise ValueError("trial must be callable")
    if direction not in ("maximize", "minimize"):
        raise ValueError("direction must be maximize or minimize")
    margin = _number("margin", margin)
    if margin < 0:
        raise ValueError("margin must be nonnegative")
    _integer("min_trials", min_trials, 2)
    confidence = _number("confidence", confidence)
    if not 0 < confidence < 1:
        raise ValueError("confidence must be between 0 and 1")
    _integer("resamples", resamples, 1)
    _integer("bootstrap_seed", bootstrap_seed, 0)

    pairs = []
    differences = []
    for seed in seed_list:
        base = _trial(trial, baseline, seed)
        cand = _trial(trial, candidate, seed)
        difference = None
        error = None
        if base.value is not None and cand.value is not None:
            difference = (cand.value - base.value if direction == "maximize"
                          else base.value - cand.value)
            if not math.isfinite(difference):
                difference = None
                error = "nonfinite difference"
            else:
                differences.append(difference)
        pairs.append(PairedResult(seed, base, cand, difference, error))

    reasons = []
    if len(differences) != len(seed_list):
        reasons.append("invalid_pairs")
    if len(differences) < min_trials:
        reasons.append("insufficient_trials")
    mean = variance = lower = upper = None
    if len(differences) >= 2:
        try:
            mean = statistics.mean(differences)
            variance = statistics.variance(differences)
            rng = random.Random(bootstrap_seed)
            n = len(differences)
            means = sorted(statistics.mean(rng.choices(differences, k=n))
                           for _ in range(resamples))

            def quantile(p: float) -> float:
                position = (len(means) - 1) * p
                lo = math.floor(position)
                hi = math.ceil(position)
                lower_mean = means[lo]
                upper_mean = means[hi]
                if lower_mean == upper_mean:
                    return lower_mean
                fraction = position - lo
                return lower_mean * (1 - fraction) + upper_mean * fraction

            alpha = (1 - confidence) / 2
            lower, upper = quantile(alpha), quantile(1 - alpha)
            if not all(math.isfinite(x) for x in (mean, variance, lower, upper)):
                raise OverflowError("nonfinite statistics")
        except (OverflowError, ValueError):
            mean = variance = lower = upper = None
            reasons.append("nonfinite_statistics")
    if lower is not None and lower <= margin:
        reasons.append("lower_bound_not_above_margin")
    return NoiseCalibration(tuple(pairs), len(differences), mean, variance,
                            lower, upper, not reasons and lower is not None,
                            tuple(reasons), direction, margin, min_trials,
                            confidence, resamples, bootstrap_seed)
