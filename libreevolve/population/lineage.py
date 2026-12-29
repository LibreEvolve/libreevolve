"""Phylogeny graph of a run: parents, inspirations, roles, models and lanes.

:class:`PhylogenyGraph` is a directed acyclic graph built from persisted
per-proposal lineage (``metadata["proposal_lineage"]``, schema
``libreevolve.proposal_lineage.v1``). Each node is one program in
``history.jsonl``. Each edge points from an earlier program to a later one
and has a kind:

- ``parent``: the program the child was mutated from (at most one per child);
- ``inspiration``: a program sampled as an inspiration, with its role and
  sampled order.

The graph loads from a run directory alone (:meth:`PhylogenyGraph.from_run_dir`),
so anyone can rebuild and check it without the process that wrote the run.
Runs saved before lineage records existed still load: the reader derives
the lineage from the underlying metadata (``source="derived"``).
In-memory programs load through :meth:`PhylogenyGraph.from_programs`, which
derives lineage the same way when a copy carries no stored record (for
example the copies kept under ``invalid_program_retention='diagnostic'``).

Queries:

- :meth:`ancestors` / :meth:`descendants`, over parent edges or parent and
  inspiration edges together;
- :meth:`path_to_root` and :meth:`depth`, O(depth) along parent edges;
- :meth:`most_recent_common_ancestor`;
- :meth:`branching_statistics` for the whole graph;
- :meth:`subtree_summary` for the score of a program's descendants.

The graph is read-only and never changes a program, the archive or any
sampler state. Scores are compared with a tolerance
(:data:`SCORE_TOLERANCE`) and rounded (:data:`SCORE_DIGITS`) before they
order anything, so last-bit float differences between platforms never change
an answer.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
import json
import math
from pathlib import Path

from libreevolve.core.proposal_lineage import (
    InspirationRef,
    LineageReadError,
    ProposalLineage,
    lineage_from_history_record,
)

PHYLOGENY_GRAPH_SCHEMA = "libreevolve.phylogeny_graph.v1"
EDGE_PARENT = "parent"
EDGE_INSPIRATION = "inspiration"
EDGE_KINDS = (EDGE_PARENT, EDGE_INSPIRATION)

#: Two scores closer than this are equal for every comparison in this module.
SCORE_TOLERANCE = 1e-9
#: Scores are rounded to this many digits before they order anything.
SCORE_DIGITS = 9

#: Admission reasons that mean the program never passed the pre-admission
#: gate (kept equal to ``resurfacing.GATE_REJECTION_REASONS``; see tests).
_GATE_REJECTION_REASONS = frozenset(
    {
        "invalid_evaluation",
        "invalid_fitness_type",
        "non_finite_fitness",
        "below_threshold",
        "missing_fixed_descriptor",
    }
)


class PhylogenyError(ValueError):
    """A lineage link is broken: an unknown parent, a cycle or a duplicate id."""


@dataclass(frozen=True)
class PhylogenyNode:
    """One program in the graph."""

    program_id: str
    generation: int
    parent_id: str | None
    candidate_type: str | None
    inspirations: tuple[InspirationRef, ...]
    models: tuple[str, ...]
    lanes: tuple[str, ...]
    fitness: float | None
    valid: bool
    gate_passed: bool
    sampling_eligible: bool | None
    admission_reason: str | None
    lineage_source: str

    @property
    def inspiration_ids(self) -> tuple[str, ...]:
        return tuple(ref.program_id for ref in self.inspirations)

    @property
    def resurfacing_eligible(self) -> bool:
        """Valid, finite, past the pre-admission gate and not a logged failure.

        Matches ``resurfacing.is_resurfacing_eligible`` for the same program.
        """
        return self.valid and self.gate_passed

    def to_record(self) -> dict:
        return {
            "program_id": self.program_id,
            "generation": self.generation,
            "parent_id": self.parent_id,
            "candidate_type": self.candidate_type,
            "inspirations": [ref.to_record() for ref in self.inspirations],
            "models": list(self.models),
            "lanes": list(self.lanes),
            "fitness": self.fitness,
            "valid": self.valid,
            "gate_passed": self.gate_passed,
            "sampling_eligible": self.sampling_eligible,
            "admission_reason": self.admission_reason,
            "lineage_source": self.lineage_source,
        }


@dataclass(frozen=True)
class PhylogenyEdge:
    """A link from an earlier program (``source``) to a later one (``target``)."""

    source: str
    target: str
    kind: str
    role: str | None = None
    order: int | None = None

    def to_record(self) -> dict:
        return {
            "source": self.source,
            "target": self.target,
            "kind": self.kind,
            "role": self.role,
            "order": self.order,
        }


@dataclass(frozen=True)
class PhylogenyIssue:
    program_id: str
    code: str
    detail: str

    def to_record(self) -> dict:
        return {"program_id": self.program_id, "code": self.code, "detail": self.detail}


@dataclass(frozen=True)
class SubtreeSummary:
    """Scores of a program and its descendants.

    ``best_*`` and ``mean_fitness`` cover valid descendants only (the root
    itself excluded). ``improvement`` is ``best_descendant_fitness`` minus the
    root's own fitness, or ``None`` when either is missing.
    """

    program_id: str
    include_inspirations: bool
    size: int
    descendant_count: int
    valid_descendant_count: int
    leaf_count: int
    max_relative_depth: int
    own_fitness: float | None
    best_descendant_id: str | None
    best_descendant_fitness: float | None
    mean_descendant_fitness: float | None
    improvement: float | None

    def to_record(self) -> dict:
        return {
            "program_id": self.program_id,
            "include_inspirations": self.include_inspirations,
            "size": self.size,
            "descendant_count": self.descendant_count,
            "valid_descendant_count": self.valid_descendant_count,
            "leaf_count": self.leaf_count,
            "max_relative_depth": self.max_relative_depth,
            "own_fitness": self.own_fitness,
            "best_descendant_id": self.best_descendant_id,
            "best_descendant_fitness": self.best_descendant_fitness,
            "mean_descendant_fitness": self.mean_descendant_fitness,
            "improvement": self.improvement,
        }


def score_key(value: float) -> float:
    """``value`` rounded to :data:`SCORE_DIGITS`, for ordering and ties."""
    rounded = round(float(value), SCORE_DIGITS)
    return 0.0 if rounded == 0.0 else rounded


def scores_close(left: float, right: float) -> bool:
    return math.isclose(left, right, rel_tol=0.0, abs_tol=SCORE_TOLERANCE)


class PhylogenyGraph:
    """Read-only ancestry DAG over a run's programs (see module docstring)."""

    def __init__(self, nodes: Iterable[PhylogenyNode], *, strict: bool = True) -> None:
        self._nodes: dict[str, PhylogenyNode] = {}
        for node in nodes:
            if node.program_id in self._nodes:
                raise PhylogenyError(f"duplicate program id {node.program_id!r}")
            self._nodes[node.program_id] = node
        self._issues: list[PhylogenyIssue] = []
        self._edges: list[PhylogenyEdge] = []
        self._children: dict[str, list[str]] = {pid: [] for pid in self._nodes}
        self._inspired: dict[str, list[str]] = {pid: [] for pid in self._nodes}
        self._incoming: dict[str, list[PhylogenyEdge]] = {pid: [] for pid in self._nodes}
        for node in self._nodes.values():
            self._link(node)
        for edge in self._edges:
            self._incoming[edge.target].append(edge)
        self._check_acyclic()
        self._depth: dict[str, int] = {}
        if strict and self._issues:
            first = self._issues[0]
            raise PhylogenyError(
                f"{len(self._issues)} lineage issue(s); first: "
                f"{first.program_id}: {first.code}: {first.detail}"
            )

    # ------------------------------------------------------------ builders

    @classmethod
    def from_history_rows(
        cls,
        rows: Sequence[Mapping[str, object]],
        *,
        failed_program_ids: Iterable[str] = (),
        strict: bool = True,
    ) -> PhylogenyGraph:
        """Build the graph from ``history.jsonl`` rows."""
        failed = frozenset(failed_program_ids)
        nodes = []
        for row in rows:
            try:
                lineage = lineage_from_history_record(row)
            except ValueError as exc:
                raise PhylogenyError(f"unreadable lineage: {exc}") from exc
            nodes.append(
                _node(
                    lineage,
                    fitness=row.get("fitness"),
                    evaluation=row.get("evaluation"),
                    metadata=row.get("metadata"),
                    failed=lineage.program_id in failed,
                )
            )
        return cls(nodes, strict=strict)

    @classmethod
    def from_run_dir(cls, run_dir: str | Path, *, strict: bool = True) -> PhylogenyGraph:
        """Build the graph from a saved run directory and nothing else."""
        run_path = Path(run_dir)
        history = run_path / "history.jsonl"
        if not history.exists():
            raise LineageReadError(f"No history.jsonl found in {run_dir}")
        failures = run_path / "failures.jsonl"
        failed: list[str] = []
        if failures.exists():
            failed = [
                row["program_id"]
                for row in _read_jsonl(failures)
                if isinstance(row.get("program_id"), str)
            ]
        return cls.from_history_rows(
            list(_read_jsonl(history)), failed_program_ids=failed, strict=strict
        )

    @classmethod
    def from_programs(
        cls,
        programs: Iterable[object],
        *,
        failed_program_ids: Iterable[str] = (),
        strict: bool = True,
    ) -> PhylogenyGraph:
        """Build the graph from in-memory programs (``Program`` objects).

        A program without a stored lineage record gets one derived from its
        fields, as for old runs; nothing is written back to the program.
        """
        failed = frozenset(failed_program_ids)
        nodes = []
        for program in programs:
            metadata = getattr(program, "metadata", None)
            metadata = metadata if isinstance(metadata, Mapping) else {}
            # lineage_from_history_record derives (source="derived") when the
            # copy has no stored record; the program itself is not changed.
            lineage = lineage_from_history_record(
                {
                    "id": program.id,
                    "generation": program.generation,
                    "parent_id": program.parent_id,
                    "lineage": list(program.lineage),
                    "metadata": metadata,
                }
            )
            nodes.append(
                _node(
                    lineage,
                    fitness=getattr(program, "fitness", None),
                    evaluation=getattr(program, "evaluation", None),
                    metadata=metadata,
                    failed=program.id in failed,
                )
            )
        return cls(nodes, strict=strict)

    # ------------------------------------------------------------- linking

    def _link(self, node: PhylogenyNode) -> None:
        pid = node.program_id
        if node.parent_id is not None:
            if node.parent_id == pid:
                self._issue(pid, "self_parent", "a program lists itself as its parent")
            elif node.parent_id not in self._nodes:
                self._issue(pid, "unknown_parent", f"parent {node.parent_id} is not in the run")
            else:
                self._edges.append(PhylogenyEdge(node.parent_id, pid, EDGE_PARENT))
                self._children[node.parent_id].append(pid)
        for ref in node.inspirations:
            if ref.program_id == pid:
                self._issue(pid, "self_inspiration", "a program lists itself as an inspiration")
            elif ref.program_id not in self._nodes:
                self._issue(
                    pid, "unknown_inspiration", f"inspiration {ref.program_id} is not in the run"
                )
            else:
                self._edges.append(
                    PhylogenyEdge(ref.program_id, pid, EDGE_INSPIRATION, ref.role, ref.order)
                )
                if pid not in self._inspired[ref.program_id]:
                    self._inspired[ref.program_id].append(pid)

    def _check_acyclic(self) -> None:
        """Kahn's algorithm over parent and inspiration edges together."""
        indegree = {pid: 0 for pid in self._nodes}
        out: dict[str, list[str]] = {pid: [] for pid in self._nodes}
        for edge in self._edges:
            out[edge.source].append(edge.target)
            indegree[edge.target] += 1
        queue = deque(pid for pid, count in indegree.items() if count == 0)
        visited = 0
        self._topological: list[str] = []
        while queue:
            pid = queue.popleft()
            visited += 1
            self._topological.append(pid)
            for target in out[pid]:
                indegree[target] -= 1
                if indegree[target] == 0:
                    queue.append(target)
        if visited != len(self._nodes):
            for pid in sorted(p for p, count in indegree.items() if count > 0):
                self._issue(pid, "cycle", "the program is on or below a lineage cycle")

    def _issue(self, program_id: str, code: str, detail: str) -> None:
        self._issues.append(PhylogenyIssue(program_id, code, detail))

    # ------------------------------------------------------------ accessors

    def __contains__(self, program_id: object) -> bool:
        return program_id in self._nodes

    def __len__(self) -> int:
        return len(self._nodes)

    def __iter__(self) -> Iterator[PhylogenyNode]:
        return iter(self._nodes.values())

    @property
    def program_ids(self) -> tuple[str, ...]:
        return tuple(self._nodes)

    @property
    def issues(self) -> tuple[PhylogenyIssue, ...]:
        """Broken links found while building (always empty when ``strict``)."""
        return tuple(self._issues)

    @property
    def edges(self) -> tuple[PhylogenyEdge, ...]:
        return tuple(self._edges)

    def node(self, program_id: str) -> PhylogenyNode:
        try:
            return self._nodes[program_id]
        except KeyError:
            raise KeyError(f"program {program_id!r} is not in this graph") from None

    def roots(self) -> tuple[str, ...]:
        """Programs with no (known) parent, in history order."""
        return tuple(
            pid
            for pid, node in self._nodes.items()
            if node.parent_id is None or node.parent_id not in self._nodes
        )

    def leaves(self) -> tuple[str, ...]:
        """Programs with no children along parent edges, in history order."""
        return tuple(pid for pid in self._nodes if not self._children[pid])

    def parents(self, program_id: str) -> tuple[PhylogenyEdge, ...]:
        """Incoming edges of ``program_id``: its parent first, then inspirations."""
        self.node(program_id)
        return tuple(sorted(self._incoming[program_id], key=lambda e: (e.kind != EDGE_PARENT, e.order or 0)))

    def children(self, program_id: str, *, include_inspirations: bool = False) -> tuple[str, ...]:
        """Direct descendants in history order."""
        self.node(program_id)
        found = list(self._children[program_id])
        if include_inspirations:
            found.extend(pid for pid in self._inspired[program_id] if pid not in found)
            order = {pid: index for index, pid in enumerate(self._nodes)}
            found.sort(key=order.__getitem__)
        return tuple(found)

    def inspired(self, program_id: str) -> tuple[str, ...]:
        """Programs that sampled ``program_id`` as an inspiration."""
        self.node(program_id)
        return tuple(self._inspired[program_id])

    # -------------------------------------------------------------- queries

    def path_to_root(self, program_id: str) -> tuple[str, ...]:
        """Parent chain from the root down to ``program_id`` in O(depth).

        Raise :class:`PhylogenyError` if the primary-parent chain has a cycle.
        """
        node = self.node(program_id)
        chain = [node.program_id]
        seen = {node.program_id}
        parent = node.parent_id
        while parent is not None and parent in self._nodes:
            if parent in seen:
                raise PhylogenyError(
                    f"primary-parent cycle for {program_id!r} at repeated program {parent!r}"
                )
            seen.add(parent)
            chain.append(parent)
            parent = self._nodes[parent].parent_id
        chain.reverse()
        return tuple(chain)

    def depth(self, program_id: str) -> int:
        """Parent edges between ``program_id`` and its root (a root is 0)."""
        cached = self._depth.get(program_id)
        if cached is None:
            cached = len(self.path_to_root(program_id)) - 1
            self._depth[program_id] = cached
        return cached

    def ancestors(
        self, program_id: str, *, include_inspirations: bool = False
    ) -> tuple[str, ...]:
        """Every ancestor, nearest first (breadth-first; ties in edge order)."""
        self.node(program_id)
        if not include_inspirations:
            return tuple(reversed(self.path_to_root(program_id)[:-1]))
        found: list[str] = []
        seen = {program_id}
        queue = deque([program_id])
        while queue:
            current = queue.popleft()
            for edge in self.parents(current):
                if edge.source not in seen:
                    seen.add(edge.source)
                    found.append(edge.source)
                    queue.append(edge.source)
        return tuple(found)

    def descendants(
        self, program_id: str, *, include_inspirations: bool = False
    ) -> tuple[str, ...]:
        """Every descendant, nearest first (breadth-first, history order)."""
        self.node(program_id)
        found: list[str] = []
        seen = {program_id}
        queue = deque([program_id])
        while queue:
            current = queue.popleft()
            for child in self.children(current, include_inspirations=include_inspirations):
                if child not in seen:
                    seen.add(child)
                    found.append(child)
                    queue.append(child)
        return tuple(found)

    def most_recent_common_ancestor(
        self, *program_ids: str, include_inspirations: bool = False
    ) -> str | None:
        """The deepest program that is an ancestor of (or equal to) all of ``program_ids``.

        Along parent edges the answer is unique. With inspirations, several
        common ancestors may be equally deep; the newest generation wins,
        then the smallest program id.
        """
        if not program_ids:
            raise ValueError("most_recent_common_ancestor needs at least one program id")
        common: set[str] | None = None
        for pid in program_ids:
            lineage = {pid, *self.ancestors(pid, include_inspirations=include_inspirations)}
            common = lineage if common is None else common & lineage
        if not common:
            return None
        return min(
            common,
            key=lambda pid: (-self.depth(pid), -self._nodes[pid].generation, pid),
        )

    def branching_statistics(self) -> dict:
        """Size, depth and branching of the parent forest (JSON-safe)."""
        child_counts = {pid: len(children) for pid, children in self._children.items()}
        histogram: dict[str, int] = {}
        for count in child_counts.values():
            histogram[str(count)] = histogram.get(str(count), 0) + 1
        internal = [count for count in child_counts.values() if count > 0]
        depths = [self.depth(pid) for pid in self._nodes]
        return {
            "node_count": len(self._nodes),
            "parent_edge_count": sum(1 for e in self._edges if e.kind == EDGE_PARENT),
            "inspiration_edge_count": sum(1 for e in self._edges if e.kind == EDGE_INSPIRATION),
            "root_count": len(self.roots()),
            "leaf_count": len(self.leaves()),
            "internal_node_count": len(internal),
            "max_depth": max(depths, default=0),
            "mean_depth": (sum(depths) / len(depths)) if depths else 0.0,
            "max_branching": max(internal, default=0),
            "mean_branching": (sum(internal) / len(internal)) if internal else 0.0,
            "branching_histogram": dict(sorted(histogram.items(), key=lambda i: int(i[0]))),
        }

    def subtree_summary(
        self, program_id: str, *, include_inspirations: bool = False
    ) -> SubtreeSummary:
        """Scores of ``program_id``'s descendants (see :class:`SubtreeSummary`)."""
        root = self.node(program_id)
        descendants = self.descendants(program_id, include_inspirations=include_inspirations)
        root_depth = self.depth(program_id)
        valid = [
            self._nodes[pid]
            for pid in descendants
            if self._nodes[pid].valid and self._nodes[pid].fitness is not None
        ]
        best = min(
            valid,
            key=lambda n: (-score_key(n.fitness), n.generation, n.program_id),
            default=None,
        )
        subtree = (program_id, *descendants)
        leaf_count = sum(
            1
            for pid in subtree
            if not any(
                child in subtree
                for child in self.children(pid, include_inspirations=include_inspirations)
            )
        )
        own = root.fitness if root.valid else None
        best_fitness = best.fitness if best is not None else None
        return SubtreeSummary(
            program_id=program_id,
            include_inspirations=include_inspirations,
            size=len(subtree),
            descendant_count=len(descendants),
            valid_descendant_count=len(valid),
            leaf_count=leaf_count,
            max_relative_depth=max(
                (
                    self.depth(pid) - root_depth
                    for pid in descendants
                    if program_id in self.path_to_root(pid)
                ),
                default=0,
            ),
            own_fitness=own,
            best_descendant_id=best.program_id if best is not None else None,
            best_descendant_fitness=best_fitness,
            mean_descendant_fitness=(
                sum(n.fitness for n in valid) / len(valid) if valid else None
            ),
            improvement=(
                None if own is None or best_fitness is None else best_fitness - own
            ),
        )

    def best_descendants(
        self, *, include_inspirations: bool = False
    ) -> dict[str, tuple[str, float]]:
        """Each program's best valid descendant as ``(program_id, fitness)``.

        One pass in reverse topological order, so the cost is linear in nodes
        and edges. Programs with no valid descendant are absent. Ties prefer
        the older generation, then the smaller program id.
        """
        best: dict[str, tuple[str, float]] = {}

        def better(left: tuple[str, float] | None, right: tuple[str, float]) -> bool:
            if left is None:
                return True
            lkey = (-score_key(left[1]), self._nodes[left[0]].generation, left[0])
            rkey = (-score_key(right[1]), self._nodes[right[0]].generation, right[0])
            return rkey < lkey

        for pid in reversed(self._topological):
            current: tuple[str, float] | None = None
            for child in self.children(pid, include_inspirations=include_inspirations):
                node = self._nodes[child]
                options = [best.get(child)]
                if node.valid and node.fitness is not None:
                    options.append((child, node.fitness))
                for option in options:
                    if option is not None and better(current, option):
                        current = option
            if current is not None:
                best[pid] = current
        return best

    def ancestor_progression(self, program_id: str) -> list[dict]:
        """Root-first chain with scores, models and lanes, for prompts and reports."""
        return [
            {
                "program_id": pid,
                "generation": self._nodes[pid].generation,
                "fitness": self._nodes[pid].fitness,
                "valid": self._nodes[pid].valid,
                "models": list(self._nodes[pid].models),
                "lanes": list(self._nodes[pid].lanes),
                "inspiration_ids": list(self._nodes[pid].inspiration_ids),
            }
            for pid in self.path_to_root(program_id)
        ]

    def to_record(self) -> dict:
        """A JSON-safe record of every node, edge and issue."""
        return {
            "schema": PHYLOGENY_GRAPH_SCHEMA,
            "nodes": [node.to_record() for node in self._nodes.values()],
            "edges": [edge.to_record() for edge in self._edges],
            "issues": [issue.to_record() for issue in self._issues],
            "statistics": self.branching_statistics(),
        }


