"""Standalone Monte Carlo graph search over code-state identifiers.

Expansion edges are selectable; reference edges record inspiration provenance
and participate in cycle detection, but do not themselves form search paths.
Rewards are bounded to [0, 1]. Statistics are shared by a state across all
incoming paths, while each evaluation credits only the supplied expansion path.
This in-memory graph is intended for serial use.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from collections.abc import Sequence


@dataclass(frozen=True)
class Edge:
    source: str
    target: str
    kind: str
    origin: str | None = None


@dataclass(frozen=True)
class NodeStats:
    visits: int = 0
    total_reward: float = 0.0

    @property
    def mean_reward(self) -> float:
        return self.total_reward / self.visits if self.visits else 0.0


def entropy_exploration(spent: float, budget: float) -> float:
    """Binary entropy at p=(1-spent/budget)/2, decreasing from one to zero.

    Both inputs must be finite and 0 <= spent <= budget, with budget > 0.
    """
    if not math.isfinite(spent) or not math.isfinite(budget) or budget <= 0 or not 0 <= spent <= budget:
        raise ValueError("budget must be positive and spent must be within it")
    p = (1.0 - spent / budget) / 2.0
    if p == 0:
        return 0.0
    return -(p * math.log2(p) + (1 - p) * math.log2(1 - p))


class MCGSGraph:
    """Mutable DAG of named code states, with immutable edge/stat snapshots."""

    def __init__(self) -> None:
        self._stats: dict[str, NodeStats] = {}
        self._edges: list[Edge] = []

    @property
    def edges(self) -> tuple[Edge, ...]:
        return tuple(self._edges)

    def add_node(self, node: str) -> None:
        if not isinstance(node, str) or not node or node in self._stats:
            raise ValueError("node must be a unique nonempty string")
        self._stats[node] = NodeStats()

    def stats(self, node: str) -> NodeStats:
        return self._stats[node]

    def incoming(self, node: str) -> tuple[Edge, ...]:
        if node not in self._stats:
            raise ValueError("unknown node")
        return tuple(edge for edge in self._edges if edge.target == node)

    def add_expansion(self, source: str, target: str) -> None:
        self._add_edge(Edge(source, target, "expansion"))

    def add_reference(self, source: str, target: str, *, origin: str) -> None:
        if not isinstance(origin, str) or not origin:
            raise ValueError("reference origin must be a nonempty string")
        self._add_edge(Edge(source, target, "reference", origin))

    def _add_edge(self, edge: Edge) -> None:
        if edge.source not in self._stats or edge.target not in self._stats:
            raise ValueError("edge endpoints must exist")
        if edge.source == edge.target or edge in self._edges:
            raise ValueError("self edges and duplicate edges are forbidden")
        # A path from target to source would make the new edge cyclic.
        pending = [edge.target]
        seen: set[str] = set()
        while pending:
            node = pending.pop()
            if node == edge.source:
                raise ValueError("edge would create a cycle")
            if node not in seen:
                seen.add(node)
                pending.extend(e.target for e in self._edges if e.source == node)
        self._edges.append(edge)

    def select_child(self, node: str, spent: float, budget: float) -> str | None:
        """Select an expansion child with bounded UCB and lexicographic ties.

        Unvisited children take precedence even at the end of the budget. For
        visited children the bonus is capped at one; the entropy schedule scales
        it to zero at budget exhaustion. Reference edges are never selected.
        """
        exploration = entropy_exploration(spent, budget)
        if node not in self._stats:
            raise ValueError("unknown node")
        children = sorted({e.target for e in self._edges if e.source == node and e.kind == "expansion"})
        if not children:
            return None
        unvisited = [child for child in children if self._stats[child].visits == 0]
        if unvisited:
            return unvisited[0]
        log_parent = math.log1p(self._stats[node].visits)
        return min(children, key=lambda child: (
            -(self._stats[child].mean_reward + exploration * min(
                1.0, math.sqrt(2.0 * log_parent / self._stats[child].visits)
            )), child
        ))

    def backpropagate(self, path: Sequence[str], reward: float) -> None:
        """Credit each node on a valid expansion path once, atomically."""
        if isinstance(path, str):
            raise ValueError("path must be a sequence of node identifiers")
        nodes = tuple(path)
        if not math.isfinite(reward) or not 0 <= reward <= 1:
            raise ValueError("reward must be finite and between zero and one")
        if not nodes or len(set(nodes)) != len(nodes) or any(node not in self._stats for node in nodes):
            raise ValueError("path must contain distinct existing nodes")
        expansions = {(e.source, e.target) for e in self._edges if e.kind == "expansion"}
        if any((source, target) not in expansions for source, target in zip(nodes, nodes[1:])):
            raise ValueError("path must follow expansion edges")
        for node in nodes:
            old = self._stats[node]
            self._stats[node] = NodeStats(old.visits + 1, old.total_reward + reward)
