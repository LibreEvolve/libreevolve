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


def _real_array(value: object, name: str) -> np.ndarray:
    try:
        raw = np.asarray(value, dtype=object)
        if any(isinstance(x, (bool, np.bool_)) or not isinstance(x, Real)
               for x in raw.flat):
            raise ValueError
        result = np.asarray(raw, dtype=float)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must contain finite real numbers") from exc
    if not np.all(np.isfinite(result)):
        raise ValueError(f"{name} must contain finite real numbers")
    return result


def generate_scenario_sets(
    train_seed: int, stress_seed: int, *, n_assets: int = 4, n_scenarios: int = 1000,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return expected returns, training returns and separately seeded stress returns.

    Seeds must be distinct nonnegative integers to avoid reusing the same draws.
    Both regimes share a positive common-factor correlation; stress doubles
    volatility and shifts returns downward. No global random state is changed.
    """
    for name, value in (("n_assets", n_assets), ("n_scenarios", n_scenarios)):
        if isinstance(value, bool) or not isinstance(value, Integral) or value < 1:
            raise ValueError(f"{name} must be a positive integer")
    for name, value in (("train_seed", train_seed), ("stress_seed", stress_seed)):
        if isinstance(value, bool) or not isinstance(value, Integral) or value < 0:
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
    No extra tolerance is applied to turnover.
    """
    if isinstance(n_assets, bool) or not isinstance(n_assets, Integral) or n_assets < 1:
        raise ValueError("n_assets must be a positive integer")
    if (isinstance(turnover_limit, (bool, np.bool_))
            or not isinstance(turnover_limit, Real)
            or not math.isfinite(turnover_limit) or turnover_limit < 0):
        raise ValueError("turnover_limit must be a nonnegative finite real")

    def allocation(value: object, name: str) -> np.ndarray:
        arr = _real_array(value, name)
        if arr.shape != (n_assets,):
            raise ValueError(f"{name} must have length {n_assets}")
        if np.any(arr < 0):
            raise ValueError(f"{name} must be nonnegative")
        try:
            # Include each bound before rounding the sum.
            above = math.fsum([*arr, -1.0, -SIMPLEX_TOLERANCE]) > 0
            below = math.fsum([*arr, -1.0, SIMPLEX_TOLERANCE]) < 0
        except OverflowError:
            raise ValueError(f"{name} must sum to one") from None
        if above or below:
            raise ValueError(f"{name} must sum to one")
        return arr

    current = allocation(weights, "weights")
    previous = allocation(prev_weights, "prev_weights")
    # Keep both operands of each absolute difference until the final sum.
    terms = [-float(turnover_limit)]
    for a, b in zip(current, previous):
        terms.extend((max(a, b), -min(a, b)))
    if math.fsum(terms) > 0:
        raise ValueError("turnover limit exceeded")
    return current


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
    with np.errstate(over="ignore", invalid="ignore"):
        projected = samples @ current
        mean_return = float(expected @ current)
    if not np.isfinite(mean_return) or not np.all(np.isfinite(projected)):
        raise ValueError("portfolio returns must be finite")
    score = mean_return - empirical_cvar(projected)
    if not math.isfinite(score):
        raise ValueError("score must be finite")
    return score