def read_phylogeny(run_dir: str | Path, *, strict: bool = True) -> PhylogenyGraph:
    """Load the phylogeny graph of a saved run."""
    return PhylogenyGraph.from_run_dir(run_dir, strict=strict)


def _node(
    lineage: ProposalLineage,
    *,
    fitness: object,
    evaluation: object,
    metadata: object,
    failed: bool,
) -> PhylogenyNode:
    evaluation = evaluation if isinstance(evaluation, Mapping) else {}
    metadata = metadata if isinstance(metadata, Mapping) else {}
    finite = (
        not isinstance(fitness, bool)
        and isinstance(fitness, (int, float))
        and math.isfinite(float(fitness))
    )
    valid = finite and evaluation.get("is_valid") is True
    admission = metadata.get("archive_admission")
    admission = admission if isinstance(admission, Mapping) else {}
    reason = admission.get("reason")
    reason = reason if isinstance(reason, str) else None
    gate_passed = (
        not failed
        and admission.get("evaluation_is_valid") is True
        and reason is not None
        and reason not in _GATE_REJECTION_REASONS
    )
    eligible = admission.get("sampling_eligible")
    return PhylogenyNode(
        program_id=lineage.program_id,
        generation=lineage.generation,
        parent_id=lineage.parent_id,
        candidate_type=lineage.candidate_type,
        inspirations=lineage.inspirations,
        models=lineage.models,
        lanes=lineage.lanes,
        fitness=float(fitness) if finite else None,
        valid=valid,
        gate_passed=gate_passed,
        sampling_eligible=eligible if isinstance(eligible, bool) else None,
        admission_reason=reason,
        lineage_source=lineage.source,
    )


def _read_jsonl(path: Path) -> Iterator[dict]:
    try:
        with path.open("r", encoding="utf-8") as stream:
            for line_number, line in enumerate(stream, start=1):
                if not line.strip():
                    continue
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise LineageReadError(f"{path.name}:{line_number} is not a JSON object")
                yield row
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise LineageReadError(f"cannot read {path.name}: {exc}") from exc
