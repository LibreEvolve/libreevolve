"""Reporting-only CFGs and evaluation, separate from search and CLI reference cases."""

from collections.abc import Callable

from libreevolve.problems.benchmarks.register_allocation_cfg import SSABlock, SSAInstruction
from libreevolve.problems.examples.register_allocation.validate import (
    AllocationInput,
    Case,
    Evaluation,
    cases_from_cfgs,
    score_solver,
)


def held_out_cases() -> tuple[Case, ...]:
    """Nested backedges and asymmetric branch-local register pressure."""
    hot = tuple(f"private_arm_live_{i}" for i in range(16))
    return cases_from_cfgs(
        (
            SSABlock("entry", (SSAInstruction("nested_loop_carry"),), ("outer",)),
            SSABlock("outer", successors=("inner", "exit"), loop_depth=1),
            SSABlock("inner", successors=("hot", "latch"), loop_depth=2),
            SSABlock("hot", (
                SSAInstruction("nested_loop_copy", ("nested_loop_carry",), is_copy=True),
                SSAInstruction("nested_loop_delta"),
                SSAInstruction(operands=("nested_loop_copy", "nested_loop_delta")),
            ), ("inner",), loop_depth=2),
            SSABlock("latch", successors=("outer",), loop_depth=1),
            SSABlock("exit", (SSAInstruction(operands=("nested_loop_carry",)),)),
        ),
        (
            SSABlock("entry", successors=("wide", "narrow")),
            SSABlock("wide", tuple(SSAInstruction(name) for name in hot) + (
                SSAInstruction(operands=hot),
            ), ("exit",)),
            SSABlock("narrow", (
                SSAInstruction("narrow_arm_live"),
                SSAInstruction(operands=("narrow_arm_live",)),
            ), ("exit",)),
            SSABlock("exit"),
        ),
    )


def evaluate_holdout(allocate: Callable[[AllocationInput], object]) -> Evaluation:
    """Explicit post-search evaluation; results are not optimization feedback."""
    return score_solver(allocate, held_out_cases())
