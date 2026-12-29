"""Offline regression for stochastic prompts across evolve checkpoints."""

from __future__ import annotations

import hashlib
import json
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
from libreevolve.core.prompt_variants import verify_selection_record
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


def _setup(tmp_path, *, marked=True, options=True, profile_path=None):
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
    config_path = profile_path or problem.problem_dir / "config.yaml"
    config_path.write_text(yaml.safe_dump(config_data), encoding="utf-8")
    return problem, (file_text, inline_text), digest


def _config(problem, tmp_path, name, profile_path=None):
    config = _build_config(problem, log_dir=str(tmp_path / "runs"), profile_path=profile_path)
    config.problem_name = name
    return config


def _run(problem, config, backend, **kwargs):
    with patch.object(loop_module, "build_llm", return_value=backend):
        evolve(problem, config, controller_checkpoint=True, **kwargs)
    return Path(config.log_dir) / config.problem_name


def _generated(run_dir):
    return [row for row in _rows(run_dir, "history.jsonl") if row["generation"] > 0]


def _assert_no_prompt_content(record, choices):
    encoded = json.dumps(record)
    assert not any(text in encoded for text in (*choices, "[[prompt:hint]]"))


def _check_manifest(run_dir, profile_path, choices):
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    if profile_path is not None:
        raw = profile_path.read_bytes()
        config_source = manifest["provenance"]["config"]
        assert config_source["status"] == "absent"  # No problem config fallback.
        profile = config_source["profile"]
        _assert_no_prompt_content(profile, choices)
        assert profile["path"] == profile_path.name
        assert profile["bytes"] == len(raw)
        assert profile["sha256"] == hashlib.sha256(raw).hexdigest()
    return manifest["runtime"]


@pytest.mark.parametrize("profile_only", [False, True], ids=["problem-config", "profile-only"])
def test_weighted_choices_and_provenance_survive_controller_resume(tmp_path, profile_only):
    profile_path = tmp_path / "weighted.yaml" if profile_only else None
    problem, choices, digest = _setup(tmp_path, profile_path=profile_path)
    reference = _ScriptedBackend()
    reference_config = _config(problem, tmp_path, "reference", profile_path)
    reference_dir = _run(problem, reference_config, reference)

    source = _ScriptedBackend(interrupt_at=4)
    source_config = _config(problem, tmp_path, "source", profile_path)
    with pytest.raises(_Interrupted):
        _run(problem, source_config, source)
    source_dir = Path(source_config.log_dir) / source_config.problem_name
    bundle = load_evolve_resume_bundle(source_dir)
    assert bundle.validation["ok"] is True
    assert bundle.generations_completed == 2
    assert bundle.start_step == 4

    resumed = _ScriptedBackend()
    resumed_config = _config(problem, tmp_path, "resumed", profile_path)
    resumed_dir = _run(problem, resumed_config, resumed, resume_from=bundle)

    reference_runtime = _check_manifest(reference_dir, profile_path, choices)
    _check_manifest(source_dir, profile_path, choices)
    runtime = _check_manifest(resumed_dir, profile_path, choices)
    replay = runtime["evolve_resume"]
    _assert_no_prompt_content(replay, choices)
    assert replay["run_fingerprint"] == bundle.run_fingerprint
    assert replay["start_step"] == bundle.start_step
    assert "run_rng" in replay["restored_surfaces"]
    assert runtime["rng"]["resume_status"] == "snapshot_restored_into_evolve"
    assert runtime["rng"]["state_sha256"] == reference_runtime["rng"]["state_sha256"]

    reference_rows = _generated(reference_dir)
    resumed_rows = _generated(resumed_dir)
    assert len(reference_rows) == len(resumed_rows) == len(reference.prompts) == 10
    assert len(resumed.prompts) == 6

    # Keep template selection fixed: checkpoint replay restores the format RNG,
    # not the prompt database's bandit statistics.
    (template,) = resumed_config.prompt_variants
    prompt_id = "prompt-seed-0-" + hashlib.sha256(template.encode()).hexdigest()[:16]
    selected = set()
    for index, (expected, actual) in enumerate(zip(reference_rows, resumed_rows)):
        expected_meta, actual_meta = expected["metadata"], actual["metadata"]
        assert actual["generation"] == expected["generation"] == index // 2 + 1
        assert actual_meta["prompt_program_id"] == expected_meta["prompt_program_id"] == prompt_id
        ref_diagnostics = expected_meta["prompt_diagnostics"]
        diagnostics = actual_meta["prompt_diagnostics"]
        _assert_no_prompt_content(ref_diagnostics, choices)
        _assert_no_prompt_content(diagnostics, choices)
        assert diagnostics["stochastic_formatting"] == ref_diagnostics["stochastic_formatting"]
        (selection,) = diagnostics["stochastic_formatting"]["selections"]
        verify_selection_record(selection, resumed_config.prompt_format_options)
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
            source.prompts[index]
            if index < bundle.start_step
            else resumed.prompts[index - bundle.start_step]
        )
        counts = tuple(prompt.count(text) for text in choices)
        assert counts[choice] == 2 and counts[1 - choice] == 0
        prompt_hash = hashlib.sha256(prompt.encode()).hexdigest()
        assert diagnostics["prompt_sha256"] == ref_diagnostics["prompt_sha256"] == prompt_hash
        assert prompt_hash == hashlib.sha256(reference.prompts[index].encode()).hexdigest()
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
