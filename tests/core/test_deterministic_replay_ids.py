"""Deterministic candidate/prompt ids and the offline two-run replay audit.

Every run here uses a fake in-process LLM. No model requests are made.
"""
from __future__ import annotations

import compileall
import json
import os
import shutil
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest

import libreevolve.core.loop as loop_module
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.loop import (
    _deterministic_generated_candidate_id,
    _deterministic_seed_candidate_id,
    evolve,
)
from libreevolve.core.meta_prompt import (
    PROMPT_ID_SCHEME_LEGACY_UUID4,
    PROMPT_ID_SCHEME_OPAQUE,
    PROMPT_ID_SCHEME_SEED,
    PromptDatabase,
    PromptProgram,
    prompt_id_scheme,
)
from libreevolve.core.provenance import (
    INTERPRETER_ARTIFACT_DIR_NAMES,
    is_interpreter_artifact_path,
    problem_provenance,
)
from libreevolve.core.replay_audit import (
    FINDING_ARTIFACT_LINKED,
    FINDING_ARTIFACT_MISSING,
    FINDING_ARTIFACT_UNREADABLE,
    FINDING_BYTES_DRIFT,
    FINDING_CONTENT_DRIFT,
    FINDING_DIGEST_MISMATCH,
    FINDING_DUPLICATE_PROGRAM_ID,
    FINDING_ENVIRONMENT_DRIFT,
    FINDING_IDENTITY_DRIFT,
    FINDING_LEGACY_UUID4_ID,
    FINDING_OPAQUE_ID,
    FINDING_RECORD_COUNT_DRIFT,
    FINDING_UNKNOWN_PARENT_ID,
    FINDING_UNKNOWN_PROMPT_ID,
    REPLAY_AUDIT_REPORT_SCHEMA,
    VOLATILE_RULE_MANIFEST_ARTIFACT_DIGEST,
    VOLATILE_RULE_MEASURED_DURATION,
    VOLATILE_RULE_RUN_ID,
    VOLATILE_RULE_WALL_CLOCK,
    ReplayFinding,
    audit_replay_pair,
    audit_run_identifiers,
    project_volatile,
)
from libreevolve.core.runtime_restore import live_problem_restore_hash, problem_restore_hash
from libreevolve.population.program import (
    PROGRAM_ID_SCHEME_GENERATED,
    PROGRAM_ID_SCHEME_LEGACY_UUID4,
    PROGRAM_ID_SCHEME_OPAQUE,
    PROGRAM_ID_SCHEME_SEED,
    Program,
    format_generated_candidate_id,
    format_seed_candidate_id,
    program_id_scheme,
)
from tests.core.test_loop_characterization import DIFF, _config, _FakeLLM, _problem

SECOND_DIFF = "<<<SEARCH\nx=2\n===\nx=3\n>>>REPLACE"
OTHER_DIFF = "<<<SEARCH\nx=1\n===\nx=4\n>>>REPLACE"
DIGEST = "ab" * 32


def _seeded_run(work: Path, problem, destination: Path, responses, **overrides) -> Path:
    """Run in ``work`` and move the result to ``destination``.

    Both runs of a pair reuse the same problem and log paths, so path-derived
    hashes match and only measured values and ``run_id`` can differ.
    """
    runs = work / "runs"
    if runs.exists():
        shutil.rmtree(runs)
    config = _config(work, "replay", max_generations=2, seed=1234, **overrides)
    with patch.object(loop_module, "build_llm", return_value=_FakeLLM(responses=responses)):
        evolve(problem, config)
    shutil.move(str(runs / "replay"), str(destination))
    return destination


