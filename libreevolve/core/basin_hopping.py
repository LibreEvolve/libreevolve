"""Standalone, bounded basin hopping over caller-supplied local operators.

This search is not wired into the evolution loop, archive, or provider routing.
It implements a plateau-triggered schedule, not the ImprovEvolve paper protocol.
"""

from collections.abc import Callable
from dataclasses import dataclass
from math import isfinite
from typing import Generic, Literal, TypeVar


State = TypeVar("State")
BasinRole = Literal["generate_config", "perturb", "improve"]


@dataclass(frozen=True)
class BasinStep:
    """One scored proposal, with the local score after the acceptance decision.

    A missing proposal score denotes an invalid result, never an accepted move.
    """

    role: BasinRole
    proposal_score: float | None
    accepted: bool
    local_score: float


@dataclass(frozen=True)
class BasinHoppingResult(Generic[State]):
    """Best state across all basins, even if the last jump went downhill."""

    best: State
    best_score: float
    steps: tuple[BasinStep, ...]


def _finite_score(value: float | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("score must be a number or None")
    try:
        score = float(value)
    except OverflowError:
        return None
    return score if isfinite(score) else None


def run_basin_hopping(
    *,
    generate_config: Callable[[int], State],
    improve: Callable[[State], State],
    perturb: Callable[[State], State],
    score: Callable[[State], float | None],
    seed: int,
    max_steps: int,
    plateau_steps: int,
) -> BasinHoppingResult[State]:
    """Maximize a training score with at most ``1 + max_steps`` scored states.

    Generate one starting state from ``seed``. Stage B (``improve``) accepts
    only strict local improvements. After ``plateau_steps`` consecutive failed
    improvements (including ties), try one Stage A jump (``perturb``), then
    resume Stage B with a fresh counter. A finite jump can lower the local
    score; it never lowers the best score across basins.

    ``None`` and non-finite scores denote invalid states. An invalid start
    raises ValueError and an invalid move leaves the local state unchanged.
    Operators and scoring must not mutate input states: use immutable states or
    return fresh proposals. Callback exceptions propagate to the caller. These
    limits count calls, not the time or work spent inside a callback.
    """
    for name, value, minimum in (
        ("max_steps", max_steps, 0), ("plateau_steps", plateau_steps, 1)
    ):
        if type(value) is not int or value < minimum:
            raise ValueError(f"{name} must be an integer >= {minimum}")
    if type(seed) is not int:
        raise ValueError("seed must be an integer")

    local = best = generate_config(seed)
    initial_score = _finite_score(score(local))
    if initial_score is None:
        raise ValueError("generate_config must produce a state with a finite score")
    local_score = best_score = initial_score
    steps = [BasinStep("generate_config", initial_score, True, local_score)]

    stalled = 0
    for _ in range(max_steps):
        role: BasinRole
        jumping = stalled >= plateau_steps
        if jumping:
            role, proposal = "perturb", perturb(local)
        else:
            role, proposal = "improve", improve(local)
        proposal_score = _finite_score(score(proposal))
        if proposal_score is not None and (jumping or proposal_score > local_score):
            accepted = True
            local, local_score = proposal, proposal_score
            if local_score > best_score:
                best, best_score = local, local_score
        else:
            accepted = False
        stalled = 0 if jumping or accepted else stalled + 1
        steps.append(BasinStep(role, proposal_score, accepted, local_score))

    return BasinHoppingResult(best=best, best_score=best_score, steps=tuple(steps))
