"""Dependency-aware scheduling of configured evaluation stages.

Configured evaluation stages normally form a linear cascade: each stage runs
only after the previous one promoted the candidate. A stage may instead name
the stages it waits on with ``depends_on``. The stages then form a directed
acyclic graph (DAG): a stage becomes *ready* once every dependency has passed,
and ready stages run cheapest-declared first (declaration order).

The graph is validated when the configuration loads. Self-loops, unknown
dependencies, duplicate names and cycles fail closed with typed
:class:`StageGraphError` subclasses, so a malformed graph never starts an
evaluation.

Pruning follows the cascade's early-exit rule. Every configured stage must
pass for a candidate to be valid, so the first failing stage settles the
verdict. All stages that have not started yet are then skipped without
running, which means they never request resource budget:

* stages downstream of the failed stage are ``upstream_failed``;
* independent stages that were still pending are ``candidate_rejected``
  (speculative pruning: their result can no longer change the verdict).

A stage that is already running when another stage fails finishes normally;
local subprocesses are not interrupted here.

Each run produces a ``stage_schedule_v1`` telemetry record with per-stage
wait time, queue depth and pruning counts. When no stage declares
``depends_on``, :attr:`StageGraph.is_linear` is true and the evaluator keeps
its original linear loop, so linear cascades are unchanged and carry no
schedule record.

This is a local, in-process scheduler for one candidate's stages. It is not a
distributed evaluator fleet and it does not overlap stages across candidates.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any

from libreevolve.core.config import ConfigError

STAGE_SCHEDULE_SCHEMA = "stage_schedule_v1"

STAGE_STATUS_PASSED = "passed"
STAGE_STATUS_FAILED = "failed"
STAGE_STATUS_PRUNED = "pruned"

PRUNE_UPSTREAM_FAILED = "upstream_failed"
PRUNE_CANDIDATE_REJECTED = "candidate_rejected"

__all__ = [
    "PRUNE_CANDIDATE_REJECTED",
    "PRUNE_UPSTREAM_FAILED",
    "STAGE_SCHEDULE_SCHEMA",
    "STAGE_STATUS_FAILED",
    "STAGE_STATUS_PASSED",
    "STAGE_STATUS_PRUNED",
    "ScheduleOutcome",
    "StageExecution",
    "StageGraph",
    "StageGraphCycleError",
    "StageGraphDependencyTypeError",
    "StageGraphDuplicateNameError",
    "StageGraphError",
    "StageGraphLevelOrderError",
    "StageGraphSelfLoopError",
    "StageGraphUnknownDependencyError",
    "StageNode",
    "StageRunRecord",
    "StageScheduler",
    "StageVerdict",
]


# --- typed graph errors -------------------------------------------------------


class StageGraphError(ConfigError):
    """A configured stage dependency graph is invalid."""

    code = "stage_graph_invalid"


class StageGraphDependencyTypeError(StageGraphError):
    """``depends_on`` is not a list of unique stage-name strings."""

    code = "stage_graph_dependency_type"

    def __init__(self, stage: str, message: str):
        self.stage = stage
        super().__init__(f"eval stage {stage!r} depends_on {message}")


class StageGraphDuplicateNameError(StageGraphError):
    """Two configured stages share a name."""

    code = "stage_graph_duplicate_name"

    def __init__(self, stage: str):
        self.stage = stage
        super().__init__(f"eval stage name {stage!r} is declared more than once")


class StageGraphSelfLoopError(StageGraphError):
    """A stage lists itself as a dependency."""

    code = "stage_graph_self_loop"

    def __init__(self, stage: str):
        self.stage = stage
        super().__init__(f"eval stage {stage!r} depends on itself")


class StageGraphUnknownDependencyError(StageGraphError):
    """A stage depends on a name that is not a configured stage."""

    code = "stage_graph_unknown_dependency"

    def __init__(self, stage: str, dependency: str):
        self.stage = stage
        self.dependency = dependency
        super().__init__(
            f"eval stage {stage!r} depends on unknown stage {dependency!r}"
        )


class StageGraphCycleError(StageGraphError):
    """The stage dependencies contain a cycle."""

    code = "stage_graph_cycle"

    def __init__(self, cycle: Sequence[str]):
        self.cycle = tuple(cycle)
        super().__init__(
            "eval stage dependencies form a cycle: " + " -> ".join(self.cycle)
        )


class StageGraphLevelOrderError(StageGraphError):
    """Declared difficulty levels do not strictly increase in execution order."""

    code = "stage_graph_level_order"

    def __init__(self, previous: str, current: str, previous_level: int, level: int):
        self.previous = previous
        self.current = current
        super().__init__(
            "eval_stages difficulty_or_scale.level values must be strictly "
            f"increasing in execution order: {current!r} (level {level}) runs "
            f"after {previous!r} (level {previous_level})"
        )


# --- graph model --------------------------------------------------------------


@dataclass(frozen=True)
class StageNode:
    """One configured stage in the dependency graph."""

    name: str
    index: int
    depends_on: tuple[str, ...]
    explicit_dependencies: bool
    spec: Mapping[str, Any] = field(compare=False, repr=False)


@dataclass(frozen=True)
class StageGraph:
    """Validated acyclic graph of configured evaluation stages.

    A stage without ``depends_on`` waits on the stage declared just before it
    (the first stage is a root), which reproduces the linear cascade.
    ``depends_on: []`` makes a stage an explicit root.
    """

    nodes: tuple[StageNode, ...]
    order: tuple[str, ...]

    @classmethod
    def from_stage_specs(cls, specs: Sequence[Mapping[str, Any]]) -> StageGraph:
        nodes: list[StageNode] = []
        seen: set[str] = set()
        for index, spec in enumerate(specs):
            name = str(spec.get("name", f"stage_{index}"))
            if name in seen:
                raise StageGraphDuplicateNameError(name)
            seen.add(name)
            if "depends_on" in spec:
                depends_on = _coerce_dependencies(name, spec["depends_on"])
                explicit = True
            else:
                depends_on = (nodes[-1].name,) if nodes else ()
                explicit = False
            nodes.append(
                StageNode(
                    name=name,
                    index=index,
                    depends_on=depends_on,
                    explicit_dependencies=explicit,
                    spec=spec,
                )
            )
        for node in nodes:
            for dependency in node.depends_on:
                if dependency == node.name:
                    raise StageGraphSelfLoopError(node.name)
                if dependency not in seen:
                    raise StageGraphUnknownDependencyError(node.name, dependency)
        return cls(nodes=tuple(nodes), order=_topological_order(nodes))

    @property
    def is_linear(self) -> bool:
        """True when no stage declares ``depends_on`` (the legacy cascade)."""

        return not any(node.explicit_dependencies for node in self.nodes)

    def require_increasing_levels(self, levels: Sequence[int]) -> None:
        """Fail closed unless ``levels`` (by declaration index) strictly increase
        along :attr:`order`, the order the scheduler executes stages in.

        For a linear cascade this is declaration order, so the rule is the
        same as before. Because :attr:`order` is a topological order, every
        stage also gets a higher level than each stage it depends on, and two
        independent branches never share a level.
        """

        if len(levels) != len(self.nodes):
            raise ValueError("levels must give one level per configured stage")
        previous: StageNode | None = None
        for name in self.order:
            node = self.node(name)
            if previous is not None and levels[node.index] <= levels[previous.index]:
                raise StageGraphLevelOrderError(
                    previous.name, node.name, levels[previous.index], levels[node.index]
                )
            previous = node

    def node(self, name: str) -> StageNode:
        for node in self.nodes:
            if node.name == name:
                return node
        raise KeyError(name)

    def dependents(self, name: str) -> tuple[str, ...]:
        return tuple(node.name for node in self.nodes if name in node.depends_on)

    def descendants(self, name: str) -> frozenset[str]:
        found: set[str] = set()
        frontier = [name]
        while frontier:
            for child in self.dependents(frontier.pop()):
                if child not in found:
                    found.add(child)
                    frontier.append(child)
        return frozenset(found)


def _coerce_dependencies(stage: str, value: object) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise StageGraphDependencyTypeError(stage, "must be a list of stage names")
    dependencies: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item:
            raise StageGraphDependencyTypeError(
                stage, "entries must be non-empty strings"
            )
        if item in dependencies:
            raise StageGraphDependencyTypeError(
                stage, f"lists {item!r} more than once"
            )
        dependencies.append(item)
    return tuple(dependencies)


def _topological_order(nodes: Sequence[StageNode]) -> tuple[str, ...]:
    """Kahn's algorithm, breaking ties by declaration order."""

    remaining = {node.name: set(node.depends_on) for node in nodes}
    index = {node.name: node.index for node in nodes}
    order: list[str] = []
    while True:
        ready = sorted(
            (name for name, deps in remaining.items() if not deps),
            key=index.__getitem__,
        )
        if not ready:
            break
        chosen = ready[0]
        order.append(chosen)
        del remaining[chosen]
        for deps in remaining.values():
            deps.discard(chosen)
    if remaining:
        raise StageGraphCycleError(_find_cycle(nodes, set(remaining)))
    return tuple(order)


