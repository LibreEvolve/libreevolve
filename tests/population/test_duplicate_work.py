"""Duplicate evaluator work keeps causal attempt lineage (issue #326).

An identical workspace is evaluated once. Every later attempt that reuses the
result keeps its own parent, lineage, prompt and mutation digest, and links to
the original evaluation, its evaluator contract hash and its lineage. All
tests are offline: a fake LLM proposes full rewrites and the validator is a
local fictional scorer.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
from libreevolve.core.config import Config
from libreevolve.core.database import (
    DUPLICATE_WORK_LINEAGE_METADATA_KEY,
    DUPLICATE_WORK_LINEAGE_SCHEMA,
    ProgramDatabase,
)
from libreevolve.core.loop import evolve
from libreevolve.population.dedup_cache import DuplicateWorkCache
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem

CONTRACT = "c" * 64
WORKSPACE = "d" * 64
CACHE_KEY = "e" * 64


class _RewriteLLM:
    """Fake mutation backend that always proposes the same full rewrite."""

    def __init__(self, rewrite: str):
        self.rewrite = rewrite
        self.call_history: list[dict] = []
        self.last_call = None
        self._sink = None
        self.namespace = "fake"

    @property
    def call_history_retention(self):
        return {"total_records": len(self.call_history), "dropped_records": 0}

    def set_call_record_sink(self, sink):
        self._sink = sink

    def set_call_id_namespace(self, namespace):
        self.namespace = namespace

    def generate(self, prompt, role="mutation"):
        sequence = len(self.call_history) + 1
        call = {
            "id": f"{self.namespace}:call:{sequence}",
            "sequence_id": sequence,
            "role": role,
            "backend_idx": 0,
            "status": "ok",
            "prompt_chars": len(prompt),
            "output_chars": len(self.rewrite),
        }
        self.call_history.append(call)
        self.last_call = call
        if self._sink is not None:
            self._sink(call)
        return self.rewrite, 0

    def record_reward(self, idx, reward, call_id=None):
        return {"record_type": "reward", "call_id": call_id, "backend_idx": idx,
                "reward": reward, "reward_raw": reward, "rewarded": True}


def _problem(tmp_path: Path, seeds: list[str]) -> Problem:
    problem_dir = tmp_path / "problem"
    problem_dir.mkdir(parents=True, exist_ok=True)
    (problem_dir / "validate.py").write_text(
        "def evaluate(code):\n"
        "    score = 1.0 if 'x=3' in code else 0.25\n"
        "    return {'score': score, 'is_valid': True}\n",
        encoding="utf-8",
    )
    return Problem(
        name="duplicate_work",
        task_description="Improve x.",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=problem_dir / "validate.py",
        initial_programs=list(seeds),
        problem_dir=problem_dir,
    )


def _run(
    tmp_path: Path,
    name: str,
    *,
    seeds: list[str],
    rewrite: str,
    generations: int,
    seed: int = 0,
    run_id: str | None = None,
    duplicate_cache: DuplicateWorkCache | None = None,
) -> tuple[Path, list[dict], list[str]]:
    """Run offline; return the run dir, history rows and validator-run codes."""
    config = Config(
        max_generations=generations,
        mutation_mode="full",
        log_dir=str(tmp_path / "runs"),
        problem_name=name,
        seed=seed,
        **({} if run_id is None else {"run_id": run_id}),
    )
    real_evaluate = loop_module.CascadeEvaluator.evaluate
    validator_runs: list[str] = []

    def counting_evaluate(self, workspace, diff_error, *args, **kwargs):
        # A proposal with a diff error never reaches the validator.
        if diff_error is None:
            validator_runs.append(workspace.code)
        return real_evaluate(self, workspace, diff_error, *args, **kwargs)

    with (
        patch.object(loop_module, "build_llm", return_value=_RewriteLLM(rewrite)),
        patch.object(loop_module.CascadeEvaluator, "evaluate", counting_evaluate),
    ):
        evolve(_problem(tmp_path, seeds), config, duplicate_cache=duplicate_cache)
    run_dir = tmp_path / "runs" / name
    history = [
        json.loads(line)
        for line in (run_dir / "history.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    return run_dir, history, validator_runs


def _runtime(run_dir: Path) -> dict:
    return json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))["runtime"]


def _lineage(row: dict) -> dict | None:
    return row["metadata"].get(DUPLICATE_WORK_LINEAGE_METADATA_KEY)


def test_identical_workspace_is_evaluated_once_and_attempts_keep_provenance(tmp_path):
    run_dir, history, validator_runs = _run(
        tmp_path, "in_run", seeds=["x=1\n", "x=2\n"], rewrite="x=3\n",
        generations=4, seed=2,
    )
    by_id = {row["id"]: row for row in history}
    rewrites = [row for row in history if row["code"] == "x=3\n"]

    assert validator_runs.count("x=3\n") == 1
    assert _runtime(run_dir)["consumed"]["candidate_evaluations"] == 1
    origin = rewrites[0]
    assert origin["metadata"]["evaluation_cache"]["status"] == "stored"
    assert _lineage(origin) is None

    reused = [row for row in rewrites[1:] if row["metadata"]["evaluation_cache"]["cache_hit"]]
    assert reused, "expected at least one reused evaluation"
    for row in reused:
        record = _lineage(row)
        assert record["schema"] == DUPLICATE_WORK_LINEAGE_SCHEMA
        assert record["evaluation_reused"] is True
        attempt = record["attempt"]
        original = record["original_evaluation"]
        # The attempt keeps its own causal provenance ...
        assert attempt["program_id"] == row["id"]
        assert attempt["parent_id"] == row["parent_id"]
        assert attempt["lineage"] == row["lineage"]
        assert attempt["generation"] == row["generation"]
        assert attempt["prompt_program_id"] == row["metadata"]["prompt_program_id"]
        assert len(attempt["mutation_sha256"]) == 64
        # ... and links to the original evaluation, contract and lineage.
        cache_meta = row["metadata"]["evaluation_cache"]
        assert original["cache_scope"] == "in_run"
        assert original["program_id"] == origin["id"]
        assert original["run_id"] == attempt["run_id"]
        assert original["evaluator_contract_sha256"] == cache_meta["evaluator_contract_sha256"]
        assert original["cache_key_sha256"] == cache_meta["cache_key_sha256"]
        assert original["workspace_sha256"] == attempt["workspace_sha256"]
        assert original["parent_id"] == origin["parent_id"]
        assert original["lineage"] == origin["lineage"]
        assert original["lineage_status"] == "resolved_from_run_history"
        assert record["same_parent_as_original"] is (row["parent_id"] == origin["parent_id"])
        assert row["fitness"] == origin["fitness"]
        assert by_id[row["parent_id"]]["id"] == row["parent_id"]

    # A distinct parent reached the same workspace and kept its own lineage.
    assert any(_lineage(row)["same_parent_as_original"] is False for row in reused)
    assert len({row["id"] for row in reused}) == len(reused)


def test_candidate_equal_to_a_seed_links_to_the_seed_evaluation(tmp_path):
    _, history, validator_runs = _run(
        tmp_path, "seed_reuse", seeds=["x=1\n", "x=3\n"], rewrite="x=1\n",
        generations=3, seed=0,
    )
    seed_row = history[0]
    reused = [row for row in history if _lineage(row) is not None]

    assert seed_row["code"] == "x=1\n"
    assert seed_row["metadata"]["candidate_type"] == "seed"
    assert validator_runs.count("x=1\n") == 1
    assert reused, "expected a generated candidate to reuse the seed evaluation"
    for row in reused:
        original = _lineage(row)["original_evaluation"]
        assert original["program_id"] == seed_row["id"]
        assert original["candidate_type"] == "seed"
        assert original["generation"] == 0
        assert original["parent_id"] is None
        assert original["lineage"] == []
        assert original["lineage_status"] == "resolved_from_run_history"
        assert _lineage(row)["attempt"]["parent_id"] == row["parent_id"] != seed_row["id"]


def test_cross_run_reuse_links_to_source_run_contract_and_program(tmp_path):
    cache_path = tmp_path / "shared" / "dedup.jsonl"
    _, first, first_runs = _run(
        tmp_path, "first", seeds=["x=1\n"], rewrite="x=3\n", generations=1,
        run_id="first-run", duplicate_cache=DuplicateWorkCache(cache_path),
    )
    first_run_id = "first-run"
    run_dir, second, second_runs = _run(
        tmp_path, "second", seeds=["x=1\n"], rewrite="x=3\n", generations=1,
        run_id="second-run", duplicate_cache=DuplicateWorkCache(cache_path),
    )

    assert first_runs == ["x=1\n", "x=3\n"]
    assert second_runs == ["x=1\n"]
    candidate = second[1]
    record = _lineage(candidate)
    cache_meta = candidate["metadata"]["evaluation_cache"]
    original = record["original_evaluation"]
    assert cache_meta["cache_scope"] == "durable_duplicate_work"
    assert original["cache_scope"] == "durable_duplicate_work"
    assert original["match"] == "exact"
    assert original["run_id"] == first_run_id == cache_meta["source_run_id"]
    assert original["program_id"] == first[1]["id"]
    # Deterministic candidate ids can repeat across runs; the run id tells
    # the attempt and its source apart.
    assert record["attempt"]["program_id"] == candidate["id"]
    assert original["evaluator_contract_sha256"] == cache_meta["evaluator_contract_sha256"]
    assert original["workspace_sha256"] == cache_meta["stored_workspace_sha256"]
    # The source program lives in the first run's history, not this one.
    assert original["lineage_status"] == "not_in_run_history"
    assert original["parent_id"] is None and original["lineage"] is None
    assert record["same_parent_as_original"] is None
    assert record["attempt"]["run_id"] == "second-run"
    assert record["attempt"]["parent_id"] == second[0]["id"]
    assert record["attempt"]["lineage"] == [second[0]["id"]]
    assert first[1]["lineage"] == [first[0]["id"]]
    assert _runtime(run_dir)["consumed"]["candidate_evaluations"] == 0


def _db(tmp_path: Path) -> ProgramDatabase:
    return ProgramDatabase(
        Config(log_dir=str(tmp_path / "runs"), problem_name="lineage"),
        objective_schema={
            "metrics": [{"name": "score", "direction": "maximize",
                         "primary": True, "bounds": [0.0, 1.0]}],
            "primary_metric": "score",
            "primary_bounds": [0.0, 1.0],
            "metric_count": 1,
        },
    )


def _program(program_id: str, parent: Program | None = None, **metadata) -> Program:
    return Program(
        code="x=3\n",
        fitness=0.5,
        id=program_id,
        parent_id=None if parent is None else parent.id,
        generation=0 if parent is None else parent.generation + 1,
        lineage=[] if parent is None else parent.lineage + [parent.id],
        metadata=dict(metadata),
        evaluation={"is_valid": True},
    )


def _hit(source_program_id: str, **overrides) -> dict:
    return {
        "status": "hit",
        "cache_hit": True,
        "cache_key_sha256": CACHE_KEY,
        "workspace_sha256": WORKSPACE,
        "evaluator_contract_sha256": CONTRACT,
        "source_program_id": source_program_id,
        "source_generation": 1,
        "source_candidate_type": "generated",
        **overrides,
    }


def _link(db: ProgramDatabase, attempt: Program, cache: dict, run_id: str = "run-a"):
    return db.duplicate_work_lineage(
        attempt, cache, run_id=run_id, mutation_text="x=3\n",
        prompt_program_id="prompt-0", backend_idx=0,
    )


def test_database_resolves_source_lineage_and_lists_reusing_attempts(tmp_path):
    db = _db(tmp_path)
    seed_a, seed_b = _program("seed-a"), _program("seed-b")
    origin = _program("origin", seed_a)
    for program in (seed_a, seed_b, origin):
        db.log(program)
    attempt = _program("attempt", seed_b)

    record = _link(db, attempt, _hit("origin"))
    attempt.metadata[DUPLICATE_WORK_LINEAGE_METADATA_KEY] = record
    db.log(attempt)

    assert record["attempt"]["parent_id"] == "seed-b"
    assert record["attempt"]["lineage"] == ["seed-b"]
    assert record["original_evaluation"]["parent_id"] == "seed-a"
    assert record["original_evaluation"]["lineage"] == ["seed-a"]
    assert record["original_evaluation"]["evaluator_contract_sha256"] == CONTRACT
    assert record["same_parent_as_original"] is False
    assert db.reused_evaluation_attempts("origin") == ["attempt"]
    assert db.reused_evaluation_attempts("origin", run_id="other-run") == []
    assert db.reused_evaluation_attempts("seed-a") == []
    assert db.logged_program("origin").lineage == ["seed-a"]
    assert db.logged_program("missing") is None
    written = json.loads(
        (tmp_path / "runs" / "lineage" / "history.jsonl").read_text(encoding="utf-8").splitlines()[-1]
    )
    assert written["metadata"][DUPLICATE_WORK_LINEAGE_METADATA_KEY] == record


def test_database_lineage_is_deterministic_for_identical_inputs(tmp_path):
    db = _db(tmp_path)
    seed = _program("seed")
    db.log(seed)
    attempt = _program("attempt", seed)

    assert _link(db, attempt, _hit("seed")) == _link(db, attempt, _hit("seed"))


def test_same_program_id_from_another_run_is_a_valid_source(tmp_path):
    db = _db(tmp_path)
    attempt = _program("shared-id")

    record = _link(db, attempt, _hit("shared-id", source_run_id="run-b"), run_id="run-a")

    assert record["original_evaluation"]["run_id"] == "run-b"
    assert record["original_evaluation"]["lineage_status"] == "not_in_run_history"
    with pytest.raises(ValueError, match="its own evaluation"):
        _link(db, attempt, _hit("shared-id", source_run_id="run-a"), run_id="run-a")


def test_database_skips_evaluations_that_were_not_reused(tmp_path):
    db = _db(tmp_path)
    attempt = _program("attempt")

    assert _link(db, attempt, {"status": "stored", "cache_hit": False}) is None
    assert _link(db, attempt, {"status": "bypassed", "cache_hit": False}) is None


@pytest.mark.parametrize(
    ("cache", "error"),
    [
        (_hit("attempt"), "its own evaluation"),
        (_hit(""), "source_program_id"),
        (_hit("seed", source_run_id=""), "source_run_id"),
        (_hit("seed", evaluator_contract_sha256="not-a-hash"), "contract hash"),
        (_hit("seed", cache_scope="elsewhere"), "cache scope"),
    ],
)
def test_database_rejects_malformed_reuse_links(tmp_path, cache, error):
    db = _db(tmp_path)
    with pytest.raises(ValueError, match=error):
        _link(db, _program("attempt"), cache)


def test_database_rejects_mistyped_attempt_fields(tmp_path):
    db = _db(tmp_path)
    with pytest.raises(TypeError, match="mutation_text"):
        db.duplicate_work_lineage(_program("a"), _hit("s"), run_id="r",
                                  mutation_text=None, prompt_program_id="p", backend_idx=0)
    with pytest.raises(TypeError, match="backend_idx"):
        db.duplicate_work_lineage(_program("a"), _hit("s"), run_id="r",
                                  mutation_text="", prompt_program_id="p", backend_idx=True)
