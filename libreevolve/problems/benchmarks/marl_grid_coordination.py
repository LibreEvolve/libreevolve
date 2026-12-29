"""Simulate a bounded, two-agent cooperative grid episode with local policies."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass
from random import Random
from typing import TypeVar

Position = tuple[int, int]
Positions = tuple[Position, Position]
Actions = tuple[int, int]
State = TypeVar("State")
Item = TypeVar("Item")

# The tile order in each observation matches these action indices.
_OFFSETS = ((0, 0), (-1, 0), (0, 1), (1, 0), (0, -1))


@dataclass(frozen=True)
class Observation:
    """An agent's position, nearby terrain, and its teammate if adjacent.

    Tiles describe the agent's own cell and then its north, east, south, and
    west neighbors. A wall or grid edge is '#', open terrain is '.', and the
    goal is 'G'. The teammate position is visible only at cardinal distance 1.
    """

    position: Position
    tiles: tuple[str, ...]
    teammate: Position | None


@dataclass(frozen=True)
class EpisodeResult:
    """Initial and successive positions, joint actions, and shared step rewards."""

    positions: tuple[Positions, ...]
    actions: tuple[Actions, ...]
    rewards: tuple[int, ...]
    mean_team_reward: float


def _pair(values: Sequence[Item], message: str) -> tuple[Item, Item]:
    if (
        not isinstance(values, Sequence)
        or isinstance(values, (str, bytes))
        or len(values) != 2
    ):
        raise ValueError(message)
    return values[0], values[1]


def _integer(value: object, message: str) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return int(value)
    raise ValueError(message)


def _terrain(grid: Sequence[str]) -> tuple[str, ...]:
    rows = (
        tuple(grid)
        if isinstance(grid, Sequence) and not isinstance(grid, (str, bytes))
        else ()
    )
    if not rows or not all(isinstance(row, str) and row for row in rows):
        raise ValueError("grid must be a nonempty sequence of nonempty string rows")
    width = len(rows[0])
    if any(len(row) != width or set(row) - {".", "#"} for row in rows):
        raise ValueError("grid must be rectangular and contain only '.' and '#'")
    return rows


def _tile(grid: tuple[str, ...], position: Position) -> str:
    row, column = position
    if 0 <= row < len(grid) and 0 <= column < len(grid[0]):
        return grid[row][column]
    return "#"


def _open_position(grid: tuple[str, ...], value: Sequence[int], name: str) -> Position:
    row, column = _pair(value, f"{name} must contain a row and column")
    message = f"{name} must be an open grid position with integer coordinates"
    position = _integer(row, message), _integer(column, message)
    if _tile(grid, position) != ".":
        raise ValueError(message)
    return position


def _adjacent(first: Position, second: Position) -> bool:
    return abs(first[0] - second[0]) + abs(first[1] - second[1]) == 1


def _offset(position: Position, delta: Position) -> Position:
    return position[0] + delta[0], position[1] + delta[1]


def _observe(
    grid: tuple[str, ...], position: Position, teammate: Position, goal: Position
) -> Observation:
    cells = (_offset(position, delta) for delta in _OFFSETS)
    tiles = tuple("G" if cell == goal else _tile(grid, cell) for cell in cells)
    return Observation(
        position, tiles, teammate if _adjacent(position, teammate) else None
    )


def _destination(grid: tuple[str, ...], position: Position, action: int) -> Position:
    target = _offset(position, _OFFSETS[action])
    return position if _tile(grid, target) == "#" else target


def _action(value: object, agent: int) -> int:
    message = f"invalid action for agent {agent}"
    action = _integer(value, message)
    if not 0 <= action < len(_OFFSETS):
        raise ValueError(message)
    return action


def run_episode(
    grid: Sequence[str],
    starts: Sequence[Sequence[int]],
    goal: Sequence[int],
    horizon: int,
    seed: int,
    select_action: Sequence[Callable[[State, Observation, Random], int]],
    update_policy: Sequence[
        Callable[[State, Observation, int, int, Observation, Random], None]
    ],
    initial_states: Sequence[State],
) -> EpisodeResult:
    """Run exactly ``horizon`` steps on rectangular rows of '.' and '#'.

    Positions are zero-based (row, column). The two starts must be distinct
    open cells. The shared goal may be any open cell, including a start.
    The horizon is a positive integer and the seed is a nonnegative integer.

    Each callback and initial state sequence contains two entries in agent
    order. Each agent gets a separate deep copy of its initial state and a
    private random generator derived from the seed. Selection receives
    ``(state, observation, rng)`` and returns a non-Boolean integer from 0
    through 4 for stay, north, east, south, or west. Both selections use the
    current positions. A wall or edge turns a move into a stay. If the resulting
    destinations coincide or the moves would swap the two agents, both stay.
    Moving into a cell that the other agent vacates is otherwise permitted.

    The shared reward is 1 if one agent occupies the goal and its teammate
    is cardinally adjacent after movement, or 0 otherwise. The mean team
    reward is the arithmetic mean of these shared step rewards. Updates
    receive ``(state, observation, action, reward, next_observation, rng)``
    and run only after both actions are valid and movement is resolved.
    Trusted callbacks may mutate their own state. Their exceptions propagate
    and external side effects cannot be rolled back.
    """
    terrain = _terrain(grid)
    first_start, second_start = _pair(starts, "two start positions are required")
    positions = (
        _open_position(terrain, first_start, "first start"),
        _open_position(terrain, second_start, "second start"),
    )
    if positions[0] == positions[1]:
        raise ValueError("start positions must be distinct")
    goal_position = _open_position(terrain, goal, "goal")
    horizon = _integer(horizon, "horizon must be a positive integer")
    seed = _integer(seed, "seed must be a nonnegative integer")
    if horizon <= 0:
        raise ValueError("horizon must be a positive integer")
    if seed < 0:
        raise ValueError("seed must be a nonnegative integer")

    selectors = _pair(select_action, "two selection callbacks are required")
    updates = _pair(update_policy, "two update callbacks are required")
    if not all(callable(callback) for callback in (*selectors, *updates)):
        raise ValueError("policy callbacks must be callable")
    first_state, second_state = _pair(initial_states, "two initial states are required")
    states = deepcopy(first_state), deepcopy(second_state)
    episode_rng = Random(seed)
    rngs = Random(episode_rng.getrandbits(128)), Random(episode_rng.getrandbits(128))

    position_trace = [positions]
    actions = []
    rewards = []
    observations = (
        _observe(terrain, positions[0], positions[1], goal_position),
        _observe(terrain, positions[1], positions[0], goal_position),
    )
    for _ in range(horizon):
        selected = [selectors[i](states[i], observations[i], rngs[i]) for i in range(2)]
        joint_action = _action(selected[0], 0), _action(selected[1], 1)
        first = _destination(terrain, positions[0], joint_action[0])
        second = _destination(terrain, positions[1], joint_action[1])
        if first != second and (second, first) != positions:
            positions = first, second

        reward = int(goal_position in positions and _adjacent(*positions))
        next_observations = (
            _observe(terrain, positions[0], positions[1], goal_position),
            _observe(terrain, positions[1], positions[0], goal_position),
        )
        for i in range(2):
            updates[i](
                states[i],
                observations[i],
                joint_action[i],
                reward,
                next_observations[i],
                rngs[i],
            )

        observations = next_observations
        position_trace.append(positions)
        actions.append(joint_action)
        rewards.append(reward)

    return EpisodeResult(
        tuple(position_trace), tuple(actions), tuple(rewards), sum(rewards) / horizon
    )
