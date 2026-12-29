"""Offline show drill-downs use the same saved records as the controller."""

import json
from pathlib import Path

from click.testing import CliRunner, Result
import pytest

from libreevolve.cli import cli
from libreevolve.core.config import Config
from libreevolve.core.database import ProgramDatabase
from libreevolve.core.evaluator import _validator_boundary_metadata
from libreevolve.core.loop import _runtime_artifact_pointers, evolve
from libreevolve.core.seed_policy import (
    ALPHAEVOLVE_STRICT,
    STRICT_SEED_REJECTION_REASON,
    STRICT_STOP_REASON,
    InitialProgramValidityWarning,
)
from libreevolve.population.program import Program
from libreevolve.problems.loader import load_problem
from tests.core.test_initial_program_validity import (
    _altered_math_problem,
    _assert_nothing_exported,
    _math_config,
    _rows_of,
    _run,
)
from tests.problems.test_seed_strict import _FakeLLM, _problem_dir


def _show(run: Path, *options: str) -> Result:
    return CliRunner().invoke(cli, ["show", str(run), *options])


@pytest.fixture
def db(tmp_path: Path) -> ProgramDatabase:
    return ProgramDatabase(
        Config(log_dir=str(tmp_path), problem_name="saved", n_islands=2, map_elites_bins=1),
        objective_schema={
            "metrics": [
                {"name": "speed", "primary": True, "direction": "maximize", "bounds": [0, 1]},
                {"name": "loss", "primary": False, "direction": "minimize", "bounds": [0, 10]},
            ],
            "primary_metric": "speed", "primary_bounds": [0, 1], "metric_count": 2,
        },
    )


@pytest.fixture
def saved(tmp_path: Path, db: ProgramDatabase) -> Path:
    evaluation_metadata = {"validator_boundary": _validator_boundary_metadata("host")}
    ancestors: list[str] = []
    for name, speed, loss in [("root", 0.6, 6), ("fast", 0.9, 7), ("precise", 0.4, 1)]:
        program = Program(
            id=name, code="raise AssertionError('must not run')", fitness=speed,
            generation=len(ancestors), parent_id=ancestors[-1] if ancestors else None,
            lineage=ancestors.copy(), evaluation={"is_valid": True, "metadata": evaluation_metadata},
            metrics={"speed": speed, "loss": loss},
            metadata={"normalized_metrics": {"speed": speed, "loss": (10 - loss) / 10},
                      "selection_score": speed},
        )
        db.admit(program)
        db.log(program)
        ancestors.append(name)
    for index, error in enumerate(["bad", "bad", "b", "c", "d", "e", "z"]):
        failed = Program(
            id=f"failed-{index}", parent_id=program.id, code="pass", fitness=0,
            generation=3, evaluation={"is_valid": False, "error": error, "metadata": evaluation_metadata},
        )
        db.log_failure(failed, program, "private mutation", None, db.admit(failed))
    db.update_manifest_runtime({
        "status": "completed", "stop_reason": "max_generations",
        "artifacts": _runtime_artifact_pointers(tmp_path / "saved"),
        "history": {"programs_logged": 3, "archive_state": db.archive_state_snapshot()},
    })
    return tmp_path / "saved"


OPTIONS = ("--metric-archive", "loss", "--lineage", "precise", "--failures")


def test_text_shows_current_cells_all_failure_buckets_and_non_best_chain(saved: Path) -> None:
    result = _show(saved, *OPTIONS)
    assert result.exit_code == 0, result.output
    assert "Metric archive: loss (2 cells; placement unverified)" in result.output
    assert "island=0 cell=(0, 0, 0) program=precise normalized=0.9" in result.output
    assert "island=1 cell=(0, 0, 0) program=fast normalized=0.3" in result.output
    assert "program=root normalized=" not in result.output
    assert "Parent chain:   root -> fast -> precise" in result.output
    assert "total=7; repeated_records=1" in result.output
    assert 'reason="invalid_evaluation" count=7' in result.output
    assert 'error="error" count=7' in result.output
    assert "private mutation" not in result.output


