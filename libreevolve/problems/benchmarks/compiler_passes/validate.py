"""Validator-owned policy evaluation for the integer expression graph simulator."""
from __future__ import annotations

from copy import deepcopy
from random import Random
from collections.abc import Callable
from typing import TypedDict

from libreevolve.problems.benchmarks.compiler_passes.ir_sim import (
    Graph,
    Instruction,
    common_subexpression_elimination,
    constant_folding,
    dead_code_elimination,
    invariant_motion,
)

MAX_PASSES = 4
PASSES: dict[str, Callable[[Graph], Graph]] = {
    "constant_folding": constant_folding,
    "common_subexpression_elimination": common_subexpression_elimination,
    "dead_code_elimination": dead_code_elimination,
    "invariant_motion": invariant_motion,
}


class EvaluationResult(TypedDict):
    simulated_cycle_savings: int
    code_size_reduction: int
    reference_simulated_cycles: int
    candidate_simulated_cycles: int
    reference_code_size: int
    candidate_code_size: int
    training_cases: int
    is_valid: bool


def _graph(scale: int, iterations: int) -> Graph:
    """Return a small graph with folding, repeated work, and removable work."""
    return Graph(
        inputs=("x", "y"), index="i", iterations=iterations,
        preheader=(Instruction("bias", "const", value=scale),),
        body=(
            Instruction("two", "const", value=2),
            Instruction("scaled", "mul", ("x", "two")),
            Instruction("duplicate", "mul", ("x", "two")),
            Instruction("invariant", "add", ("scaled", "bias")),
            Instruction("varying", "add", ("invariant", "i")),
            Instruction("out", "sub", ("varying", "duplicate")),
            Instruction("unused", "mul", ("y", "y")),
        ),
        outputs=("out", "invariant"),
    )


def _cases(seed: int, descriptors: tuple[tuple[int, int], ...]):
    rng = Random(seed)
    cases = []
    for scale, iterations in descriptors:
        graph = _graph(scale, iterations)
        inputs = tuple(
            {"x": rng.randint(-20, 20), "y": rng.randint(-20, 20)}
            for _ in range(5)
        )
        cases.append((graph, inputs))
    return tuple(cases)


_TRAINING = _cases(491, ((1, 2), (3, 5), (-4, 7)))
_HOLDOUT = _cases(492, ((11, 3), (-9, 6), (17, 9)))


def training_cases():
    """Return deterministic training graphs and their validator-owned inputs."""
    return deepcopy(_TRAINING)


def holdout_cases():
    """Return separate deterministic reporting graphs and inputs."""
    return deepcopy(_HOLDOUT)


def _invalid(case_count: int = 0, *, holdout: bool = False) -> EvaluationResult:
    return {
        "simulated_cycle_savings": 0,
        "code_size_reduction": 0,
        "reference_simulated_cycles": 0,
        "candidate_simulated_cycles": 0,
        "reference_code_size": 0,
        "candidate_code_size": 0,
        "training_cases" if not holdout else "holdout_cases": case_count,
        "is_valid": False,
    }


def _policy(code: str) -> tuple[str, ...] | None:
    try:
        namespace: dict[str, object] = {}
        exec(compile(code, "<candidate-policy>", "exec"), namespace)  # noqa: S102
        choose = namespace.get("choose_passes")
        if not callable(choose):
            return None
        names = choose()
        if type(names) is not tuple or len(names) > MAX_PASSES:
            return None
        if any(type(name) is not str or name not in PASSES for name in names):
            return None
        return names
    except BaseException:
        return None


def _evaluate(code: str, cases, *, holdout: bool) -> EvaluationResult:
    names = _policy(code)
    label = "holdout_cases" if holdout else "training_cases"
    if names is None:
        return _invalid(0, holdout=holdout)

    reference_cycles = candidate_cycles = 0
    reference_size = candidate_size = 0
    try:
        for original, inputs in cases:
            candidate = deepcopy(original)
            for name in names:
                candidate = PASSES[name](candidate)
                if not isinstance(candidate, Graph):
                    return _invalid(len(cases), holdout=holdout)
            for values in inputs:
                if candidate.execute(values) != original.execute(values):
                    return _invalid(len(cases), holdout=holdout)
            reference_cycles += original.operation_cost
            candidate_cycles += candidate.operation_cost
            reference_size += original.code_size
            candidate_size += candidate.code_size
    except BaseException:
        return _invalid(len(cases), holdout=holdout)

    return {
        "simulated_cycle_savings": reference_cycles - candidate_cycles,
        "code_size_reduction": reference_size - candidate_size,
        "reference_simulated_cycles": reference_cycles,
        "candidate_simulated_cycles": candidate_cycles,
        "reference_code_size": reference_size,
        "candidate_code_size": candidate_size,
        label: len(cases),
        "is_valid": True,
    }


def evaluate(code: str) -> EvaluationResult:
    """Equivalence-check and score a policy on the training corpus."""
    return _evaluate(code, training_cases(), holdout=False)


def evaluate_holdout(code: str) -> EvaluationResult:
    """Report a policy on held-out cases kept separate from training inputs."""
    return _evaluate(code, holdout_cases(), holdout=True)
