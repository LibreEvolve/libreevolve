import json
from dataclasses import asdict

import pytest

from libreevolve.core.candidate import CandidateWorkspace, DEFAULT_MAX_CANDIDATE_FILE_CHARS
from libreevolve.tools.warm_start import load_warm_start_candidates


def row(program_id, score, files=None, **extra):
    return {"id": program_id, "fitness": score, "files": files or {"main.py": program_id},
            "primary_file": "main.py", "evaluation": {"is_valid": True}, **extra}


def write(run, rows):
    run.mkdir(exist_ok=True)
    (run / "history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_round_trip_ranking_dedup_and_clean_handoff(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    files = {"main.py": "from pkg import x\n", "pkg/x.py": "x = 1\n"}
    write(a, [row("z", 3, files, metrics={"secret": 123}, metadata={"held_out": "secret"}),
              row("a", 2), row("bad", 99, evaluation={"is_valid": False})])
    write(b, [row("better", 4, files), row("b", 2)])
    result = load_warm_start_candidates([b, a], top_k=3)
    assert [x.source_program_id for x in result] == ["better", "a", "b"]
    assert result[0].source_run == str(b)
    assert result[0].workspace.to_dict() == CandidateWorkspace(files, "main.py").to_dict()
    assert set(asdict(result[0])) == {"workspace", "source_run", "source_program_id"}
    assert [x.source_program_id for x in load_warm_start_candidates([a, b], 3)] == ["better", "a", "b"]


@pytest.mark.parametrize("value", [0, -1, True, 1.1, "1", None])
def test_bad_top_k(tmp_path, value):
    with pytest.raises(ValueError):
        load_warm_start_candidates([tmp_path], value)


def test_invalid_records_skipped_and_legacy_code_supported(tmp_path):
    run = tmp_path / "run"
    rows = [row("nan", float("nan")), row("bool", True), row("no-valid", 100, evaluation={}),
            row("path", 20, {"../x": "x"}), row("large", 20, {"main.py": "x" * (DEFAULT_MAX_CANDIDATE_FILE_CHARS + 1)}),
            row("collision", 20, {"main.py": "x", "p": "x", "p/x": "x"}),
            {"id": "legacy", "fitness": 1, "code": "x=1", "evaluation": {"is_valid": True}}]
    write(run, rows)
    with (run / "history.jsonl").open("a") as f:
        f.write('{bad json}\n[]\n')
    result = load_warm_start_candidates([run])
    assert [x.source_program_id for x in result] == ["legacy"]
    assert result[0].workspace.code == "x=1"


def test_linked_paths_are_refused(tmp_path):
    run = tmp_path / "run"
    write(run, [row("a", 1)])
    link = tmp_path / "link"
    link.symlink_to(run, target_is_directory=True)
    with pytest.raises(ValueError):
        load_warm_start_candidates([link])
    (run / "history.jsonl").unlink()
    (run / "history.jsonl").symlink_to(tmp_path / "outside")
    with pytest.raises(ValueError):
        load_warm_start_candidates([run])


def test_bounded_history_and_unavailable_static_rejected(tmp_path, monkeypatch):
    import libreevolve.tools.warm_start as warm
    run = tmp_path / "run"
    write(run, [row("a", 1)])
    monkeypatch.setattr(warm, "MAX_HISTORY_BYTES", 10)
    with pytest.raises(ValueError):
        load_warm_start_candidates([run])
    monkeypatch.setattr(warm, "MAX_HISTORY_BYTES", 100000)
    write(run, [row("a", 1, static_files=[{"path": "x", "source_copy_path": "elsewhere"}])])
    assert load_warm_start_candidates([run]) == []


def test_saved_program_round_trip_with_embedded_binary(tmp_path):
    from libreevolve.core.config import Config
    from libreevolve.core.database import ProgramDatabase
    from libreevolve.population.program import Program

    workspace = CandidateWorkspace({"main.py": "x = 1\n", "pkg/data.bin": b"\x00\xff"})
    schema = {"metrics": [{"name": "score", "direction": "maximize", "primary": True,
                           "bounds": [0.0, 1.0]}], "primary_metric": "score",
              "primary_bounds": [0.0, 1.0], "metric_count": 1}
    database = ProgramDatabase(Config(log_dir=str(tmp_path), problem_name="source"),
                               objective_schema=schema)
    database.log(Program(id="saved", files=workspace.files, static_files=workspace.static_files,
                         fitness=0.7, evaluation={"is_valid": True, "held_out": "secret"}))
    run = tmp_path / "source"
    before = {p.name: p.read_bytes() for p in run.iterdir() if p.is_file()}
    result = load_warm_start_candidates([run])
    assert len(result) == 1
    assert result[0].workspace.files == workspace.files
    assert result[0].workspace.static_files[0]["content_b64"] == workspace.static_files[0]["content_b64"]
    assert {p.name: p.read_bytes() for p in run.iterdir() if p.is_file()} == before


def test_record_size_limit_and_duplicate_json_keys(tmp_path, monkeypatch):
    import libreevolve.tools.warm_start as warm

    run = tmp_path / "run"
    write(run, [row("a", 1)])
    monkeypatch.setattr(warm, "MAX_RECORD_BYTES", 10)
    with pytest.raises(ValueError):
        load_warm_start_candidates([run])
    monkeypatch.setattr(warm, "MAX_RECORD_BYTES", 10000)
    (run / "history.jsonl").write_text('{"id":"a","id":"b","fitness":1,"evaluation":{"is_valid":true},"code":"x"}\n')
    assert load_warm_start_candidates([run]) == []
