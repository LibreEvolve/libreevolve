"""Offline checks for the synthetic register-allocation benchmark."""

import json
import random
from pathlib import Path

import pytest
from click.testing import CliRunner

from libreevolve.cli import cli
from libreevolve.cli_benchmarks import build_reference_bundle, get_benchmark, problem_source
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.core.prompt import PromptSampler
from libreevolve.core.prompt_guards import HoldoutLeakGuard
from libreevolve.population.program import Program
from libreevolve.problems.benchmarks.register_allocation import (
    MAX_ACCESSES, MAX_RANGES, Graph, LiveRange, Move, Score, greedy_assignment, score_assignment,
)
from libreevolve.problems.benchmarks.register_allocation_cfg import (
    SSABlock, SSAInstruction, build_interference_graph,
)
from libreevolve.problems.examples.register_allocation import validate
from libreevolve.problems.examples.register_allocation.held_out.validate_holdout import (
    evaluate_holdout,
    held_out_cases,
)
from libreevolve.problems.examples.register_allocation.initial_programs.seed import allocate
from libreevolve.problems.loader import load_problem


BENCHMARK = "register_allocation"


def graph():
    return Graph(
        ranges=(LiveRange("a", (1, 10)), LiveRange("b", (2,)),
                LiveRange("c", (3,)), LiveRange("d", (7,))),
        interference=(("a", "b"), ("b", "c")),
        moves=(Move("a", "c", 5), Move("a", "b", 11), Move("c", "d", 2)),
    )


@pytest.mark.parametrize("registers", [4, 8, 12])
def test_exact_costs_and_legal_move_savings(registers):
    result = score_assignment(graph(), registers, {"a": 0, "b": 1, "c": 0, "d": None})
    assert result.spill_cost == 7
    assert result.move_savings == 5
    assert result.total_cost == 2


def test_edge_order_does_not_change_results_or_baseline():
    g = graph()
    reordered = Graph(tuple(reversed(g.ranges)), tuple((b, a) for a, b in reversed(g.interference)),
                      tuple(Move(m.target, m.source, m.weight) for m in reversed(g.moves)))
    assert greedy_assignment(g, 4) == greedy_assignment(reordered, 4)
    assignment = {"a": 0, "b": 1, "c": 0, "d": None}
    assert score_assignment(g, 4, assignment) == score_assignment(reordered, 4, assignment)


@pytest.mark.parametrize("registers", [4, 8, 12])
def test_forced_spill_clique_and_deterministic_baseline(registers):
    ranges = tuple(LiveRange(str(i), (i + 1,)) for i in range(registers + 1))
    edges = tuple((ranges[i].name, ranges[j].name) for i in range(len(ranges)) for j in range(i))
    g = Graph(ranges, edges, ())
    allocation = greedy_assignment(g, registers)
    assert allocation == greedy_assignment(g, registers)
    assert list(allocation.values()).count(None) == 1
    assert score_assignment(g, registers, allocation).spill_cost == 1


@pytest.mark.parametrize("assignment", [
    {"a": 0, "b": 0, "c": 1, "d": None},
    {"a": 0, "b": 1, "c": 2},
    {"a": 0, "b": 1, "c": 2, "d": None, "unknown": 1},
    {"a": 0, "b": 1, "c": 2, "d": 4},
    {"a": 0, "b": 1, "c": 2, "d": -1},
    {"a": 0, "b": 1, "c": 2, "d": True},
])
def test_invalid_assignments_are_rejected(assignment):
    with pytest.raises(ValueError):
        score_assignment(graph(), 4, assignment)


@pytest.mark.parametrize("bad_graph", [
    Graph((LiveRange("a", (1,)), LiveRange("a", (2,))), (), ()),
    Graph((LiveRange("a", (-1,)),), (), ()),
    Graph((LiveRange("a", (True,)),), (), ()),
    Graph((LiveRange("a", (1,)),), (("a", "missing"),), ()),
    Graph((LiveRange("a", (1,)),), (("a", "a"),), ()),
    Graph((LiveRange("a", (1,)), LiveRange("b", (1,))), (("a", "b"), ("b", "a")), ()),
    Graph((LiveRange("a", (1,)),), (), (Move("a", "missing", 1),)),
    Graph((LiveRange("a", (1,)),), (), (Move("a", "a", 1),)),
    Graph((LiveRange("a", (1,)), LiveRange("b", (1,))), (), (Move("a", "b", -1),)),
    Graph((LiveRange("a", (1,)), LiveRange("b", (1,))), (), (Move("a", "b", 1), Move("b", "a", 2))),
])
def test_inconsistent_graphs_rejected_by_both_entry_points(bad_graph):
    with pytest.raises(ValueError):
        score_assignment(bad_graph, 4, {})
    with pytest.raises(ValueError):
        greedy_assignment(bad_graph, 4)


