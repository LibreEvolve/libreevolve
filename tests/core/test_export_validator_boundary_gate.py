"""Exported best artifacts stay bound to the run's validator boundary (#658).

One scripted circle-packing run is made offline through the CLI ``run``
command: the provider replays one fixed hand-written program, so no model
request is made. Each test copies that run and edits the copy. Mismatch cases
check that ``export_best_artifacts`` (programmatic), ``export_best_artifact``
(verified export) and ``verify_export`` (independent check) each refuse with
a typed reason. Nothing here is a live-model result.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from libreevolve.core.best_artifacts import (
    BEST_ARTIFACT_VALIDATOR_BOUNDARY_REASONS,
    BestArtifactExportError,
    BestArtifactValidatorBoundaryError,
    best_artifact_validator_boundary_binding,
    export_best_artifacts,
)
from libreevolve.core.export_validator_boundary import (
    EXPORT_VALIDATOR_BOUNDARY_BINDING_SCHEMA,
    VALIDATOR_BOUNDARY_BINDING_REASONS,
    ValidatorBoundaryBindingError,
)
from libreevolve.export_verification import (
    ExportError,
    ExportVerificationFailure,
    export_best_artifact,
    sha256_file,
    verify_export,
)
from libreevolve.population.program import Program

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "libreevolve" / "problems" / "examples"


def _load_demo():
    spec = importlib.util.spec_from_file_location(
        "e2e_offline_demo_658", ROOT / "tools" / "e2e_offline_demo.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def base_run(tmp_path_factory):
    import libreevolve.cli as cli_module
    import libreevolve.core.loop as loop_module
    from libreevolve.problems.abstractions import problem_seed_workspace
    from libreevolve.problems.loader import load_problem

    demo = _load_demo()
    root = tmp_path_factory.mktemp("vb658")
    problem_dir = root / "problem"
    shutil.copytree(EXAMPLES / "circle_packing", problem_dir,
                    ignore=shutil.ignore_patterns("__pycache__", "runs"))
    reference = root / "reference"
    reference.mkdir()
    shutil.copyfile(problem_dir / "validate.py", reference / "verify.py")
    seed = problem_seed_workspace(load_problem(problem_dir), 0)
    provider = demo.ScriptedProvider([demo._improve_circle_packing(seed.files[seed.primary_file])])
    previous = os.getcwd()
    os.chdir(root)
    try:
        with patch.object(loop_module, "build_llm", return_value=provider), patch.object(
            cli_module, "_preflight_llm_backends_if_needed", lambda *_a, **_k: None
        ):
            cli_module.cli.main(
                ["run", str(problem_dir), "-g", "1", "--seed", "658", "--run-name", "cp"],
                prog_name="libreevolve", standalone_mode=False,
            )
    finally:
        os.chdir(previous)
    return {"run_dir": root / "runs" / "cp", "problem": problem_dir, "reference": reference}


@pytest.fixture
def ctx(base_run, tmp_path):
    run_dir = tmp_path / "run"
    shutil.copytree(base_run["run_dir"], run_dir)
    problem = tmp_path / "problem"
    shutil.copytree(base_run["problem"], problem)
    return {"run_dir": run_dir, "problem": problem, "reference": base_run["reference"],
            "tmp": tmp_path}


def _manifest(run_dir: Path) -> dict:
    return json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))


def _write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2), encoding="utf-8")


def _history(run_dir: Path) -> list[dict]:
    text = (run_dir / "history.jsonl").read_text(encoding="utf-8").replace("\r\n", "\n")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _write_history(run_dir: Path, rows: list[dict]) -> None:
    (run_dir / "history.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )


def _best_id(run_dir: Path) -> str:
    return _manifest(run_dir)["runtime"]["best_artifact_export"][
        "validator_boundary_binding"]["best_program_id"]


def _edit_best(run_dir: Path, edit) -> None:
    best_id = _best_id(run_dir)
    rows = _history(run_dir)
    for row in rows:
        if row["id"] == best_id:
            edit(row)
    _write_history(run_dir, rows)


def _program(row: dict, **overrides) -> Program:
    values = {
        "id": row["id"], "files": dict(row["files"]), "primary_file": row["primary_file"],
        "fitness": row["fitness"], "generation": row["generation"],
        "parent_id": row["parent_id"], "lineage": list(row["lineage"]),
    }
    values.update(overrides)
    return Program(**values)


def _best_program(run_dir: Path, **overrides) -> Program:
    best_id = _best_id(run_dir)
    (row,) = [row for row in _history(run_dir) if row["id"] == best_id]
    return _program(row, **overrides)


def _clear_best(run_dir: Path) -> None:
    (run_dir / "best.py").unlink()
    shutil.rmtree(run_dir / "best_workspace")


def _set_boundary_network(row: dict) -> None:
    row["evaluation"]["metadata"]["validator_boundary"]["network_policy"] = "deny"


def _invalidate(row: dict) -> None:
    row["evaluation"]["is_valid"] = False


def _not_admitted(row: dict) -> None:
    row["metadata"]["archive_admission"]["admitted"] = False


def _diagnostic_invalid(row: dict) -> None:
    row["metadata"]["archive_admission"]["evaluation_is_valid"] = False


def _validator_stage_dropped(row: dict) -> None:
    row["evaluation"]["stages"] = [
        stage for stage in row["evaluation"]["stages"] if stage["name"] == "syntax"
    ]


def _stage_failed(row: dict) -> None:
    row["evaluation"]["stages"][-1]["passed"] = False


def _configured_stage_skipped(row: dict) -> None:
    cascade = row["evaluation"]["metadata"]["cascade_exit"]
    cascade["configured_stages_planned"] = 2
    cascade["configured_stages_run"] = 1


def _boundary_never_crossed(row: dict) -> None:
    # A row the run-wide check classifies as pre-validator still cannot be best.
    metadata = row["evaluation"]["metadata"]
    del metadata["validator_boundary"]
    metadata["synthetic_metrics"] = {}


def _unpinned_validator(row: dict) -> None:
    row["evaluation"]["metadata"]["validate_path_hash"] = "0" * 64


MISMATCHES = [
    pytest.param(_set_boundary_network, "validator_boundary_inconsistent", id="tampered-boundary"),
    pytest.param(_invalidate, "best_invalid", id="invalid"),
    pytest.param(_not_admitted, "best_diagnostic_retained", id="not-admitted"),
    pytest.param(_diagnostic_invalid, "best_diagnostic_retained", id="diagnostic-invalid"),
    pytest.param(_validator_stage_dropped, "best_stage_not_run", id="validator-stage-missing"),
    pytest.param(_stage_failed, "best_stage_not_run", id="stage-failed"),
    pytest.param(_configured_stage_skipped, "best_stage_not_run", id="configured-stage-skipped"),
    pytest.param(_boundary_never_crossed, "best_validator_boundary_missing", id="no-boundary"),
    pytest.param(_unpinned_validator, "validator_hash_mismatch", id="unpinned-validator"),
]


# -- valid run -----------------------------------------------------------------


def test_valid_run_records_binding_exports_and_verifies(ctx):
    run_dir = ctx["run_dir"]
    record = _manifest(run_dir)["runtime"]["best_artifact_export"]
    binding = record["validator_boundary_binding"]
    assert record["status"] == "completed"
    assert binding["schema"] == EXPORT_VALIDATOR_BOUNDARY_BINDING_SCHEMA
    assert binding["validator_boundary_verified"] is True
    assert binding["validator"]["relative_path"] == "validate.py"
    assert binding["validator"]["sha256"] == sha256_file(ctx["problem"] / "validate.py")
    assert binding["result"]["stages"] == ["syntax", "validate"]

    # The programmatic re-export binds identically and rewrites identical bytes.
    before = {path.name: path.read_bytes() for path in (run_dir / "best_workspace").iterdir()}
    again = export_best_artifacts(_best_program(run_dir), run_dir)
    assert again["status"] == "completed"
    assert again["validator_boundary_binding"] == binding
    assert {key: value for key, value in again.items() if key != "validator_boundary_binding"} == {
        key: value for key, value in record.items() if key != "validator_boundary_binding"
    }
    assert {p.name: p.read_bytes() for p in (run_dir / "best_workspace").iterdir()} == before

    export_dir = ctx["tmp"] / "export"
    result = export_best_artifact(run_dir, export_dir)
    assert result.manifest["validator_boundary_binding"] == binding
    receipt = verify_export(export_dir, ctx["problem"], ctx["reference"], entrypoint="solve")
    assert receipt["status"] == "passed", receipt["detail"]
    assert "validator_boundary" in [check["check"] for check in receipt["checks"]]
    assert receipt["validator_boundary"]["verified"] is True
    assert receipt["validator_boundary"]["problem_validator_checked"] is True


def test_bare_directory_without_a_run_manifest_has_no_boundary_to_bind(ctx):
    program = _best_program(ctx["run_dir"])
    assert best_artifact_validator_boundary_binding(program, ctx["tmp"] / "bare") is None
    record = export_best_artifacts(program, ctx["tmp"] / "bare")
    assert record["status"] == "completed"
    assert "validator_boundary_binding" not in record


def test_result_hash_ignores_measured_durations_and_captured_output(ctx):
    run_dir = ctx["run_dir"]
    binding = _manifest(run_dir)["runtime"]["best_artifact_export"]["validator_boundary_binding"]

    def remeasure(row: dict) -> None:
        row["evaluation"]["elapsed_sec"] = 123.0
        row["evaluation"]["stderr"] = "timing noise"
        for stage in row["evaluation"]["stages"]:
            stage["elapsed_sec"] = 9.0

    _edit_best(run_dir, remeasure)
    assert best_artifact_validator_boundary_binding(_best_program(run_dir), run_dir) == binding


def test_reason_vocabularies_agree():
    assert BEST_ARTIFACT_VALIDATOR_BOUNDARY_REASONS == VALIDATOR_BOUNDARY_BINDING_REASONS
    error = BestArtifactValidatorBoundaryError("best_invalid", "x")
    assert isinstance(error, BestArtifactExportError)
    assert error.to_manifest_record()["reason"] == "best_invalid"
    with pytest.raises(ValueError):
        BestArtifactValidatorBoundaryError("made_up", "x")
    with pytest.raises(ValueError):
        ValidatorBoundaryBindingError("made_up", "x")


# -- programmatic export refusals ----------------------------------------------


@pytest.mark.parametrize("edit, reason", MISMATCHES)
def test_programmatic_export_refuses_mismatch_and_writes_nothing(ctx, edit, reason):
    run_dir = ctx["run_dir"]
    program = _best_program(run_dir)
    _edit_best(run_dir, edit)
    _clear_best(run_dir)

    with pytest.raises(BestArtifactValidatorBoundaryError) as caught:
        best_artifact_validator_boundary_binding(program, run_dir)
    assert caught.value.reason == reason

    record = export_best_artifacts(program, run_dir)
    assert record["status"] == "failed"
    assert record["reason"] == reason
    assert record["error_type"] == "BestArtifactValidatorBoundaryError"
    assert "validator_boundary_binding" not in record
    assert not (run_dir / "best.py").exists()
    assert not (run_dir / "best_workspace").exists()


def test_programmatic_export_refuses_program_missing_from_history(ctx):
    run_dir = ctx["run_dir"]
    program = _best_program(run_dir, id="candidate-not-in-history", parent_id=None, lineage=[])
    record = export_best_artifacts(program, run_dir)
    assert (record["status"], record["reason"]) == ("failed", "best_not_in_history")


def test_programmatic_export_refuses_program_that_differs_from_its_history_row(ctx):
    run_dir = ctx["run_dir"]
    best = _best_program(run_dir)
    files = {path: text + "\n# edited\n" for path, text in best.files.items()}
    record = export_best_artifacts(_best_program(run_dir, files=files), run_dir)
    assert (record["status"], record["reason"]) == ("failed", "best_result_mismatch")


def test_programmatic_export_refuses_unreadable_run_records(ctx):
    run_dir = ctx["run_dir"]
    program = _best_program(run_dir)
    (run_dir / "history.jsonl").write_text("{not json\n", encoding="utf-8")
    record = export_best_artifacts(program, run_dir)
    assert (record["status"], record["reason"]) == ("failed", "validator_boundary_inconsistent")


def test_programmatic_export_refuses_changed_manifest_policy(ctx):
    run_dir = ctx["run_dir"]
    manifest = _manifest(run_dir)
    manifest["policies"]["validator_execution"]["network_policy"] = "deny"
    _write_json(run_dir / "manifest.json", manifest)
    record = export_best_artifacts(_best_program(run_dir), run_dir)
    assert (record["status"], record["reason"]) == ("failed", "validator_boundary_inconsistent")


# -- verified export refusals --------------------------------------------------


@pytest.mark.parametrize("edit, reason", MISMATCHES)
def test_verified_export_refuses_mismatch(ctx, edit, reason):
    _edit_best(ctx["run_dir"], edit)
    destination = ctx["tmp"] / "export"
    with pytest.raises(ExportError) as caught:
        export_best_artifact(ctx["run_dir"], destination)
    assert caught.value.reason == reason
    assert not destination.exists()


def test_verified_export_refuses_binding_that_drifted_since_the_run(ctx):
    def touch(row: dict) -> None:
        row["evaluation"]["stages"][0]["score"] = 0.5

    _edit_best(ctx["run_dir"], touch)
    with pytest.raises(ExportError) as caught:
        export_best_artifact(ctx["run_dir"], ctx["tmp"] / "export")
    assert caught.value.reason == "validator_boundary_binding_mismatch"


# -- independent verification --------------------------------------------------


@pytest.fixture
def exported(ctx):
    export_dir = ctx["tmp"] / "export"
    export_best_artifact(ctx["run_dir"], export_dir)
    return export_dir


def _verify(ctx: dict, export_dir: Path) -> dict:
    return verify_export(export_dir, ctx["problem"], ctx["reference"], entrypoint="solve")


def _edit_export_manifest(export_dir: Path, edit) -> None:
    path = export_dir / "export_manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    edit(manifest)
    _write_json(path, manifest)


def _rewrite_run_record(export_dir: Path, name: str, edit) -> None:
    """Edit a copied run record and re-digest it, so the boundary check is reached."""
    path = export_dir / "run" / name
    if name == "manifest.json":
        value = json.loads(path.read_text(encoding="utf-8"))
        edit(value)
        _write_json(path, value)
    else:
        rows = _history(export_dir / "run")
        edit(rows)
        _write_history(export_dir / "run", rows)
    key = "run_manifest_sha256" if name == "manifest.json" else "run_history_sha256"
    _edit_export_manifest(export_dir, lambda manifest: manifest.__setitem__(key, sha256_file(path)))


def _assert_boundary_failure(receipt: dict, fragment: str) -> None:
    assert receipt["status"] == "failed"
    assert receipt["reason"] == ExportVerificationFailure.VALIDATOR_BOUNDARY_MISMATCH.value
    assert fragment in receipt["detail"]
    assert receipt["reference"] is None  # refused before any candidate code ran


@pytest.mark.parametrize("field", ["evaluator_bundle_sha256", "validator_execution_policy_sha256"])
def test_tampered_binding_hash_in_export_manifest_fails_verification(ctx, exported, field):
    _edit_export_manifest(
        exported, lambda manifest: manifest["validator_boundary_binding"].__setitem__(field, "0" * 64)
    )
    _assert_boundary_failure(_verify(ctx, exported), "validator_boundary_binding_mismatch")


def test_tampered_validator_hash_in_export_manifest_fails_verification(ctx, exported):
    _edit_export_manifest(
        exported,
        lambda manifest: manifest["validator_boundary_binding"]["validator"].__setitem__(
            "sha256", "0" * 64),
    )
    _assert_boundary_failure(_verify(ctx, exported), "validator_boundary_binding_mismatch")


def test_missing_binding_fails_verification(ctx, exported):
    _edit_export_manifest(exported, lambda manifest: manifest.pop("validator_boundary_binding"))
    _assert_boundary_failure(_verify(ctx, exported), "no binding")


def test_redigested_run_manifest_with_changed_validator_hash_fails(ctx, exported):
    def retarget(manifest: dict) -> None:
        manifest["problem"]["evaluator_sources"][0]["sha256"] = "1" * 64

    _rewrite_run_record(exported, "manifest.json", retarget)
    _assert_boundary_failure(_verify(ctx, exported), "validator_boundary_binding_mismatch")


def test_redigested_history_with_tampered_boundary_fails(ctx, exported):
    def tamper(rows: list[dict]) -> None:
        for row in rows:
            _set_boundary_network(row)

    _rewrite_run_record(exported, "history.jsonl", tamper)
    _assert_boundary_failure(_verify(ctx, exported), "validator_boundary_inconsistent")


def test_validator_changed_in_problem_directory_since_the_run_fails(ctx, exported):
    with (ctx["problem"] / "validate.py").open("a", encoding="utf-8") as stream:
        stream.write("\n# changed after the run\n")
    _assert_boundary_failure(_verify(ctx, exported), "validator_hash_mismatch")


# -- strict seed stop (#705) is unchanged ----------------------------------------


def test_strict_stop_exports_nothing_and_cannot_be_exported(tmp_path):
    import libreevolve.core.loop as loop_module
    from libreevolve.core.config import Config
    from libreevolve.core.loop import evolve
    from libreevolve.core.seed_policy import (
        ALPHAEVOLVE_STRICT,
        InitialProgramValidityWarning,
    )
    from libreevolve.problems.loader import load_problem
    from tests.problems.test_seed_strict import _FakeLLM, _problem_dir

    problem = load_problem(_problem_dir(tmp_path, "x=1\n", "INVALID = True\nx=1\n"))
    config = Config(
        max_generations=1, mutation_mode="diff", log_dir=str(tmp_path / "runs"),
        problem_name="strict", initial_program_validity_policy=ALPHAEVOLVE_STRICT,
    )
    with patch.object(loop_module, "build_llm", return_value=_FakeLLM()):
        with pytest.warns(InitialProgramValidityWarning):
            assert evolve(problem, config) is None
    run_dir = tmp_path / "runs" / "strict"
    runtime = _manifest(run_dir)["runtime"]
    assert "best_artifact_export" not in runtime
    assert runtime["initial_program_validity"]["best_program_exported"] is False
    assert not (run_dir / "best.py").exists()
    assert not (run_dir / "best_workspace").exists()
    with pytest.raises(ExportError) as caught:
        export_best_artifact(run_dir, tmp_path / "export")
    assert caught.value.reason in {"run_unreadable", "run_not_completed"}
    assert not (tmp_path / "export").exists()
