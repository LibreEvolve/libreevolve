"""Offline checks for the synthetic simulator and bundled shard-routing task."""
import json
import random
import sys

from click.testing import CliRunner
import pytest

from libreevolve.cli import cli
from libreevolve.cli_benchmarks import (
    build_reference_bundle, get_benchmark, problem_source, scaffold_problem,
)
from libreevolve.problems.examples.consistent_hashing_lb import validate as sim
from libreevolve.problems.examples.consistent_hashing_lb.held_out.validate_holdout import (
    evaluate_holdout, held_out_cases,
)
from libreevolve.problems.examples.consistent_hashing_lb.initial_programs.seed import (
    assign_shard, solve,
)
from libreevolve.problems.loader import load_problem


NAME = "consistent_hashing_lb"
SEED = (problem_source(NAME) / "initial_programs" / "seed.py").read_text(encoding="utf-8")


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


def test_ring_seed_is_reproducible_and_scores_each_trace_independently():
    before = random.getstate()
    results = []
    for case in sim.TRAINING:
        states = case.states()
        assert states == case.states()
        result = sim.simulate(assign_shard, states, case.seed)
        assert result.error is None
        for loads in result.loads:
            assert sum(load for _, load in loads) == 1024
            assert max(load for _, load in loads) <= 512
        results.append(result)

    verdict = sim.evaluate(SEED)
    assert verdict == sim.evaluate(SEED)
    assert random.getstate() == before
    assert verdict["is_valid"] is True
    assert verdict["outputs"]["trace_count"] == len(results) == 3
    imbalance = sum(r.p99_load_imbalance for r in results) / len(results)
    churn = sum(r.remapping_churn_fraction for r in results) / len(results)
    assert 1 <= imbalance <= 2.5 and 0 < churn < 1
    assert verdict["p99_load_imbalance"] == pytest.approx(imbalance)
    assert verdict["remapping_churn_fraction"] == pytest.approx(churn)
    assert verdict["routing_score"] == pytest.approx(1 / (imbalance + churn))


def test_ring_only_moves_keys_to_new_node_when_load_limit_is_inactive():
    nodes = [{"id": n, "capacity": 512, "load": 0} for n in range(5)]
    moved = set()
    for key, _, seed in sim.reference_cases("")[0]["requests"]:
        old = assign_shard(key, nodes[:-1], seed)
        new = assign_shard(key, nodes, seed)
        if new != old:
            moved.add(new)
    assert moved == {4}


@pytest.mark.parametrize("code, reason", [
    ("def assign_shard(*args): return 0", "capacity exceeded"),
    ("def assign_shard(*args): return -1", "nonexistent node"),
    ("def assign_shard(*args): return True", "nonexistent node"),
    ("def assign_shard(*args): raise ValueError()", "callback failed"),
    ("def solve(case): return []", "missing assign_shard"),
    ("def assign_shard(", "candidate load failed"),
])
def test_public_policy_failures_earn_no_credit(code, reason):
    verdict = sim.evaluate(code)
    assert verdict["is_valid"] is False
    assert verdict["routing_score"] == 0
    assert reason in verdict["outputs"]["reason"]


def test_reference_replays_public_witnesses_and_rejects_bad_assignments():
    cases = sim.reference_cases("")
    outputs = [solve(case) for case in cases]
    public = sim.evaluate(SEED)
    reference = sim.reference_score("", cases, outputs)
    assert reference["is_valid"] is True
    assert reference["score"] == public["routing_score"]
    for metric in ("p99_load_imbalance", "remapping_churn_fraction"):
        assert reference[metric] == public[metric]

    # Invalidate only the last trace: the verifier must discard earlier successes.
    last = outputs[-1]
    for bad in (last[:-1], [0] * len(last), [False] + last[1:], [99] + last[1:], {"score": 1}):
        rejected = sim.reference_score("", cases, outputs[:-1] + [bad])
        assert not rejected["is_valid"] and rejected["score"] == 0
    cases[0]["memberships"][0][0] = False
    assert not sim.reference_score("", cases, outputs)["is_valid"]


def test_holdout_is_disjoint_and_scored_only_on_request(monkeypatch):
    held = held_out_cases()
    assert {c.seed for c in held}.isdisjoint(c.seed for c in sim.TRAINING)
    assert {c.skew for c in held}.isdisjoint(c.skew for c in sim.TRAINING)
    assert max(c.skew for c in held) > max(c.skew for c in sim.TRAINING)
    generated = []
    generate = sim.generate_trace

    def record(seed, keys, count, skew):
        generated.append((seed, skew))
        return generate(seed, keys, count, skew)

    monkeypatch.setattr(sim, "generate_trace", record)
    assert sim.evaluate(SEED)["is_valid"]
    cases = sim.reference_cases("")
    assert sim.reference_score("", cases, [solve(c) for c in cases])["is_valid"]
    assert set(generated) == {(c.seed, c.skew) for c in sim.TRAINING}
    generated.clear()
    report = evaluate_holdout(assign_shard)
    assert generated == [(c.seed, c.skew) for c in held]
    assert report["is_valid"] is True, report
    assert report == evaluate_holdout(assign_shard)
    assert report["outputs"]["trace_count"] == len(held)
    assert report["routing_score"] == pytest.approx(
        1 / (report["p99_load_imbalance"] + report["remapping_churn_fraction"])
    )
    assert not evaluate_holdout(lambda *args: 0)["is_valid"]


def test_holdout_stays_out_of_prompts_scaffold_and_reference_bundle(tmp_path):
    problem = load_problem(problem_source(NAME))
    assert problem.held_out is not None
    material = str(problem.prompt_material())
    assert "validate_holdout" not in material and "held_out" not in material
    scaffold = tmp_path / "task"
    scaffold_problem(NAME, scaffold)
    assert not (scaffold / "held_out").exists()
    assert load_problem(scaffold).prompt_material() == problem.prompt_material()
    bundle = tmp_path / "reference"
    build_reference_bundle(get_benchmark(NAME), bundle)
    assert {p.name for p in bundle.iterdir()} == {"verify.py"}
    for case in held_out_cases():
        assert repr(case.skew) not in material
        assert repr(case.skew) not in (bundle / "verify.py").read_text(encoding="utf-8")


def test_cli_verifies_seed_on_public_traces():
    result = CliRunner().invoke(cli, ["benchmark", "verify", NAME, "--json"])
    assert result.exit_code == 0, result.output
    verdict = json.loads(result.output)
    assert verdict["accepted"] is True
    assert verdict["reference_verification"]["execution"]["case_count"] == len(sim.TRAINING)
    assert verdict["quality"]["observed"] == sim.evaluate(SEED)["routing_score"]
