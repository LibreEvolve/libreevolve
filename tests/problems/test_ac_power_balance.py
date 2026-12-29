import math
from dataclasses import replace

import pytest

from libreevolve.problems.benchmarks.ac_power_balance import Branch, check_ac_power_balance


def branch(**changes):
    return replace(Branch(0, 1, 1-1j, -1+1j, -1+1j, 1-1j, 1.0), **changes)


def check(voltage, load, generation, branches, p_tol=1e-9, q_tol=1e-9):
    return check_ac_power_balance(voltage, load, generation, branches, p_tol, q_tol)


def test_flat_network_and_inactive_line():
    result = check([1+0j, 1+0j], [0j, 0j], [0j, 0j], [branch(), branch(in_service=False)])
    assert result.feasible
    assert result.from_power == (0j, 0j)
    assert result.to_power == (0j, 0j)
    assert result.residual == (0j, 0j)


def test_nonflat_loss_and_sending_end_rating():
    args = ([1.1+0j, 1+0j], [0j, .1+.1j], [.11+.11j, 0j])
    result = check(*args, [branch(rating=.16)])
    assert result.feasible
    assert result.from_power[0] == pytest.approx(.11+.11j)
    assert result.to_power[0] == pytest.approx(-.1-.1j)
    assert result.losses == pytest.approx(.01+.01j)
    overloaded = check(*args, [branch(rating=.15)])
    assert not overloaded.feasible
    assert overloaded.overloaded == (True,)
    assert abs(overloaded.to_power[0]) < .15 < abs(overloaded.from_power[0])


def test_receiving_end_overload_and_reactive_residual():
    result = check([1+0j, 1.1+0j], [.1+.1j, 0j], [0j, .11+.11j], [branch(rating=.15)])
    assert result.overloaded == (True,)
    mismatch = check([1, 1], [0j, 1j], [0j, 0j], [branch()])
    assert not mismatch.feasible
    assert mismatch.residual == (0j, -1j)
    assert check([1, 1], [0j, 1j], [0j, 0j], [branch()], q_tol=1).feasible


def test_full_admittance_matrix_and_voltage_angle():
    line = branch(y_ff=2j, y_ft=-1j, y_tf=-2j, y_tt=3j)
    result = check([1+0j, 1j], [0j, 0j], [0j, 0j], [line])
    assert result.from_power[0] == pytest.approx(1-2j)
    assert result.to_power[0] == pytest.approx(-2-3j)
    assert result.losses == pytest.approx(-1-5j)


@pytest.mark.parametrize('voltage,load,generation,branches,p_tol,q_tol', [
    ([], [], [], [], 0, 0),
    ([1], [], [0], [], 0, 0),
    ([1], [0], [0, 0], [], 0, 0),
    ([complex(math.nan, 0)], [0], [0], [], 0, 0),
    ([1], [complex(0, math.inf)], [0], [], 0, 0),
    ([1], [0], [math.nan], [], 0, 0),
    ([1, 1], [0, 0], [0, 0], [branch(y_ft=complex(math.inf, 0))], 0, 0),
    ([1, 1], [0, 0], [0, 0], [branch(rating=-1)], 0, 0),
    ([1, 1], [0, 0], [0, 0], [branch(rating=math.inf, in_service=False)], 0, 0),
    ([1, 1], [0, 0], [0, 0], [branch(to_bus=2)], 0, 0),
    ([1, 1], [0, 0], [0, 0], [branch(from_bus=-1)], 0, 0),
    ([1, 1], [0, 0], [0, 0], [branch(from_bus=0.5)], 0, 0),
    ([1], [0], [0], [], math.nan, 0),
    ([1], [0], [0], [], 0, -1),
    ([1e308, 1], [0, 0], [0, 0], [branch()], 0, 0),
])
def test_invalid_data_is_rejected(voltage, load, generation, branches, p_tol, q_tol):
    with pytest.raises(ValueError):
        check(voltage, load, generation, branches, p_tol, q_tol)


def test_outage_ignores_nonflat_voltage_and_active_tolerance_is_independent():
    line = branch(in_service=False)
    result = check([1.1, 1], [0, .2], [.2, 0], [line], p_tol=.2)
    assert result.feasible
    assert result.from_power == result.to_power == (0j,)
    assert result.losses == 0j
    assert not check([1.1, 1], [0, .2], [.2, 0], [line], p_tol=.19, q_tol=1).feasible


def test_exact_rating_is_permitted():
    result = check([1.1, 1], [0, .1+.1j], [.11+.11j, 0], [branch()])
    rating = abs(result.from_power[0])
    assert check([1.1, 1], [0, .1+.1j], [.11+.11j, 0], [branch(rating=rating)]).feasible


def test_overflowing_apparent_power_is_rejected():
    line = branch(y_ff=1+1j, y_ft=0j, y_tf=0j, y_tt=0j)
    with pytest.raises(ValueError):
        check([1.3e154, 1], [0, 0], [0, 0], [line])