@pytest.fixture(scope="module")
def replay_pair(tmp_path_factory) -> tuple[Path, Path]:
    base = tmp_path_factory.mktemp("replay")
    work = base / "work"
    problem = _problem(work)
    responses = (DIFF, SECOND_DIFF)
    left = _seeded_run(work, problem, base / "left", responses)
    right = _seeded_run(work, problem, base / "right", responses)
    return left, right


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _projected_bytes(run_dir: Path, artifact: str) -> bytes:
    path = run_dir / artifact
    records = _jsonl(path) if path.suffix == ".jsonl" else [json.loads(path.read_text("utf-8"))]
    projected = [
        project_volatile(record, artifact=artifact, _path=(str(index),))
        for index, record in enumerate(records)
    ]
    return json.dumps(projected, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _codes(findings) -> set[str]:
    return {finding.code for finding in findings}


# Two-run replay ---------------------------------------------------------------


def test_two_seeded_runs_replay_identical_ids_and_digests(replay_pair):
    left, right = replay_pair
    left_history = _jsonl(left / "history.jsonl")
    right_history = _jsonl(right / "history.jsonl")
    assert len(left_history) == 3
    assert [row["id"] for row in left_history] == [row["id"] for row in right_history]
    assert [row["parent_id"] for row in left_history] == [
        row["parent_id"] for row in right_history
    ]
    assert [row["metadata"].get("prompt_program_id") for row in left_history] == [
        row["metadata"].get("prompt_program_id") for row in right_history
    ]

    report = audit_replay_pair(left, right)
    assert report.ok, [finding.to_record() for finding in report.findings]
    assert report.findings == ()
    assert report.digests_match
    assert report.left.program_id_schemes == {
        PROGRAM_ID_SCHEME_SEED: 1,
        PROGRAM_ID_SCHEME_GENERATED: 2,
    }
    assert report.left.prompt_id_schemes == {PROMPT_ID_SCHEME_SEED: 1}
    assert report.left.findings == ()
    for rule in (
        VOLATILE_RULE_WALL_CLOCK,
        VOLATILE_RULE_MEASURED_DURATION,
        VOLATILE_RULE_RUN_ID,
        VOLATILE_RULE_MANIFEST_ARTIFACT_DIGEST,
    ):
        assert report.ignored_volatile.get(rule, 0) > 0, rule
    assert {"manifest.json", "history.jsonl", "archive_events.jsonl"} <= set(
        report.artifacts_compared
    )


def test_two_seeded_runs_match_byte_for_byte_after_volatile_projection(replay_pair):
    left, right = replay_pair
    # Streams without measured values replay byte for byte as written.
    for artifact in (
        "archive_events.jsonl",
        "prompt_history.jsonl",
        "llm_calls.jsonl",
        "evaluator_results.jsonl",
        "best.py",
        "best_workspace/main.py",
    ):
        assert (left / artifact).read_bytes() == (right / artifact).read_bytes(), artifact
    # The manifest and history carry wall-clock and duration fields, so they
    # match byte for byte once the declared volatile fields are projected out.
    for artifact in ("manifest.json", "history.jsonl", "controller_budget_events.jsonl"):
        assert _projected_bytes(left, artifact) == _projected_bytes(right, artifact), artifact
    left_manifest = json.loads((left / "manifest.json").read_text(encoding="utf-8"))
    right_manifest = json.loads((right / "manifest.json").read_text(encoding="utf-8"))
    assert left_manifest["config"]["run_id"] != right_manifest["config"]["run_id"]


def test_explicit_run_id_leaves_only_measured_values_volatile(tmp_path):
    work = tmp_path / "work"
    problem = _problem(work)
    responses = (DIFF, SECOND_DIFF)
    left = _seeded_run(work, problem, tmp_path / "left", responses, run_id="replay-run")
    right = _seeded_run(work, problem, tmp_path / "right", responses, run_id="replay-run")
    report = audit_replay_pair(left, right)
    assert report.ok and report.digests_match
    left_manifest = json.loads((left / "manifest.json").read_text(encoding="utf-8"))
    right_manifest = json.loads((right / "manifest.json").read_text(encoding="utf-8"))
    assert left_manifest["config"] == right_manifest["config"]


def test_different_mocked_response_is_reported_as_identity_drift(tmp_path, replay_pair):
    left, _ = replay_pair
    work = tmp_path / "work"
    problem = _problem(work)
    drifted = _seeded_run(work, problem, tmp_path / "drifted", (OTHER_DIFF, SECOND_DIFF))

    report = audit_replay_pair(left, drifted)
    assert not report.ok
    assert not report.digests_match
    codes = _codes(report.findings)
    assert {FINDING_IDENTITY_DRIFT, FINDING_DIGEST_MISMATCH} <= codes
    identity_paths = {
        (finding.artifact, finding.path)
        for finding in report.findings
        if finding.code == FINDING_IDENTITY_DRIFT
    }
    assert ("history.jsonl", "/1/id") in identity_paths
    assert ("run", "/digests/program_ids") in {
        (f.artifact, f.path) for f in report.findings if f.code == FINDING_DIGEST_MISMATCH
    }
    # Different paths for the problem are environment input, not id drift.
    assert all(
        finding.severity == "warning"
        for finding in report.findings
        if finding.code == FINDING_ENVIRONMENT_DRIFT
    )


def test_audit_is_read_only_and_deterministic(replay_pair):
    left, right = replay_pair

    def snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
        return {
            path.relative_to(root).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in sorted(root.rglob("*"))
            if path.is_file()
        }

    before = (snapshot(left), snapshot(right))
    first = audit_replay_pair(left, right).to_record()
    second = audit_replay_pair(left, right).to_record()
    assert (snapshot(left), snapshot(right)) == before
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    assert first["schema"] == REPLAY_AUDIT_REPORT_SCHEMA
    rendered = json.dumps(first)
    assert str(left) not in rendered and str(right) not in rendered


# Id schemes ------------------------------------------------------------------


def test_loop_id_generators_are_content_addressed():
    workspace = CandidateWorkspace({"main.py": "x=1\n"}, "main.py")
    seed_id = _deterministic_seed_candidate_id(0, workspace)
    assert seed_id == _deterministic_seed_candidate_id(0, workspace)
    assert program_id_scheme(seed_id) == PROGRAM_ID_SCHEME_SEED
    kwargs = dict(
        generation=1,
        loop_generation_index=1,
        proposal_index=0,
        parent_id=seed_id,
        prompt_program_id="prompt-seed-0-0123456789abcdef",
        mutation_text=DIFF,
        workspace=workspace,
    )
    generated = _deterministic_generated_candidate_id(**kwargs)
    assert generated == _deterministic_generated_candidate_id(**kwargs)
    assert program_id_scheme(generated) == PROGRAM_ID_SCHEME_GENERATED
    assert generated != _deterministic_generated_candidate_id(
        **{**kwargs, "mutation_text": OTHER_DIFF}
    )


def test_format_helpers_and_scheme_classification():
    assert format_seed_candidate_id(3, DIGEST) == "candidate-seed-3-abababababababab"
    assert (
        format_generated_candidate_id(
            generation=2, loop_generation_index=5, proposal_index=1, payload_sha256=DIGEST
        )
        == "candidate-gen-2-5-p1-abababababababab"
    )
    for bad in (-1, True, "1"):
        with pytest.raises(ValueError):
            format_seed_candidate_id(bad, DIGEST)  # type: ignore[arg-type]
    for bad_digest in ("ABAB" * 16, "short", "zz" * 32):
        with pytest.raises(ValueError):
            format_seed_candidate_id(0, bad_digest)
    legacy = uuid4().hex
    assert program_id_scheme(legacy) == PROGRAM_ID_SCHEME_LEGACY_UUID4
    assert program_id_scheme("candidate-seed-01-abababababababab") == PROGRAM_ID_SCHEME_OPAQUE
    assert program_id_scheme("hand-written") == PROGRAM_ID_SCHEME_OPAQUE
    assert program_id_scheme(None) == PROGRAM_ID_SCHEME_OPAQUE
    assert prompt_id_scheme("prompt-seed-0-abababababababab") == PROMPT_ID_SCHEME_SEED
    assert prompt_id_scheme(legacy) == PROMPT_ID_SCHEME_LEGACY_UUID4
    assert prompt_id_scheme("custom") == PROMPT_ID_SCHEME_OPAQUE


# Legacy compatibility -----------------------------------------------------------


def test_legacy_uuid4_ids_stay_readable(tmp_path):
    seed_id, child_id, prompt_id = uuid4().hex, uuid4().hex, uuid4().hex
    # Program still accepts legacy ids and still defaults to one.
    Program(id=child_id, code="x=2\n", parent_id=seed_id, lineage=[seed_id])
    assert program_id_scheme(Program(code="x=1\n").id) == PROGRAM_ID_SCHEME_LEGACY_UUID4

    log_dir = tmp_path / "legacy"
    prompts = PromptDatabase(log_dir)
    prompts.add(PromptProgram(template=prompts.all()[0].template, id=prompt_id))
    restored = PromptDatabase(log_dir)
    assert prompt_id in {program.id for program in restored.all()}

    rows = [
        {"id": seed_id, "parent_id": None, "metadata": {}},
        {"id": child_id, "parent_id": seed_id, "metadata": {"prompt_program_id": prompt_id}},
    ]
    (log_dir / "history.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    audit = audit_run_identifiers(log_dir)
    assert audit.ok
    assert audit.program_id_schemes == {PROGRAM_ID_SCHEME_LEGACY_UUID4: 2}
    assert audit.prompt_id_schemes == {
        PROMPT_ID_SCHEME_SEED: 1,
        PROMPT_ID_SCHEME_LEGACY_UUID4: 1,
    }
    legacy = [f for f in audit.findings if f.code == FINDING_LEGACY_UUID4_ID]
    assert len(legacy) == 3 and all(f.severity == "info" for f in legacy)


def test_run_identifier_reference_findings(tmp_path):
    rows = [
        {"id": "candidate-seed-0-abababababababab", "parent_id": None, "metadata": {}},
        {
            "id": "custom-id",
            "parent_id": "missing-parent",
            "metadata": {"prompt_program_id": "prompt-seed-9-abababababababab"},
        },
        {"id": "custom-id", "parent_id": None, "metadata": {}},
    ]
    (tmp_path / "history.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    PromptDatabase(tmp_path)
    audit = audit_run_identifiers(tmp_path)
    codes = _codes(audit.findings)
    assert {
        FINDING_OPAQUE_ID,
        FINDING_UNKNOWN_PARENT_ID,
        FINDING_UNKNOWN_PROMPT_ID,
        FINDING_DUPLICATE_PROGRAM_ID,
    } <= codes
    assert not audit.ok
    assert audit.findings == tuple(sorted(audit.findings, key=ReplayFinding.sort_key))


# Projection and artifact handling ------------------------------------------------


def test_volatile_projection_keeps_limits_and_anchors_manifest_digests():
    counts: dict[str, int] = {}
    manifest = {
        "config": {"run_id": "r", "max_runtime_seconds": 30},
        "runtime": {
            "consumed": {"runtime_seconds": 1.5},
            "wall_clock": {"started_at": "t"},
            "artifacts": {"history.jsonl": {"sha256": "x", "bytes": 3, "records": 2}},
        },
        "problem": {"sha256": "kept"},
    }
    projected = project_volatile(manifest, artifact="manifest.json", counts=counts, _path=("0",))
    assert projected == {
        "config": {"max_runtime_seconds": 30},
        "runtime": {
            "consumed": {},
            "wall_clock": {},
            "artifacts": {"history.jsonl": {"records": 2}},
        },
        "problem": {"sha256": "kept"},
    }
    assert counts == {
        VOLATILE_RULE_RUN_ID: 1,
        VOLATILE_RULE_MEASURED_DURATION: 1,
        VOLATILE_RULE_WALL_CLOCK: 1,
        VOLATILE_RULE_MANIFEST_ARTIFACT_DIGEST: 2,
    }
    # The artifact-digest rule applies only to the manifest inventory.
    history_row = {"runtime": {"artifacts": {"x": {"sha256": "y"}}}}
    assert project_volatile(history_row, artifact="history.jsonl", _path=("0",)) == history_row


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_artifact_level_findings(tmp_path):
    left, right = tmp_path / "left", tmp_path / "right"
    _write(left / "history.jsonl", '{"id": "a", "path_hash": "1", "score": 1}\n')
    _write(right / "history.jsonl", '{"id": "a", "path_hash": "2", "score": 2}\n{"id": "b"}\n')
    _write(left / "best.py", "x=1\n")
    _write(right / "best.py", "x=2\n")
    _write(left / "only_left.jsonl", "")
    _write(left / "manifest.json", "{bad json")
    _write(right / "manifest.json", "{}")
    _write(left / ".history.jsonl.lock", "")
    report = audit_replay_pair(left, right)
    by_code = {finding.code: finding for finding in report.findings}
    assert by_code[FINDING_RECORD_COUNT_DRIFT].artifact == "history.jsonl"
    assert by_code[FINDING_ENVIRONMENT_DRIFT].path == "/0/path_hash"
    assert by_code[FINDING_CONTENT_DRIFT].path == "/0/score"
    assert by_code[FINDING_BYTES_DRIFT].artifact == "best.py"
    assert by_code[FINDING_ARTIFACT_MISSING].artifact == "only_left.jsonl"
    assert by_code[FINDING_ARTIFACT_UNREADABLE].artifact == "manifest.json"
    assert ".history.jsonl.lock" not in report.artifacts_compared
    assert not report.ok


def test_linked_artifacts_are_not_followed(tmp_path):
    left, right = tmp_path / "left", tmp_path / "right"
    target = tmp_path / "outside.jsonl"
    _write(target, '{"id": "a"}\n')
    _write(right / "history.jsonl", '{"id": "a"}\n')
    left.mkdir()
    try:
        os.symlink(target, left / "history.jsonl")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    report = audit_replay_pair(left, right)
    assert FINDING_ARTIFACT_LINKED in _codes(report.findings)
    assert not report.ok


def test_rejects_invalid_arguments(tmp_path):
    with pytest.raises(ValueError):
        audit_replay_pair(tmp_path / "missing", tmp_path)
    with pytest.raises(ValueError):
        audit_replay_pair(tmp_path, tmp_path, max_artifact_bytes=0)
    with pytest.raises(ValueError):
        ReplayFinding("info", FINDING_IDENTITY_DRIFT, "a", "/0")
    with pytest.raises(ValueError):
        ReplayFinding("error", "made_up", "a", "/0")


# Interpreter artefacts in tree provenance -------------------------------------

_HASH_KEYS = ("tree_hash", "skipped_hash", "provenance_hash", "file_count", "skipped_count")


def _fixed_tree(root: Path) -> Path:
    (root / "pkg" / "sub").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_bytes(b"")
    (root / "pkg" / "mod.py").write_bytes(b"x = 1\n")
    (root / "pkg" / "sub" / "data.txt").write_bytes(b"alpha\nbeta\n")
    (root / "evaluate.py").write_bytes(b"def evaluate():\n    return 0.0\n")
    (root / ".git").mkdir()
    (root / ".git" / "HEAD").write_bytes(b"ref\n")
    return root


def _tree_identity(root: Path) -> bytes:
    record = problem_provenance(root)
    public = {key: value for key, value in record.items() if key not in {"path", "filesystem_path"}}
    return json.dumps(public, sort_keys=True, separators=(",", ":")).encode("utf-8")


def test_tree_provenance_golden_hash_is_unchanged_for_bytecode_free_tree(tmp_path):
    # Pinned from the tree walker before interpreter artefacts were ignored, so
    # trees without bytecode keep the hashes earlier manifests recorded.
    record = problem_provenance(_fixed_tree(tmp_path / "problem"))
    assert {key: record[key] for key in _HASH_KEYS} == {
        "tree_hash": "245c403a6ce48f567b11a593ef20ee76d34d6342393b3a153d82fc61ceb36a00",  # pragma: allowlist secret
        "skipped_hash": "45361a71185ce7d0590c11a61abcc668e7142a788601962ba89c6fc44668b33c",  # pragma: allowlist secret
        "provenance_hash": "d0d350e23b66fabc3d49ab344c6eb61d3b1e8ca0d8f7f67f557a5e15dac12cb1",  # pragma: allowlist secret
        "file_count": 4,
        "skipped_count": 1,
    }


def test_bytecode_written_between_runs_leaves_provenance_byte_identical(tmp_path):
    root = _fixed_tree(tmp_path / "problem")
    before = _tree_identity(root)

    # Python itself writes __pycache__/*.pyc, as a concurrent xdist worker would.
    assert compileall.compile_dir(str(root), quiet=1, force=True)
    assert list((root / "pkg" / "__pycache__").glob("*.pyc"))
    for name in sorted(INTERPRETER_ARTIFACT_DIR_NAMES):
        (root / "pkg" / "sub" / name).mkdir(exist_ok=True)
        (root / "pkg" / "sub" / name / "cache.bin").write_bytes(b"cache")
    (root / "pkg" / "legacy.pyc").write_bytes(b"legacy bytecode")
    (root / "pkg" / "optimized.pyo").write_bytes(b"optimized bytecode")
    assert _tree_identity(root) == before

    for cache in sorted(root.rglob("__pycache__")):
        shutil.rmtree(cache)
    assert _tree_identity(root) == before


def test_real_source_edit_still_changes_provenance(tmp_path):
    root = _fixed_tree(tmp_path / "problem")
    before = problem_provenance(root)
    (root / "pkg" / "mod.py").write_bytes(b"x = 2\n")
    after = problem_provenance(root)
    assert after["tree_hash"] != before["tree_hash"]
    assert after["provenance_hash"] != before["provenance_hash"]


def test_interpreter_artifact_rule_matches_whole_path_components(tmp_path):
    for path in (
        "__pycache__",
        "pkg/__pycache__/mod.cpython-312.pyc",
        "pkg\\.pytest_cache\\v\\cache",
        ".mypy_cache/3.12/x.json",
        "pkg/mod.pyc",
        "pkg/mod.pyo",
    ):
        assert is_interpreter_artifact_path(path), path
    for path in ("", "pkg/my__pycache__notes.txt", "pkg/pyc_notes.md", "pkg/mod.pyc.txt", "pkg/mod.py"):
        assert not is_interpreter_artifact_path(path), path

    root = _fixed_tree(tmp_path / "problem")
    (root / "pkg" / "my__pycache__notes.txt").write_bytes(b"kept")
    (root / "pkg" / "mod.pyc.txt").write_bytes(b"kept")
    paths = {item["path"] for item in problem_provenance(root)["files"]}
    assert {"pkg/my__pycache__notes.txt", "pkg/mod.pyc.txt"} <= paths


def test_legacy_manifest_with_pycache_skip_record_still_matches_live_restore_hash(tmp_path):
    root = _fixed_tree(tmp_path / "problem")
    run_dir = tmp_path / "run"
    recorded = problem_provenance(root, generated_roots=[run_dir])
    legacy = dict(recorded)
    legacy["skipped"] = [
        *recorded["skipped"],
        {"path": "pkg/__pycache__", "reason": "excluded_directory"},
    ]
    assert compileall.compile_dir(str(root), quiet=1, force=True)
    assert problem_restore_hash(legacy) == live_problem_restore_hash(root, run_dir)
    assert problem_restore_hash(recorded) == problem_restore_hash(legacy)
