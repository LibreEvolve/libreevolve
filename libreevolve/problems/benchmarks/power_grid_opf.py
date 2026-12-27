"""Synthetic DC dispatch feasibility, in consistent power and cost units.

Branch flow from i to j is b * (theta_i - theta_j). Bus 0 is the
reference. This lossless active-power model is not an AC OPF benchmark.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

# Absolute tolerances in the synthetic power units; relative tolerance is zero.
BALANCE_ATOL = 1e-8
RESIDUAL_ATOL = 1e-8
LIMIT_ATOL = 1e-8


@dataclass(frozen=True)
class Generator:
    bus: int
    minimum: float
    maximum: float
    cost: float  # linear cost per unit of generation


@dataclass(frozen=True)
class Branch:
    source: int
    target: int
    susceptance: float
    limit: float


@dataclass(frozen=True)
class Grid:
    loads: tuple[float, ...]
    generators: tuple[Generator, ...]
    branches: tuple[Branch, ...]


@dataclass(frozen=True)
class DispatchResult:
    feasible: bool
    reason: str
    cost: float | None = None
    angles: tuple[float, ...] = ()
    flows: tuple[float, ...] = ()
    residuals: tuple[float, ...] = ()


def _chain_fixture(n: int) -> Grid:
    # Artificial chain: 10 units at each non-reference bus, equal line b.
    return Grid(
        loads=(0.0,) + (10.0,) * (n - 1),
        generators=(Generator(0, 0, 10.0 * n, 10),
                    Generator(n - 1, 0, 10.0 * (n - 1), 20)),
        branches=tuple(Branch(i, i + 1, 10.0, 10.0 * n) for i in range(n - 1)),
    )


def six_bus_fixture() -> Grid:
    """Return a deterministic, entirely synthetic six-bus network."""
    return _chain_fixture(6)


def fourteen_bus_fixture() -> Grid:
    """Return a deterministic, entirely synthetic fourteen-bus network."""
    return _chain_fixture(14)


def check_dispatch(grid: Grid, dispatch: object) -> DispatchResult:
    """Check a generator-ordered dispatch and return cost only if feasible.

    Total imbalance up to BALANCE_ATOL is tolerated at the reference bus;
    the actual residual at every bus is still checked against RESIDUAL_ATOL.
    Disconnected networks are rejected even if each island balances locally.
    """
    def reject(reason: str) -> DispatchResult:
        return DispatchResult(False, reason)

    try:
        raw = np.asarray(dispatch)
        if np.iscomplexobj(raw):
            return reject("dispatch must be real")
        power = np.asarray(dispatch, dtype=float)
    except (TypeError, ValueError, OverflowError):
        return reject("dispatch must be numeric")
    if power.shape != (len(grid.generators),) or not np.isfinite(power).all():
        return reject("dispatch must be a finite vector with one value per generator")
    if any(p < gen.minimum - LIMIT_ATOL or p > gen.maximum + LIMIT_ATOL
           for p, gen in zip(power, grid.generators)):
        return reject("generator bounds exceeded")
    n = len(grid.loads)
    with np.errstate(over="ignore", invalid="ignore"):
        injections = -np.asarray(grid.loads, dtype=float)
        for p, gen in zip(power, grid.generators):
            injections[gen.bus] += p
        imbalance = float(np.sum(injections))
    if not np.isfinite(injections).all() or not np.isfinite(imbalance):
        return reject("non-finite injection")
    if abs(imbalance) > BALANCE_ATOL:
        return reject("total generation and load are imbalanced")

    matrix = np.zeros((n, n))
    adjacency: list[list[int]] = [[] for _ in range(n)]
    for branch in grid.branches:
        i, j, b = branch.source, branch.target, branch.susceptance
        matrix[i, i] += b
        matrix[j, j] += b
        matrix[i, j] -= b
        matrix[j, i] -= b
        adjacency[i].append(j)
        adjacency[j].append(i)
    seen = {0}
    pending = [0]
    while pending:
        for neighbor in adjacency[pending.pop()]:
            if neighbor not in seen:
                seen.add(neighbor)
                pending.append(neighbor)
    if len(seen) != n:
        return reject("network is disconnected")
    try:
        angles = np.concatenate(([0.0], np.linalg.solve(matrix[1:, 1:], injections[1:])))
    except np.linalg.LinAlgError:
        return reject("reduced nodal equations are singular")
    with np.errstate(over="ignore", invalid="ignore"):
        residuals = matrix @ angles - injections
        flows = np.array([b.susceptance * (angles[b.source] - angles[b.target])
                          for b in grid.branches])
    if not np.isfinite(angles).all() or not np.isfinite(residuals).all() or not np.isfinite(flows).all():
        return reject("non-finite power flow")
    if np.any(np.abs(residuals) > RESIDUAL_ATOL):
        return reject("nodal residual exceeded tolerance")
    if any(abs(flow) > branch.limit + LIMIT_ATOL for flow, branch in zip(flows, grid.branches)):
        return reject("branch thermal limit exceeded")
    with np.errstate(over="ignore", invalid="ignore"):
        cost = float(sum(p * gen.cost for p, gen in zip(power, grid.generators)))
    if not np.isfinite(cost):
        return reject("non-finite generation cost")
    return DispatchResult(True, "feasible", cost, tuple(angles), tuple(flows), tuple(residuals))
