"""Validate a fictional work dependency graph without executing a plan.

Pass an iterable of ``(work_id, prerequisites)`` pairs, retaining each
individual declaration even when IDs repeat. IDs and prerequisites are
nonempty strings; prerequisites are lists or tuples of IDs. Edges from all
declarations of a repeated ID are considered for every diagnostic.

Diagnostics are ordered by category, then lexically by their items. Each
repeated ID or edge is reported once. Cycles are strongly connected components,
including singleton self-loops. ``blocked`` contains non-cycle members that
transitively depend on a cycle. No topological order is returned on any error.
"""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from heapq import heapify, heappop, heappush


def _plan_declarations(plan: dict) -> list[tuple[str, list[str]]]:
    """Adapt a plan already accepted by plan_manifest.validate.

    A ``blocks`` edge means its source is a prerequisite of its target.
    Parent edges describe other structure and do not participate in scheduling.
    """
    prerequisites = {name: [] for name in plan["nodes"]}
    for edge in plan["edges"]:
        if edge["kind"] == "blocks":
            prerequisites[edge["target"]].append(edge["source"])
    return [(name, prerequisites[name]) for name in plan["nodes"]]


def main(argv=None) -> int:
    """Validate one local fictional plan manifest and print stable JSON."""
    import argparse
    import json
    import sys
    from pathlib import Path

    from libreevolve.tools import plan_manifest

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args(argv)
    try:
        plan = json.loads(
            args.manifest.read_text(encoding="utf-8"),
            object_pairs_hook=plan_manifest._unique_pairs,
        )
        plan_manifest.validate(plan)
        result = validate_dependencies(_plan_declarations(plan))
    except (OSError, UnicodeError, ValueError, RecursionError):
        print("invalid plan", file=sys.stderr)
        return 1

    report = {
        "valid": result.valid,
        "diagnostics": [
            {"code": diagnostic.code, "items": list(diagnostic.items)}
            for diagnostic in result.diagnostics
        ],
        "blocked": list(result.blocked),
        "order": list(result.order) if result.order is not None else None,
    }
    print(json.dumps(report, indent=2))
    return 0 if result.valid else 1


@dataclass(frozen=True)
class Diagnostic:
    """A category and its work IDs (for edges: dependent, prerequisite)."""

    code: str
    items: tuple[str, ...]


@dataclass(frozen=True)
class DependencyResult:
    """Stable diagnostics, cycle-blocked IDs, and a clean graph's order."""

    diagnostics: tuple[Diagnostic, ...]
    blocked: tuple[str, ...]
    order: tuple[str, ...] | None

    @property
    def valid(self) -> bool:
        return not self.diagnostics


def validate_dependencies(declarations: Iterable[tuple[str, Sequence[str]]]) -> DependencyResult:
    """Inspect every declaration; malformed input raises ValueError."""
    ids: Counter[str] = Counter()
    edges: Counter[tuple[str, str]] = Counter()
    for declaration in declarations:
        if not isinstance(declaration, (tuple, list)) or len(declaration) != 2:
            raise ValueError("each declaration must contain an ID and prerequisites")
        name, parents = declaration
        if not isinstance(name, str) or not name.strip():
            raise ValueError("work IDs must be nonempty strings")
        if not isinstance(parents, (list, tuple)) or any(
            not isinstance(parent, str) or not parent.strip() for parent in parents
        ):
            raise ValueError("prerequisites must be a list or tuple of nonempty strings")
        ids[name] += 1
        edges.update((name, parent) for parent in parents)

    nodes = set(ids)
    children = {name: set() for name in nodes}
    parents_of = {name: set() for name in nodes}
    for name, parent in edges:
        if parent in nodes:
            children[parent].add(name)
            parents_of[name].add(parent)

    diagnostics = [Diagnostic("duplicate_id", (name,)) for name in sorted(ids) if ids[name] > 1]
    diagnostics += [Diagnostic("repeated_edge", edge) for edge in sorted(edges) if edges[edge] > 1]
    diagnostics += [Diagnostic("missing_parent", (name, parent)) for name, parent in sorted(edges) if parent not in nodes]
    diagnostics += [Diagnostic("self_reference", (name,)) for name in sorted(nodes) if name in parents_of[name]]

    # Iterative Kosaraju traversal avoids recursion limits for large graphs.
    visited: set[str] = set()
    finished: list[str] = []
    for start in sorted(nodes):
        if start in visited:
            continue
        visited.add(start)
        stack = [(start, iter(sorted(children[start])))]
        while stack:
            node, adjacent = stack[-1]
            nxt = next(adjacent, None)
            if nxt is None:
                finished.append(node)
                stack.pop()
            elif nxt not in visited:
                visited.add(nxt)
                stack.append((nxt, iter(sorted(children[nxt]))))

    visited.clear()
    cycles = []
    for start in reversed(finished):
        if start in visited:
            continue
        component = []
        pending = [start]
        visited.add(start)
        while pending:
            node = pending.pop()
            component.append(node)
            for parent in parents_of[node]:
                if parent not in visited:
                    visited.add(parent)
                    pending.append(parent)
        component_tuple = tuple(sorted(component))
        if len(component_tuple) > 1 or start in parents_of[start]:
            cycles.append(component_tuple)
    diagnostics.extend(Diagnostic("cycle", component) for component in sorted(cycles))

    cycle_nodes = {node for component in cycles for node in component}
    reachable = set(cycle_nodes)
    pending_nodes = deque(cycle_nodes)
    while pending_nodes:
        for child in children[pending_nodes.popleft()]:
            if child not in reachable:
                reachable.add(child)
                pending_nodes.append(child)
    blocked = tuple(sorted(reachable - cycle_nodes))

    if diagnostics:
        return DependencyResult(tuple(diagnostics), blocked, None)

    indegree = {name: len(parents_of[name]) for name in nodes}
    ready = [name for name in nodes if not indegree[name]]
    heapify(ready)
    order = []
    while ready:
        name = heappop(ready)
        order.append(name)
        for child in children[name]:
            indegree[child] -= 1
            if indegree[child] == 0:
                heappush(ready, child)
    return DependencyResult((), (), tuple(order))


if __name__ == "__main__":
    raise SystemExit(main())