@pytest.mark.parametrize("k", [0, 3, 5, 13, True])
def test_unsupported_register_counts_rejected(k):
    with pytest.raises(ValueError):
        greedy_assignment(graph(), k)
    with pytest.raises(ValueError):
        score_assignment(graph(), k, {})


def test_rejection_does_not_change_inputs():
    g = graph()
    assignment = {"a": 0, "b": 0, "c": 1, "d": None}
    original = assignment.copy()
    with pytest.raises(ValueError):
        score_assignment(g, 4, assignment)
    assert assignment == original
    assert g == graph()


def test_graph_size_bounds():
    at_limit = Graph(tuple(LiveRange(str(i), ()) for i in range(MAX_RANGES)), (), ())
    assert len(greedy_assignment(at_limit, 4)) == MAX_RANGES
    too_many = Graph(at_limit.ranges + (LiveRange("extra", ()),), (), ())
    with pytest.raises(ValueError):
        greedy_assignment(too_many, 4)
    assert score_assignment(Graph((LiveRange("a", (1,) * MAX_ACCESSES),), (), ()), 4,
                            {"a": None}).spill_cost == MAX_ACCESSES
    with pytest.raises(ValueError):
        greedy_assignment(Graph((LiveRange("a", (1,) * (MAX_ACCESSES + 1)),), (), ()), 4)


@pytest.mark.parametrize("registers", [4, 8, 12])
def test_cfg_weights_spills_and_a_coalesced_copy_exactly(registers: int) -> None:
    entry = SSABlock("entry", (SSAInstruction("a"), SSAInstruction("x")), ("body",))
    body = SSABlock("body", (
        SSAInstruction("b", ("a",), is_copy=True),
        SSAInstruction(operands=("b", "x", "x")),
        SSAInstruction(operands=("a",)),  # source remains live after the copy
    ), loop_depth=1)
    g = build_interference_graph((entry, body), entry="entry")
    assert g == build_interference_graph((body, entry), entry="entry")
    assert {r.name: sum(r.access_weights) for r in g.ranges} == {"a": 21, "b": 20, "x": 21}
    assert g.interference == (("a", "x"), ("b", "x"))
    assert g.moves == (Move("a", "b", 10),)
    assert score_assignment(g, registers, {"a": 0, "b": 0, "x": None}) == Score(21, 10, 11)
    assert score_assignment(g, registers, greedy_assignment(g, registers)).spill_cost == 0
    with pytest.raises(ValueError, match="interfering ranges"):
        score_assignment(g, registers, {"a": 0, "b": 0, "x": 0})


@pytest.mark.parametrize("registers", [4, 8, 12])
def test_cfg_simultaneous_operands_force_a_spill(registers: int) -> None:
    operands = tuple(f"v{i}" for i in range(registers + 1))
    instructions = tuple(SSAInstruction(name) for name in operands) + (
        SSAInstruction(operands=operands),
    )
    g = build_interference_graph((SSABlock("entry", instructions),), entry="entry")
    assert len(g.interference) == registers * (registers + 1) // 2
    seed_allocation = greedy_assignment(g, registers)
    assert list(seed_allocation.values()).count(None) == 1
    assert score_assignment(g, registers, seed_allocation) == Score(2, 0, 2)


def test_cfg_liveness_follows_backedges_through_empty_blocks() -> None:
    blocks = (
        SSABlock("entry", (SSAInstruction("carry"),), ("head",)),
        SSABlock("head", successors=("body", "exit")),
        SSABlock("body", (
            SSAInstruction(operands=("carry",)),
            SSAInstruction("temp"),
            SSAInstruction(operands=("temp",)),
        ), successors=("head",), loop_depth=2),
        SSABlock("exit"),
    )
    g = build_interference_graph(blocks, entry="entry")
    # The earlier use of carry keeps it live at temp's definition only via the backedge.
    assert g.interference == (("carry", "temp"),)
    assert score_assignment(g, 4, {"carry": None, "temp": 0}) == Score(101, 0, 101)


