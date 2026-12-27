"""Offline checks for the synthetic DC dispatch component."""
from dataclasses import replace

import numpy as np
import pytest

from libreevolve.problems.benchmarks.power_grid_opf import (
    BALANCE_ATOL,
    check_dispatch,
    six_bus_fixture,
    fourteen_bus_fixture,
)


def test_hand_calculated_six_bus_flow_and_cost():
    grid = six_bus_fixture()
    result = check_dispatch(grid, [50, 0])
    assert result.feasible
    assert result.cost == pytest.approx(500)
    np.testing.assert_allclose(result.angles, [0, -5, -9, -12, -14, -15], atol=1e-10)
    np.testing.assert_allclose(result.flows, [50, 40, 30, 20, 10], atol=1e-10)
    np.testing.assert_allclose(result.residuals, 0, atol=1e-10)
    naive = check_dispatch(grid, [25, 25])
    assert naive.feasible and result.cost < naive.cost


def test_fourteen_bus_fixture_and_reproducibility():
    assert six_bus_fixture() == six_bus_fixture()
    grid = fourteen_bus_fixture()
    assert grid == fourteen_bus_fixture()
    assert len(grid.loads) == 14
    result = check_dispatch(grid, [130, 0])
    assert result.feasible and result.cost == pytest.approx(1300)
    np.testing.assert_allclose(result.flows, np.arange(130, 0, -10), atol=1e-9)


def test_imbalance_tolerance_is_explicit_and_residual_checked():
    grid = six_bus_fixture()
    tiny = check_dispatch(grid, [50 + BALANCE_ATOL / 2, 0])
    assert tiny.feasible
    assert abs(tiny.residuals[0]) <= BALANCE_ATOL
    assert not check_dispatch(grid, [50 + 2 * BALANCE_ATOL, 0]).feasible


@pytest.mark.parametrize("dispatch", [[-1, 51], [61, -11], [0, 50.1]])
def test_generator_bounds_rejected(dispatch):
    result = check_dispatch(six_bus_fixture(), dispatch)
    assert not result.feasible and result.cost is None


def test_thermal_overload_and_line_outage():
    grid = six_bus_fixture()
    overloaded = replace(grid, branches=(replace(grid.branches[0], limit=49), *grid.branches[1:]))
    result = check_dispatch(overloaded, [50, 0])
    assert not result.feasible and result.cost is None
    outage = replace(grid, branches=grid.branches[1:])
    result = check_dispatch(outage, [50, 0])
    assert not result.feasible and result.cost is None
    assert 'disconnect' in result.reason.lower()
    # Even separately balanced islands must not be accepted.
    assert not check_dispatch(outage, [0, 50]).feasible


@pytest.mark.parametrize("dispatch", [[50], [50, 0, 0], [np.nan, 0], [np.inf, 0], [50+1j, 0], [[50], [0]], ['x', 0]])
def test_bad_dispatch_is_infeasible(dispatch):
    result = check_dispatch(six_bus_fixture(), dispatch)
    assert not result.feasible and result.cost is None


def test_exact_limits_and_flow_direction():
    grid = six_bus_fixture()
    result = check_dispatch(grid, [0, 50])
    assert result.feasible
    np.testing.assert_allclose(result.flows, [0, -10, -20, -30, -40], atol=1e-10)
    assert check_dispatch(replace(grid, branches=(replace(grid.branches[0], limit=50), *grid.branches[1:])), [50, 0]).feasible


def test_solver_failure_and_bad_nodal_solution_are_infeasible(monkeypatch):
    def singular(*args):
        raise np.linalg.LinAlgError("singular")

    monkeypatch.setattr(np.linalg, "solve", singular)
    result = check_dispatch(six_bus_fixture(), [50, 0])
    assert not result.feasible and result.cost is None
    monkeypatch.setattr(np.linalg, "solve", lambda *args: np.zeros(5))
    result = check_dispatch(six_bus_fixture(), [50, 0])
    assert not result.feasible and result.cost is None
    assert "residual" in result.reason
