"""Synthetic allocation scenarios and a mean-return minus CVaR score.

Scenarios are synthetic one-period simple returns, not market observations.
The paired generator is for offline analysis. The bundled example draws only
one regime at a time so search does not depend on stress data. Its standalone
validator owns the shared exact arithmetic used by this public API.
"""
from __future__ import annotations

from numbers import Integral

import numpy as np

from libreevolve.problems.examples.cvar_portfolio_opt.validate import (
    SIMPLEX_TOLERANCE,
    _is_real,
    _sample_regime,
    empirical_cvar,
    score_allocation,
    validate_allocation,
)

__all__ = [
    "SIMPLEX_TOLERANCE", "empirical_cvar", "generate_scenario_sets",
    "score_allocation", "validate_allocation",
]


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
    expected, train = _sample_regime(train_seed, n_assets, n_scenarios, stress=False)
    _, stress = _sample_regime(stress_seed, n_assets, n_scenarios, stress=True)
    return expected, train, stress
