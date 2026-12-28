"""A local, two-player repeated matrix game simulator.

Each payoff table has shape (player 0 actions, player 1 actions). A policy
receives only its own state and random generator when selecting an action.
After both actions have been collected, each update receives its state, the
joint action, the joint reward, and its generator. Callbacks may mutate their
own state; initial states are deep-copied separately for every run and player.
Callbacks are trusted Python code, not sandboxed.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from fractions import Fraction
import math
from numbers import Integral
import operator
import sys
from typing import Any, Callable, Sequence

import numpy as np


@dataclass(frozen=True)
class GameResult:
    """A complete trace, mean sum of rewards, and cumulative external regrets.

    Regret compares actual cumulative reward with the best single action in
    hindsight against the observed opponent actions. It may be negative.
    """

    actions: tuple[tuple[int, int], ...]
    rewards: tuple[tuple[float, float], ...]
    mean_team_reward: float
    external_regret: tuple[float, float]


def _has_masked_payoff(value: object) -> bool:
    # Array conversion can drop masks on the game or on individual rows.
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return any(_has_masked_payoff(item) for item in value)
    return np.ma.is_masked(value)


def _integer_index(value: object, message: str) -> int:
    if isinstance(value, (bool, np.bool_)):
        raise ValueError(message)
    try:
        # A masked scalar array still exposes its underlying integer to index().
        if np.ma.is_masked(value):
            raise ValueError(message)
        return operator.index(value)
    except TypeError as exc:
        raise ValueError(message) from exc


def _payoffs(value: object) -> np.ndarray:
    if _has_masked_payoff(value):
        raise ValueError("payoffs must not contain masked entries")
    try:
        # Inspect original scalars before NumPy promotion can lose precision.
        original = np.asarray(value, dtype=object)
        for item in original.flat:
            if isinstance(item, np.ndarray) and item.ndim == 0:
                item = item[()]
            if isinstance(item, Integral) and int(float(item)) != int(item):
                raise ValueError("integer payoffs must be exactly representable as floats")
            if (isinstance(item, (float, np.floating)) and np.isfinite(item)
                    and np.longdouble(float(item)) != item):
                raise ValueError("floating payoffs must be exactly representable as floats")
        raw = np.asarray(value)
        if raw.dtype.kind not in "iuf":
            raise ValueError("payoffs must be real numeric values")
        tables = np.array(raw, dtype=float, copy=True)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("payoffs must be two rectangular finite matrices") from exc
    if (tables.ndim != 3 or tables.shape[0] != 2 or
            not tables.shape[1] or not tables.shape[2] or
            not np.isfinite(tables).all()):
        raise ValueError("payoffs must be two rectangular finite matrices of equal shape")
    return tables


def run_game(
    payoffs: object,
    horizon: int,
    seed: int,
    select_action: Sequence[Callable[[Any, np.random.Generator], int]],
    update_policy: Sequence[Callable[[Any, tuple[int, int], tuple[float, float], np.random.Generator], None]],
    initial_states: Sequence[Any],
) -> GameResult:
    """Simulate one episode with independent player callbacks and state.

    The callbacks are each pairs ordered by player. Updates happen only after
    both selected actions have been validated. Random generators are private
    to this run and separately seeded for each player. Exceptions from policy
    callbacks propagate; external callback side effects cannot be rolled back.
    Payoffs must be exactly representable as floats. Scores outside
    the finite float range are rejected after the episode.
    """
    tables = _payoffs(payoffs)
    horizon = _integer_index(horizon, "horizon must be a positive integer")
    if horizon <= 0:
        raise ValueError("horizon must be a positive integer")
    if len(select_action) != 2 or len(update_policy) != 2 or len(initial_states) != 2:
        raise ValueError("two callbacks and initial states are required")
    if not all(callable(callback) for callback in (*select_action, *update_policy)):
        raise ValueError("policy callbacks must be callable")
    states = [deepcopy(state) for state in initial_states]
    rngs = [np.random.default_rng(s) for s in np.random.SeedSequence(seed).spawn(2)]
    actions = []
    rewards = []
    for _ in range(horizon):
        selected = [select_action[i](states[i], rngs[i]) for i in range(2)]
        for i, action in enumerate(selected):
            message = f"invalid action for player {i}"
            selected[i] = _integer_index(action, message)
            if not 0 <= selected[i] < tables.shape[i + 1]:
                raise ValueError(message)
        joint = (selected[0], selected[1])
        reward = (float(tables[0, *joint]), float(tables[1, *joint]))
        actions.append(joint)
        rewards.append(reward)
        for i in range(2):
            update_policy[i](states[i], joint, reward, rngs[i])

    # Round once, since even a finite float total can lose a decisive bit.
    total = sum((Fraction.from_float(x) for reward in rewards for x in reward), Fraction())
    limit = Fraction.from_float(sys.float_info.max)
    mean = total / horizon
    if abs(mean) > limit:
        raise ValueError("game scores are not finite")
    team = float(mean)

    try:
        regret = (
            max(math.fsum(value for (_, opponent), reward in zip(actions, rewards)
                          for value in (float(tables[0, a, opponent]), -reward[0]))
                for a in range(tables.shape[1])),
            max(math.fsum(value for (opponent, _), reward in zip(actions, rewards)
                          for value in (float(tables[1, opponent, a]), -reward[1]))
                for a in range(tables.shape[2])),
        )
    except OverflowError:
        regret = (math.inf, math.inf)

    if any(abs(value) >= sys.float_info.max for value in regret):
        # Intermediate regret totals can overflow before later terms cancel.
        exact = lambda x: Fraction.from_float(float(x))
        regret_exact = (
            max(sum((exact(tables[0, a, opponent]) - exact(reward[0])
                     for (_, opponent), reward in zip(actions, rewards)), Fraction())
                for a in range(tables.shape[1])),
            max(sum((exact(tables[1, opponent, a]) - exact(reward[1])
                     for (opponent, _), reward in zip(actions, rewards)), Fraction())
                for a in range(tables.shape[2])),
        )
        if any(abs(value) > limit for value in regret_exact):
            raise ValueError("game scores are not finite")
        regret = tuple(float(value) for value in regret_exact)
    return GameResult(tuple(actions), tuple(rewards), team, regret)
