"""Public CFG fixtures, training evaluator and pinned reference verifier."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import json
from typing import TypedDict

# The subprocess loaders run validate.py (or its pinned copy verify.py) as a
# standalone module. Both ship the same local evaluator companion sources.
if __package__:
    from ._register_allocation_support.cfg import SSABlock, SSAInstruction, build_interference_graph
    from ._register_allocation_support.graph import Graph, Score, score_assignment
else:
    from _register_allocation_support.cfg import SSABlock, SSAInstruction, build_interference_graph
    from _register_allocation_support.graph import Graph, Score, score_assignment


REGISTER_COUNTS = (4, 8, 12)


class MoveInput(TypedDict):
    source: str
    target: str
    weight: int


class AllocationInput(TypedDict):
    registers: int
    spill_costs: dict[str, int]
    interference: list[list[str]]
    moves: list[MoveInput]


class EvaluationDetails(TypedDict):
    case_count: int
    reason: str | None
    failed_case: int | None


class Evaluation(TypedDict):
    is_valid: bool
    allocation_quality: float
    spill_cost: int
    move_savings: int
    total_cost: int
    outputs: EvaluationDetails


@dataclass(frozen=True)
class Case:
    graph: Graph
    registers: int

    def candidate_input(self) -> AllocationInput:
        """A fresh copy of the graph data, without access to scoring state."""
        return {
            "registers": self.registers,
            "spill_costs": {live.name: sum(live.access_weights) for live in self.graph.ranges},
            "interference": [list(edge) for edge in self.graph.interference],
            "moves": [{"source": m.source, "target": m.target, "weight": m.weight}
                      for m in self.graph.moves],
        }


def cases_from_cfgs(*cfgs: tuple[SSABlock, ...]) -> tuple[Case, ...]:
    graphs = (build_interference_graph(blocks, entry=blocks[0].name) for blocks in cfgs)
    return tuple(Case(graph, k) for graph in graphs for k in REGISTER_COUNTS)


def training_cases() -> tuple[Case, ...]:
    """Public straight-line pressure, branching, and single-loop CFG fixtures."""
    live = tuple(f"temp_{i}" for i in range(13))
    return cases_from_cfgs(
        (SSABlock("entry", tuple(SSAInstruction(name) for name in live) + (
            SSAInstruction(operands=live + live[1:]),
        )),),
        (
            SSABlock("entry", (SSAInstruction("value"), SSAInstruction("bias")), ("left", "right")),
            SSABlock("left", (
                SSAInstruction("left_copy", ("value",), is_copy=True),
                SSAInstruction(operands=("left_copy", "bias")),
            ), ("exit",)),
            SSABlock("right", (
                SSAInstruction("right_copy", ("bias",), is_copy=True),
                SSAInstruction(operands=("right_copy", "value")),
            ), ("exit",)),
            SSABlock("exit", (SSAInstruction(operands=("value", "bias")),)),
        ),
        (
            SSABlock("entry", (SSAInstruction("loop_value"),), ("header",)),
            SSABlock("header", successors=("body", "exit"), loop_depth=1),
            SSABlock("body", (
                SSAInstruction("scratch", ("loop_value",), is_copy=True),
                SSAInstruction(operands=("scratch",)),
            ), ("header",), loop_depth=1),
            SSABlock("exit"),
        ),
    )


def _invalid(count: int, reason: str, failed_case: int | None = None) -> Evaluation:
    return {
        "is_valid": False, "allocation_quality": 0.0, "spill_cost": 0,
        "move_savings": 0, "total_cost": 0,
        "outputs": {"case_count": count, "reason": reason, "failed_case": failed_case},
    }


def score_allocations(cases: Sequence[Case], allocations: Sequence[object]) -> Evaluation:
    if not cases or len(cases) != len(allocations):
        return _invalid(len(cases), "wrong_case_count")
    spill_cost = move_savings = all_spill_cost = all_move_weight = 0
    for index, (case, assignment) in enumerate(zip(cases, allocations, strict=True)):
        if type(assignment) is not dict or any(type(key) is not str for key in assignment):
            return _invalid(len(cases), "allocation must be a plain dict with string keys", index)
        try:
            result: Score = score_assignment(case.graph, case.registers, assignment)
        except ValueError as error:
            return _invalid(len(cases), str(error), index)
        spill_cost += result.spill_cost
        move_savings += result.move_savings
        all_spill_cost += sum(sum(live.access_weights) for live in case.graph.ranges)
        all_move_weight += sum(move.weight for move in case.graph.moves)
    total_cost = spill_cost - move_savings
    scale = all_spill_cost + all_move_weight
    return {
        "is_valid": True,
        "allocation_quality": (all_spill_cost - total_cost) / scale if scale else 0.0,
        "spill_cost": spill_cost,
        "move_savings": move_savings,
        "total_cost": total_cost,
        "outputs": {"case_count": len(cases), "reason": None, "failed_case": None},
    }


def score_solver(solve: Callable[[AllocationInput], object], cases: Sequence[Case]) -> Evaluation:
    allocations: list[object] = []
    for index, case in enumerate(cases):
        try:
            assignment = solve(case.candidate_input())
        except (Exception, SystemExit) as error:
            return _invalid(len(cases), f"candidate_raised:{type(error).__name__}", index)
        # Results are scalar dictionaries; snapshot before the next call.
        allocations.append(assignment.copy() if type(assignment) is dict else None)
    return score_allocations(cases, allocations)


def evaluate(code: str) -> Evaluation:
    """Search-time entry point. No held-out cases or outcomes enter this path."""
    cases = training_cases()
    namespace: dict[str, object] = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
    except (Exception, SystemExit) as error:
        return _invalid(len(cases), f"candidate_load_failed:{type(error).__name__}")
    solve = namespace.get("allocate")
    if not callable(solve):
        return _invalid(len(cases), "missing_allocate")
    return score_solver(solve, cases)


def reference_cases(root: str) -> list[AllocationInput]:
    del root
    return [case.candidate_input() for case in training_cases()]


def reference_score(root: str, cases: list[AllocationInput], outputs: list[object]) -> dict[str, object]:
    """Score against trusted public CFGs, not candidate-returned graph data."""
    del root
    public = training_cases()
    expected = [case.candidate_input() for case in public]
    # The wire protocol is JSON. Compare the encoding to distinguish bools,
    # floats and ints (ordinary Python equality would conflate them).
    if type(cases) is not list or json.dumps(cases, sort_keys=True) != json.dumps(expected, sort_keys=True):
        verdict = _invalid(len(public), "unexpected_reference_cases")
    elif type(outputs) is not list:
        verdict = _invalid(len(public), "unexpected_reference_outputs")
    else:
        verdict = score_allocations(public, outputs)
    return {
        "is_valid": verdict["is_valid"],
        "score": verdict["allocation_quality"],
        "reason": verdict["outputs"]["reason"],
    }
