"""Offline AC feasibility calculation for synthetic networks.

All quantities must use the same per-unit base. Branch admittances form the
complex two-port matrix: currents entering the branch are Y times the two
bus voltages. Loads and generation are positive complex bus injections of
consumption and production respectively. No voltage or generator limits,
network solving, or dispatch optimization are performed here.
"""

from dataclasses import dataclass
import math
from numbers import Integral
from collections.abc import Sequence


@dataclass(frozen=True)
class Branch:
    from_bus: int
    to_bus: int
    y_ff: complex
    y_ft: complex
    y_tf: complex
    y_tt: complex
    rating: float
    in_service: bool = True


@dataclass(frozen=True)
class ACFeasibility:
    feasible: bool
    from_power: tuple[complex, ...]
    to_power: tuple[complex, ...]
    residual: tuple[complex, ...]
    losses: complex
    overloaded: tuple[bool, ...]


def _finite_complex(value: complex) -> bool:
    try:
        return math.isfinite(value.real) and math.isfinite(value.imag)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return False


def _nonnegative_finite(value: float) -> bool:
    try:
        return math.isfinite(value) and value >= 0
    except (TypeError, ValueError, OverflowError):
        return False


def check_ac_power_balance(
    voltage: Sequence[complex],
    load: Sequence[complex],
    generation: Sequence[complex],
    branches: Sequence[Branch],
    p_tolerance: float,
    q_tolerance: float,
) -> ACFeasibility:
    """Recompute branch powers and compare bus residuals to absolute tolerances.

    A branch's rating applies independently to the magnitude of power at each
    end. Out-of-service branches contribute zero power but must still contain
    valid data. Residuals are generation minus load minus branch injections.
    Invalid or nonfinite inputs and nonfinite intermediate results raise ValueError.
    """
    n = len(voltage)
    if n == 0 or len(load) != n or len(generation) != n:
        raise ValueError("bus arrays must have the same nonzero length")
    if not _nonnegative_finite(p_tolerance) or not _nonnegative_finite(q_tolerance):
        raise ValueError("tolerances must be finite and nonnegative")
    if not all(_finite_complex(x) for values in (voltage, load, generation) for x in values):
        raise ValueError("bus data must be finite complex numbers")
    for line in branches:
        if not isinstance(line, Branch):
            raise ValueError("branches must be Branch instances")
        if any(not isinstance(i, Integral) or isinstance(i, bool) or not 0 <= i < n
               for i in (line.from_bus, line.to_bus)):
            raise ValueError("invalid branch bus index")
        if not isinstance(line.in_service, bool):
            raise ValueError("in_service must be boolean")
        if not _nonnegative_finite(line.rating) or not all(
            _finite_complex(y) for y in (line.y_ff, line.y_ft, line.y_tf, line.y_tt)
        ):
            raise ValueError("branch admittances and rating must be finite")

    residual = [g - d for g, d in zip(generation, load)]
    from_power = []
    to_power = []
    overloaded = []
    losses = 0j
    for line in branches:
        if line.in_service:
            vf, vt = voltage[line.from_bus], voltage[line.to_bus]
            sf = vf * (line.y_ff * vf + line.y_ft * vt).conjugate()
            st = vt * (line.y_tf * vf + line.y_tt * vt).conjugate()
        else:
            sf = st = 0j
        if not _finite_complex(sf) or not _finite_complex(st):
            raise ValueError("nonfinite branch power")
        residual[line.from_bus] -= sf
        residual[line.to_bus] -= st
        losses += sf + st
        from_power.append(sf)
        to_power.append(st)
        apparent_from = math.hypot(sf.real, sf.imag)
        apparent_to = math.hypot(st.real, st.imag)
        if not math.isfinite(apparent_from) or not math.isfinite(apparent_to):
            raise ValueError("nonfinite apparent power")
        overloaded.append(apparent_from > line.rating or apparent_to > line.rating)
    if not _finite_complex(losses) or not all(_finite_complex(x) for x in residual):
        raise ValueError("nonfinite balance calculation")
    feasible = not any(overloaded) and all(
        abs(x.real) <= p_tolerance and abs(x.imag) <= q_tolerance for x in residual
    )
    return ACFeasibility(feasible, tuple(from_power), tuple(to_power), tuple(residual),
                         losses, tuple(overloaded))
