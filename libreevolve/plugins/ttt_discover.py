"""Explicit, offline TTT-Discover-inspired selection and reward weighting.

Callers own the records and supply public rewards only. This module does not
register a plugin, change population sampling, train a model, or evaluate a
held-out set. The policy is a standalone building block, not a reproduction of
the paper's training or evaluation results.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
import math
import sys
from typing import Literal


def _finite(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(result):
        raise ValueError(f"{name} must be a finite number")
    return value


@dataclass(frozen=True)
class StateStats:
    """Immutable public reward statistics for a state, with a prior in [0, 1].

    Unvisited states have no reward statistics and use zero as their value.
    Records are replaced explicitly with the result of :meth:`record`.
    """

    prior: float
    visits: int = 0
    max_reward: float | None = None
    mean_reward: float | None = None
    _reward_sum: Fraction = field(init=False, repr=False)

    def __post_init__(self) -> None:
        prior = _finite(self.prior, "prior")
        if not 0 <= prior <= 1:
            raise ValueError("prior must be in [0, 1]")
        object.__setattr__(self, "prior", prior)
        if (isinstance(self.visits, bool) or not isinstance(self.visits, int)
                or not 0 <= self.visits <= sys.maxsize):
            raise ValueError("visits must be a non-negative bounded integer")
        if self.visits == 0:
            if self.max_reward is not None or self.mean_reward is not None:
                raise ValueError("unvisited states have no reward statistics")
            object.__setattr__(self, "_reward_sum", Fraction(0))
        else:
            maximum = _finite(self.max_reward, "max_reward")
            mean = _finite(self.mean_reward, "mean_reward")
            if mean > maximum:
                raise ValueError("mean reward cannot exceed maximum reward")
            if self.visits == 1 and mean != maximum:
                raise ValueError("a single reward must equal its mean and maximum")
            object.__setattr__(self, "max_reward", maximum)
            object.__setattr__(self, "mean_reward", mean)
            object.__setattr__(self, "_reward_sum", Fraction(mean) * self.visits)

    def record(self, public_reward: float) -> StateStats:
        """Return a new record after one finite public reward observation."""
        reward = _finite(public_reward, "public_reward")
        if self.visits == sys.maxsize:
            raise ValueError("visit count is at its limit")
        if not self.visits:
            return StateStats(self.prior, 1, reward, reward)
        assert self.max_reward is not None and self.mean_reward is not None
        count = self.visits + 1
        # Preserve the exact sum across updates; round only the exposed mean.
        total = self._reward_sum + Fraction(reward)
        maximum = max(self.max_reward, reward)
        # Repeated integers can round down as floats. Keep the exact maximum
        # for equal rewards and cap upward rounding for mixed rewards.
        exact_mean = total / count
        mean = maximum if exact_mean == maximum else min(maximum, float(exact_mean))
        updated = StateStats(self.prior, count, maximum, mean)
        object.__setattr__(updated, "_reward_sum", total)
        return updated


# At this midpoint a float conversion rounds up to infinity.
_OVERFLOW = int(sys.float_info.max) + int(math.ulp(sys.float_info.max)) // 2


def _positive(a: Fraction, b: Fraction, n: int) -> bool:
    """Test a + b*sqrt(n) > 0 exactly for positive n."""
    if b == 0:
        return a > 0
    if b > 0:
        return a >= 0 or n * b * b > a * a
    return a > 0 and a * a > n * b * b


def select_state(
    states: Mapping[str, StateStats], *, c_puct: float = 1.0,
    value: Literal["max", "mean"] = "max",
) -> str:
    """Choose the highest Q + c*prior*sqrt(N)/(1+visits).

    N is the sum of candidate visits, floored to one so initial selection
    prefers the largest prior. Unvisited Q is zero. Equal scores choose the
    lexicographically smallest state ID, independent of mapping order. Priors
    are individual probabilities; callers need not normalize a candidate subset.
    Selection does not itself record a visit.
    """
    c = _finite(c_puct, "c_puct")
    if c < 0 or value not in ("max", "mean"):
        raise ValueError("invalid selection policy")
    if not states or any(not isinstance(k, str) or not isinstance(v, StateStats)
                         for k, v in states.items()):
        raise ValueError("states must map string IDs to state statistics")
    total = max(1, sum(state.visits for state in states.values()))
    scale = Fraction(c)
    best_id: str | None = None
    best_q = best_bonus = Fraction(0)
    for state_id in sorted(states):
        state = states[state_id]
        if not state.visits:
            q = Fraction(0)
        elif value == "mean":
            # Distinct exact means can round to the same public float.
            q = state._reward_sum / state.visits
        else:
            assert state.max_reward is not None
            q = Fraction(state.max_reward)
        bonus = scale * Fraction(state.prior) / (1 + state.visits)
        # The bonus is nonnegative, so only the upper limit can be crossed.
        if not _positive(_OVERFLOW - q, -bonus, total):
            raise ValueError("selection score exceeds finite range")
        if best_id is None or _positive(q - best_q, bonus - best_bonus, total):
            best_id, best_q, best_bonus = state_id, q, bonus
    assert best_id is not None
    return best_id


def entropic_weights(rewards: Sequence[float], *, temperature: float = 1.0) -> list[float]:
    """Return normalized exp((reward - max_reward)/temperature) weights.

    Temperature is positive and finite. Empty input yields an empty list;
    equal rewards yield uniform weights. Very small weights may underflow to
    zero. Reward differences are scaled exactly before exponentiation.
    """
    temp = Fraction(_finite(temperature, "temperature"))
    if temp <= 0:
        raise ValueError("temperature must be positive")
    values = [_finite(reward, "reward") for reward in rewards]
    if not values:
        return []
    maximum = Fraction(max(values))
    weights = []
    for reward in values:
        exponent = (Fraction(reward) - maximum) / temp
        try:
            weights.append(math.exp(float(exponent)))
        except OverflowError:
            # The exponent is nonpositive and too negative even for float.
            weights.append(0.0)
    total = math.fsum(weights)
    return [weight / total for weight in weights]
