"""Deterministic integer expression graphs and composable optimization passes.

Integers have Python's unbounded arithmetic. A graph executes its preheader once,
then its body for indices 0 through iterations - 1. Outputs are read after the
last iteration. Every node executes, including nodes whose values are unused.
Code size counts nodes; operation cost counts executed arithmetic operations,
with add/sub/neg costing one and multiplication two. Constants cost zero.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Mapping


@dataclass(frozen=True)
class Instruction:
    """A single SSA definition; only const uses the integer value field."""

    name: str
    op: str
    args: tuple[str, ...] = ()
    value: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "args", tuple(self.args))
        arities = {"const": 0, "add": 2, "sub": 2, "mul": 2, "neg": 1}
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("instruction name must be nonempty")
        if self.op not in arities or len(self.args) != arities[self.op]:
            raise ValueError("unknown operation or incorrect arity")
        if any(not isinstance(arg, str) or not arg for arg in self.args):
            raise ValueError("operand names must be nonempty strings")
        if self.op == "const":
            if type(self.value) is not int:
                raise ValueError("constant must be an integer")
        elif self.value is not None:
            raise ValueError("only constants have values")


def _order(nodes: tuple[Instruction, ...], available: set[str]) -> tuple[Instruction, ...]:
    """Topologically order a region, rejecting undefined and cyclic dependencies."""
    pending = list(nodes)
    ordered = []
    while pending:
        ready = next((n for n in pending if set(n.args) <= available), None)
        if ready is None:
            raise ValueError("undefined operand, invalid region dependency, or cycle")
        pending.remove(ready)
        ordered.append(ready)
        available.add(ready.name)
    return tuple(ordered)


@dataclass(frozen=True)
class Graph:
    inputs: tuple[str, ...]
    index: str
    iterations: int
    preheader: tuple[Instruction, ...]
    body: tuple[Instruction, ...]
    outputs: tuple[str, ...]

    def __post_init__(self) -> None:
        for field in ("inputs", "preheader", "body", "outputs"):
            object.__setattr__(self, field, tuple(getattr(self, field)))
        if type(self.iterations) is not int or self.iterations < 1:
            raise ValueError("iterations must be a positive integer")
        names = (*self.inputs, self.index)
        if any(not isinstance(n, str) or not n for n in names):
            raise ValueError("input and index names must be nonempty strings")
        nodes = self.preheader + self.body
        if any(not isinstance(n, Instruction) for n in nodes):
            raise ValueError("regions must contain instructions")
        all_names = (*names, *(n.name for n in nodes))
        if len(set(all_names)) != len(all_names):
            raise ValueError("definitions must have unique names")
        available = set(self.inputs)
        preheader = _order(self.preheader, available)
        available.add(self.index)
        body = _order(self.body, available)
        if not self.outputs or any(not isinstance(n, str) or n not in available for n in self.outputs):
            raise ValueError("outputs must reference defined values")
        object.__setattr__(self, "preheader", preheader)
        object.__setattr__(self, "body", body)

    def execute(self, inputs: Mapping[str, int]) -> tuple[int, ...]:
        if set(inputs) != set(self.inputs) or any(type(v) is not int for v in inputs.values()):
            raise ValueError("inputs must match the graph and contain integers")
        values = dict(inputs)
        for node in self.preheader:
            values[node.name] = _evaluate(node, values)
        for i in range(self.iterations):
            values[self.index] = i
            for node in self.body:
                values[node.name] = _evaluate(node, values)
        return tuple(values[name] for name in self.outputs)

    @property
    def code_size(self) -> int:
        return len(self.preheader) + len(self.body)

    @property
    def operation_cost(self) -> int:
        costs = {"const": 0, "add": 1, "sub": 1, "mul": 2, "neg": 1}
        return sum(costs[n.op] for n in self.preheader) + self.iterations * sum(
            costs[n.op] for n in self.body
        )


def _evaluate(node: Instruction, values: Mapping[str, int]) -> int:
    if node.op == "const":
        assert node.value is not None
        return node.value
    a = values[node.args[0]]
    if node.op == "neg":
        return -a
    b = values[node.args[1]]
    if node.op == "add":
        return a + b
    if node.op == "sub":
        return a - b
    return a * b


def constant_folding(graph: Graph) -> Graph:
    constants: dict[str, int] = {}

    def fold(nodes: tuple[Instruction, ...]) -> tuple[Instruction, ...]:
        result = []
        for node in nodes:
            if all(arg in constants for arg in node.args):
                value = _evaluate(node, constants)
                constants[node.name] = value
                node = Instruction(node.name, "const", value=value)
            result.append(node)
        return tuple(result)

    return replace(graph, preheader=fold(graph.preheader), body=fold(graph.body))


def common_subexpression_elimination(graph: Graph) -> Graph:
    aliases: dict[str, str] = {}
    seen: dict[tuple[object, ...], str] = {}

    def eliminate(nodes: tuple[Instruction, ...]) -> tuple[Instruction, ...]:
        result = []
        for node in nodes:
            args = tuple(aliases.get(arg, arg) for arg in node.args)
            key = (node.op, args, node.value)
            if key in seen:
                aliases[node.name] = seen[key]
            else:
                seen[key] = node.name
                result.append(replace(node, args=args))
        return tuple(result)

    preheader = eliminate(graph.preheader)
    body = eliminate(graph.body)
    return replace(graph, preheader=preheader, body=body,
                   outputs=tuple(aliases.get(name, name) for name in graph.outputs))


def dead_code_elimination(graph: Graph) -> Graph:
    needed = set(graph.outputs)

    def prune(nodes: tuple[Instruction, ...]) -> tuple[Instruction, ...]:
        result = []
        for node in reversed(nodes):
            if node.name in needed:
                needed.update(node.args)
                result.append(node)
        return tuple(reversed(result))

    body = prune(graph.body)
    preheader = prune(graph.preheader)
    return replace(graph, preheader=preheader, body=body)


def invariant_motion(graph: Graph) -> Graph:
    invariant = set(graph.inputs) | {n.name for n in graph.preheader}
    preheader = list(graph.preheader)
    body = []
    for node in graph.body:
        if set(node.args) <= invariant:
            preheader.append(node)
            invariant.add(node.name)
        else:
            body.append(node)
    return replace(graph, preheader=tuple(preheader), body=tuple(body))
