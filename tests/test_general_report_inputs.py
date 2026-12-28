import base64
import hashlib
import json

import pytest

from libreevolve.core.best_artifacts import BestArtifactExportStatusError, export_best_artifacts
from libreevolve.population.program import Program
from libreevolve.run_report import read_general_report_inputs


def save(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def make_run(tmp_path, *, static=False, primary="main.py"):
    run = tmp_path / "run"
    files = {primary: "value = 1\n", "nested/helper.txt": "hello\n"}
    static_files = ()
    if static:
        raw = b"\x00\xffbinary"
        static_files = ({"path": "data/input.bin", "kind": "binary", "bytes": len(raw),
                         "sha256": hashlib.sha256(raw).hexdigest(),
                         "content_b64": base64.b64encode(raw).decode()},)
    program = Program(id="seed", files=files, primary_file=primary, static_files=static_files)
    record = export_best_artifacts(program, run)
    assert record["status"] == "completed"
    row = {"id": "seed", "parent_id": None, "fitness": 1, "files": files,
           "primary_file": primary, "static_files": list(static_files),
           "metadata": {"candidate_type": "seed", "seed_index": 0}}
    manifest = {"runtime": {"status": "completed", "best_artifact_export": record},
                "problem": {"seed_sources": [{"seed_index": 0, "primary_file": primary}]}}
    save(run / "manifest.json", manifest)
    (run / "history.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    return run, manifest, row


@pytest.mark.parametrize("static,primary", [(False, "main.py"), (True, "main.py"), (False, "main.c")])
def test_reads_export(tmp_path, static, primary):
    run, _, _ = make_run(tmp_path, static=static, primary=primary)
    result = read_general_report_inputs(run)
    assert result.primary_file == primary
    assert result.files[primary] == b"value = 1\n"
    assert result.files["nested/helper.txt"] == b"hello\n"
    assert result.seed_index == 0 and result.best_program_id == "seed"
    if static:
        assert result.files["data/input.bin"] == b"\x00\xffbinary"


@pytest.mark.parametrize("change", ["secondary", "missing", "extra", "link", "root_link", "best_py", "tree", "count", "failed", "history", "primary", "seed", "duplicate", "static"])
def test_rejects_inconsistent_export(tmp_path, change):
    run, manifest, row = make_run(tmp_path, static=True)
    root = run / "best_workspace"
    if change == "secondary": (root / "nested/helper.txt").write_text("changed")
    elif change == "missing": (root / "nested/helper.txt").unlink()
    elif change == "extra": (root / "extra").write_text("extra")
    elif change == "link": (root / "link").symlink_to(root / "main.py")
    elif change == "root_link":
        root.rename(run / "other")
        root.symlink_to(run / "other", target_is_directory=True)
    elif change == "best_py": (run / "best.py").write_text("changed")
    elif change == "tree": manifest["runtime"]["best_artifact_export"]["paths"]["best_workspace"]["tree_hash"] = "0" * 64
    elif change == "count": manifest["runtime"]["best_artifact_export"]["paths"]["best_workspace"]["file_count"] = 99
    elif change == "failed": manifest["runtime"]["best_artifact_export"]["status"] = "failed"
    elif change == "history": row["files"]["nested/helper.txt"] = "changed"
    elif change == "primary": row["primary_file"] = "nested/helper.txt"
    elif change == "seed": manifest["problem"]["seed_sources"][0]["primary_file"] = "different.py"
    elif change == "static": row["static_files"][0]["sha256"] = "0" * 64
    save(run / "manifest.json", manifest)
    (run / "history.jsonl").write_text(json.dumps(row) + "\n" + (json.dumps(row) + "\n" if change == "duplicate" else ""), encoding="utf-8")
    with pytest.raises((ValueError, BestArtifactExportStatusError)):
        read_general_report_inputs(run)


def test_single_file_export(tmp_path):
    run = tmp_path / "run"
    program = Program(id="seed", files={"main.py": "pass\n"}, primary_file="main.py")
    record = export_best_artifacts(program, run)
    save(run / "manifest.json", {"runtime": {"status": "completed", "best_artifact_export": record}})
    row = {"id": "seed", "files": program.files, "primary_file": "main.py", "parent_id": None,
           "fitness": 0, "metadata": {"candidate_type": "seed", "seed_index": 0}}
    (run / "history.jsonl").write_text(json.dumps(row) + "\n")
    assert read_general_report_inputs(run).files == {"main.py": b"pass\n"}


def test_rehashed_secondary_still_conflicts_with_history(tmp_path):
    from libreevolve.export_verification import workspace_tree_hash

    run, manifest, _ = make_run(tmp_path)
    root = run / "best_workspace"
    (root / "nested/helper.txt").write_text("tampered")
    hashes = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in root.rglob("*") if p.is_file()}
    manifest["runtime"]["best_artifact_export"]["paths"]["best_workspace"]["tree_hash"] = workspace_tree_hash(hashes)
    save(run / "manifest.json", manifest)
    with pytest.raises(ValueError):
        read_general_report_inputs(run)


@pytest.mark.parametrize("change", ["seed_digest", "binding", "status", "history_link", "best_link"])
def test_rejects_other_provenance_conflicts(tmp_path, change):
    run, manifest, _ = make_run(tmp_path)
    if change == "seed_digest":
        manifest["problem"]["seed_sources"][0]["seed_sha256"] = "0" * 64
    elif change == "binding":
        manifest["runtime"]["best_artifact_export"]["validator_boundary_binding"] = {"best_program_id": "other"}
    elif change == "status":
        manifest["runtime"]["status"] = "aborted"
    elif change == "history_link":
        (run / "history.jsonl").rename(run / "history-copy")
        (run / "history.jsonl").symlink_to(run / "history-copy")
    else:
        (run / "best.py").unlink()
        (run / "best.py").symlink_to(run / "best_workspace/main.py")
    save(run / "manifest.json", manifest)
    with pytest.raises(ValueError):
        read_general_report_inputs(run)


def test_windows_compatibility_copy(tmp_path):
    run, manifest, _ = make_run(tmp_path)
    raw = b"value = 1\r\n"
    (run / "best.py").write_bytes(raw)
    record = manifest["runtime"]["best_artifact_export"]["paths"]["best.py"]
    record.update(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    save(run / "manifest.json", manifest)
    assert read_general_report_inputs(run).files["main.py"] == b"value = 1\n"


def test_refusal_does_not_change_run(tmp_path):
    run, _, _ = make_run(tmp_path)
    (run / "best_workspace/nested/helper.txt").write_text("tampered")
    before = {p.relative_to(run): p.read_bytes() for p in run.rglob("*") if p.is_file()}
    with pytest.raises(ValueError):
        read_general_report_inputs(run)
    assert {p.relative_to(run): p.read_bytes() for p in run.rglob("*") if p.is_file()} == before
