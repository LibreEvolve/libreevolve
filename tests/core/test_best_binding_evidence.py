"""Strict evidence checks for the public saved-best binding function."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from libreevolve.core.export_validator_boundary import (
    ValidatorBoundaryBindingError,
    compute_validator_boundary_binding,
)

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "libreevolve" / "problems" / "examples"


@pytest.fixture(scope="module")
def valid_run(tmp_path_factory):
    import libreevolve.cli as cli_module
    import libreevolve.core.loop as loop_module
    from libreevolve.problems.abstractions import problem_seed_workspace
    from libreevolve.problems.loader import load_problem

    spec = importlib.util.spec_from_file_location(
        "best_binding_evidence_demo", ROOT / "tools" / "e2e_offline_demo.py"
    )
    demo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(demo)
    root = tmp_path_factory.mktemp("best-binding-evidence")
    problem_dir = root / "problem"
    shutil.copytree(EXAMPLES / "circle_packing", problem_dir,
                    ignore=shutil.ignore_patterns("__pycache__", "runs"))
    problem = load_problem(problem_dir)
    seed = problem_seed_workspace(problem, 0)
    provider = demo.ScriptedProvider(
        [demo._improve_circle_packing(seed.files[seed.primary_file])]
    )
    previous = os.getcwd()
    os.chdir(root)
    try:
        with patch.object(loop_module, "build_llm", return_value=provider), patch.object(
            cli_module, "_preflight_llm_backends_if_needed", lambda *_args, **_kwargs: None
        ):
            cli_module.cli.main(
                ["run", str(problem_dir), "-g", "1", "--seed", "658", "--run-name", "run"],
                prog_name="libreevolve",
                standalone_mode=False,
            )
    finally:
        os.chdir(previous)
    run_dir = root / "runs" / "run"
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    history = [
        json.loads(line)
        for line in (run_dir / "history.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    best_id = manifest["runtime"]["best_artifact_export"]["validator_boundary_binding"][
        "best_program_id"
    ]
    return run_dir, manifest, history, best_id


def _copy_history(history):
    return json.loads(json.dumps(history))


def _bind(run_dir, manifest, history, best_id):
    return compute_validator_boundary_binding(run_dir, manifest, history, best_id)


def test_valid_seed_without_admission_metadata_and_complete_cascade_bind(valid_run):
    run_dir, manifest, history, best_id = valid_run
    rows = _copy_history(history)
    row = next(item for item in rows if item["id"] == best_id)
    row["metadata"].pop("archive_admission", None)
    cascade = row["evaluation"]["metadata"]["cascade_exit"]
    cascade["configured_stages_planned"] = 2
    cascade["configured_stages_run"] = 2

    binding = _bind(run_dir, manifest, rows, best_id)
    assert binding["best_program_id"] == best_id


@pytest.mark.parametrize("value", [0, 1, 0.0, 1.0, "true", "false", None])
def test_supplied_row_validity_must_be_the_true_boolean(valid_run, value):
    run_dir, manifest, history, best_id = valid_run
    rows = _copy_history(history)
    row = next(item for item in rows if item["id"] == best_id)
    row["is_valid"] = value

    with pytest.raises(ValidatorBoundaryBindingError) as caught:
        _bind(run_dir, manifest, rows, best_id)
    assert caught.value.reason == "best_invalid"


@pytest.mark.parametrize("value", [0, 1, 0.0, 1.0, "true", "false", None])
def test_supplied_admission_validity_must_be_the_true_boolean(valid_run, value):
    run_dir, manifest, history, best_id = valid_run
    rows = _copy_history(history)
    row = next(item for item in rows if item["id"] == best_id)
    row["metadata"]["archive_admission"]["evaluation_is_valid"] = value

    with pytest.raises(ValidatorBoundaryBindingError) as caught:
        _bind(run_dir, manifest, rows, best_id)
    assert caught.value.reason == "best_diagnostic_retained"


@pytest.mark.parametrize(
    "counts",
    [
        {"configured_stages_planned": 2},
        {"configured_stages_run": 2},
        {"configured_stages_planned": True, "configured_stages_run": 1},
        {"configured_stages_planned": 2, "configured_stages_run": False},
        {"configured_stages_planned": -1, "configured_stages_run": 0},
        {"configured_stages_planned": 2, "configured_stages_run": 1},
        {"configured_stages_planned": 1, "configured_stages_run": 2},
    ],
)
def test_supplied_cascade_counts_must_be_a_coherent_completed_pair(valid_run, counts):
    run_dir, manifest, history, best_id = valid_run
    rows = _copy_history(history)
    cascade = next(item for item in rows if item["id"] == best_id)["evaluation"][
        "metadata"
    ]["cascade_exit"]
    cascade.pop("configured_stages_planned", None)
    cascade.pop("configured_stages_run", None)
    cascade.update(counts)

    with pytest.raises(ValidatorBoundaryBindingError) as caught:
        _bind(run_dir, manifest, rows, best_id)
    assert caught.value.reason == "best_stage_not_run"


def test_oversized_integer_fitness_is_refused_as_best_invalid(valid_run):
    run_dir, manifest, history, best_id = valid_run
    rows = _copy_history(history)
    next(item for item in rows if item["id"] == best_id)["fitness"] = 10**10000

    with pytest.raises(ValidatorBoundaryBindingError) as caught:
        _bind(run_dir, manifest, rows, best_id)
    assert caught.value.reason == "best_invalid"
