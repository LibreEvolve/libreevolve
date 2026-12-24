"""Seed digest fields from ``seed_policy.yaml`` survive the run artifacts (#618).

``problems.loader`` attaches ``seed_sha256`` and ``seed_digest_status`` to each
seed source record when a problem declares ``seed_digests``. These tests check
that ``core.database`` validates the two optional fields strictly, that an
offline ``evolve()`` on such a problem writes a manifest and archive that
validate, and that replay and a restored database accept the saved records.
All fixtures are fictional and no test makes a model request.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

import libreevolve.core.loop as loop_module
from libreevolve.cli import _build_config
from libreevolve.core.archive_event_replay import (
    ArchiveEventReplayEngine,
    load_history_program_snapshots,
)
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.database import (
    ProgramDatabase,
    validate_seed_source_record,
    validate_seed_sources,
)
from libreevolve.core.loop import evolve
from libreevolve.core.jsonl import StrictJsonlError
from libreevolve.problems.abstractions import workspace_sha256
from libreevolve.problems.loader import load_problem
from tests.core.test_loop_characterization import _FakeLLM

REPO = Path(__file__).resolve().parents[2]
WORKSPACE_MATH = REPO / "libreevolve" / "problems" / "examples" / "workspace_math"

DIGEST = "0123456789abcdef" * 4
DIFF = "<<<SEARCH\nx=1\n===\nx=2\n>>>REPLACE"
VERIFIED_CODE = "x=1\n"
UNDECLARED_CODE = "x=1\ny=0\n"


# --- strict field validation ------------------------------------------------


def _source(**fields) -> dict:
    return {"seed_index": 0, "seed_source_kind": "inline", **fields}


@pytest.mark.parametrize("status", ["verified", "undeclared"])
def test_valid_digest_fields_are_kept(status):
    record = validate_seed_source_record(
        0, _source(seed_sha256=DIGEST, seed_digest_status=status)
    )
    assert record["seed_sha256"] == DIGEST
    assert record["seed_digest_status"] == status


def test_records_without_digest_fields_are_unchanged():
    record = validate_seed_source_record(0, _source())
    assert "seed_sha256" not in record
    assert "seed_digest_status" not in record


def test_digest_without_status_and_undeclared_without_digest_are_allowed():
    assert validate_seed_source_record(0, _source(seed_sha256=DIGEST))["seed_sha256"] == DIGEST
    record = validate_seed_source_record(0, _source(seed_digest_status="undeclared"))
    assert record["seed_digest_status"] == "undeclared"


@pytest.mark.parametrize(
    "digest",
    [
        pytest.param(DIGEST.upper(), id="uppercase"),
        pytest.param(DIGEST[:-1], id="63-chars"),
        pytest.param(DIGEST + "0", id="65-chars"),
        pytest.param("g" * 64, id="non-hex"),
        pytest.param(DIGEST[:-1] + "\n", id="trailing-newline"),
        pytest.param(" " + DIGEST[1:], id="leading-space"),
        pytest.param("", id="empty"),
        pytest.param(None, id="none"),
        pytest.param(int(DIGEST, 16), id="int"),
        pytest.param(DIGEST.encode("ascii"), id="bytes"),
        pytest.param([DIGEST], id="list"),
    ],
)
def test_malformed_seed_sha256_fails_closed(digest):
    with pytest.raises(StrictJsonlError, match=r"seed_sources\[0\]\.seed_sha256"):
        validate_seed_source_record(0, _source(seed_sha256=digest))


@pytest.mark.parametrize(
    "status",
    ["mismatch", "Verified", "UNDECLARED", "", None, True, 1, ["verified"]],
)
def test_unknown_seed_digest_status_fails_closed(status):
    with pytest.raises(StrictJsonlError, match=r"seed_sources\[0\]\.seed_digest_status"):
        validate_seed_source_record(
            0, _source(seed_sha256=DIGEST, seed_digest_status=status)
        )


def test_verified_status_requires_seed_sha256():
    with pytest.raises(StrictJsonlError, match="'verified' requires seed_sha256"):
        validate_seed_source_record(0, _source(seed_digest_status="verified"))


def test_unrelated_unknown_fields_are_still_rejected():
    with pytest.raises(StrictJsonlError, match="unsupported fields"):
        validate_seed_source_record(0, _source(seed_sha256=DIGEST, seed_sha512=DIGEST))


def test_validate_seed_sources_reports_failing_index():
    sources = [
        _source(seed_sha256=DIGEST, seed_digest_status="verified"),
        {"seed_index": 1, "seed_source_kind": "inline", "seed_sha256": DIGEST.upper()},
    ]
    with pytest.raises(StrictJsonlError, match=r"seed_sources\[1\]\.seed_sha256"):
        validate_seed_sources(sources)


# --- loader + offline evolve end to end --------------------------------------


def _digest_problem(tmp_path: Path) -> Path:
    problem_dir = tmp_path / "digest_problem"
    seeds = problem_dir / "initial_programs"
    seeds.mkdir(parents=True)
    (problem_dir / "task_description.txt").write_text("Improve x.", encoding="utf-8")
    (problem_dir / "metrics.yaml").write_text(
        yaml.safe_dump(
            {"metrics": [{"name": "score", "direction": "maximize", "primary": True,
                          "bounds": [0.0, 1.0]}]}
        ),
        encoding="utf-8",
    )
    (problem_dir / "validate.py").write_text(
        "def evaluate(code):\n"
        "    score = 1.0 if 'x=2' in code else 0.25\n"
        "    return {'score': score, 'is_valid': True}\n",
        encoding="utf-8",
    )
    (seeds / "a_verified.py").write_bytes(VERIFIED_CODE.encode("utf-8"))
    (seeds / "b_undeclared.py").write_bytes(UNDECLARED_CODE.encode("utf-8"))
    declared = workspace_sha256(CandidateWorkspace({"a_verified.py": VERIFIED_CODE}, "a_verified.py"))
    (seeds / "seed_policy.yaml").write_text(
        yaml.safe_dump({"seed_digests": {"a_verified.py": declared}}), encoding="utf-8"
    )
    return problem_dir


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _run_offline(problem, tmp_path: Path, responses=(DIFF,)):
    config = _build_config(problem, max_generations=1, seed=1234)
    config.mutation_mode = "diff"
    config.log_dir = str(tmp_path / "runs")
    llm = _FakeLLM(responses=responses)
    with patch.object(loop_module, "build_llm", return_value=llm):
        best = evolve(problem, config)
    return best, config, tmp_path / "runs" / problem.name, llm


def _expected_statuses(problem) -> list[tuple[str, str]]:
    return [
        (source["seed_sha256"], source["seed_digest_status"])
        for source in problem.initial_workspace_sources
    ]


def test_loader_attaches_verified_and_undeclared_digest_fields(tmp_path):
    problem = load_problem(_digest_problem(tmp_path))
    statuses = [source["seed_digest_status"] for source in problem.initial_workspace_sources]
    assert statuses == ["verified", "undeclared"]
    for pin, source in zip(problem.seed_pins, problem.initial_workspace_sources):
        assert source["seed_sha256"] == pin.sha256
    # The loader's records pass the database's strict validation unchanged.
    validated = validate_seed_sources(problem.initial_workspace_sources)
    assert _expected_statuses(problem) == [
        (record["seed_sha256"], record["seed_digest_status"]) for record in validated
    ]


def test_offline_evolve_records_seed_digest_fields_in_manifest_and_history(tmp_path):
    problem = load_problem(_digest_problem(tmp_path))
    best, config, run_dir, llm = _run_offline(problem, tmp_path)

    assert best is not None and best.fitness == 1.0
    assert len(llm.call_history) == 1
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["runtime"]["status"] == "completed"
    manifest_sources = manifest["problem"]["seed_sources"]
    assert [
        (source["seed_sha256"], source["seed_digest_status"]) for source in manifest_sources
    ] == _expected_statuses(problem)
    # The persisted records still validate strictly when read back.
    assert validate_seed_sources(manifest_sources) == manifest_sources

    seed_rows = [row for row in _rows(run_dir / "history.jsonl") if row["generation"] == 0]
    assert [
        (row["metadata"]["seed_sha256"], row["metadata"]["seed_digest_status"])
        for row in seed_rows
    ] == _expected_statuses(problem)

    # The archive stream replays to the persisted archive state.
    engine = ArchiveEventReplayEngine(config, metric_order=["score"])
    assert engine.replay_run_dir(run_dir)["status"] == "verified"


def test_saved_seed_digest_records_restore_into_a_fresh_database(tmp_path):
    problem = load_problem(_digest_problem(tmp_path))
    _best, config, run_dir, _llm = _run_offline(problem, tmp_path)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    programs = load_history_program_snapshots(run_dir / "history.jsonl")

    restored_config = _build_config(problem, max_generations=1, seed=1234)
    restored_config.log_dir = str(tmp_path / "restored")
    restored = ProgramDatabase(
        restored_config,
        objective_schema=manifest["problem"]["objective_schema"],
        seed_sources=manifest["problem"]["seed_sources"],
        seed_policy=manifest["problem"]["seed_policy"],
        archive_state_snapshot=manifest["runtime"]["history"]["archive_state"],
        archive_programs_by_id=programs,
    )
    assert restored.archive_state_snapshot() == manifest["runtime"]["history"]["archive_state"]
    restored_manifest = json.loads(
        (Path(restored_config.log_dir) / problem.name / "manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert restored_manifest["problem"]["seed_sources"] == manifest["problem"]["seed_sources"]


def test_restore_rejects_tampered_saved_seed_digest_record(tmp_path):
    problem = load_problem(_digest_problem(tmp_path))
    _best, config, run_dir, _llm = _run_offline(problem, tmp_path)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    sources = manifest["problem"]["seed_sources"]
    sources[0]["seed_sha256"] = sources[0]["seed_sha256"].upper()

    restored_config = _build_config(problem, max_generations=1, seed=1234)
    restored_config.log_dir = str(tmp_path / "restored")
    with pytest.raises(StrictJsonlError, match=r"seed_sources\[0\]\.seed_sha256"):
        ProgramDatabase(
            restored_config,
            objective_schema=manifest["problem"]["objective_schema"],
            seed_sources=sources,
        )


# --- workspace_math with a pinned seed digest (#617) ------------------------


def test_workspace_math_with_pinned_seed_digest_runs_offline_evolve(tmp_path):
    copy = tmp_path / "workspace_math"
    shutil.copytree(WORKSPACE_MATH, copy)
    pinned = load_problem(copy).seed_pins[0].sha256
    policy_path = copy / "initial_programs" / "seed_policy.yaml"
    policy = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    policy["seed_digests"] = {"baseline": pinned}
    policy["require_seed_digests"] = True
    policy_path.write_text(yaml.safe_dump(policy), encoding="utf-8")

    problem = load_problem(copy)
    (source,) = problem.initial_workspace_sources
    assert source["seed_digest_status"] == "verified"
    assert source["seed_sha256"] == pinned

    # A no-op response keeps the run short; the point is the seed records.
    best, config, run_dir, llm = _run_offline(problem, tmp_path, responses=("no change",))
    assert best is not None and best.fitness == 1.0
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["runtime"]["status"] == "completed"
    (recorded,) = manifest["problem"]["seed_sources"]
    assert recorded["seed_sha256"] == pinned
    assert recorded["seed_digest_status"] == "verified"
    engine = ArchiveEventReplayEngine(config, metric_order=["score"])
    assert engine.replay_run_dir(run_dir)["status"] == "verified"
