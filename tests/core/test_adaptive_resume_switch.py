"""Integrated adaptive mutation switch coverage across controller resume."""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
from libreevolve.core.archive_event_replay import ArchiveEventReplayEngine
from libreevolve.core.evolve_resume import load_evolve_resume_bundle
from libreevolve.core.loop import evolve
from tests.core.test_loop import TO_3, _FakeLLM, _config, _problem, _rows


class _Stop(BaseException):
    pass


class _AdaptiveBackend(_FakeLLM):
    """Provider error, two bad full edits, then valid diff edits."""

    def __init__(self, *, offset: int = 0, stop_at: int | None = None):
        super().__init__([TO_3])
        self.offset = offset
        self.stop_at = stop_at

    def generate(self, prompt, role="mutation"):
        index = self.offset + len(self.prompts)
        if index == self.stop_at:
            raise _Stop("deterministic interruption")
        if index == 0:
            self.prompts.append(prompt)
            raise RuntimeError("provider unavailable")
        if index in (1, 2):
            self.responses = [""]
        else:
            self.responses = [TO_3]
        return super().generate(prompt, role)


def _run(problem, config, *, offset=0, stop_at=None, resume_from=None):
    backend = _AdaptiveBackend(offset=offset, stop_at=stop_at)
    with patch.object(loop_module, "build_llm", return_value=backend):
        best = evolve(problem, config, controller_checkpoint=True, resume_from=resume_from)
    return best, Path(config.log_dir) / config.problem_name


def _tree_digest(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _replay(config, run_dir):
    result = ArchiveEventReplayEngine(config, metric_order=["score"]).replay_run_dir(run_dir)
    assert result["status"] == "verified"
    assert result["archive_state_match"] is True
    assert result["admission_stream_committed"] is True


def test_adaptive_failure_switch_is_restored_and_matches_control(tmp_path):
    common = {
        "max_generations": 5,
        "proposals_per_generation": 3,
        "mutation_mode": "adaptive",
        "adaptive_mutation_failure_switch_count": 2,
        "max_llm_calls": 100,
        "max_llm_provider_attempts": 100,
        "max_evaluations": 100,
    }
    problem = _problem(tmp_path)
    control_config = _config(tmp_path, "control", **common)
    _, control_dir = _run(problem, control_config)

    source_config = _config(tmp_path, "source", **common)
    with pytest.raises(_Stop):
        _run(problem, source_config, stop_at=3)
    source_dir = Path(source_config.log_dir) / source_config.problem_name
    source_before = _tree_digest(source_dir)
    bundle = load_evolve_resume_bundle(source_dir)

    resumed_config = _config(tmp_path, "resumed", **common)
    _, resumed_dir = _run(
        problem, resumed_config, offset=bundle.start_step, resume_from=bundle
    )

    control_rows = _rows(control_dir, "history.jsonl")
    resumed_rows = _rows(resumed_dir, "history.jsonl")
    control_next = next(row for row in control_rows if row["generation"] == 2)
    resumed_next = next(row for row in resumed_rows if row["generation"] == 2)
    for row in (control_next, resumed_next):
        selection = row["metadata"]["mutation_mode_selection"]
        assert selection["selected_mode"] == "diff"
        assert selection["selection_reason"] == "parent_mode_failure_threshold_switch"
        assert selection["failure_history"]["parent_failure_count"] == 3
        assert selection["failure_history"]["initial_mode_failure_count"] == 2
        assert row["code"] == "x=3\n"
    assert resumed_next["metadata"]["mutation_mode_selection"] == control_next["metadata"]["mutation_mode_selection"]
    assert resumed_next["code"] == control_next["code"]

    _replay(control_config, control_dir)
    _replay(source_config, source_dir)
    _replay(resumed_config, resumed_dir)
    assert _tree_digest(source_dir) == source_before
