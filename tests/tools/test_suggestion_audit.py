import json
import random

import pytest

from libreevolve.core.database import _program_history_record
from libreevolve.core.loop import _workspace_sha256
from libreevolve.population.program import Program
from libreevolve.tools.suggestion_audit import sample_run


def event(pid, admitted, reason, valid):
    return {"program_id": pid, "admitted": admitted, "reason": reason,
            "evaluation_is_valid": valid}


def history(pid, admission, *, parent=None, code="x = 1\n"):
    program = Program(id=pid, code=code, fitness=1, generation=1,
                      parent_id=parent, evaluation={"is_valid": admission["evaluation_is_valid"]},
                      metadata={"archive_admission": admission})
    return _program_history_record(program)


def failure(pid, admission=None, *, parent=None):
    row = {"program_id": pid, "parent_id": parent, "generation": 1,
           "mutation_text": "", "mutation_sha256": "0" * 64,
           "changed_files": [], "file_deltas": []}
    if admission is not None:
        row.update(archive_admission=admission, admission_reason=admission["reason"],
                   is_valid=admission["evaluation_is_valid"])
    return row


def write_rows(path, rows):
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding="utf-8")


def test_sampling_groups_and_coverage(tmp_path):
    admitted = event("a", True, "elite_only", True)
    invalid = event("b", False, "invalid_evaluation", False)
    competition = event("c", False, "not_improving_cell", True)
    missing = event("d", False, "invalid_evaluation", False)
    records = [history("a", admitted), history("b", invalid), history("c", competition)]
    records[0]["metadata"]["evaluation_cache"] = {"workspace_sha256": _workspace_sha256(Program(id="a", code="x = 1\n", fitness=1).workspace())}
    write_rows(tmp_path / "history.jsonl", records)
    write_rows(tmp_path / "failure_history.jsonl", [failure("b", invalid), failure("c", competition), failure("d", missing), failure("e")])
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    random.seed(123)
    state = random.getstate()
    sample = sample_run(tmp_path, k=10, seed=4)
    assert random.getstate() == state
    assert [s.program_id for s in sample.admitted] == ["a"]
    assert [s.program_id for s in sample.rejected] == ["b"]
    assert sample.admitted[0].workspace.code == "x = 1\n"
    assert sample.coverage == {"history_records": 3, "failure_records": 4,
        "overlapping_records": 2, "admitted": 1, "rejected": 1,
        "archive_competition": 1, "generation_failure": 1,
        "missing_workspace": 1, "unclassified": 0, "sampled_admitted": 1, "sampled_rejected": 1}
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_determinism_and_bounds(tmp_path):
    write_rows(tmp_path / "history.jsonl", [history(f"p{i}", event(f"p{i}", True, "empty_cell", True)) for i in range(10)])
    a = sample_run(tmp_path, k=3, seed=13)
    b = sample_run(tmp_path, k=3, seed=13)
    assert [p.program_id for p in a.admitted] == [p.program_id for p in b.admitted]
    assert len(a.admitted) == 3
    assert len(sample_run(tmp_path, k=0, seed=13).admitted) == 0
    with pytest.raises(ValueError):
        sample_run(tmp_path, k=-1, seed=13)


@pytest.mark.parametrize("conflict", ["admission", "parent", "digest", "duplicate"])
def test_conflicting_records_fail(tmp_path, conflict):
    admission = event("a", False, "invalid_evaluation", False)
    row = history("a", admission)
    bad = failure("a", admission)
    if conflict == "admission":
        bad["archive_admission"] = event("a", True, "empty_cell", True)
        bad["admission_reason"] = "empty_cell"
        bad["is_valid"] = True
    if conflict == "parent":
        bad["parent_id"] = "other"
    if conflict == "digest":
        row["metadata"]["evaluation_cache"] = {"workspace_sha256": "0" * 64}
    write_rows(tmp_path / "history.jsonl", [row, row] if conflict == "duplicate" else [row])
    write_rows(tmp_path / "failure_history.jsonl", [bad])
    with pytest.raises(ValueError):
        sample_run(tmp_path, k=1, seed=1)


