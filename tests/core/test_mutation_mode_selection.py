from __future__ import annotations

from types import SimpleNamespace

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.config import Config
from libreevolve.core.mutation_mode_selection import (
    failure_selected_mutation_mode,
    select_mutation_mode,
)


def _settings(**overrides):
    values = {
        "mutation_mode": "adaptive",
        "adaptive_mutation_full_max_chars": 200,
        "adaptive_mutation_full_max_files": 1,
        "adaptive_mutation_full_max_evolve_blocks": 1,
        "adaptive_mutation_task_preference": "auto",
        "adaptive_mutation_failure_switch_count": 2,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


SMALL = CandidateWorkspace.from_code("x = 1\n")
LARGE = CandidateWorkspace(
    files={"main.py": "x = 1\n" * 100, "helper.py": "y = 2\n"},
    primary_file="main.py",
)


@pytest.mark.parametrize("mode", ["diff", "full"])
def test_run_wide_modes_pass_through(mode):
    selected, record = select_mutation_mode(_settings(mutation_mode=mode), LARGE, "p", [])
    assert selected == mode
    assert record["selection_reason"] == "configured_run_wide_mode"


def test_adaptive_picks_by_workspace_shape_and_preference():
    assert select_mutation_mode(_settings(), SMALL, "p", [])[0] == "full"
    selected, record = select_mutation_mode(_settings(), LARGE, "p", [])
    assert selected == "diff"
    assert record["candidate_shape"]["text_file_count"] == 2
    assert record["effective_mode"] == "diff" and record["adaptive"] is True
    preferred = _settings(adaptive_mutation_task_preference="diff")
    assert select_mutation_mode(preferred, SMALL, "p", [])[1]["selection_reason"] == (
        "explicit_task_preference"
    )


def test_adaptive_switches_after_parent_failures_with_selected_mode():
    failures = [
        {"parent_id": "p", "mutation_mode_selection": {"selected_mode": "full"}},
        {"parent_id": "p", "mutation_mode": "full"},
        {"parent_id": "other", "mutation_mode": "full"},
    ]
    selected, record = select_mutation_mode(_settings(), SMALL, "p", failures)
    assert selected == "diff"
    assert record["failure_history"] == {
        "parent_failure_count": 2,
        "initial_mode": "full",
        "initial_mode_failure_count": 2,
        "switch_threshold": 2,
        "switched": True,
    }
    llm_failures = [
        {"parent_id": "p", "mutation_mode": "full", "diff_error": "llm_mutation_failed"},
    ] * 3
    assert select_mutation_mode(_settings(), SMALL, "p", llm_failures)[0] == "full"


def test_failure_selected_mode_prefers_selection_record():
    assert failure_selected_mutation_mode(
        {"mutation_mode": "adaptive", "mutation_mode_selection": {"selected_mode": "diff"}}
    ) == "diff"
    assert failure_selected_mutation_mode({"mutation_mode": "full"}) == "full"


def test_config_object_satisfies_selection_settings():
    config = Config(mutation_mode="adaptive", adaptive_mutation_full_max_chars=10)
    selected, record = select_mutation_mode(config, SMALL, "p", [])
    assert selected == "full"
    assert record["policy"]["full_max_chars"] == 10
