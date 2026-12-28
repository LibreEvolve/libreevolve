"""Offline checks for the standalone synthetic routing simulator."""
import importlib.util
from pathlib import Path
import random
import sys

import pytest

PATH = (Path(__file__).resolve().parents[2] /
        "libreevolve/problems/examples/consistent_hashing_lb/validate.py")
spec = importlib.util.spec_from_file_location("routing_validator", PATH)
sim = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sim)


def test_hand_computed_loads_and_unique_key_churn():
    states = (
        sim.State(((0, 10), (1, 10)), ((0, 2), (0, 1), (1, 1))),
        sim.State(((0, 10), (1, 10), (2, 10)), ((0, 1), (0, 2), (1, 1), (2, 1))),
        sim.State(((0, 10), (2, 10)), ((0, 3), (1, 1))),
    )
    def policy(key, nodes, seed):
        if len(nodes) == 3 and key == 0:
            return 2
        return 0 if key == 0 else nodes[-1]["id"]

    result = sim.simulate(policy, states, 7)
    assert result.error is None
    assert result.loads == (((0, 3), (1, 1)), ((0, 0), (1, 0), (2, 5)), ((0, 3), (2, 1)))
    # Per-node utilization divided by overall utilization, nearest-rank p99.
    assert result.p99_load_imbalance == pytest.approx(3.0)
    # First transition: 2/2 move; second: 1/2 move.
    assert result.remapping_churn_fraction == pytest.approx(3 / 4)


def test_replay_zipf_and_local_random_state():
    before = random.getstate()
    a = sim.generate_trace(42, 20, 200, 1.2)
    assert a == sim.generate_trace(42, 20, 200, 1.2)
    assert a != sim.generate_trace(43, 20, 200, 1.2)
    assert random.getstate() == before
    states = sim.membership_states(a, ((0, 500), (1, 500)), (2, 500), 0)
    policy = lambda key, nodes, seed: nodes[key % len(nodes)]["id"]
    assert sim.simulate(policy, states, 99) == sim.simulate(policy, states, 99)
    assert [tuple(n for n, _ in s.nodes) for s in states] == [(0, 1), (0, 1, 2), (1, 2)]


def test_seed_dependent_policy_has_no_churn_with_unchanged_membership():
    nodes = ((0, 10), (1, 10))
    state = sim.State(nodes, ((7, 1),))
    expanded = sim.State(nodes, ((-2, 1), (7, 1)))
    reordered = sim.State(nodes, tuple(reversed(expanded.trace)))

    def policy(key, nodes, seed):
        return seed % 2

    result = sim.simulate(policy, (state, state, expanded, reordered), 0)
    assert result.error is None
    assert result.remapping_churn_fraction == 0


def test_policy_seeds_depend_only_on_simulation_seed_and_key():
    state = sim.State(((0, 10),), ((-1, 1), (-2, 1)))

    def seeds_for(trace, simulation_seed):
        seeds = {}

        def record(key, nodes, seed):
            seeds[key] = seed
            return 0

        result = sim.simulate(record, (state._replace(trace=trace),), simulation_seed)
        assert result.error is None
        return seeds

    seeds = seeds_for(state.trace, 0)
    assert seeds == seeds_for(tuple(reversed(state.trace)), 0)
    assert seeds[-1] != seeds[-2]
    assert seeds != seeds_for(state.trace, 1)


def test_candidate_cannot_mutate_internal_state():
    states = (sim.State(((0, 10), (1, 10)), ((0, 3), (1, 2))),)
    def vandal(key, nodes, seed):
        assert nodes[0]["capacity"] == 10
        nodes[0]["load"] = -100
        nodes[0]["capacity"] = 10000
        nodes.clear()
        return 0
    assert sim.simulate(vandal, states, 0) == sim.simulate(lambda *args: 0, states, 0)


def test_missing_removed_or_overloaded_destination_rejected():
    states = (sim.State(((0, 3), (1, 3)), ((0, 2), (1, 2))),
              sim.State(((1, 3),), ((0, 2),)))
    assert "capacity" in sim.simulate(lambda *args: 0, states, 0).error
    assert "node" in sim.simulate(lambda *args: 7, states, 0).error
    assert "node" in sim.simulate(lambda *args: 0, (states[0]._replace(trace=((0, 2),)), states[1]), 0).error
    assert "node" in sim.simulate(lambda *args: True, states, 0).error


def test_unchanged_assignments_and_no_comparable_keys():
    state = sim.State(((0, 10),), ((1, 1), (1, 1)))
    other = sim.State(((0, 10),), ((2, 1),))
    assert sim.simulate(lambda *a: 0, (state, state), 0).remapping_churn_fraction == 0
    assert sim.simulate(lambda *a: 0, (state, other), 0).remapping_churn_fraction == 0


@pytest.mark.parametrize("state", [
    sim.State((), ((0, 1),)), sim.State(((0, 0),), ((0, 1),)),
    sim.State(((0, 1), (0, 2)), ((0, 1),)), sim.State(((0, 1),), ((0, 0),)),
])
def test_bad_inputs_rejected_before_policy(state):
    calls = []
    with pytest.raises(ValueError):
        sim.simulate(lambda *args: calls.append(args), (state,), 0)
    assert not calls


def test_total_capacity_limit_checked_for_all_states_before_policy():
    calls = []
    valid = sim.State(((0, 1),), ((0, 1),))
    too_large = sim.State(((0, 1), (1, 10**309)), ((0, 1),))
    with pytest.raises(ValueError, match="total capacity"):
        sim.simulate(lambda *args: calls.append(args), (valid, too_large), 0)
    assert not calls

    maximum = int(sys.float_info.max)
    boundary = sim.State(((0, 1), (1, maximum - 1)), ((0, 1),))
    result = sim.simulate(lambda *args: 0, (boundary,), 0)
    assert result.error is None
    assert result.p99_load_imbalance == sys.float_info.max

    above_boundary = boundary._replace(nodes=((0, 1), (1, maximum)))
    with pytest.raises(ValueError, match="total capacity"):
        sim.simulate(lambda *args: calls.append(args), (above_boundary,), 0)
    assert not calls


def test_candidate_exception_produces_invalid_result():
    def fail(*args):
        raise RuntimeError("failed")
    assert sim.simulate(fail, (sim.State(((0, 1),), ((0, 1),)),), 0).error


def test_imbalance_uses_capacity_weighted_cluster_utilization():
    state = sim.State(((0, 2), (1, 6)), ((0, 1), (1, 3)))
    result = sim.simulate(lambda key, nodes, seed: key, (state,), 0)
    assert result.error is None
    assert result.p99_load_imbalance == pytest.approx(1.0)
    idle = sim.State(((0, 2), (1, 6)), ())
    assert sim.simulate(lambda *a: 0, (idle,), 0).p99_load_imbalance == 0


@pytest.mark.parametrize("args", [(1, 0, 1, 1), (1, 1, -1, 1), (1, 1, 1, float('nan'))])
def test_trace_generator_rejects_invalid_parameters(args):
    with pytest.raises(ValueError):
        sim.generate_trace(*args)
