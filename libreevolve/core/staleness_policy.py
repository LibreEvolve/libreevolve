"""Pure decisions for proposals made against an earlier archive snapshot.

Fitness is maximized. A missing incumbent is represented by ``None`` and
makes dominance unknown, not false. A fresh-proposal request is only a
recommendation: the controller must capture a new snapshot, dispatch work,
account for it and eventually decide admission. Nothing here mutates archives.
"""

from dataclasses import dataclass
from enum import Enum
import math


class StalenessPolicy(str, Enum):
    ADMIT_ALWAYS = "admit_always"
    DROP_STALE = "drop_stale"
    REBASE_IF_DOMINATED = "rebase_if_dominated"


class StalenessAction(str, Enum):
    ADMIT = "admit"
    DROP = "drop"
    REQUEST_FRESH = "request_fresh"


@dataclass(frozen=True)
class ArchiveSnapshot:
    """Immutable dispatch-time or completion-time archive observation."""

    epoch: int
    best_fitness: float | None

    def __post_init__(self) -> None:
        if isinstance(self.epoch, bool) or not isinstance(self.epoch, int) or self.epoch < 0:
            raise ValueError("epoch must be a non-negative integer")
        score = self.best_fitness
        if score is not None and (
            isinstance(score, bool)
            or not isinstance(score, (int, float))
            or (isinstance(score, float) and not math.isfinite(score))
        ):
            raise ValueError("best_fitness must be finite or None")


@dataclass(frozen=True)
class StalenessDecision:
    """Lag, strict incumbent dominance (or unknown), and controller action."""

    lag: int
    dominated: bool | None
    action: StalenessAction


def decide_staleness(
    base: ArchiveSnapshot,
    current: ArchiveSnapshot,
    policy: StalenessPolicy | str,
) -> StalenessDecision:
    """Compare snapshots without performing dispatch, accounting or admission.

    Equal fitness is not domination. If either incumbent is absent, dominance
    is unknown; rebase_if_dominated requests fresh work only on known strict
    domination. drop_stale acts on epoch lag regardless of incumbent fitness.
    """
    policy = StalenessPolicy(policy)
    lag = current.epoch - base.epoch
    if lag < 0:
        raise ValueError("current epoch cannot precede base epoch")
    base_score, current_score = base.best_fitness, current.best_fitness
    if base_score is None or current_score is None:
        dominated = None
    else:
        # Float subclasses may coerce integers to floats during comparison,
        # losing precision. Native float/int comparisons preserve it.
        if isinstance(base_score, float):
            base_score = float(base_score)
        if isinstance(current_score, float):
            current_score = float(current_score)
        dominated = bool(current_score > base_score)
    action = StalenessAction.ADMIT
    if lag and policy is StalenessPolicy.DROP_STALE:
        action = StalenessAction.DROP
    elif lag and policy is StalenessPolicy.REBASE_IF_DOMINATED and dominated is True:
        action = StalenessAction.REQUEST_FRESH
    return StalenessDecision(lag, dominated, action)
