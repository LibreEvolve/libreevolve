"""Tests for the deterministic integer graph and its optimization passes."""
import random

import pytest

from libreevolve.problems.benchmarks.compiler_passes.ir_sim import (
    Graph, Instruction, constant_folding, common_subexpression_elimination,
    dead_code_elimination, invariant_motion,
)


def graph():
    return Graph(
        inputs=("x", "y"), index="i", iterations=4,
        preheader=(Instruction("two", "const", value=2),),
        body=(Instruction("three", "const", value=3),
              Instruction("five", "add", ("two", "three")),
              Instruction("a", "mul", ("x", "five")),
              Instruction("b", "mul", ("x", "five")),
              Instruction("vary", "add", ("a", "i")),
              Instruction("out", "sub", ("vary", "b")),
              Instruction("dead", "mul", ("y", "y"))),
        outputs=("out", "a"),
    )


def test_execute_and_cost():
    g = graph()
    assert g.execute({"x": 7, "y": 9}) == (3, 35)
    assert g.code_size == 8
    assert g.operation_cost == 4 * (1 + 2 + 2 + 1 + 1 + 2)
    with pytest.raises(ValueError):
        g.execute({"x": 1})
    with pytest.raises(ValueError):
        g.execute({"x": True, "y": 1})


def test_each_pass_changes_expected_structure():
    g = graph()
    folded = constant_folding(g)
    assert next(n for n in folded.body if n.name == "five").value == 5
    eliminated = common_subexpression_elimination(g)
    assert "b" not in [n.name for n in eliminated.body]
    assert dead_code_elimination(g).code_size == 7
    moved = invariant_motion(g)
    assert {n.name for n in moved.preheader} == {"two", "three", "five", "a", "b", "dead"}
    assert {n.name for n in moved.body} == {"vary", "out"}
    assert moved.operation_cost < g.operation_cost


@pytest.mark.parametrize("passes", [
    (constant_folding,), (common_subexpression_elimination,),
    (dead_code_elimination,), (invariant_motion,),
    (constant_folding, common_subexpression_elimination, dead_code_elimination, invariant_motion),
    (invariant_motion, dead_code_elimination, common_subexpression_elimination, constant_folding),
    (common_subexpression_elimination, invariant_motion, constant_folding, dead_code_elimination),
])
def test_pass_orders_preserve_outputs(passes):
    original = graph()
    optimized = original
    for transform in passes:
        optimized = transform(optimized)
    rng = random.Random(491)
    for _ in range(100):
        values = {"x": rng.randint(-1000, 1000), "y": rng.randint(-1000, 1000)}
        assert optimized.execute(values) == original.execute(values)


def test_forward_references_are_topologically_sorted():
    g = Graph(("x",), "i", 2, (),
              (Instruction("b", "add", ("a", "i")), Instruction("a", "neg", ("x",))), ("b",))
    assert g.execute({"x": 3}) == (-2,)
    assert invariant_motion(g).execute({"x": 3}) == (-2,)


@pytest.mark.parametrize("pre, body, outputs", [
    ((), (Instruction("a", "add", ("x", "missing")),), ("a",)),
    ((), (Instruction("a", "neg", ("b",)), Instruction("b", "neg", ("a",))), ("a",)),
    ((Instruction("a", "neg", ("b",)),), (Instruction("b", "neg", ("x",)),), ("a",)),
    ((), (Instruction("x", "const", value=1),), ("x",)),
    ((), (), ("missing",)),
])
def test_invalid_graphs_are_rejected(pre, body, outputs):
    with pytest.raises(ValueError):
        Graph(("x",), "i", 3, pre, body, outputs)


def test_graph_contract_and_direct_outputs():
    for iterations in (0, -1, True):
        with pytest.raises(ValueError):
            Graph(("x",), "i", iterations, (), (), ("x",))
    with pytest.raises(ValueError):
        Graph(("x", "x"), "i", 1, (), (), ("x",))
    g = Graph(("x",), "i", 3, (), (), ("i", "x"))
    for transform in (constant_folding, common_subexpression_elimination, dead_code_elimination, invariant_motion):
        assert transform(g).execute({"x": -4}) == (2, -4)


@pytest.mark.parametrize("op,args,value", [
    ("add", ("x",), None), ("div", ("x", "x"), None),
    ("const", (), True), ("neg", ("x",), 2),
])
def test_invalid_instructions_are_rejected(op, args, value):
    with pytest.raises(ValueError):
        Instruction("a", op, args, value)
