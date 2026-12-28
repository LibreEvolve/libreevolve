"""Synthetic allocation scenarios and a mean-return minus CVaR score.

Scenarios are synthetic one-period simple returns, not market observations.
The stress stream has its own seed and uses a higher-volatility regime. Callers
must keep stress data out of candidate inputs and selection; this module does
not execute candidates or enforce that operational separation.
"""
from __future__ import annotations

import math
from fractions import Fraction
from numbers import Integral, Real

import numpy as np

SIMPLEX_TOLERANCE = 1e-7


def _is_real(value: object) -> bool:
    # NumPy registers timedelta64 as an integer.
    return isinstance(value, Real) and not isinstance(value, (bool, np.bool_, np.timedelta64))


def _has_temporal_dtype(value: object) -> bool:
    # Check rows separately because mixed rows can infer an object dtype.
    if isinstance(value, (list, tuple)):
        return any(_has_temporal_dtype(item) for item in value)
    return isinstance(value, (np.ndarray, np.generic)) and value.dtype.kind in "mM"


def _real_values(value: object, name: str) -> np.ndarray:
    try:
        # Object conversion can turn nanosecond timestamps and durations into ints.
        if _has_temporal_dtype(value):
            raise ValueError
        raw = np.asarray(value, dtype=object)
        if not all(_is_real(x) for x in raw.flat):
            raise ValueError
        return raw
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must contain finite real numbers") from exc


def _real_array(value: object, name: str) -> np.ndarray:
    raw = _real_values(value, name)
    try:
        result = np.asarray(raw, dtype=float)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must contain finite real numbers") from exc
    if not np.all(np.isfinite(result)):
        raise ValueError(f"{name} must contain finite real numbers")
    return result


def _exact(value: Real) -> Fraction:
    # Explicit ratios preserve NumPy extended precision on Python 3.12.
    if isinstance(value, Integral):
        return Fraction(int(value))
    if hasattr(value, "as_integer_ratio"):
        return Fraction(*value.as_integer_ratio())
    raise ValueError("An exact ratio is required for allocation constraints")


def generate_scenario_sets(
    train_seed: int, stress_seed: int, *, n_assets: int = 4, n_scenarios: int = 1000,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return expected returns, training returns and separately seeded stress returns.

    Seeds must be distinct nonnegative integers to avoid reusing the same draws.
    Both regimes share a positive common-factor correlation; stress doubles
    volatility and shifts returns downward. No global random state is changed.
    """
    for name, value in (("n_assets", n_assets), ("n_scenarios", n_scenarios)):
        if not _is_real(value) or not isinstance(value, Integral) or value < 1:
            raise ValueError(f"{name} must be a positive integer")
    for name, value in (("train_seed", train_seed), ("stress_seed", stress_seed)):
        if not _is_real(value) or not isinstance(value, Integral) or value < 0:
            raise ValueError(f"{name} must be a nonnegative integer")
    if int(train_seed) == int(stress_seed):
        raise ValueError("train_seed and stress_seed must differ")
    expected = np.linspace(0.001, 0.003, n_assets)
    volatility = np.linspace(0.01, 0.03, n_assets)

    def sample(seed: int, scale: float, shift: float) -> np.ndarray:
        rng = np.random.default_rng(seed)
        common = rng.standard_normal((n_scenarios, 1))
        individual = rng.standard_normal((n_scenarios, n_assets))
        return expected + shift + scale * volatility * (0.6 * common + 0.8 * individual)

    return expected, sample(train_seed, 1.0, 0.0), sample(stress_seed, 2.0, -0.005)


def validate_allocation(
    weights: object, n_assets: int, prev_weights: object, turnover_limit: float,
) -> np.ndarray:
    """Validate both allocations and the exact L1 turnover cap; return a copy.

    Each allocation must be nonnegative and sum to one within 1e-7, inclusive.
    Constraints use the original values before conversion to float64.
    No extra tolerance is applied to turnover.
    """
    if not _is_real(n_assets) or not isinstance(n_assets, Integral) or n_assets < 1:
        raise ValueError("n_assets must be a positive integer")
    try:
        if not _is_real(turnover_limit) or turnover_limit < 0:
            raise ValueError
        limit = _exact(turnover_limit)
    except (ValueError, OverflowError) as exc:
        raise ValueError("turnover_limit must be a nonnegative finite real") from exc

    def allocation(value: object, name: str) -> list[Fraction]:
        raw = _real_values(value, name)
        if raw.shape != (n_assets,):
            raise ValueError(f"{name} must have length {n_assets}")
        try:
            amounts = [_exact(x) for x in raw]
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"{name} must contain finite real numbers") from exc
        if any(x < 0 for x in amounts):
            raise ValueError(f"{name} must be nonnegative")
        if abs(sum(amounts) - 1) > SIMPLEX_TOLERANCE:
            raise ValueError(f"{name} must sum to one")
        return amounts

    current = allocation(weights, "weights")
    previous = allocation(prev_weights, "prev_weights")
    if sum(abs(a - b) for a, b in zip(current, previous)) > limit:
        raise ValueError("turnover limit exceeded")
    return np.asarray(current, dtype=float)


def empirical_cvar(portfolio_returns: object) -> float:
    """Empirical 95% CVaR of losses, where loss is minus portfolio return.

    Average the worst 5% of equally weighted observations. When 5% of the
    sample count is fractional, include that fraction of the next loss;
    with fewer than 20 observations the result is the single worst loss.
    Tied losses receive the same value regardless of their ordering.
    """
    returns = _real_array(portfolio_returns, "portfolio_returns")
    if returns.ndim != 1 or returns.size == 0:
        raise ValueError("portfolio_returns must be a nonempty vector")
    losses = np.sort(-returns)[::-1]
    # Count the 5% tail in twentieths to keep the fractional weight exact.
    whole, remainder = divmod(returns.size, 20)
    # Exact ratios avoid overflow and preserve cancellation until division.
    total = sum((Fraction.from_float(float(x)) for x in losses[:whole]), Fraction())
    weighted = 20 * total
    if remainder:
        weighted += remainder * Fraction.from_float(float(losses[whole]))
    return float(weighted / returns.size)


def score_allocation(
    weights: object, expected_returns: object, scenarios: object,
    prev_weights: object, turnover_limit: float,
) -> float:
    """Return expected portfolio return less empirical 95% loss CVaR."""
    expected = _real_array(expected_returns, "expected_returns")
    if expected.ndim != 1 or expected.size == 0:
        raise ValueError("expected_returns must be a nonempty vector")
    current = validate_allocation(weights, expected.size, prev_weights, turnover_limit)
    samples = _real_array(scenarios, "scenarios")
    if samples.ndim != 2 or samples.shape[0] == 0 or samples.shape[1] != expected.size:
        raise ValueError("scenarios must be a nonempty matrix with one column per asset")

    def project(row: np.ndarray) -> float:
        try:
            result = math.fsum(float(x) * float(w) for x, w in zip(row, current))
        except OverflowError as exc:
            raise ValueError("portfolio returns must be finite") from exc
        if not math.isfinite(result):
            raise ValueError("portfolio returns must be finite")
        return result

    projected = [project(row) for row in samples]
    mean_return = project(expected)
    score = mean_return - empirical_cvar(projected)
    if not math.isfinite(score):
        raise ValueError("score must be finite")
    return score
