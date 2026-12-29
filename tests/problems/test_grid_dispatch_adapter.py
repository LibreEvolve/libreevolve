"""Offline tests for the grid dispatch candidate adapter."""

from unittest.mock import Mock

import pytest

from libreevolve.problems.benchmarks.grid_dispatch_adapter import (
    DispatchScenario,
    DispatchVerification,
    evaluate_dispatch,
)


def test_cheaper_feasible_dispatch_ranks_higher_at_verified_cost():
    scenario = DispatchScenario([10.0], [2.0, 5.0], [], [[0j]])

    class ClaimedDispatch(list[float]):
        valid = False
        cost = -1_000_000.0

    verifier = Mock(
        side_effect=[DispatchVerification(True, 26.0), DispatchVerification(True, 35.0)]
    )

    cheaper = evaluate_dispatch(lambda *_: [8.0, 2.0], scenario, verifier)
    costlier = evaluate_dispatch(
        lambda *_: ClaimedDispatch([5.0, 5.0]), scenario, verifier
    )

    assert cheaper.valid and costlier.valid
    assert cheaper.reason is None and costlier.reason is None
    assert cheaper.score is not None and costlier.score is not None
    assert cheaper.score == -26.0
    assert costlier.score == -35.0
    assert cheaper.score > costlier.score
    assert [call.args for call in verifier.call_args_list] == [
        ((8.0, 2.0), scenario),
        ((5.0, 5.0), scenario),
    ]


@pytest.mark.parametrize(
    "output",
    [
        pytest.param(None, id="missing"),
        pytest.param({"dispatch": [8.0, 2.0], "valid": True, "cost": 0}, id="claims"),
        pytest.param([10.0], id="too-short"),
        pytest.param([8.0, 2.0, 0.0], id="too-long"),
        pytest.param([[8.0], [2.0]], id="nested"),
        pytest.param(["8.0", 2.0], id="numeric-string"),
        pytest.param([True, 9.0], id="boolean"),
        pytest.param([8 + 0j, 2.0], id="complex"),
        pytest.param([float("nan"), 2.0], id="nan"),
        pytest.param([float("inf"), 2.0], id="positive-infinity"),
        pytest.param([8.0, float("-inf")], id="negative-infinity"),
        pytest.param([10**400, 2.0], id="float-overflow"),
    ],
)
def test_malformed_dispatch_is_rejected_before_verification(output: object):
    scenario = DispatchScenario([10.0], [2.0, 5.0], [], [[0j]])
    verifier = Mock()

    result = evaluate_dispatch(lambda *_: output, scenario, verifier)

    assert not result.valid
    assert result.score is None
    assert result.reason
    verifier.assert_not_called()


def test_candidate_exception_is_invalid_without_verifying():
    scenario = DispatchScenario([10.0], [2.0, 5.0], [], [[0j]])
    candidate = Mock(side_effect=RuntimeError("candidate failed"))
    verifier = Mock()

    result = evaluate_dispatch(candidate, scenario, verifier)

    assert not result.valid
    assert result.score is None
    assert result.reason and "candidate" in result.reason.lower()
    verifier.assert_not_called()


def test_verifier_reported_infeasibility_has_no_score():
    scenario = DispatchScenario([10.0], [2.0, 5.0], [3.0], [[0j]])
    verifier = Mock(
        return_value=DispatchVerification(False, 0.0, "line limit exceeded")
    )

    result = evaluate_dispatch(lambda *_: [10.0, 0.0], scenario, verifier)

    assert not result.valid
    assert result.score is None
    assert result.reason == "line limit exceeded"
    verifier.assert_called_once_with((10.0, 0.0), scenario)


@pytest.mark.parametrize("cost", [None, float("nan"), float("inf"), float("-inf")])
def test_missing_or_nonfinite_verified_cost_has_no_score(cost: float | None):
    scenario = DispatchScenario([10.0], [2.0, 5.0], [], [[0j]])
    verifier = Mock(return_value=DispatchVerification(True, cost))

    result = evaluate_dispatch(lambda *_: [8.0, 2.0], scenario, verifier)

    assert not result.valid
    assert result.score is None
    assert result.reason and "cost" in result.reason.lower()


def test_verifier_exception_is_invalid():
    scenario = DispatchScenario([10.0], [2.0, 5.0], [], [[0j]])
    verifier = Mock(side_effect=RuntimeError("verification failed"))

    result = evaluate_dispatch(lambda *_: [8.0, 2.0], scenario, verifier)

    assert not result.valid
    assert result.score is None
    assert result.reason and "verif" in result.reason.lower()


def test_callback_mutations_do_not_reach_verifier_or_later_calls():
    scenario = DispatchScenario([6.0, 4.0], [2.0, 5.0], [3.0], [[1j, -1j], [-1j, 1j]])
    candidate_inputs: list[
        tuple[list[float], list[float], list[float], list[list[complex]]]
    ] = []

    def dispatch_generators(
        bus_loads: list[float],
        gen_costs: list[float],
        line_limits: list[float],
        admittance: list[list[complex]],
    ) -> list[float]:
        candidate_inputs.append((bus_loads, gen_costs, line_limits, admittance))
        assert bus_loads == [6.0, 4.0]
        assert gen_costs == [2.0, 5.0]
        assert line_limits == [3.0]
        assert admittance == [[1j, -1j], [-1j, 1j]]
        bus_loads.clear()
        gen_costs.clear()
        line_limits[0] = 0.0
        admittance[0][0] = 0j
        admittance.append([])
        return [8.0, 2.0]

    def verify(
        dispatch: tuple[float, ...], inputs: DispatchScenario
    ) -> DispatchVerification:
        assert dispatch == (8.0, 2.0)
        assert inputs == scenario
        assert inputs is not scenario
        return DispatchVerification(True, 26.0)

    first = evaluate_dispatch(dispatch_generators, scenario, verify)
    second = evaluate_dispatch(dispatch_generators, scenario, verify)

    assert first.valid and second.valid
    assert first.score == second.score == -26.0
    assert scenario == DispatchScenario(
        [6.0, 4.0], [2.0, 5.0], [3.0], [[1j, -1j], [-1j, 1j]]
    )
    first_inputs, second_inputs = candidate_inputs
    assert all(
        first_arg is not second_arg
        for first_arg, second_arg in zip(first_inputs, second_inputs)
    )
    assert first_inputs[3][0] is not second_inputs[3][0]
