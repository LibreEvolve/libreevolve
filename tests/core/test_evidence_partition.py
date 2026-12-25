"""Evidence partition metadata and public vs held-out isolation enforcement."""

import pytest

from libreevolve.core.evidence_partition import (
    EvidenceMetadata,
    EvidencePartition,
    require_matching_metadata,
)


def test_matching_synthetic_metadata_for_each_partition():
    for partition in EvidencePartition:
        require_matching_metadata(
            EvidenceMetadata("synthetic-1", partition),
            EvidenceMetadata("synthetic-1", partition),
        )


@pytest.mark.parametrize("expected,actual", [
    (EvidencePartition.PUBLIC, EvidencePartition.HELD_OUT),
    (EvidencePartition.HELD_OUT, EvidencePartition.PUBLIC),
])
def test_rejects_cross_partition_metadata(expected, actual):
    with pytest.raises(ValueError, match="mismatch"):
        require_matching_metadata(EvidenceMetadata("synthetic-1", expected),
                                  EvidenceMetadata("synthetic-1", actual))


def test_rejects_different_identity():
    with pytest.raises(ValueError, match="mismatch"):
        require_matching_metadata(EvidenceMetadata("synthetic-1", EvidencePartition.PUBLIC),
                                  EvidenceMetadata("synthetic-2", EvidencePartition.PUBLIC))


@pytest.mark.parametrize("partition", ["public", "held_out", "other", None])
def test_rejects_untyped_or_unknown_partition(partition):
    with pytest.raises(ValueError, match="partition"):
        EvidenceMetadata("synthetic-1", partition)


@pytest.mark.parametrize("record_id", ["", "  ", None])
def test_rejects_missing_identity(record_id):
    with pytest.raises(ValueError, match="record_id"):
        EvidenceMetadata(record_id, EvidencePartition.PUBLIC)


def test_rejects_non_metadata_comparison():
    with pytest.raises(ValueError, match="EvidenceMetadata"):
        require_matching_metadata(EvidenceMetadata("synthetic-1", EvidencePartition.PUBLIC), None)


# --- runtime isolation: loader and evaluator ------------------------------
# Everything below uses synthetic local fixtures and local subprocesses only.

import os
import sys
from pathlib import Path

import yaml

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import CascadeEvaluator, preflight_evaluator_contracts
from libreevolve.core.evidence_partition import (
    HELD_OUT_DIRNAME,
    HeldOutIsolationError,
    discover_held_out_partition,
    require_public_paths,
    verify_prompt_material,
    verify_seed_workspaces,
    verify_workspace_isolation,
)
from libreevolve.problems.loader import (
    Problem,
    ProblemLoadError,
    ProblemLoadReason,
    load_problem,
)

HELD_OUT_TEXT = '{"case": "synthetic-held-out-7", "target": 41}\n'

# Validator that runs candidate code in-process and scores its probe() result.
_PROBE_VALIDATOR = (
    "def evaluate(code):\n"
    "    ns = {}\n"
    "    exec(code, ns)\n"
    "    return {'score': float(ns['probe']()), 'is_valid': True}\n"
)


def _probe_candidate(path: Path) -> str:
    """Candidate that reports 1.0 if it could read ``path``, else 0.0."""
    return (
        "def probe():\n"
        "    try:\n"
        f"        with open({str(path)!r}, encoding='utf-8') as handle:\n"
        "            handle.read()\n"
        "    except PermissionError:\n"
        "        return 0.0\n"
        "    return 1.0\n"
    )


def _write_problem(root: Path, *, task: str = "A fictional scalar task",
                   seed: str = "x = 1\n", validator: str = _PROBE_VALIDATOR) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "task_description.txt").write_text(task, encoding="utf-8")
    (root / "metrics.yaml").write_text(
        yaml.safe_dump({"metrics": [
            {"name": "score", "direction": "maximize", "bounds": [0.0, 1.0]}
        ]}),
        encoding="utf-8",
    )
    (root / "validate.py").write_text(validator, encoding="utf-8")
    (root / "initial_programs").mkdir(exist_ok=True)
    (root / "initial_programs" / "seed.py").write_text(seed, encoding="utf-8")
    held = root / HELD_OUT_DIRNAME
    held.mkdir(exist_ok=True)
    (held / "cases.json").write_bytes(HELD_OUT_TEXT.encode("utf-8"))
    return root


