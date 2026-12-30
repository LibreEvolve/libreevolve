"""Offline checks joining planned work, dependencies, and evidence paths."""

from dataclasses import replace

import pytest

from libreevolve.tools.provenance_graph import (
    Component,
    Edge,
    Finding,
    Graph,
    Issue,
    NamedTest,
    SourceLocator,
)
from libreevolve.tools.traceability import PlannedTask, validate_traceability


def inventory():
    return Graph(
        sources=(
            SourceLocator("source-a", "https://example.org/a", "v1", "section 1"),
            SourceLocator("source-b", "https://example.org/b", "v2", "table 2"),
        ),
        findings=(Finding("claim-a", True), Finding("claim-b", True)),
        components=(Component("component-a"), Component("component-b")),
        issues=(Issue("issue-a"), Issue("issue-b")),
        tests=(
            NamedTest("test-a", "tests/test_a.py::test_a"),
            NamedTest("test-b", "tests/test_b.py::test_b"),
        ),
        edges=(
            Edge("source-a", "claim-a"), Edge("claim-a", "component-a"),
            Edge("component-a", "issue-a"), Edge("issue-a", "test-a"),
            Edge("source-b", "claim-b"), Edge("claim-b", "component-b"),
            Edge("component-b", "issue-b"), Edge("issue-b", "test-b"),
        ),
    )


def test_valid_mixed_plan_resolves_citations_assumptions_and_tests():
    tasks = (
        PlannedTask("task-source", (), "component-a", "claim-a", None, "test-a"),
        PlannedTask("task-assumption", ("task-source",), "component-b", None,
                    "Engineering choice: keep the adapter offline.", "test-b"),
    )

    result = validate_traceability(tasks, inventory())

    assert result.valid
    assert result.diagnostics == ()
    assert result.dependency_order == ("task-source", "task-assumption")
    assert result.evidence_paths == (("task-source", "source-a", "claim-a", "component-a", "test-a"),)
    assert result.assumptions == (("task-assumption", "Engineering choice: keep the adapter offline."),)


def test_assumption_uses_draft_finding_links_but_citation_requires_promotion():
    graph = inventory()
    graph = replace(graph, findings=(Finding("claim-a", True), Finding("claim-b", False)))
    source = PlannedTask("source", (), "component-a", "claim-a", None, "test-a")
    assumed = PlannedTask("assumed", ("source",), "component-b", None, "choice", "test-b")

    result = validate_traceability((source, assumed), graph)
    assert result.valid
    assert result.assumptions == (("assumed", "choice"),)
    assert result.evidence_paths == (("source", "source-a", "claim-a", "component-a", "test-a"),)

    cited = replace(assumed, claim_id="claim-b", assumption=None)
    assert not validate_traceability((source, cited), graph).valid
    unrelated = replace(assumed, acceptance_test_id="test-a")
    assert "assumed: acceptance test test-a is not linked to component component-b" in (
        validate_traceability((source, unrelated), graph).diagnostics
    )


def test_malformed_task_beside_valid_task_is_rejected():
    task = PlannedTask("valid", (), "component-a", "claim-a", None, "test-a")
    with pytest.raises(ValueError, match="task at index 1: expected PlannedTask"):
        validate_traceability((task, {"task_id": "unchecked"}), inventory())


@pytest.mark.parametrize("field,value", [
    ("task_id", []),
    ("prerequisites", [[]]),
    ("prerequisites", "task-a"),
    ("component_id", []),
    ("claim_id", []),
    ("assumption", []),
    ("acceptance_test_id", []),
    ("acceptance_test_id", 123),
])
def test_malformed_task_field_is_rejected_before_lookups(field, value):
    task = PlannedTask("valid", (), "component-a", "claim-a", None, "test-a")
    malformed = replace(task, **{field: value})

    with pytest.raises(ValueError, match=rf"task at index 1: {field} "):
        validate_traceability((task, malformed), inventory())


def test_missing_citation_or_assumption_is_task_scoped():
    task = PlannedTask("task-no-evidence", (), "component-a", None, None, "test-a")

    result = validate_traceability((task,), inventory())

    assert not result.valid
    assert result.diagnostics == ("task-no-evidence: requires a source claim or nonempty engineering assumption",)


def test_unresolved_citation_is_rejected():
    task = PlannedTask("task-unknown-claim", (), "component-a", "claim-missing", None, "test-a")

    result = validate_traceability((task,), inventory())

    assert not result.valid
    assert result.diagnostics == (
        "task-unknown-claim: claim claim-missing does not resolve through component "
        "component-a to acceptance test test-a",
    )


def test_empty_assumption_does_not_count_as_evidence():
    task = PlannedTask("task-empty-assumption", (), "component-a", None, "  ", "test-a")

    result = validate_traceability((task,), inventory())

    assert not result.valid
    assert result.diagnostics == (
        "task-empty-assumption: requires a source claim or nonempty engineering assumption",
    )


def test_unrelated_acceptance_test_is_rejected():
    task = PlannedTask("task-a", (), "component-a", "claim-a", None, "test-b")

    result = validate_traceability((task,), inventory())

    assert not result.valid
    assert result.diagnostics == ("task-a: acceptance test test-b is not linked to component component-a",)


def test_orphan_component_is_rejected():
    task = PlannedTask("task-orphan", (), "component-missing", None,
                       "Engineering assumption.", "test-a")

    result = validate_traceability((task,), inventory())

    assert not result.valid
    assert result.diagnostics == ("task-orphan: component component-missing does not resolve",)


def test_cycle_is_reported_with_stable_task_ids_even_with_complete_evidence():
    tasks = (
        PlannedTask("task-a", ("task-b",), "component-a", "claim-a", None, "test-a"),
        PlannedTask("task-b", ("task-a",), "component-b", None, "Engineering assumption.", "test-b"),
    )

    result = validate_traceability(tasks, inventory())

    assert not result.valid
    assert result.diagnostics == ("task-a,task-b: prerequisite cycle",)
    assert result.dependency_order is None


def test_missing_prerequisite_is_associated_with_dependent_task():
    task = PlannedTask("task-a", ("not-declared",), "component-a", "claim-a", None, "test-a")

    result = validate_traceability((task,), inventory())

    assert not result.valid
    assert "task-a: prerequisite not-declared does not resolve" in result.diagnostics