def _find_cycle(nodes: Sequence[StageNode], candidates: set[str]) -> list[str]:
    deps = {node.name: node.depends_on for node in nodes}
    start = min(candidates, key=lambda name: next(n.index for n in nodes if n.name == name))
    path: list[str] = []
    position: dict[str, int] = {}
    current = start
    # Every unresolved node has at least one unresolved dependency, so the
    # walk must revisit a node and close a cycle.
    while current not in position:
        position[current] = len(path)
        path.append(current)
        current = next(dep for dep in deps[current] if dep in candidates)
    return path[position[current]:] + [current]


# --- scheduling ---------------------------------------------------------------


@dataclass(frozen=True)
class StageVerdict:
    """What a stage executor reports back: promotion plus an opaque payload."""

    passed: bool
    payload: Any = None


StageExecution = Callable[[StageNode], StageVerdict]


@dataclass
class StageRunRecord:
    name: str
    stage_index: int
    depends_on: tuple[str, ...]
    status: str | None = None
    ready_at_sec: float | None = None
    started_at_sec: float | None = None
    wait_sec: float | None = None
    queue_depth: int | None = None
    elapsed_sec: float | None = None
    prune_reason: str | None = None
    pruned_by: str | None = None
    pruned_downstream_count: int = 0
    pruned_speculative_count: int = 0

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "stage_index": self.stage_index,
            "depends_on": list(self.depends_on),
            "status": self.status,
            "wait_sec": self.wait_sec,
            "queue_depth": self.queue_depth,
            "elapsed_sec": self.elapsed_sec,
            "prune_reason": self.prune_reason,
            "pruned_by": self.pruned_by,
            "pruned_downstream_count": self.pruned_downstream_count,
            "pruned_speculative_count": self.pruned_speculative_count,
        }


