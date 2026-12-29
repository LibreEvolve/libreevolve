"""Synthetic allocation benchmark. Only training snapshots reach the candidate.

Keep the numeric core here so scaffolded validators and the benchmark API use
identical arithmetic without a second installation in the validator subprocess.
Direct evaluation runs candidate code locally, not in a security sandbox.
"""
from __future__ import annotations

from collections.abc import Sequence
from fractions import Fraction
import json
from math import fsum
from numbers import Integral, Real
from pathlib import Path

import numpy as np

SIMPLEX_TOLERANCE = Fraction(1, 10_000_000)


def _is_real(value: object) -> bool:
    # NumPy registers timedelta64 as an integer.
    return isinstance(value, Real) and not isinstance(value, (bool, np.bool_, np.timedelta64))


def _has_masked_or_temporal_data(value: object) -> bool:
    # Object conversion can discard a row's mask or turn timestamps into ints.
    if isinstance(value, np.flatiter):
        value = value.base
    if isinstance(value, (np.ndarray, np.generic)):
        return value.dtype.kind in "mM" or np.ma.is_masked(value)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, memoryview)):
        return any(_has_masked_or_temporal_data(item) for item in value)
    return False


def _exact(value: Real) -> Fraction:
    # Explicit ratios preserve NumPy extended precision on Python 3.12.
    if isinstance(value, Integral):
        return Fraction(int(value))
    if hasattr(value, "as_integer_ratio"):
        # Fraction can retain fixed-width NumPy integers that overflow in sums.
        numerator, denominator = value.as_integer_ratio()
        return Fraction(int(numerator), int(denominator))
    raise ValueError("An exact ratio is required for portfolio calculations")


def _exact_array(value: object, name: str) -> np.ndarray:
    try:
        if _has_masked_or_temporal_data(value):
            raise ValueError
        raw = np.asarray(value, dtype=object)
        if not all(_is_real(x) for x in raw.flat):
            raise ValueError
        ratios = np.fromiter((_exact(x) for x in raw.flat), dtype=object, count=raw.size)
        return ratios.reshape(raw.shape)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must contain finite real numbers") from exc


def _sample_regime(
    seed: int, n_assets: int, n_scenarios: int, *, stress: bool,
) -> tuple[np.ndarray, np.ndarray]:
    """Draw just one regime, without constructing stress evidence during search."""
    expected = np.linspace(0.001, 0.003, n_assets)
    volatility = np.linspace(0.01, 0.03, n_assets)
    scale, shift = (2.0, -0.005) if stress else (1.0, 0.0)
    rng = np.random.default_rng(seed)
    common = rng.standard_normal((n_scenarios, 1))
    individual = rng.standard_normal((n_scenarios, n_assets))
    returns = expected + shift + scale * volatility * (0.6 * common + 0.8 * individual)
    return expected, returns


def validate_allocation(
    weights: object, n_assets: int, prev_weights: object, turnover_limit: float,
) -> np.ndarray:
    """Validate both allocations and the exact L1 turnover cap; return a copy.

    Each allocation must be nonnegative and sum to one within 1e-7, inclusive.
    The returned object array preserves the validated values as Fractions.
    No extra tolerance is applied to turnover.
    """
    current = _validated_weights(weights, n_assets, prev_weights, turnover_limit)
    return np.asarray(current, dtype=object)


def _validated_weights(
    weights: object, n_assets: int, prev_weights: object, turnover_limit: float,
) -> list[Fraction]:
    if not _is_real(n_assets) or not isinstance(n_assets, Integral) or n_assets < 1:
        raise ValueError("n_assets must be a positive integer")
    try:
        if not _is_real(turnover_limit) or turnover_limit < 0:
            raise ValueError
        limit = _exact(turnover_limit)
    except (ValueError, OverflowError) as exc:
        raise ValueError("turnover_limit must be a nonnegative finite real") from exc

    def allocation(value: object, name: str) -> list[Fraction]:
        raw = _exact_array(value, name)
        if raw.shape != (n_assets,):
            raise ValueError(f"{name} must have length {n_assets}")
        amounts = raw.tolist()
        if any(x < 0 for x in amounts):
            raise ValueError(f"{name} must be nonnegative")
        if abs(sum(amounts) - 1) > SIMPLEX_TOLERANCE:
            raise ValueError(f"{name} must sum to one")
        return amounts

    current = allocation(weights, "weights")
    previous = allocation(prev_weights, "prev_weights")
    if sum(abs(a - b) for a, b in zip(current, previous)) > limit:
        raise ValueError("turnover limit exceeded")
    return current