def test_cfg_does_not_interfere_between_branch_local_definitions() -> None:
    blocks = (
        SSABlock("entry", successors=("left", "right")),
        SSABlock("left", (SSAInstruction("a"), SSAInstruction(operands=("a",))), ("exit",)),
        SSABlock("right", (SSAInstruction("b"), SSAInstruction(operands=("b",))), ("exit",)),
        SSABlock("exit"),
    )
    g = build_interference_graph(blocks, entry="entry")
    assert g.interference == ()
    assert score_assignment(g, 4, {"a": 0, "b": 0}) == Score(0, 0, 0)


@pytest.mark.parametrize(("blocks", "reason"), [
    ((SSABlock("not_entry"),), "unknown entry"),
    ((SSABlock("entry"), SSABlock("entry")), "duplicate block"),
    ((SSABlock("entry", successors=("missing",)),), "unknown successor"),
    ((SSABlock("entry", successors=("entry", "entry")),), "invalid successors"),
    ((SSABlock("entry"), SSABlock("orphan")), "unreachable"),
    ((SSABlock("entry", loop_depth=True),), "loop depth"),
    ((SSABlock("entry", loop_depth=-1),), "loop depth"),
    ((SSABlock("entry", (SSAInstruction("v"), SSAInstruction("v"))),), "duplicate definition"),
    ((SSABlock("entry", (SSAInstruction("v", ("v",)),)),), "does not dominate"),
    ((SSABlock("entry", (SSAInstruction(operands=("missing",)),)),), "undefined operand"),
    ((SSABlock("entry", (SSAInstruction("v", is_copy=True),)),), "invalid copy"),
    ((SSABlock("entry", (SSAInstruction(operands=("v",), is_copy=True),)),), "invalid copy"),
    ((
        SSABlock("entry", successors=("left", "right")),
        SSABlock("left", (SSAInstruction("v"),), ("join",)),
        SSABlock("right", successors=("join",)),
        SSABlock("join", (SSAInstruction(operands=("v",)),)),
    ), "does not dominate"),
])
def test_cfg_rejects_bad_topology_and_non_ssa_uses(
    blocks: tuple[SSABlock, ...], reason: str,
) -> None:
    with pytest.raises(ValueError, match=reason):
        build_interference_graph(blocks, entry="entry")


def test_cfg_preserves_kernel_access_and_range_bounds() -> None:
    too_many_defs = tuple(SSAInstruction(f"r{i}") for i in range(MAX_RANGES + 1))
    with pytest.raises(ValueError, match="too many live ranges"):
        build_interference_graph((SSABlock("entry", too_many_defs),), entry="entry")

    repeats = SSAInstruction(operands=("v",) * (MAX_ACCESSES - 1))
    operations = (SSAInstruction("v"), repeats)
    g = build_interference_graph((SSABlock("entry", operations),), entry="entry")
    assert score_assignment(g, 4, {"v": None}).spill_cost == MAX_ACCESSES
    with pytest.raises(ValueError, match="too many accesses"):
        build_interference_graph((SSABlock("entry", operations + (repeats,)),), entry="entry")


def test_cli_scaffold_and_training_subprocess_run_seed(tmp_path: Path) -> None:
    destination = tmp_path / BENCHMARK
    init = CliRunner().invoke(cli, ["init", "--problem", BENCHMARK, str(destination)])
    assert init.exit_code == 0, init.output
    assert not (destination / "held_out").exists()
    problem = load_problem(destination)
    result = CascadeEvaluator(problem, validator_network_policy="deny").evaluate(
        problem.initial_workspaces[0], None,
    )
    assert result.is_valid, result.error
    assert result.metrics["spill_cost"] == 42
    assert result.metrics["move_savings"] == 36
    assert result.metrics["total_cost"] == 6
    assert result.metrics["allocation_quality"] == result.fitness
    assert 0 < result.fitness < 1


def test_cli_reference_accepts_seed_and_rejects_all_spill(tmp_path: Path) -> None:
    seed = CliRunner().invoke(cli, ["benchmark", "verify", BENCHMARK, "--json"])
    assert seed.exit_code == 0, seed.output
    verdict = json.loads(seed.output)
    training = validate.score_solver(allocate, validate.training_cases())
    assert verdict["accepted"]
    assert verdict["validity"]["case_count"] == training["outputs"]["case_count"] == 9
    assert verdict["quality"]["observed"] == training["allocation_quality"]
    assert verdict["receipt_digest"]

    candidate = tmp_path / "spill.py"
    candidate.write_text(
        "def allocate(case):\n    return dict.fromkeys(case['spill_costs'])\n",
        encoding="utf-8",
    )
    spill = CliRunner().invoke(
        cli, ["benchmark", "verify", BENCHMARK, "--candidate", str(candidate), "--json"],
    )
    assert spill.exit_code != 0
    verdict = json.loads(spill.output)
    assert not verdict["accepted"]
    assert verdict["validity"]["passed"]
    assert not verdict["quality"]["passed"]
    assert verdict["quality"]["observed"] == 0


