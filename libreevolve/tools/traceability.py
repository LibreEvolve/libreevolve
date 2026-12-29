"""Validate planned work against prerequisites and a supplied evidence graph.

This is a structural, offline check. It does not fetch sources, inspect test
files, or establish that a named test ran or passed.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Sequence

from libreevolve.tools.dependency_dag import validate_dependencies
from libreevolve.tools.provenance_graph import Graph, validate_graph


@dataclass(frozen=True)
class PlannedTask:
    """One planned unit of work and its declared traceability references."""

    task_id: str
    prerequisites: tuple[str, ...]
    component_id: str
    claim_id: str | None
    assumption: str | None
    acceptance_test_id: str


@dataclass(frozen=True)
class TraceabilityResult:
    """Stable diagnostics and resolved source paths for a plan."""

    diagnostics: tuple[str, ...]
    dependency_order: tuple[str, ...] | None
    evidence_paths: tuple[tuple[str, str, str, str, str], ...]
    assumptions: tuple[tuple[str, str], ...]

    @property
    def valid(self) -> bool:
        return not self.diagnostics


def validate_traceability(
    tasks: Sequence[PlannedTask], evidence: Graph,
) -> TraceabilityResult:
    """Check plan dependencies and each task's resolved evidence references.

    A cited task must match a complete source-to-test path in ``evidence``.
    An engineering assumption may replace its source claim, but still needs a
    declared component linked through an issue to a named acceptance test in
    the valid graph. Malformed task records raise ValueError. All findings are
    based only on the supplied records.
    """
    for index, task in enumerate(tasks):
        if not isinstance(task, PlannedTask):
            raise ValueError(f"task at index {index}: expected PlannedTask")
        for field in ("task_id", "component_id", "acceptance_test_id"):
            if not isinstance(getattr(task, field), str):
                raise ValueError(f"task at index {index}: {field} must be a string")
        for field in ("claim_id", "assumption"):
            value = getattr(task, field)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"task at index {index}: {field} must be a string or None")
        if not isinstance(task.prerequisites, (list, tuple)) or any(
            not isinstance(parent, str) for parent in task.prerequisites
        ):
            raise ValueError(f"task at index {index}: prerequisites must be a list or tuple of strings")
    errors: set[str] = set()
    task_counts = Counter(
        task.task_id for task in tasks
        if isinstance(task, PlannedTask) and isinstance(task.task_id, str)
    )
    duplicate_ids = {task_id for task_id, count in task_counts.items() if count > 1}
    errors.update(f"{task_id}: duplicate task identifier" for task_id in duplicate_ids)
    by_id = {
        task.task_id: task for task in tasks
        if isinstance(task, PlannedTask) and isinstance(task.task_id, str)
        and task.task_id.strip() and task.task_id not in duplicate_ids
    }

    dependencies = validate_dependencies(
        (task.task_id, task.prerequisites)
        for task in tasks if isinstance(task, PlannedTask)
    )
    for diagnostic in dependencies.diagnostics:
        if diagnostic.code == "cycle":
            errors.add(f"{','.join(diagnostic.items)}: prerequisite cycle")
        elif diagnostic.code == "missing_parent":
            dependent, prerequisite = diagnostic.items
            errors.add(f"{dependent}: prerequisite {prerequisite} does not resolve")
        elif diagnostic.code == "duplicate_id":
            # Already reported above with the stable task ID.
            continue
        elif diagnostic.code == "repeated_edge":
            dependent, prerequisite = diagnostic.items
            errors.add(f"{dependent}: repeated prerequisite {prerequisite}")
        elif diagnostic.code == "self_reference":
            errors.add(f"{diagnostic.items[0]}: task cannot depend on itself")

    validated_evidence = validate_graph(evidence)
    errors.update(f"inventory: {diagnostic}" for diagnostic in validated_evidence.diagnostics)
    paths = validated_evidence.paths
    path_keys = {
        (path.finding, path.component, path.test) for path in paths
    }
    path_component_tests = {(path.component, path.test) for path in paths}
    path_components = {path.component for path in paths}
    path_tests = {path.test for path in paths}
    # Only use the raw inventories and edges after the entire graph validates.
    # Draft findings do not produce source paths, but their downstream links
    # can still support an engineering assumption.
    if not validated_evidence.diagnostics:
        declared_components = {component.id for component in evidence.components}
        declared_tests = {test.id for test in evidence.tests}
        issues = {issue.id for issue in evidence.issues}
        issue_tests: dict[str, set[str]] = {}
        for edge in evidence.edges:
            if edge.source in issues and edge.target in declared_tests:
                issue_tests.setdefault(edge.source, set()).add(edge.target)
        assumption_keys = {
            (edge.source, test)
            for edge in evidence.edges if edge.source in declared_components
            for test in issue_tests.get(edge.target, ())
        }
    else:
        declared_components, declared_tests, assumption_keys = set(), set(), set()

    resolved_paths: list[tuple[str, str, str, str, str]] = []
    assumptions: list[tuple[str, str]] = []
    for task_id, task in by_id.items():
        has_claim = isinstance(task.claim_id, str) and bool(task.claim_id.strip())
        has_assumption = isinstance(task.assumption, str) and bool(task.assumption.strip())
        if has_claim or not has_assumption:
            component_test_keys = path_component_tests
            components = path_components
            test_ids = path_tests
        else:
            component_test_keys = assumption_keys
            components = declared_components
            test_ids = declared_tests
        if not isinstance(task.component_id, str) or not task.component_id.strip():
            errors.add(f"{task_id}: component identifier is required")
            continue
        if task.component_id not in components:
            errors.add(f"{task_id}: component {task.component_id} does not resolve")
        if not isinstance(task.acceptance_test_id, str) or not task.acceptance_test_id.strip():
            errors.add(f"{task_id}: acceptance test identifier is required")
        elif task.acceptance_test_id not in test_ids:
            errors.add(f"{task_id}: acceptance test {task.acceptance_test_id} does not resolve")

        if not has_claim and not has_assumption:
            errors.add(f"{task_id}: requires a source claim or nonempty engineering assumption")
            continue
        if has_assumption:
            assumptions.append((task_id, task.assumption.strip()))
        if (
            task.component_id in components
            and task.acceptance_test_id in test_ids
            and (task.component_id, task.acceptance_test_id) not in component_test_keys
        ):
            errors.add(
                f"{task_id}: acceptance test {task.acceptance_test_id} is not linked "
                f"to component {task.component_id}"
            )
            continue
        if has_claim:
            key = (task.claim_id, task.component_id, task.acceptance_test_id)
            if key not in path_keys:
                errors.add(
                    f"{task_id}: claim {task.claim_id} does not resolve through component "
                    f"{task.component_id} to acceptance test {task.acceptance_test_id}"
                )
            else:
                matching = next(
                    path for path in paths
                    if (path.finding, path.component, path.test) == key
                )
                resolved_paths.append((
                    task_id, matching.source.id, matching.finding,
                    matching.component, matching.test,
                ))
    return TraceabilityResult(
        tuple(sorted(errors)), dependencies.order,
        tuple(sorted(resolved_paths)), tuple(sorted(assumptions)),
    )