@dataclass
class ScheduleOutcome:
    """Result of scheduling one candidate's stages."""

    graph: StageGraph
    max_concurrent: int
    executed: list[tuple[StageNode, StageVerdict]]
    failed: StageNode | None
    records: dict[str, StageRunRecord]
    max_queue_depth: int

    @property
    def passed(self) -> bool:
        return self.failed is None

    @property
    def pruned(self) -> list[str]:
        return [
            name for name in self.graph.order
            if self.records[name].status == STAGE_STATUS_PRUNED
        ]

    def telemetry(self) -> dict:
        records = [self.records[node.name] for node in self.graph.nodes]
        upstream = sum(1 for r in records if r.prune_reason == PRUNE_UPSTREAM_FAILED)
        speculative = sum(
            1 for r in records if r.prune_reason == PRUNE_CANDIDATE_REJECTED
        )
        return {
            "schema": STAGE_SCHEDULE_SCHEMA,
            "order": list(self.graph.order),
            "execution_order": [node.name for node, _ in self.executed],
            "max_concurrent": self.max_concurrent,
            "failed_stage": None if self.failed is None else self.failed.name,
            "stages_planned": len(records),
            "stages_executed": len(self.executed),
            "early_pruned_count": upstream + speculative,
            "upstream_pruned_count": upstream,
            "speculative_pruned_count": speculative,
            "max_queue_depth": self.max_queue_depth,
            "total_wait_sec": sum(r.wait_sec or 0.0 for r in records),
            "stages": [record.to_dict() for record in records],
        }


