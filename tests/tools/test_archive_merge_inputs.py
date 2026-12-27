from __future__ import annotations

import json
from pathlib import Path

import pytest

from libreevolve.core.config import Config
from libreevolve.core.database import ProgramDatabase
from libreevolve.core.evaluator import _evaluator_source_record
from libreevolve.core.provenance import problem_provenance
from libreevolve.population.program import Program
from libreevolve.problems.abstractions import workspace_sha256
from libreevolve.tools.archive_merge import ArchiveMergeInputError, load_archive_merge_inputs

SCHEMA = {"metrics": [{"name": "score", "direction": "maximize", "primary": True, "bounds": [0.0, 1.0]}], "primary_metric": "score", "primary_bounds": [0.0, 1.0], "metric_count": 1}


def make_run(tmp_path, run_id, *, support="shared", local_id="same", score=0.5):
    problem = tmp_path / "problem"
    problem.mkdir(exist_ok=True)
    (problem / "validate.py").write_text("# evaluator\n")
    config = Config(log_dir=str(tmp_path / run_id), problem_name="example", run_id=run_id, n_islands=1)
    db = ProgramDatabase(config, objective_schema=SCHEMA, evaluator_sources=[_evaluator_source_record(problem / "validate.py", problem, role="validator")], run_provenance={"problem": problem_provenance(problem)})
    program = Program(id=local_id, code="x = 1\n", files={"main.py": "x = 1\n", "support.txt": support}, fitness=score, metrics={"score": score}, evaluation={"is_valid": True})
    program.metadata["evaluation_cache"] = {"workspace_sha256": workspace_sha256(program.workspace()), "evaluator_contract_sha256": "b" * 64}
    db.admit(program)
    db.log(program)
    db.update_manifest_runtime({"status": "completed", "history": {"programs_logged": 1, "archive_state": db.archive_state_snapshot(), "archive_admission_stream_commitment": db.admission_stream_commitment()}})
    return Path(config.log_dir) / config.problem_name


def edit_json(path, edit):
    data = json.loads(path.read_text())
    edit(data)
    path.write_text(json.dumps(data))


def test_groups_duplicate_workspaces_and_keeps_run_local_ids(tmp_path):
    a = make_run(tmp_path, "a")
    b = make_run(tmp_path, "b")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    result = load_archive_merge_inputs([a, b])
    assert len(result.groups) == 1
    assert {(x.source_run_id, x.source_program_id) for x in result.groups[0].sources} == {("a", "same"), ("b", "same")}
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


def test_changed_support_file_creates_separate_group(tmp_path):
    result = load_archive_merge_inputs([make_run(tmp_path, "a"), make_run(tmp_path, "b", support="different")])
    assert len(result.groups) == 2


@pytest.mark.parametrize("mutation", ["history_truncated", "support_tampered", "direction", "incomplete", "no_digest", "duplicate_id", "contract", "count", "missing_commitment", "same_run", "code_conflict", "events_truncated", "archive_settings", "problem", "bad_contract", "orphan"])
def test_refuses_invalid_evidence_without_writes(tmp_path, mutation):
    a = make_run(tmp_path, "a")
    b = make_run(tmp_path, "b")
    manifest = b / "manifest.json"
    history = b / "history.jsonl"
    if mutation == "history_truncated":
        history.write_text("")
    elif mutation == "support_tampered":
        edit_json(history, lambda x: x["files"].update({"support.txt": "altered"}))
    elif mutation == "direction":
        edit_json(manifest, lambda x: x["problem"]["objective_schema"]["metrics"][0].update({"direction": "minimize"}))
    elif mutation == "incomplete":
        edit_json(manifest, lambda x: x["runtime"].update({"status": "aborted"}))
    elif mutation == "no_digest":
        edit_json(history, lambda x: x["metadata"].pop("evaluation_cache"))
    elif mutation == "duplicate_id":
        history.write_text(history.read_text() * 2)
    elif mutation == "contract":
        edit_json(manifest, lambda x: x["problem"]["evaluator_sources"][0].update({"sha256": "c" * 64}))
    elif mutation == "count":
        edit_json(manifest, lambda x: x["runtime"]["history"].update({"programs_logged": 2}))
    elif mutation == "missing_commitment":
        edit_json(manifest, lambda x: x["runtime"]["history"].pop("archive_admission_stream_commitment"))
    elif mutation == "same_run":
        edit_json(manifest, lambda x: x["config"].update({"run_id": "a"}))
    elif mutation == "events_truncated":
        (b / "archive_events.jsonl").write_text("")
    elif mutation == "archive_settings":
        edit_json(manifest, lambda x: x["config"].update({"map_elites_bins": 3}))
    elif mutation == "problem":
        edit_json(manifest, lambda x: x["config"].update({"problem_name": "other"}))
    elif mutation == "bad_contract":
        edit_json(history, lambda x: x["metadata"]["evaluation_cache"].update({"evaluator_contract_sha256": "d" * 64}))
    elif mutation == "orphan":
        edit_json(history, lambda x: x.update({"id": "orphan"}))
    elif mutation == "code_conflict":
        edit_json(history, lambda x: x.update({"code": "bad"}))
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    with pytest.raises((ArchiveMergeInputError, ValueError)):
        load_archive_merge_inputs([a, b])
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


def test_requires_distinct_input_paths(tmp_path):
    a = make_run(tmp_path, "a")
    with pytest.raises((ArchiveMergeInputError, ValueError)):
        load_archive_merge_inputs([a, a])


def test_refuses_altered_retained_workspace(tmp_path):
    from libreevolve.core.archive_event_replay import load_history_program_snapshots
    from libreevolve.core.workspace_retention import store_candidate_workspace

    a, b = make_run(tmp_path, "a"), make_run(tmp_path, "b")
    program = load_history_program_snapshots(b / "history.jsonl")["same"]
    store_candidate_workspace(b, program)
    assert len(load_archive_merge_inputs([a, b]).groups) == 1
    next((b / "candidate_workspaces" / "same").rglob("support.txt")).write_text("tampered")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    with pytest.raises(ValueError):
        load_archive_merge_inputs([a, b])
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