def test_training_and_reference_reject_interference_conflicts() -> None:
    result = validate.evaluate(
        "def allocate(case):\n    return dict.fromkeys(case['spill_costs'], 0)\n",
    )
    assert not result["is_valid"]
    assert result["outputs"]["reason"] == "interfering ranges share a register"
    cases = validate.reference_cases("")
    reference = validate.reference_score("", cases, [dict.fromkeys(c["spill_costs"], 0) for c in cases])
    assert not reference["is_valid"]
    assert reference["reason"] == result["outputs"]["reason"]


def test_baseline_scores_exact_separate_held_out_cases() -> None:
    cases = held_out_cases()
    assert [case.registers for case in cases] == [4, 8, 12] * 2
    assert all(case not in validate.training_cases() for case in cases)
    result = evaluate_holdout(allocate)
    assert result["is_valid"]
    assert result["outputs"]["case_count"] == 6
    assert (result["spill_cost"], result["move_savings"], result["total_cost"]) == (48, 300, -252)

    # A known held-out witness: spill only the loop delta. Its weighted def
    # and use cost 100 each, while coalescing the copy saves 100.
    nested = cases[0]
    witness = {name: None if name.endswith("delta") else 0 for name in nested.candidate_input()["spill_costs"]}
    scored = validate.score_allocations([nested], [witness])
    assert scored["is_valid"]
    assert (scored["spill_cost"], scored["move_savings"], scored["total_cost"]) == (200, 100, 100)
    assert not evaluate_holdout(lambda case: dict.fromkeys(case["spill_costs"], 0))["is_valid"]


def test_solver_cannot_change_scoring_inputs_or_reuse_previous_allocations() -> None:
    shared: dict[str, int | None] = {}

    def mutating_solver(case: validate.AllocationInput) -> dict[str, int | None]:
        shared.clear()
        shared.update(allocate(case))
        case["spill_costs"].clear()
        case["moves"].clear()
        case["interference"].clear()
        return shared

    assert evaluate_holdout(mutating_solver) == evaluate_holdout(allocate)


def test_reference_binds_public_case_inputs_and_companion_sources(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    pin = build_reference_bundle(get_benchmark(BENCHMARK), bundle)
    assert {file.path for file in pin.files} == {
        "verify.py",
        "_register_allocation_support/__init__.py",
        "_register_allocation_support/cfg.py",
        "_register_allocation_support/graph.py",
    }

    cases = [case.candidate_input() for case in held_out_cases()]
    reference = validate.reference_score("", cases, [allocate(case) for case in cases])
    assert not reference["is_valid"]
    assert reference["reason"] == "unexpected_reference_cases"
    cases = validate.reference_cases("")
    outputs = [allocate(case) for case in cases]
    cases[0]["registers"] = 4.0
    assert not validate.reference_score("", cases, outputs)["is_valid"]


def test_holdout_does_not_change_training_or_candidate_prompt(tmp_path: Path) -> None:
    source = load_problem(problem_source(BENCHMARK))
    assert source.held_out is not None
    destination = tmp_path / BENCHMARK
    init = CliRunner().invoke(cli, ["init", "--problem", BENCHMARK, str(destination)])
    assert init.exit_code == 0, init.output
    scaffold = load_problem(destination)
    assert scaffold.held_out is None

    def training_prompt(problem):
        workspace = problem.initial_workspaces[0]
        result = CascadeEvaluator(problem, validator_network_policy="deny").evaluate(workspace, None)
        assert result.is_valid, result.error
        sampler = PromptSampler(
            rng=random.Random(0), holdout_guard=HoldoutLeakGuard.from_partition(problem.held_out),
        )
        program = Program(id="seed", code=workspace.code, fitness=result.fitness, metrics=result.metrics)
        prompt = sampler.build(program, [], problem, "")
        return prompt, result.metrics

    prompt, metrics = training_prompt(source)
    assert (prompt, metrics) == training_prompt(scaffold)
    assert "Implement allocate(case)" in prompt and "def allocate(" in prompt
    assert all(
        name not in prompt
        for case in held_out_cases() for name in case.candidate_input()["spill_costs"]
    )
    assert "validate_holdout.py" not in prompt and "held_out/" not in prompt
