"""Offline regression for stochastic prompts across evolve checkpoints."""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

import libreevolve.core.loop as loop_module
from libreevolve.cli import _build_config
from libreevolve.core.controller_checkpoint import (
    controller_checkpoint_path,
    load_controller_checkpoint,
)
from libreevolve.core.evolve_resume import load_evolve_resume_bundle
from libreevolve.core.loop import evolve
from tests.core.test_loop import TO_2, _FakeLLM, _problem, _rows


class _Interrupted(BaseException):
    pass


class _ScriptedBackend(_FakeLLM):
    def __init__(self, interrupt_at=None):
        super().__init__([TO_2])
        self.interrupt_at = interrupt_at

    def generate(self, prompt, role="mutation"):
        if len(self.prompts) == self.interrupt_at:
            raise _Interrupted()
        return super().generate(prompt, role)


def _setup(tmp_path, *, marked=True, options=True):
    problem = _problem(tmp_path)
    file_text = "FILE ALTERNATIVE: use a heap."
    inline_text = "INLINE ALTERNATIVE: use a list."
    digest = hashlib.sha256(file_text.encode()).hexdigest()
    (problem.problem_dir / "hint.txt").write_text(file_text, encoding="utf-8")
    template = "Task: {task}\nParent: {parent_code}\n{mutation_instructions}\n"
    if marked:
        template += "[[prompt:hint]]\n[[prompt:hint]]\n"
    config_data = {
        "prompt_variants": [template],
        "prompt_variant_semantic_policy": "compatibility",
        "max_generations": 5,
        "proposals_per_generation": 2,
        "mutation_mode": "diff",
        "seed": 11,
        "n_islands": 1,
        "max_evaluations": 100,
        "max_llm_calls": 100,
        "max_llm_provider_attempts": 100,
    }
    if options:
        config_data["prompt_format_options"] = {
            "hint": [
                {"path": "hint.txt", "sha256": digest, "weight": 3},
                {"text": inline_text, "weight": 1},
            ]
        }
    (problem.problem_dir / "config.yaml").write_text(
        yaml.safe_dump(config_data), encoding="utf-8"
    )
    return problem, (file_text, inline_text), digest


def _config(problem, tmp_path, name):
    config = _build_config(problem, log_dir=str(tmp_path / "runs"))
    config.problem_name = name
    return config


def _run(problem, config, backend, **kwargs):
    with patch.object(loop_module, "build_llm", return_value=backend):
        evolve(problem, config, controller_checkpoint=True, **kwargs)
    return Path(config.log_dir) / config.problem_name


def _generated(run_dir):
    return [row for row in _rows(run_dir, "history.jsonl") if row["generation"] > 0]


def test_weighted_choices_and_provenance_survive_controller_resume(tmp_path):
    problem, choices, digest = _setup(tmp_path)
    reference = _ScriptedBackend()
    reference_dir = _run(problem, _config(problem, tmp_path, "reference"), reference)

    source = _ScriptedBackend(interrupt_at=4)
    source_config = _config(problem, tmp_path, "source")
    with pytest.raises(_Interrupted):
        _run(problem, source_config, source)
    source_dir = Path(source_config.log_dir) / source_config.problem_name
    bundle = load_evolve_resume_bundle(source_dir)
    assert bundle.validation["ok"] is True
    assert bundle.generations_completed == 2
    assert bundle.start_step == 4

    resumed = _ScriptedBackend()
    resumed_dir = _run(
        problem, _config(problem, tmp_path, "resumed"), resumed, resume_from=bundle
    )
    reference_rows = _generated(reference_dir)
    resumed_rows = _generated(resumed_dir)
    assert len(reference_rows) == len(resumed_rows) == len(reference.prompts) == 10
    assert len(resumed.prompts) == 6

    selected = set()
    for index, (expected, actual) in enumerate(zip(reference_rows, resumed_rows)):
        expected_meta, actual_meta = expected["metadata"], actual["metadata"]
        assert actual["generation"] == expected["generation"] == index // 2 + 1
        assert actual_meta["prompt_program_id"] == expected_meta["prompt_program_id"]
        ref_diagnostics = expected_meta["prompt_diagnostics"]
        diagnostics = actual_meta["prompt_diagnostics"]
        assert diagnostics["stochastic_formatting"] == ref_diagnostics["stochastic_formatting"]
        (selection,) = diagnostics["stochastic_formatting"]["selections"]
        choice = selection["choice_index"]
        selected.add(choice)
        assert selection["name"] == "hint"
        assert selection["occurrences"] == 2
        assert selection["alternative_count"] == 2
        assert selection["probability"] == (0.75, 0.25)[choice]
        assert selection["weight"] == (3, 1)[choice]
        assert selection["weight_source"] == "prompt_format_options"
        assert selection["text_sha256"] == hashlib.sha256(
            choices[choice].encode()
        ).hexdigest()
        if choice == 0:
            assert selection["source_path"] == "hint.txt"
            assert selection["source_sha256"] == digest
        else:
            assert "source_path" not in selection and "source_sha256" not in selection
        prompt = (
            reference.prompts[index]
            if index < bundle.start_step
            else resumed.prompts[index - bundle.start_step]
        )
        assert prompt.count(choices[choice]) == 2
        assert choices[1 - choice] not in prompt
        assert diagnostics["prompt_sha256"] == hashlib.sha256(prompt.encode()).hexdigest()
        assert prompt == reference.prompts[index]
    assert selected == {0, 1}


def test_marker_free_options_do_not_advance_controller_rng(tmp_path):
    problem, _, _ = _setup(tmp_path, marked=False, options=True)
    with_options = _ScriptedBackend()
    first_dir = _run(problem, _config(problem, tmp_path, "declared"), with_options)
    problem, _, _ = _setup(tmp_path, marked=False, options=False)
    without_options = _ScriptedBackend()
    second_dir = _run(problem, _config(problem, tmp_path, "undeclared"), without_options)
    assert with_options.prompts == without_options.prompts
    first = _generated(first_dir)
    second = _generated(second_dir)
    assert len(first) == len(second) == 10
    for left, right in zip(first, second):
        a, b = left["metadata"], right["metadata"]
        assert a["prompt_program_id"] == b["prompt_program_id"]
        assert "stochastic_formatting" not in a["prompt_diagnostics"]
        assert "stochastic_formatting" not in b["prompt_diagnostics"]
    first_checkpoint = load_controller_checkpoint(controller_checkpoint_path(first_dir))
    second_checkpoint = load_controller_checkpoint(controller_checkpoint_path(second_dir))
    assert first_checkpoint.rng_state == second_checkpoint.rng_state