def test_json_is_opt_in_does_not_change_selection_or_include_source(saved: Path) -> None:
    default = _show(saved, "--json")
    assert default.exit_code == 0, default.output
    result = _show(saved, "--json", *OPTIONS)
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data.pop("lineage") == ["root", "fast", "precise"]
    assert data.pop("metric_archive") == {"metric": "loss", "placement_verified": False, "elites": [
        {"island_id": 0, "cell": [0, 0, 0], "program_id": "precise", "normalized_value": 0.9},
        {"island_id": 1, "cell": [0, 0, 0], "program_id": "fast", "normalized_value": 0.3},
    ]}
    assert data.pop("failures") == {
        "total": 7, "repeated_records": 1, "admission_reasons": {"invalid_evaluation": 7},
        "errors": {"error": 7},
    }
    assert data == json.loads(default.output)
    assert data["best"]["id"] == "fast"
    assert "private mutation" not in result.output and "must not run" not in result.output


@pytest.fixture
def rejected_only(tmp_path: Path, db: ProgramDatabase) -> Path:
    run = tmp_path / "saved"
    seed = Program(
        id="seed", code="raise AssertionError('rejected source')", generation=0, fitness=0,
        evaluation={
            "is_valid": False, "error": "seed failed",
            "metadata": {"validator_boundary": _validator_boundary_metadata("host")},
        },
    )
    admission = db.admit(seed)
    assert not admission["admitted"]
    db.log_seed_failure(seed, admission)
    db.log(seed)
    db.update_manifest_runtime({
        "status": "completed", "stop_reason": "no_valid_programs",
        "artifacts": _runtime_artifact_pointers(run),
        "history": {"programs_logged": 1, "archive_state": db.archive_state_snapshot()},
    })
    return run


def test_failures_without_a_winner_shows_counts_not_rejected_source(rejected_only: Path) -> None:
    default = _show(rejected_only)
    assert default.exit_code == 1 and "No archive-retained valid programs" in default.output
    result = _show(rejected_only, "--failures")
    assert result.exit_code == 0, result.output
    assert "no_valid_programs" in result.output
    assert "total=1; repeated_records=0" in result.output
    assert 'reason="invalid_evaluation" count=1' in result.output
    assert 'error="error" count=1' in result.output
    assert "none (no archive-retained valid programs)" in result.output
    assert "Best fitness" not in result.output and "rejected source" not in result.output


def test_failures_json_without_a_winner_has_no_best_even_with_full_source(rejected_only: Path) -> None:
    result = _show(rejected_only, "--failures", "--json", "--full-source")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["total_programs"] == 1 and "no_valid_programs" in data["run_status"]
    assert data["selection"] is None and data["best"] is None
    assert data["workspace"] is None and data["source"] is None
    assert data["failures"] == {
        "total": 1, "repeated_records": 0, "admission_reasons": {"invalid_evaluation": 1},
        "errors": {"error": 1},
    }
    assert "rejected source" not in result.output


