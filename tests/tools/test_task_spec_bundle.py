import hashlib
import shutil
from pathlib import Path

import pytest

from libreevolve.tools.task_spec_bundle import InventoryError, collect_inventory


EXAMPLES = Path(__file__).resolve().parents[2] / "libreevolve/problems/examples"


@pytest.fixture
def problem(tmp_path):
    source = EXAMPLES / "workspace_math"
    dest = tmp_path / "problem"
    shutil.copytree(source, dest)
    return dest


def test_examples_and_relocation(problem, tmp_path):
    other = tmp_path / "relocated"
    shutil.copytree(problem, other)
    inventory = collect_inventory(problem)
    assert inventory == collect_inventory(other)
    assert list(inventory) == sorted(inventory)
    for name in ("task_description.txt", "metrics.yaml", "validate.py",
                 "initial_programs/seed_policy.yaml",
                 "initial_programs/baseline/assets/offset.bin",
                 "source_setup/fixture_lib_v1/MANIFEST.md", "codebase_integration.yaml"):
        assert inventory[name] == hashlib.sha256((problem / name).read_bytes()).hexdigest()
    assert collect_inventory(EXAMPLES / "bin_packing")


@pytest.mark.parametrize("name", ["metrics.yaml", "initial_programs/baseline/assets/offset.bin"])
def test_exact_byte_changes(problem, name):
    before = collect_inventory(problem)
    with (problem / name).open("ab") as stream:
        stream.write(b"\x00\xff")
    after = collect_inventory(problem)
    assert before[name] != after[name]
    assert {key for key in before if before[key] != after[key]} == {name}


def test_optional_additions_and_nested_deletion(problem):
    before = collect_inventory(problem)
    (problem / "config.yaml").write_text("setting: true\n")
    (problem / "context").mkdir()
    (problem / "context" / "note.txt").write_text("context")
    (problem / "initial_programs/baseline/pkg/helpers.py").unlink()
    after = collect_inventory(problem)
    assert set(after) - set(before) == {"config.yaml", "context/note.txt"}
    assert set(before) - set(after) == {"initial_programs/baseline/pkg/helpers.py"}


def test_excluded_trees_and_locks(problem):
    before = collect_inventory(problem)
    for name in ("held_out", "runs", "__pycache__", ".pytest_cache"):
        path = problem / "initial_programs" / name
        path.mkdir()
        (path / "canary").write_text("held-out canary")
    (problem / "initial_programs/task_specification.lock.json").write_text("canary")
    assert collect_inventory(problem) == before


@pytest.mark.parametrize("name", ["task_description.txt", "metrics.yaml", "validate.py", "initial_programs"])
def test_missing_required(problem, name):
    path = problem / name
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()
    with pytest.raises(InventoryError):
        collect_inventory(problem)


@pytest.mark.parametrize("name", ["metrics.yaml", "initial_programs/baseline/pkg", "context"])
def test_refuses_symlinks_before_reading(problem, tmp_path, monkeypatch, name):
    path = problem / name
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()
    try:
        path.symlink_to(tmp_path, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links unavailable")
    def fail_read(*args, **kwargs):
        pytest.fail("read before validating inputs")
    monkeypatch.setattr(Path, "read_bytes", fail_read)
    with pytest.raises(InventoryError):
        collect_inventory(problem)


def test_refuses_nonportable_name(problem):
    if __import__("os").name == "nt":
        pytest.skip("backslash cannot appear in a Windows filename")
    (problem / "initial_programs" / "bad\\name").write_text("x")
    with pytest.raises(InventoryError):
        collect_inventory(problem)


def test_hard_link_rejected(problem, tmp_path):
    import os
    target = tmp_path / "external"
    target.write_text("external")
    try:
        os.link(target, problem / "context-link")
        os.link(target, problem / "initial_programs" / "linked")
    except OSError:
        pytest.skip("hard links unavailable")
    with pytest.raises(InventoryError):
        collect_inventory(problem)


def test_parent_traversal_rejected(problem):
    with pytest.raises(InventoryError):
        collect_inventory(problem / ".." / problem.name)


def test_read_failure_is_reported(problem, monkeypatch):
    def fail_read(*args, **kwargs):
        raise OSError("read failure")
    monkeypatch.setattr(Path, "read_bytes", fail_read)
    with pytest.raises(InventoryError, match="cannot read input"):
        collect_inventory(problem)