def empirical_cvar(portfolio_returns: object) -> float:
    """Empirical 95% CVaR of losses, where loss is minus portfolio return.

    Average the worst 5% of equally weighted observations. When 5% of the
    sample count is fractional, include that fraction of the next loss;
    with fewer than 20 observations the result is the single worst loss.
    Tied losses receive the same value regardless of their ordering.
    """
    returns = _exact_array(portfolio_returns, "portfolio_returns")
    if returns.ndim != 1 or returns.size == 0:
        raise ValueError("portfolio_returns must be a nonempty vector")
    return _finite_float(_tail_loss(returns.tolist()), "CVaR")


def _finite_float(value: Fraction, name: str) -> float:
    try:
        return float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be finite") from exc


def _tail_loss(returns: list[Fraction]) -> Fraction:
    # Lowest returns are the worst losses. Count the tail in twentieths.
    ordered = sorted(returns)
    whole, remainder = divmod(len(ordered), 20)
    weighted = 20 * sum(ordered[:whole], Fraction())
    if remainder:
        weighted += remainder * ordered[whole]
    return -weighted / len(ordered)


def score_allocation(
    weights: object, expected_returns: object, scenarios: object,
    prev_weights: object, turnover_limit: float,
) -> float:
    """Return expected portfolio return less empirical 95% loss CVaR."""
    expected = _exact_array(expected_returns, "expected_returns")
    if expected.ndim != 1 or expected.size == 0:
        raise ValueError("expected_returns must be a nonempty vector")
    current = _validated_weights(weights, expected.size, prev_weights, turnover_limit)
    samples = _exact_array(scenarios, "scenarios")
    if samples.ndim != 2 or samples.shape[0] == 0 or samples.shape[1] != expected.size:
        raise ValueError("scenarios must be a nonempty matrix with one column per asset")

    def project(row: np.ndarray) -> Fraction:
        return sum((x * w for x, w in zip(row, current)), Fraction())

    projected = [project(row) for row in samples]
    return _finite_float(project(expected) - _tail_loss(projected), "score")


_TRAIN_SEEDS = (1103, 1109, 1117, 1123)
_ASSETS = 4
_SCENARIOS = 200
_TURNOVER_LIMIT = 0.5


def _stress_seeds() -> list[int]:
    path = Path(__file__).with_name("held_out") / "seeds.json"
    seeds = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(seeds, list) or len(seeds) != len(_TRAIN_SEEDS)
            or any(type(seed) is not int or seed < 0 for seed in seeds)
            or len(set(seeds)) != len(seeds) or set(seeds).intersection(_TRAIN_SEEDS)):
        raise ValueError("expected one distinct non-training stress seed per period")
    return seeds


def _evaluate(code: str, *, stress: bool) -> dict[str, float | bool]:
    invalid = {"return_minus_cvar": 0.0, "is_valid": False}
    namespace: dict[str, object] = {"__name__": "_libreevolve_candidate"}
    training = [_sample_regime(seed, _ASSETS, _SCENARIOS, stress=False) for seed in _TRAIN_SEEDS]
    previous = [1.0 / _ASSETS] * _ASSETS
    allocations: list[list[float] | list[Fraction]] = [previous]
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
        allocate = namespace.get("allocate_weights")
        if not callable(allocate):
            return invalid
        for expected, scenarios in training:
            weights = allocate(expected.tolist(), scenarios.tolist(), previous.copy(), _TURNOVER_LIMIT)
            if type(weights) is not list or len(weights) != _ASSETS:
                return invalid
            # Freeze exact values before the next call can reuse the returned list.
            current = _validated_weights(weights, _ASSETS, allocations[-1], _TURNOVER_LIMIT)
            allocations.append(current)
            previous = weights.copy()
    except (Exception, SystemExit):
        return invalid

    # Even in reporting mode, decide every allocation before drawing any stress data.
    periods = training
    if stress:
        periods = [_sample_regime(seed, _ASSETS, _SCENARIOS, stress=True) for seed in _stress_seeds()]
    scores = [
        score_allocation(allocations[i + 1], expected, scenarios, allocations[i], _TURNOVER_LIMIT)
        for i, (expected, scenarios) in enumerate(periods)
    ]
    return {"return_minus_cvar": fsum(scores) / len(scores), "is_valid": True}


def evaluate(code: str) -> dict[str, float | bool]:
    """Training fitness only; no stress seed or scenario is needed."""
    return _evaluate(code, stress=False)


def evaluate_holdout(code: str) -> dict[str, float | bool]:
    """Report on a frozen candidate using the bundled, separately seeded stress periods."""
    return _evaluate(code, stress=True)
