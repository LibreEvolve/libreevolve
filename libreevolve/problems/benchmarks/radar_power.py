"""Internal synthetic power-allocation model; no physical calibration is implied.

Each scenario supplies nonnegative gain and interference matrices indexed by
(target, node), and strictly positive target noise. For allocation p, target t
has SINR (gain[t] @ p) / (noise[t] + interference[t] @ p). The score is the
minimum SINR across all supplied targets and scenarios. Fairness is the ratio
of the smallest to largest of those SINRs, in [0, 1]; it is 1 if all are zero.
Scenario sets are supplied by the caller so training and holdout data can be
kept separate. This model is synthetic and does not reproduce a paper.
"""
from __future__ import annotations

from dataclasses import dataclass
from numbers import Real

import numpy as np
from numpy.typing import NDArray


@dataclass(frozen=True)
class Scenario:
    """Explicit gains, interference coefficients and noise for each target."""

    gain: object
    interference: object
    noise: object


@dataclass(frozen=True)
class Result:
    """Invalid allocations have no numerical scores."""

    is_valid: bool
    worst_sinr: float | None = None
    fairness: float | None = None


def _array(value: object, name: str) -> NDArray[np.float64]:
    try:
        raw = np.asarray(value, dtype=object)
        if any(isinstance(x, (bool, np.bool_)) or not isinstance(x, Real) for x in raw.flat):
            raise ValueError
        arr = np.asarray(raw, dtype=np.float64)
        if not np.isfinite(arr).all():
            raise ValueError
        return arr
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must contain finite real numbers") from exc


def score_allocation(
    allocation: object, scenarios: object, *, caps: object, budget: object
) -> Result:
    """Score an allocation under explicit scenarios and power constraints.

    Caps and budget must be finite and nonnegative. Scenario arrays must have
    matching nonempty shapes and nonnegative coefficients, with positive noise.
    Invalid configuration raises ValueError; malformed or infeasible allocations
    and computations that cannot produce finite scores return an invalid Result.
    Constraints are strict, without an overspending tolerance.
    """
    cap = _array(caps, "caps")
    total = _array(budget, "budget")
    if cap.ndim != 1 or not cap.size or (cap < 0).any():
        raise ValueError("caps must be a nonempty nonnegative vector")
    if total.ndim != 0 or total < 0:
        raise ValueError("budget must be a nonnegative scalar")
    try:
        cases = list(scenarios)
    except TypeError as exc:
        raise ValueError("scenarios must be a nonempty sequence") from exc
    if not cases:
        raise ValueError("scenarios must be a nonempty sequence")
    checked = []
    for case in cases:
        if not isinstance(case, Scenario):
            raise ValueError("each scenario must be a Scenario")
        gain = _array(case.gain, "gain")
        interference = _array(case.interference, "interference")
        noise = _array(case.noise, "noise")
        if (gain.ndim != 2 or gain.shape[0] == 0 or gain.shape[1] != cap.size
                or interference.shape != gain.shape or noise.shape != (gain.shape[0],)
                or (gain < 0).any() or (interference < 0).any() or (noise <= 0).any()):
            raise ValueError("invalid scenario dimensions or coefficients")
        checked.append((gain, interference, noise))
    try:
        power = _array(allocation, "allocation")
    except ValueError:
        return Result(False)
    if power.shape != cap.shape or (power < 0).any() or (power > cap).any():
        return Result(False)
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        if not np.isfinite(power.sum()) or power.sum() > total:
            return Result(False)
        scores = []
        for gain, interference, noise in checked:
            denominator = noise + interference @ power
            if not np.isfinite(denominator).all() or (denominator <= 0).any():
                return Result(False)
            sinr = (gain @ power) / denominator
            if not np.isfinite(sinr).all():
                return Result(False)
            scores.extend(sinr.tolist())
    worst, best = min(scores), max(scores)
    return Result(True, worst, worst / best if best else 1.0)
