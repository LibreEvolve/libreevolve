import json

import pytest

from libreevolve.tools.lineage_diff_export import (
    LineageExportError,
    build_export,
    render_json,
    render_markdown,
    write_export,
)


def row(pid, parent, generation, files, fitness=1.0, metrics=None):
    return {"id": pid, "parent_id": parent, "generation": generation,
            "files": files, "fitness": fitness, "metrics": metrics or {},
            "metadata": {}, "evaluation": {"is_valid": True}}


def saved(tmp_path, rows, winner="win"):
    (tmp_path / "history.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    manifest = {"runtime": {"best_artifact_export": {"status": "completed",
                "validator_boundary_binding": {"best_program_id": winner}}}}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


def test_branched_multifile_and_recorded_winner(tmp_path):
    rows = [row("seed", None, 0, {"a.py": "x = 1\n", "old.txt": "old\n"}, 1, {"speed": 2}),
            row("other", "seed", 1, {"a.py": "x = 99\n"}, 9),
            row("middle", "seed", 1, {"a.py": "x = 2\n", "new.txt": "new\n"}, 1, {"speed": 3}),
            row("win", "middle", 2, {"a.py": "x = 3\n", "new.txt": "new\n"}, 1, {"speed": 5})]
    report = build_export(saved(tmp_path, rows))
    assert report["lineage"] == ["seed", "middle", "win"]
    first, second = report["steps"]
    assert [f["path"] for f in first["files"]] == ["a.py", "new.txt", "old.txt"]
    assert [f["change"] for f in first["files"]] == ["modified", "added", "deleted"]
    assert "+x = 2" in first["files"][0]["diff"]
    assert "--- /dev/null" in first["files"][1]["diff"]
    assert "+++ /dev/null" in first["files"][2]["diff"]
    assert first["fitness_delta"] == 0
    assert second["metric_deltas"] == {"speed": 2}
    assert first["classification"]["edit_class"]
    assert render_json(report) == render_json(build_export(tmp_path))
    assert "x = 99" not in render_json(report)


@pytest.mark.parametrize("rows, winner, message", [
    ([row("win", "missing", 1, {"x.py": "a"})], "win", "missing ancestor"),
    ([row("win", "a", 1, {"x.py": "a"}), row("a", "win", 1, {"x.py": "b"})], "win", "cycle"),
    ([row("win", None, 0, {"x.py": "a"}), row("win", None, 0, {"x.py": "b"})], "win", "duplicate"),
    ([row("win", None, 1, {"x.py": "a"})], "win", "seed"),
    ([row("win", None, 0, {}) | {"files": None, "code": None}], "win", "source"),
    ([row("seed", None, 0, {"x.py": "a"})], "win", "missing ancestor"),
])
def test_rejects_bad_chain_without_output(tmp_path, rows, winner, message):
    run = tmp_path / "run"
    run.mkdir()
    saved(run, rows, winner)
    out = tmp_path / "private"
    with pytest.raises(LineageExportError, match=message):
        write_export(run, out)
    assert not out.exists()


def test_missing_winner_is_not_guessed(tmp_path):
    saved(tmp_path, [row("seed", None, 0, {"x.py": "a"})])
    (tmp_path / "manifest.json").write_text('{}', encoding="utf-8")
    with pytest.raises(LineageExportError, match="winner"):
        build_export(tmp_path)


def test_fences_and_no_trailing_newline(tmp_path):
    rows = [row("seed", None, 0, {"x.txt": "before"}),
            row("win", "seed", 1, {"x.txt": "```\n````\n"})]
    report = build_export(saved(tmp_path, rows))
    diff = report["steps"][0]["files"][0]["diff"]
    assert "\\ No newline at end of file" in diff
    md = render_markdown(report)
    assert "`````diff\n" in md
    assert "`````\n" in md


def test_output_is_new_and_does_not_modify_run(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    saved(run, [row("seed", None, 0, {"x.py": "x=1\n"}),
                row("win", "seed", 1, {"x.py": "x=2\n"})])
    out = tmp_path / "private"
    write_export(run, out)
    assert json.loads((out / "lineage_diff.json").read_text())["lineage"] == ["seed", "win"]
    assert (out / "lineage_diff.md").exists()
    with pytest.raises(LineageExportError, match="exists"):
        write_export(run, out)
    with pytest.raises(LineageExportError, match="outside"):
        write_export(run, run / "export")


def test_legacy_code_and_uncomparable_metrics(tmp_path):
    seed = row("seed", None, 0, {}, metrics={"known": 3, "bool": True, "missing": 1})
    seed.update(code="v = 1\n", primary_file="main.py")
    winner = row("win", "seed", 1, {"main.py": "v = 2\n"},
                 metrics={"known": 4, "bool": 2, "new": 5})
    step = build_export(saved(tmp_path, [seed, winner]))["steps"][0]
    assert step["metric_deltas"] == {"known": 1}
    assert step["classification"]["edit_class"] == "hyperparameter_tweak"


def test_conflicting_lineage_and_partial_sources_are_rejected(tmp_path):
    seed = row("seed", None, 0, {"main.py": "x=1\n"})
    winner = row("win", "seed", 1, {"main.py": "x=2\n"})
    winner["metadata"] = {"proposal_lineage": {"program_id": "another"}}
    saved(tmp_path, [seed, winner])
    with pytest.raises(LineageExportError, match="ambiguous"):
        build_export(tmp_path)
    winner["metadata"] = {}
    winner["primary_file"] = "missing.py"
    saved(tmp_path, [seed, winner])
    with pytest.raises(LineageExportError, match="source"):
        build_export(tmp_path)


def test_failed_write_removes_output(tmp_path, monkeypatch):
    run = tmp_path / "run"
    run.mkdir()
    saved(run, [row("seed", None, 0, {"x.py": "a\n"}),
                row("win", "seed", 1, {"x.py": "b\n"})])
    from pathlib import Path
    original = Path.write_text

    def fail_markdown(path, *args, **kwargs):
        if path.name == "lineage_diff.md":
            raise OSError("disk full")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_markdown)
    out = tmp_path / "private"
    with pytest.raises(OSError, match="disk full"):
        write_export(run, out)
    assert not out.exists()


def test_reversion_ignores_inspiration_and_does_not_execute(tmp_path):
    marker = tmp_path / "executed"
    code = f"open({str(marker)!r}, 'w').write('bad')\nx = 1\n"
    seed = row("seed", None, 0, {"x.py": code})
    middle = row("middle", "seed", 1, {"x.py": code.replace("x = 1", "x = 2")})
    winner = row("win", "middle", 2, {"x.py": code})
    winner["metadata"] = {"inspiration_ids": ["unrelated"]}
    report = build_export(saved(tmp_path, [seed, middle, winner]))
    assert report["steps"][1]["classification"]["edit_class"] == "reversion"
    assert not marker.exists()


def test_destination_creation_race_is_refused(tmp_path, monkeypatch):
    from pathlib import Path
    run = tmp_path / "run"
    run.mkdir()
    saved(run, [row("win", None, 0, {"x.py": "a"})])
    original = Path.mkdir
    out = tmp_path / "private"

    def race(path, *args, **kwargs):
        if path == out:
            original(path)
            (path / "existing").write_text("keep")
            raise FileExistsError("raced")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", race)
    with pytest.raises(LineageExportError, match="exists"):
        write_export(run, out)
    assert (out / "existing").read_text() == "keep"
