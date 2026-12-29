"""Internal offline adapter for a grid dispatch candidate and verifier."""

from collections.abc import Callable
from dataclasses import dataclass
from math import isfinite
from numbers import Real
from typing import cast


@dataclass(frozen=True)
class DispatchScenario:
    """Explicit inputs with one cost entry per generator."""

    bus_loads: list[float]
    gen_costs: list[float]
    line_limits: list[float]
    admittance: list[list[complex]]


@dataclass(frozen=True)
class DispatchVerification:
    """Verifier verdict with a finite total generation cost when feasible."""

    feasible: bool
    cost: float | None = None
    reason: str | None = None


@dataclass(frozen=True)
class DispatchResult:
    """Feasible dispatches have a score; invalid dispatches have a reason."""

    valid: bool
    score: float | None = None
    reason: str | None = None


def _copy_scenario(scenario: DispatchScenario) -> DispatchScenario:
    return DispatchScenario(
        scenario.bus_loads.copy(),
        scenario.gen_costs.copy(),
        scenario.line_limits.copy(),
        [row.copy() for row in scenario.admittance],
    )


def _finite_float(value: object) -> float | None:
    try:
        if isinstance(value, bool) or not isinstance(value, Real):
            return None
        number = float(value)
    except Exception:  # noqa: BLE001 - Custom numeric conversion can raise any exception.
        return None
    return number if isfinite(number) else None


def evaluate_dispatch(
    candidate: Callable[
        [list[float], list[float], list[float], list[list[complex]]], object
    ],
    scenario: DispatchScenario,
    verifier: Callable[[tuple[float, ...], DispatchScenario], DispatchVerification],
) -> DispatchResult:
    """Run a candidate on fresh inputs and rank feasible dispatches by negative cost.

    The verifier receives the normalized generator vector and its own scenario
    copy. It determines physical feasibility and generation cost.
    """
    verification_inputs = _copy_scenario(scenario)
    inputs = _copy_scenario(verification_inputs)
    try:
        output = candidate(
            inputs.bus_loads, inputs.gen_costs, inputs.line_limits, inputs.admittance
        )
    except Exception:  # noqa: BLE001 - Callback failures produce invalid results.
        return DispatchResult(False, reason="Dispatch candidate raised an exception")

    if not issubclass(type(output), list):
        return DispatchResult(False, reason="Dispatch candidate must return a list")
    # Use list storage directly, independent of any subclass claims or iteration.
    values = list.copy(cast(list[object], output))
    expected_length = len(verification_inputs.gen_costs)
    if len(values) != expected_length:
        return DispatchResult(
            False, reason=f"Dispatch vector must have length {expected_length}"
        )

    dispatch: list[float] = []
    for value in values:
        number = _finite_float(value)
        if number is None:
            return DispatchResult(
                False, reason="Dispatch vector must contain finite real numbers"
            )
        dispatch.append(number)

    try:
        verification = verifier(tuple(dispatch), verification_inputs)
    except Exception:  # noqa: BLE001 - Verifier failures produce invalid results.
        return DispatchResult(False, reason="Dispatch verifier raised an exception")

    if not isinstance(verification, DispatchVerification) or not isinstance(
        verification.feasible, bool
    ):
        return DispatchResult(
            False, reason="Dispatch verifier returned an invalid verdict"
        )
    if not verification.feasible:
        return DispatchResult(
            False, reason=verification.reason or "Dispatch is infeasible"
        )
    cost = _finite_float(verification.cost)
    if cost is None:
        return DispatchResult(
            False, reason="Dispatch verifier must supply a finite cost"
        )
    return DispatchResult(True, score=-cost)