def _symlink_or_skip(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        os.symlink(target, link, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


def test_loader_labels_held_out_files_with_the_held_out_partition(tmp_path):
    problem = load_problem(_write_problem(tmp_path / "p"))

    assert problem.held_out is not None
    [record] = problem.held_out.records
    assert record.metadata == EvidenceMetadata("cases.json", EvidencePartition.HELD_OUT)
    assert problem.held_out.summary()["file_count"] == 1
    assert HELD_OUT_TEXT not in "".join(map(str, problem.prompt_material().values()))


def test_loader_without_held_out_directory_has_no_partition(tmp_path):
    root = _write_problem(tmp_path / "p")
    (root / HELD_OUT_DIRNAME / "cases.json").unlink()
    (root / HELD_OUT_DIRNAME).rmdir()

    assert load_problem(root).held_out is None


def test_loader_rejects_task_description_that_embeds_held_out_data(tmp_path):
    root = _write_problem(tmp_path / "p", task="Solve it. Hint:\n" + HELD_OUT_TEXT)

    with pytest.raises(HeldOutIsolationError, match="task_description") as info:
        load_problem(root)
    assert info.value.reason == "held_out_prompt_leak"


def test_loader_rejects_seed_program_that_copies_held_out_file(tmp_path):
    root = _write_problem(tmp_path / "p", seed=HELD_OUT_TEXT)

    with pytest.raises(HeldOutIsolationError) as info:
        load_problem(root)
    assert info.value.reason == "held_out_seed_copy"


def test_loader_rejects_seed_program_that_embeds_held_out_text(tmp_path):
    root = _write_problem(tmp_path / "p", seed=f"DATA = {HELD_OUT_TEXT.strip()!r}\n")

    with pytest.raises(HeldOutIsolationError) as info:
        load_problem(root)
    assert info.value.reason == "held_out_prompt_leak"


def test_loader_rejects_links_inside_held_out(tmp_path):
    root = _write_problem(tmp_path / "p")
    outside = tmp_path / "public.json"
    outside.write_text("{}", encoding="utf-8")
    _symlink_or_skip(root / HELD_OUT_DIRNAME / "alias.json", outside)

    # The load-time preflight rejects held-out links before hashing; the
    # partition walker keeps its own ``held_out_link`` check as a backstop.
    with pytest.raises(ProblemLoadError) as info:
        load_problem(root)
    assert info.value.reason is ProblemLoadReason.LINK
    assert info.value.path == f"{HELD_OUT_DIRNAME}/alias.json"


def test_loader_rejects_held_out_that_is_not_a_directory(tmp_path):
    root = _write_problem(tmp_path / "p")
    (root / HELD_OUT_DIRNAME / "cases.json").unlink()
    (root / HELD_OUT_DIRNAME).rmdir()
    (root / HELD_OUT_DIRNAME).write_text("x", encoding="utf-8")

    with pytest.raises(HeldOutIsolationError) as info:
        load_problem(root)
    assert info.value.reason == "held_out_not_directory"


def test_direct_problem_construction_checks_context_files(tmp_path):
    root = _write_problem(tmp_path / "p")
    partition = discover_held_out_partition(root)

    with pytest.raises(HeldOutIsolationError, match="context file"):
        Problem(
            name="p", task_description="task", metrics=[
                {"name": "score", "primary": True, "bounds": [0.0, 1.0]}
            ],
            primary_metric="score", primary_bounds=(0.0, 1.0),
            validate_path=root / "validate.py", initial_programs=["x = 1\n"],
            problem_dir=root, context_files={"notes.md": HELD_OUT_TEXT},
            held_out=partition,
        )


def test_seed_directory_nested_with_held_out_is_rejected(tmp_path):
    root = _write_problem(tmp_path / "p")
    partition = discover_held_out_partition(root)

    with pytest.raises(HeldOutIsolationError) as info:
        verify_seed_workspaces(partition, root / HELD_OUT_DIRNAME / "seeds", [])
    assert info.value.reason == "held_out_seed_overlap"


def test_prompt_check_ignores_short_generic_held_out_text(tmp_path):
    root = _write_problem(tmp_path / "p")
    (root / HELD_OUT_DIRNAME / "tiny.txt").write_text("1\n", encoding="utf-8")
    partition = discover_held_out_partition(root)

    verify_prompt_material(partition, {"task_description": "return 1\n"})


def test_candidate_code_cannot_read_held_out_file_during_validation(tmp_path):
    root = _write_problem(tmp_path / "p")
    problem = load_problem(root)
    held_file = root / HELD_OUT_DIRNAME / "cases.json"

    result = CascadeEvaluator(problem).evaluate(_probe_candidate(held_file), None)

    assert result.is_valid is True
    assert result.metrics["score"] == 0.0


def test_probe_control_can_read_a_public_file_outside_the_problem(tmp_path):
    root = _write_problem(tmp_path / "p")
    problem = load_problem(root)
    public_file = tmp_path / "public.json"
    public_file.write_text("{}", encoding="utf-8")

    result = CascadeEvaluator(problem).evaluate(_probe_candidate(public_file), None)

    assert result.is_valid is True
    assert result.metrics["score"] == 1.0


def test_held_out_read_is_denied_even_without_loader_partition(tmp_path):
    root = _write_problem(tmp_path / "p")
    problem = load_problem(root)
    problem.held_out = None  # evaluator rediscovers held_out/ from problem_dir
    held_file = root / HELD_OUT_DIRNAME / "cases.json"

    result = CascadeEvaluator(problem).evaluate(_probe_candidate(held_file), None)

    assert result.metrics["score"] == 0.0


def test_embedded_candidate_evaluate_cannot_read_held_out_file(tmp_path):
    root = _write_problem(tmp_path / "p")
    problem = load_problem(root)
    held_file = root / HELD_OUT_DIRNAME / "cases.json"
    source = _probe_candidate(held_file) + (
        "def evaluate(eval_inputs):\n"
        "    return {'score': probe(), 'is_valid': True}\n"
    )
    workspace = CandidateWorkspace(files={"main.py": source}, primary_file="main.py")
    stage = {"name": "candidate_eval", "mode": "embedded_evaluate"}

    result = CascadeEvaluator(problem, stages=[stage]).evaluate(workspace, None)

    assert result.metrics["score"] == 0.0


def test_held_out_cannot_be_declared_as_search_time_evaluator_data(tmp_path):
    root = _write_problem(tmp_path / "p")
    problem = load_problem(root)

    with pytest.raises(HeldOutIsolationError) as info:
        preflight_evaluator_contracts(problem, evaluator_data_include=["held_out/*.json"])
    assert info.value.reason == "held_out_dependency"
    with pytest.raises(HeldOutIsolationError):
        CascadeEvaluator(problem, data_include=["held_out/*.json"]).evaluate("x = 1\n", None)


def test_workspace_copy_of_held_out_file_is_rejected_before_validation(tmp_path):
    marker = tmp_path / "validator-ran"
    validator = (
        "def evaluate(code):\n"
        f"    open({str(marker)!r}, 'w').close()\n"
        "    return {'score': 1.0, 'is_valid': True}\n"
    )
    problem = load_problem(_write_problem(tmp_path / "p", validator=validator))
    workspace = CandidateWorkspace(
        files={"main.py": "x = 1\n", "cases.json": HELD_OUT_TEXT.replace("\n", "\r\n")},
        primary_file="main.py",
    )

    result = CascadeEvaluator(problem).evaluate(workspace, None)

    assert result.is_valid is False
    assert result.error == "held_out_isolation_violation"
    assert result.metadata["held_out_isolation"]["reason"] == "held_out_workspace_copy"
    assert not marker.exists()


def test_workspace_link_into_held_out_is_rejected(tmp_path):
    root = _write_problem(tmp_path / "p")
    partition = discover_held_out_partition(root)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _symlink_or_skip(workspace / "data", root / HELD_OUT_DIRNAME, directory=True)

    with pytest.raises(HeldOutIsolationError) as info:
        verify_workspace_isolation(partition, workspace)
    assert info.value.reason == "held_out_workspace_link"


def test_workspace_nested_with_held_out_is_rejected(tmp_path):
    root = _write_problem(tmp_path / "p")
    partition = discover_held_out_partition(root)

    for workspace in (root / HELD_OUT_DIRNAME / "ws", root):
        with pytest.raises(HeldOutIsolationError) as info:
            verify_workspace_isolation(partition, workspace)
        assert info.value.reason == "held_out_workspace_overlap"


def test_public_workspace_passes_isolation(tmp_path):
    root = _write_problem(tmp_path / "p")
    partition = discover_held_out_partition(root)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "main.py").write_text("x = 1\n", encoding="utf-8")

    verify_workspace_isolation(partition, workspace)
    verify_workspace_isolation(None, workspace)


def test_require_public_paths_checks_paths_without_the_directory(tmp_path):
    require_public_paths(tmp_path, [tmp_path / "data" / "a.json"], label="dep")
    with pytest.raises(HeldOutIsolationError):
        require_public_paths(tmp_path, [tmp_path / HELD_OUT_DIRNAME / "a.json"], label="dep")
