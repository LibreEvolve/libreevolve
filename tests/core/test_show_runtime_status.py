import json

import pytest
from click.testing import CliRunner

from libreevolve.cli import cli
from libreevolve.core.database import _validator_execution_policy
from libreevolve.core.evaluator import _validator_boundary_metadata
from libreevolve.core.run_inspection import RunInspectionError, inspect_run


ERROR = "Malformed manifest.json: runtime.status must be 'completed' or 'aborted'"
MARKER = "synthetic_private_marker"


@pytest.fixture
def run_dir(tmp_path):
    history = {
        "id": "program-1", "fitness": 1.0, "generation": 0, "code": "pass",
        "evaluation": {"metadata": {"validator_boundary": _validator_boundary_metadata("deny")}},
    }
    (tmp_path / "history.jsonl").write_text(json.dumps(history) + "\n", encoding="utf-8")
    return tmp_path


def write_manifest(run_dir, manifest):
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


@pytest.mark.parametrize("status", [[], [MARKER], {}, {"value": MARKER}, None, True, 42, MARKER])
def test_malformed_status_uses_inspection_error_and_concise_cli_error(run_dir, status):
    write_manifest(run_dir, {"runtime": {"status": status, "stop_reason": "done"}})

    with pytest.raises(RunInspectionError) as exc:
        inspect_run(run_dir)
    assert str(exc.value) == ERROR

    for options in ([], ["--json"]):
        result = CliRunner().invoke(cli, ["show", *options, str(run_dir)])
        assert result.exit_code == 1
        assert result.output == f"Error: {ERROR}\n"
        assert "Traceback" not in result.output
        assert MARKER not in result.output


@pytest.mark.parametrize(
    ("manifest", "expected"),
    [
        ({"runtime": {"status": "completed", "stop_reason": "done", "history": {"programs_logged": 1}}}, "completed (stop_reason: done)"),
        ({"runtime": {"status": "aborted", "stop_reason": "aborted", "history": {"programs_logged": 1}}}, "aborted best-so-far (stop_reason: aborted)"),
        ({}, "partial best-so-far (manifest runtime missing)"),
        (None, "legacy history-only (manifest.json missing)"),
    ],
)
def test_valid_and_missing_runtime_presentation(run_dir, manifest, expected):
    if manifest is not None:
        if "runtime" in manifest:
            manifest["policies"] = {"validator_execution": _validator_execution_policy("deny")}
        write_manifest(run_dir, manifest)

    inspection = inspect_run(run_dir)
    assert inspection.runtime_status == expected
    assert inspection.selection == "legacy highest-fitness"

    runner = CliRunner()
    result = runner.invoke(cli, ["show", str(run_dir)])
    assert result.exit_code == 0, result.output
    assert f"Run status:     {expected}" in result.output
    result = runner.invoke(cli, ["show", "--json", str(run_dir)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["run_status"] == expected
