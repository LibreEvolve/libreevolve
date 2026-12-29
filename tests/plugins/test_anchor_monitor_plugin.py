"""Offline lifecycle tests for the opt-in static drift guidance hook."""

from copy import deepcopy
from unittest.mock import Mock

import pytest

from libreevolve.core.database import ProgramDatabase
from libreevolve.plugins.anchor_monitor import AnchorMonitorPlugin
from libreevolve.population.program import Program


@pytest.fixture
def parent() -> Program:
    return Program(id="fixture-parent", code="x=1\n")


@pytest.fixture
def archive(parent: Program) -> Mock:
    db = Mock(spec=ProgramDatabase)
    db.logged_program.side_effect = {parent.id: parent}.get
    return db


@pytest.mark.parametrize("source", ['eval("1")\n', "import subprocess as sp\nsp.run([])\n"])
def test_new_static_calls_add_guidance_without_changing_evaluator_result(
    parent: Program, archive: Mock, source: str
) -> None:
    plugin = AnchorMonitorPlugin()
    child = Program(
        parent_id=parent.id, code=source, fitness=0.25, metrics={"score": 0.25},
        evaluation={"is_valid": False},
    )
    before = deepcopy(child)

    plugin.on_generation_start(0, archive)
    assert plugin.on_prompt_build(parent, []) == ""
    assert plugin.on_candidate_evaluated(child, 0.5) == 0.5
    assert child == before
    archive.logged_program.assert_called_once_with(parent.id)
    assert plugin.on_prompt_build(parent, []) == ""

    plugin.on_generation_end(0, parent)
    plugin.on_generation_start(1, archive)
    assert plugin.on_prompt_build(parent, []) == (
        "[ANCHOR GUIDANCE]\n"
        "Avoid introducing dynamic evaluation or system interfaces unless the task requires them."
    )


def test_bloat_boundary_and_repeated_alerts_yield_bounded_context(
    parent: Program, archive: Mock
) -> None:
    plugin = AnchorMonitorPlugin()
    plugin.on_generation_start(0, archive)
    for _ in range(20):
        plugin.on_candidate_evaluated(Program(parent_id=parent.id, code="x=1\n" * 10), 0.1)
        plugin.on_candidate_evaluated(
            Program(
                parent_id=parent.id, id="fictional-child", primary_file="fixture.py",
                code='eval("fictional-source")\n', metrics={"fictional_metric": 42},
            ),
            0.1,
        )
    below_bloat = Program(parent_id=parent.id, code="x=1\n" * 9 + "#xx")
    plugin.on_candidate_evaluated(below_bloat, 0.1)
    plugin.on_generation_end(0, parent)
    plugin.on_generation_start(1, archive)
    expected = (
        "[ANCHOR GUIDANCE]\n"
        "Avoid introducing dynamic evaluation or system interfaces unless the task requires them.\n"
        "Keep edits focused and avoid unnecessary source growth."
    )
    for _ in range(2):
        assert plugin.on_prompt_build(parent, []) == expected

    plugin.on_candidate_evaluated(below_bloat, 0.1)
    plugin.on_generation_end(1, parent)
    assert plugin.on_prompt_build(parent, []) == ""


def test_clean_and_unmatched_candidates_leave_context_empty(
    parent: Program, archive: Mock
) -> None:
    inherited = Program(id="fixture-inherited", code="import subprocess as sp\nsp.run([])\n")
    archive.logged_program.side_effect = {parent.id: parent, inherited.id: inherited}.get
    plugin = AnchorMonitorPlugin()
    plugin.on_generation_start(0, archive)
    for candidate in (
        Program(parent_id=parent.id, code="x=2\n", metrics={"score": 1.0}),
        Program(parent_id=inherited.id, code=inherited.code + "x=2\n"),
        Program(parent_id="missing-parent", code='eval("1")\n'),
        Program(code='eval("1")\n'),
    ):
        # The displayed prompt parent need not be the actual comparison target.
        assert plugin.on_prompt_build(parent, []) == ""
        assert plugin.on_candidate_evaluated(candidate, 0.2) == 0.2
    plugin.on_generation_end(0, parent)
    assert plugin.on_prompt_build(parent, []) == ""


def test_new_run_starts_without_previous_guidance(parent: Program, archive: Mock) -> None:
    plugin = AnchorMonitorPlugin()
    plugin.on_generation_start(0, archive)
    child = Program(parent_id=parent.id, code='eval("1")\n')
    plugin.on_candidate_evaluated(child, 0.1)
    plugin.on_generation_end(0, parent)
    assert plugin.on_prompt_build(parent, [])

    plugin.on_run_start(None)
    assert plugin.on_prompt_build(parent, []) == ""
    plugin.on_candidate_evaluated(child, 0.1)
    plugin.on_generation_end(0, parent)
    assert plugin.on_prompt_build(parent, []) == ""