class StageScheduler:
    """Run a :class:`StageGraph` with dependency waits and early pruning.

    ``max_concurrent`` bounds how many ready stages execute at once. With the
    default of 1, stages run one at a time in deterministic order (lowest
    declaration index among ready stages first). With more, the executor is
    called from worker threads; all bookkeeping stays on the calling thread.
    An exception raised by the executor propagates unchanged after running
    stages have joined.
    """

    def __init__(
        self,
        graph: StageGraph,
        *,
        max_concurrent: int = 1,
        clock: Callable[[], float] = time.perf_counter,
    ):
        if isinstance(max_concurrent, bool) or not isinstance(max_concurrent, int):
            raise TypeError("max_concurrent must be an integer")
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be >= 1")
        self._graph = graph
        self._max_concurrent = max_concurrent
        self._clock = clock

    @property
    def graph(self) -> StageGraph:
        return self._graph

    def run(self, execute: StageExecution) -> ScheduleOutcome:
        state = _RunState(self._graph, self._clock)
        if self._max_concurrent == 1:
            while state.failed is None and state.ready:
                node = state.start_next()
                state.finish(node, _checked_verdict(execute(node)))
        else:
            self._run_concurrent(state, execute)
        state.prune_remaining()
        return ScheduleOutcome(
            graph=self._graph,
            max_concurrent=self._max_concurrent,
            executed=state.executed,
            failed=state.failed,
            records=state.records,
            max_queue_depth=state.max_queue_depth,
        )

    def _run_concurrent(self, state: _RunState, execute: StageExecution) -> None:
        running: dict[Future, StageNode] = {}
        with ThreadPoolExecutor(
            max_workers=self._max_concurrent,
            thread_name_prefix="libreevolve-stage",
        ) as pool:
            while True:
                while (
                    state.failed is None
                    and state.ready
                    and len(running) < self._max_concurrent
                ):
                    node = state.start_next()
                    running[pool.submit(execute, node)] = node
                if not running:
                    return
                done, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in sorted(done, key=lambda f: running[f].index):
                    node = running.pop(future)
                    # Re-raises the executor's own exception; the pool joins
                    # the remaining running stages on exit.
                    state.finish(node, _checked_verdict(future.result()))


def _checked_verdict(verdict: object) -> StageVerdict:
    if not isinstance(verdict, StageVerdict):
        raise TypeError("stage executor must return a StageVerdict")
    if not isinstance(verdict.passed, bool):
        raise TypeError("StageVerdict.passed must be a bool")
    return verdict


class _RunState:
    def __init__(self, graph: StageGraph, clock: Callable[[], float]):
        self.graph = graph
        self.clock = clock
        self.origin = clock()
        self.records = {
            node.name: StageRunRecord(
                name=node.name, stage_index=node.index, depends_on=node.depends_on
            )
            for node in graph.nodes
        }
        self.passed: set[str] = set()
        self.started: set[str] = set()
        self.ready: list[StageNode] = []
        self.executed: list[tuple[StageNode, StageVerdict]] = []
        self.failed: StageNode | None = None
        self.max_queue_depth = 0
        for node in graph.nodes:
            if not node.depends_on:
                self._mark_ready(node)

    def _now(self) -> float:
        return self.clock() - self.origin

    def _mark_ready(self, node: StageNode) -> None:
        self.records[node.name].ready_at_sec = self._now()
        self.ready.append(node)
        self.ready.sort(key=lambda item: item.index)
        self.max_queue_depth = max(self.max_queue_depth, len(self.ready))

    def start_next(self) -> StageNode:
        record_depth = len(self.ready)
        node = self.ready.pop(0)
        record = self.records[node.name]
        record.started_at_sec = self._now()
        assert record.ready_at_sec is not None
        record.wait_sec = record.started_at_sec - record.ready_at_sec
        record.queue_depth = record_depth
        self.started.add(node.name)
        return node

    def finish(self, node: StageNode, verdict: StageVerdict) -> None:
        record = self.records[node.name]
        assert record.started_at_sec is not None
        record.elapsed_sec = self._now() - record.started_at_sec
        self.executed.append((node, verdict))
        if not verdict.passed:
            record.status = STAGE_STATUS_FAILED
            if self.failed is None:
                self.failed = node
            return
        record.status = STAGE_STATUS_PASSED
        self.passed.add(node.name)
        if self.failed is not None:
            return
        for child_name in self.graph.dependents(node.name):
            child = self.graph.node(child_name)
            if child_name not in self.started and all(
                dep in self.passed for dep in child.depends_on
            ):
                self._mark_ready(child)

    def prune_remaining(self) -> None:
        if self.failed is None:
            return
        failed = self.failed.name
        downstream = self.graph.descendants(failed)
        failed_record = self.records[failed]
        self.ready.clear()
        for name in self.graph.order:
            record = self.records[name]
            if name in self.started:
                continue
            record.status = STAGE_STATUS_PRUNED
            record.pruned_by = failed
            if name in downstream:
                record.prune_reason = PRUNE_UPSTREAM_FAILED
                failed_record.pruned_downstream_count += 1
            else:
                record.prune_reason = PRUNE_CANDIDATE_REJECTED
                failed_record.pruned_speculative_count += 1
