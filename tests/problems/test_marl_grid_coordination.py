"""Offline checks for the two-agent grid episode simulator."""

import random

import pytest

from libreevolve.problems.benchmarks.marl_grid_coordination import run_episode

STAY, NORTH, EAST, SOUTH, WEST = range(5)
GRID = ("....", ".#..", "....")
STARTS = ((0, 0), (0, 3))
GOAL = (0, 1)


def noop(state, observation, action, reward, next_observation, rng):
    pass


def unexpected_callback(*args):
    pytest.fail("unexpected policy callback")


def test_hand_calculated_cooperative_trace_and_local_observations():
    seen = []

    def choose(state, observation, rng):
        seen.append((observation.position, observation.tiles, observation.teammate))
        return next(state)

    states = (
        iter((EAST, STAY, STAY, WEST, STAY)),
        iter((SOUTH, NORTH, WEST, WEST, EAST)),
    )
    result = run_episode(
        GRID, STARTS, GOAL, 5, 0, (choose, choose), (noop, noop), states
    )

    assert result.positions == (
        STARTS,
        ((0, 1), (1, 3)),
        ((0, 1), (0, 3)),
        ((0, 1), (0, 2)),
        ((0, 0), (0, 1)),
        ((0, 0), (0, 2)),
    )
    assert result.actions == (
        (EAST, SOUTH),
        (STAY, NORTH),
        (STAY, WEST),
        (WEST, WEST),
        (STAY, EAST),
    )
    assert result.rewards == (0, 0, 1, 1, 0)
    assert result.mean_team_reward == 2 / 5
    assert seen[:2] == [
        ((0, 0), (".", "#", "G", ".", "#"), None),
        ((0, 3), (".", "#", "#", ".", "."), None),
    ]
    assert seen[6:8] == [
        ((0, 1), ("G", "#", ".", "#", "."), (0, 2)),
        ((0, 2), (".", "#", ".", ".", "G"), (0, 1)),
    ]


@pytest.mark.parametrize(
    "starts, actions, expected",
    [
        pytest.param(
            ((0, 0), (1, 0)), (NORTH, EAST), ((0, 0), (1, 0)), id="edge-and-wall"
        ),
        pytest.param(
            ((0, 0), (0, 2)), (EAST, WEST), ((0, 0), (0, 2)), id="shared-destination"
        ),
        pytest.param(((0, 0), (0, 1)), (EAST, WEST), ((0, 0), (0, 1)), id="swap"),
        pytest.param(
            ((0, 0), (0, 1)), (EAST, STAY), ((0, 0), (0, 1)), id="occupied-cell"
        ),
        pytest.param(
            ((0, 1), (0, 0)), (SOUTH, EAST), ((0, 1), (0, 0)), id="wall-blocks-follower"
        ),
        pytest.param(
            ((0, 0), (0, 1)), (EAST, EAST), ((0, 1), (0, 2)), id="vacated-cell"
        ),
    ],
)
def test_simultaneous_movement(starts, actions, expected):
    def choose(state, observation, rng):
        return state

    result = run_episode(
        GRID, starts, GOAL, 1, 0, (choose, choose), (noop, noop), actions
    )
    assert result.positions == (starts, expected)


def test_both_agents_select_before_updates_receive_local_transitions():
    events = []

    def choose(action):
        def select(state, observation, rng):
            events.append(("select", observation.position))
            return action

        return select

    def update(state, observation, action, reward, next_observation, rng):
        events.append(
            ("update", observation.position, action, reward, next_observation.position)
        )

    run_episode(
        GRID,
        ((0, 0), (0, 3)),
        GOAL,
        1,
        0,
        (choose(EAST), choose(WEST)),
        (update, update),
        (None, None),
    )
    assert events == [
        ("select", (0, 0)),
        ("select", (0, 3)),
        ("update", (0, 0), EAST, 1, (0, 1)),
        ("update", (0, 3), WEST, 1, (0, 2)),
    ]


@pytest.mark.parametrize("action", [True, False, -1, 5, 1.0, float("nan"), "1"])
@pytest.mark.parametrize("agent", [0, 1])
def test_invalid_actions_refuse_updates_for_either_agent(action, agent):
    selected = []

    def choose(state, observation, rng):
        selected.append(observation.position)
        return state

    actions = [STAY, STAY]
    actions[agent] = action
    with pytest.raises(ValueError, match=f"invalid action for agent {agent}"):
        run_episode(
            GRID,
            STARTS,
            GOAL,
            1,
            0,
            (choose, choose),
            (unexpected_callback, unexpected_callback),
            actions,
        )
    assert selected == list(STARTS)


@pytest.mark.parametrize(
    "overrides",
    [
        {"grid": ()},
        {"grid": ("",)},
        {"grid": ("...", "..")},
        {"grid": (".x..",)},
        {"grid": "...."},
        {"starts": ((0, 0),)},
        {"starts": ((0, 0), (0, 0))},
        {"starts": ((0, 0), (1, 1))},
        {"starts": ((0, 0), (0, 4))},
        {"starts": ((False, 0), (0, 3))},
        {"goal": (1, 1)},
        {"goal": (-1, 1)},
        {"goal": (0, 1, 2)},
        {"goal": (0, 1.0)},
        {"horizon": 0},
        {"horizon": -1},
        {"horizon": True},
        {"horizon": 1.5},
        {"seed": True},
        {"seed": -1},
        {"select_action": (unexpected_callback,)},
        {"update_policy": (None, noop)},
        {"initial_states": (None,)},
    ],
)
def test_invalid_episode_inputs_refuse_callbacks(overrides):
    callbacks = (unexpected_callback, unexpected_callback)
    arguments = {
        "grid": GRID,
        "starts": STARTS,
        "goal": GOAL,
        "horizon": 1,
        "seed": 0,
        "select_action": callbacks,
        "update_policy": callbacks,
        "initial_states": (None, None),
    }
    arguments.update(overrides)
    with pytest.raises(ValueError):
        run_episode(**arguments)


def test_seeded_episode_replays_with_independent_policy_state_and_rngs():
    def episode(seed, extra_draws):
        shared = {"rounds": []}

        def select(state, observation, rng):
            return rng.randrange(5)

        def consume_draws(state, observation, rng):
            for _ in range(extra_draws):
                rng.random()
            return select(state, observation, rng)

        def update(state, observation, action, reward, next_observation, rng):
            state["rounds"].append(action)

        def checked_policy(state, observation, rng):
            assert len(state["rounds"]) == len(second_agent_actions)
            action = select(state, observation, rng)
            second_agent_actions.append(action)
            return action

        second_agent_actions = []
        result = run_episode(
            GRID,
            STARTS,
            GOAL,
            24,
            seed,
            (consume_draws, checked_policy),
            (update, update),
            (shared, shared),
        )
        assert shared == {"rounds": []}
        return result, second_agent_actions

    before = random.getstate()
    first, second_actions = episode(7, 0)
    assert episode(7, 0)[0] == first
    assert episode(8, 0)[0].actions != first.actions
    extra_draws_result, second_actions_with_extra_draws = episode(7, 3)
    assert extra_draws_result.actions != first.actions
    assert second_actions_with_extra_draws == second_actions
    assert random.getstate() == before