OBJECTIVES = {"metrics": [{"name": "score", "primary": True, "direction": "maximize", "bounds": [0.0, 1.0]}], "primary_metric": "score", "primary_bounds": [0.0, 1.0], "metric_count": 1}


def test_real_database_records_and_archive_competition(tmp_path):
    from libreevolve.core.config import Config
    from libreevolve.core.database import ProgramDatabase

    db = ProgramDatabase(Config(log_dir=str(tmp_path), problem_name="run", n_islands=1, map_elites_bins=1), objective_schema=OBJECTIVES)
    parent = Program(id="parent", code="x=1\n", fitness=1,
                     evaluation={"is_valid": True})
    db.admit(parent)
    db.log(parent)
    child = Program(id="child", parent_id="parent", generation=1, code="x=2\n",
                    fitness=0.5, evaluation={"is_valid": False})
    admission = db.admit(child)
    db.log(child)
    db.log_failure(child, parent, "mutation", None, admission)
    sampled = sample_run(tmp_path / "run", k=5, seed=2)
    assert {item.program_id for item in sampled.admitted} == {"parent"}
    assert {item.program_id for item in sampled.rejected} == {"child"}
    assert sampled.coverage["overlapping_records"] == 1


def test_failure_only_partial_run_and_missing_history(tmp_path):
    rejected = event("lost", False, "invalid_evaluation", False)
    write_rows(tmp_path / "failure_history.jsonl", [failure("lost", rejected)])
    sample = sample_run(tmp_path, k=2, seed=3)
    assert sample.coverage["missing_workspace"] == 1
    assert not sample.rejected


def test_real_elite_kept_when_cell_does_not_improve(tmp_path):
    from libreevolve.core.config import Config
    from libreevolve.core.database import ProgramDatabase

    db = ProgramDatabase(Config(log_dir=str(tmp_path), problem_name="run", n_islands=1, map_elites_bins=1), objective_schema=OBJECTIVES)
    first = Program(id="first", code="x=1\n", fitness=1, evaluation={"is_valid": True})
    second = Program(id="second", code="x=2\n", fitness=0.5, evaluation={"is_valid": True})
    db.admit(first)
    db.log(first)
    admission = db.admit(second)
    db.log(second)
    assert admission["cell_replacement_reason"] == "not_improving_cell"
    assert admission["admitted"] is True
    assert {item.program_id for item in sample_run(tmp_path / "run", k=5, seed=1).admitted} == {"first", "second"}


def test_seed_digest_evidence_checked(tmp_path):
    from libreevolve.core.config import Config
    from libreevolve.core.database import ProgramDatabase

    db = ProgramDatabase(Config(log_dir=str(tmp_path), problem_name="run", n_islands=1), objective_schema=OBJECTIVES)
    seed = Program(id="seed", code="x=1\n", fitness=0, evaluation={"is_valid": False})
    admission = db.admit(seed)
    db.log(seed)
    db.log_seed_failure(seed, admission)
    run = tmp_path / "run"
    assert sample_run(run, k=1, seed=2).rejected[0].program_id == "seed"
    path = run / "failure_history.jsonl"
    row = json.loads(path.read_text())
    row["seed_workspace"]["files"][0]["sha256"] = "0" * 64
    write_rows(path, [row])
    with pytest.raises(ValueError, match="digest"):
        sample_run(run, k=1, seed=2)


def test_malformed_and_absent_streams_refused_without_writes(tmp_path):
    with pytest.raises(ValueError):
        sample_run(tmp_path, k=1, seed=1)
    path = tmp_path / "history.jsonl"
    path.write_text('{"id": "a", "id": "b"}\n')
    before = path.read_bytes()
    with pytest.raises(ValueError):
        sample_run(tmp_path, k=1, seed=1)
    assert path.read_bytes() == before