@pytest.mark.parametrize("case", ["altered", "mixed"])
def test_strict_seed_failures_only_show_retained_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    run = tmp_path / "runs" / case
    if case == "altered":
        problem, _ = _altered_math_problem()
        llm = _FakeLLM()
        monkeypatch.setattr("libreevolve.core.loop.build_llm", lambda *args, **kwargs: llm)
        with pytest.warns(InitialProgramValidityWarning, match="seed_workspace_mutated"):
            assert evolve(problem, _math_config(tmp_path, case)) is None
        rejected_source = "return x * (x + 1)"
    else:
        problem = load_problem(_problem_dir(tmp_path, "x=1\n", "INVALID = True\nx=1\n"))
        with pytest.warns(InitialProgramValidityWarning, match="seed_evaluator_invalid"):
            llm, _, _ = _run(
                tmp_path, problem, case, initial_program_validity_policy=ALPHAEVOLVE_STRICT,
            )
        rejected_source = "INVALID = True"
    assert not llm.call_history
    rows = _rows_of(run, "history.jsonl")
    rejected = rows[-1]
    assert "archive_admission" not in rejected["metadata"]
    assert rejected_source in rejected["files"][rejected["primary_file"]]
    if case == "altered":
        assert rejected["evaluation"]["is_valid"] and rejected["fitness"] == 1.0

    for options in ((), ("--full-source",)):
        text = _show(run, "--failures", *options)
        summary = _show(run, "--failures", "--json", *options)
        for result in (text, summary):
            assert result.exit_code == 0, result.output
            assert rejected_source not in result.output
            assert STRICT_STOP_REASON in result.output
        assert f'reason="{STRICT_SEED_REJECTION_REASON}" count=1' in text.output
        data = json.loads(summary.output)
        assert data["failures"]["admission_reasons"] == {STRICT_SEED_REJECTION_REASON: 1}
        assert data["total_programs"] == len(rows)
        assert data["best_artifact_export"] is None
        if case == "altered":
            assert "none (no archive-retained valid programs)" in text.output
            assert data["selection"] is None and data["best"] is None
            assert data["workspace"] is None and data["source"] is None
        else:
            assert "archive-retained valid" in text.output and "x=1" in text.output
            assert data["selection"] == "archive-retained valid"
            assert data["best"]["id"] == rows[0]["id"]
            assert data["source"] == (rows[0]["files"] if options else None)
    # The inspection path used for recovery still requires a run winner.
    default = _show(run, "--full-source")
    assert default.exit_code == 1 and rejected_source not in default.output
    assert "mixed legacy/current" not in default.output
    _assert_nothing_exported(run)

    rejected["metadata"]["failure_record"]["archive_admission"]["program_id"] = "other"
    (run / "history.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    broken = _show(run, "--failures", "--json", "--full-source")
    assert broken.exit_code == 1 and "inconsistent strict seed rejection" in broken.output
    assert rejected_source not in broken.output


def test_metric_query_selects_named_overlay_and_rejects_unknown(saved: Path) -> None:
    result = _show(saved, "--metric-archive", "speed")
    assert result.exit_code == 0, result.output
    assert "program=root normalized=0.6" in result.output
    assert "program=precise normalized=" not in result.output
    unknown = _show(saved, "--metric-archive", "unknown")
    assert unknown.exit_code == 1 and "not recorded" in unknown.output
    invalid = _show(saved, "--metric-archive", "not a metric")
    assert invalid.exit_code == 1 and "Invalid metric name" in invalid.output


def test_metric_archive_cannot_promote_an_invalid_history_row(saved: Path) -> None:
    path = saved / "history.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    rows[-1]["evaluation"]["is_valid"] = False
    path.write_text("\n".join(map(json.dumps, rows)) + "\n", encoding="utf-8")
    result = _show(saved, "--metric-archive", "loss")
    assert result.exit_code == 1 and "does not match history.jsonl" in result.output


@pytest.mark.parametrize("field,value", [
    ("metric_value", True), ("metric_value", 0.2), ("program_id", "absent"), ("cell", [1, 0, 0]),
])
def test_inconsistent_saved_metric_projection_fails_cleanly(saved: Path, field: str, value: object) -> None:
    path = saved / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    islands = manifest["runtime"]["history"]["archive_state"]["archive_contents"]["islands"]
    archives = islands[0]["archive"]["metric_cell_archives"]
    next(row for row in archives if row["metric"] == "loss")["cells"][0][field] = value
    path.write_text(json.dumps(manifest), encoding="utf-8")
    result = _show(saved, "--metric-archive", "loss", "--json")
    assert result.exit_code == 1 and "Error:" in result.output
    assert "metric archive" in result.output.lower()


def _legacy(run: Path, root_parent: str | None = None) -> None:
    rows = [
        {"id": name, "parent_id": parent, "code": "pass", "fitness": 1, "generation": index}
        for index, (name, parent) in enumerate([("seed", root_parent), ("child", "seed")])
    ]
    (run / "history.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")


def test_legacy_history_missing_evidence_is_not_an_empty_archive_or_zero_failures(tmp_path: Path) -> None:
    _legacy(tmp_path)
    result = _show(tmp_path, "--json", "--lineage", "child", "--failures")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["selection"] == "legacy highest-fitness"
    assert json.loads(result.output)["lineage"] == ["seed", "child"]
    assert json.loads(result.output)["failures"] is None
    assert "unavailable" in _show(tmp_path, "--failures").output
    archive = _show(tmp_path, "--metric-archive", "speed")
    assert archive.exit_code == 1 and "No saved metric archive" in archive.output
    path = tmp_path / "failure_history.jsonl"
    path.write_text("", encoding="utf-8")
    assert json.loads(_show(tmp_path, "--json", "--failures").output)["failures"]["total"] == 0
    path.write_text("{}\n", encoding="utf-8")
    broken = _show(tmp_path, "--failures")
    assert broken.exit_code == 1 and "failure_history.jsonl" in broken.output


def test_unrelated_nested_failure_does_not_mask_mixed_history(tmp_path: Path) -> None:
    _legacy(tmp_path)
    rows = _rows_of(tmp_path, "history.jsonl")
    rows[0]["metadata"] = {"failure_record": {"archive_admission": {"admitted": False}}}
    rows[1]["metadata"] = {"archive_admission": {"admitted": False}}
    (tmp_path / "history.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    result = _show(tmp_path, "--failures")
    assert result.exit_code == 1 and "mixed legacy/current history schemas" in result.output


@pytest.mark.parametrize("parent,target,expected", [
    (None, "unknown", "No such lineage candidate"),
    ("missing", "child", "parent missing"),
    ("child", "child", "Cycle"),
])
def test_lineage_never_presents_a_broken_chain_as_complete(
    tmp_path: Path, parent: str | None, target: str, expected: str,
) -> None:
    _legacy(tmp_path, parent)
    result = _show(tmp_path, "--lineage", target)
    assert result.exit_code == 1 and expected in result.output


@pytest.mark.parametrize("options", [("--failures",), ("--failures", "--json"),
                                   ("--failures", "--json", "--full-source")])
def test_failure_labels_never_include_rejected_source(rejected_only: Path, options: tuple[str, ...]) -> None:
    path = rejected_only / "failure_history.jsonl"
    records = [json.loads(line) for line in path.read_text().splitlines()]
    records[0]["error"] = "Traceback: raise AssertionError('rejected source')"
    records[0]["admission_reason"] = "raise AssertionError('rejected source')"
    path.write_text("\n".join(map(json.dumps, records)) + "\n")
    result = _show(rejected_only, *options)
    assert result.exit_code == 0, result.output
    assert "rejected source" not in result.output
    assert "AssertionError" not in result.output
    assert "other" in result.output and "error" in result.output


def test_in_range_wrong_metric_cell_is_reported_unverified(saved: Path) -> None:
    path = saved / "manifest.json"
    manifest = json.loads(path.read_text())
    islands = manifest["runtime"]["history"]["archive_state"]["archive_contents"]["islands"]
    for island in islands:
        island["archive"]["bins"] = 2
    cells = next(row for row in islands[0]["archive"]["metric_cell_archives"]
                 if row["metric"] == "loss")["cells"]
    cells[0]["cell"] = [1, 0, 0]
    path.write_text(json.dumps(manifest))
    result = _show(saved, "--metric-archive", "loss")
    assert result.exit_code == 0, result.output
    assert "placement unverified" in result.output
    assert "cell=(1, 0, 0)" in result.output
    result = _show(saved, "--metric-archive", "loss", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["metric_archive"]["placement_verified"] is False
