"""Initial-program validity policy and the random/simple seed matrix (#309).

All runs are offline: the mutation LLM is a local fake, every evaluator is a
small local ``validate.py`` fixture, and every database is a fictional run in
a temporary directory.
"""
from __future__ import annotations

import json
import random
from pathlib import Path
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
from libreevolve.core.config import Config, ConfigError
from libreevolve.core.database import ProgramDatabase, validate_seed_source_record
from libreevolve.core.loop import evolve
from libreevolve.core.seed_policy import (
    ADMISSION_ROUND_ROBIN,
    ALPHAEVOLVE_STRICT,
    PERMISSIVE_BASELINE,
    SEED_IDEA_ORIGIN_CHOICES,
    SEED_INDEX_MODULO,
    SEED_ISLAND_METADATA_KEY,
    STRICT_STOP_REASON,
    InitialProgramValidityError,
    build_seed_initialization_plan,
    initial_program_validity_exit,
    pinned_seed_island,
    require_valid_initial_programs,
)
from libreevolve.population.islands import IslandModel
from libreevolve.population.program import Program
from libreevolve.problems.loader import (
    SeedPin,
    SeedValidationReport,
    classify_seed,
    load_problem,
)
from libreevolve.core.candidate import CandidateWorkspace
from tests.problems.test_seed_strict import _FakeLLM, _problem_dir

OBJECTIVE_SCHEMA = {
    "metrics": [
        {"name": "score", "direction": "maximize", "primary": True, "bounds": [0.0, 1.0]}
    ],
    "primary_metric": "score",
    "primary_bounds": [0.0, 1.0],
    "metric_count": 1,
}


def _run(tmp_path: Path, problem, name: str, **overrides) -> tuple[_FakeLLM, list[dict], dict]:
    values = {
        "max_generations": 1,
        "mutation_mode": "diff",
        "log_dir": str(tmp_path / "runs"),
        "problem_name": name,
    }
    values.update(overrides)
    llm = _FakeLLM()
    with patch.object(loop_module, "build_llm", return_value=llm):
        evolve(problem, Config(**values))
    run_dir = tmp_path / "runs" / name
    history = [
        json.loads(line)
        for line in (run_dir / "history.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    return llm, history, manifest


def _archive_rows(tmp_path: Path, name: str) -> list[dict]:
    path = tmp_path / "runs" / name / "archive_events.jsonl"
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _seed_rows(history: list[dict]) -> list[dict]:
    return [row for row in history if row["metadata"].get("candidate_type") == "seed"]


def _report(policy: str, *, valid: bool) -> SeedValidationReport:
    workspace = CandidateWorkspace.from_code("x=1\n")
    pin = SeedPin.from_workspace(0, workspace)
    validation = classify_seed(
        pin,
        workspaces_after=(workspace,),
        evaluation={"is_valid": valid, "error": None if valid else "domain_invalid"},
        metrics={"score": 0.5},
        fitness=0.5,
        declared_metrics=("score",),
        valid_threshold=0.0,
    )
    return SeedValidationReport(policy, (pin,), (validation,))


# -- config ------------------------------------------------------------------


def test_config_defaults_keep_todays_behaviour():
    config = Config()
    assert config.initial_program_validity_policy == PERMISSIVE_BASELINE
    assert config.seed_idea_origins == []
    assert config.seed_island_assignment == ADMISSION_ROUND_ROBIN


def test_config_accepts_the_seed_matrix_fields():
    config = Config(
        initial_program_validity_policy=ALPHAEVOLVE_STRICT,
        seed_idea_origins=list(SEED_IDEA_ORIGIN_CHOICES),
        seed_island_assignment=SEED_INDEX_MODULO,
    )
    assert config.seed_idea_origins == [
        "simple_baseline",
        "random_construction",
        "researcher_hint",
    ]


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("initial_program_validity_policy", "lenient", "initial_program_validity_policy"),
        ("seed_idea_origins", ["vibes"], r"seed_idea_origins\[0\]"),
        ("seed_idea_origins", "simple_baseline", "list of origin labels"),
        ("seed_island_assignment", "random", "seed_island_assignment"),
    ],
)
def test_config_rejects_unknown_seed_policy_values(field, value, match):
    with pytest.raises(ConfigError, match=match):
        Config(**{field: value})


# -- plan --------------------------------------------------------------------


def test_modulo_plan_pins_each_seed_to_a_deterministic_island():
    kwargs = dict(seed_count=5, n_islands=3, topology="star", assignment=SEED_INDEX_MODULO)
    plan = build_seed_initialization_plan(**kwargs)
    assert plan.island_ids == (0, 1, 2, 0, 1)
    assert plan == build_seed_initialization_plan(**kwargs)
    assert plan.program_metadata(4) == {
        SEED_ISLAND_METADATA_KEY: {
            "policy": SEED_INDEX_MODULO,
            "island_id": 1,
            "n_islands": 3,
            "topology": "star",
        }
    }


def test_default_plan_adds_no_metadata():
    plan = build_seed_initialization_plan(seed_count=2, n_islands=4, topology="ring")
    assert plan.island_ids == (None, None)
    assert plan.program_metadata(0) == {}
    source = {"seed_index": 0, "seed_source_kind": "inline"}
    assert plan.source_record(0, source) == source


def test_single_origin_applies_to_every_seed():
    plan = build_seed_initialization_plan(
        seed_count=3, n_islands=1, topology="ring", origins=["random_construction"]
    )
    assert plan.origins == ("random_construction",) * 3


def test_origin_count_must_match_the_seeds():
    with pytest.raises(ValueError, match="2 labels for 3 seeds"):
        build_seed_initialization_plan(
            seed_count=3,
            n_islands=1,
            topology="ring",
            origins=["simple_baseline", "researcher_hint"],
        )


def test_conflicting_declared_origin_is_refused():
    plan = build_seed_initialization_plan(
        seed_count=1, n_islands=1, topology="ring", origins=["researcher_hint"]
    )
    with pytest.raises(ValueError, match="declares seed_idea_origin"):
        plan.source_record(0, {"seed_idea_origin": "simple_baseline"})
    assert plan.source_record(0, {"seed_idea_origin": "unknown"})["seed_idea_origin"] == (
        "researcher_hint"
    )


@pytest.mark.parametrize("origin", SEED_IDEA_ORIGIN_CHOICES)
def test_every_origin_passes_the_seed_source_validator(origin):
    record = validate_seed_source_record(
        0, {"seed_index": 0, "seed_source_kind": "inline", "seed_idea_origin": origin}
    )
    assert record["seed_idea_origin"] == origin


def test_pinned_island_metadata_is_validated():
    assert pinned_seed_island({}, 2) is None
    assert pinned_seed_island({SEED_ISLAND_METADATA_KEY: {"island_id": 1}}, 2) == 1
    with pytest.raises(ValueError, match="island index below 2"):
        pinned_seed_island({SEED_ISLAND_METADATA_KEY: {"island_id": 2}}, 2)
    with pytest.raises(ValueError, match="must be an object"):
        pinned_seed_island({SEED_ISLAND_METADATA_KEY: 1}, 2)


# -- typed strict stop -------------------------------------------------------


def test_strict_report_raises_the_typed_error_and_builds_the_exit_record():
    require_valid_initial_programs(_report(ALPHAEVOLVE_STRICT, valid=True))
    require_valid_initial_programs(_report(PERMISSIVE_BASELINE, valid=False))
    with pytest.raises(InitialProgramValidityError) as caught:
        require_valid_initial_programs(_report(ALPHAEVOLVE_STRICT, valid=False))
    error = caught.value
    assert error.failure_codes == ("seed_evaluator_invalid",)
    record = initial_program_validity_exit(error)
    assert record["error_type"] == "InitialProgramValidityError"
    assert record["stop_reason"] == STRICT_STOP_REASON
    assert record["mutation_llm_calls"] == 0
    assert record["report"]["blocks_evolution"] is True


# -- island model and replay -------------------------------------------------


def test_pinned_seed_does_not_advance_the_rotation():
    model = IslandModel(Config(n_islands=3), rng=random.Random(0))
    pinned = Program(
        id="seed-a",
        code="x = 1\n",
        fitness=0.5,
        evaluation={"is_valid": True},
        metadata={SEED_ISLAND_METADATA_KEY: {"island_id": 2}},
    )
    assert model.add(pinned)["island_id"] == 2
    free = Program(id="child-a", code="x = 2\n", fitness=0.6, generation=1,
                   evaluation={"is_valid": True})
    assert model.add(free)["island_id"] == 0


def test_pinned_seed_admissions_replay_to_the_live_archive(tmp_path):
    config = Config(
        log_dir=str(tmp_path / "logs"),
        problem_name="fictional",
        n_islands=3,
        migration_topology="hypercube",
        seed_island_assignment=SEED_INDEX_MODULO,
    )
    plan = build_seed_initialization_plan(
        seed_count=4, n_islands=3, topology="hypercube", assignment=SEED_INDEX_MODULO
    )
    db = ProgramDatabase(config, objective_schema=OBJECTIVE_SCHEMA)
    islands = []
    for index in range(4):
        program = Program(
            id=f"seed-{index}",
            code=f"x = {index}\n" + "# pad\n" * index,
            fitness=0.2 + 0.1 * index,
            generation=0,
            evaluation={"is_valid": True},
            metrics={"score": 0.2 + 0.1 * index},
            metadata={"candidate_type": "seed", **plan.program_metadata(index)},
        )
        islands.append(db.admit(program)["island_id"])
        db.log(program)
    assert islands == [0, 1, 2, 0]
    assert db.replay_archive_events()["status"] == "verified"


# -- evolve() ----------------------------------------------------------------


def test_permissive_default_run_has_no_new_manifest_blocks(tmp_path):
    problem = load_problem(_problem_dir(tmp_path, "x=1\n"))
    llm, history, manifest = _run(tmp_path, problem, "default")
    runtime = manifest["runtime"]
    assert "initial_program_validity" not in runtime
    assert "seed_initialization" not in runtime
    (seed,) = _seed_rows(history)
    assert SEED_ISLAND_METADATA_KEY not in seed["metadata"]
    assert "seed_idea_origin" not in seed["metadata"]
    assert llm.call_history


def test_strict_invalid_seed_writes_the_exit_record_and_never_calls_the_llm(tmp_path):
    problem = load_problem(_problem_dir(tmp_path, "x=1\n", "INVALID = True\nx=1\n"))
    llm, history, manifest = _run(
        tmp_path,
        problem,
        "strict",
        initial_program_validity_policy=ALPHAEVOLVE_STRICT,
        seed_idea_origins=["simple_baseline", "random_construction"],
    )
    runtime = manifest["runtime"]
    assert runtime["stop_reason"] == STRICT_STOP_REASON
    exit_record = runtime["initial_program_validity"]
    assert exit_record["error_type"] == "InitialProgramValidityError"
    assert exit_record["decision"] == "stopped_before_mutation"
    assert exit_record["failure_codes"] == ["seed_evaluator_invalid"]
    assert exit_record["report"]["seed_count"] == 2
    assert llm.call_history == []
    assert all(row["metadata"]["candidate_type"] == "seed" for row in history)
    assert [row["metadata"]["seed_idea_origin"] for row in _seed_rows(history)] == [
        "simple_baseline",
        "random_construction",
    ]


def test_strict_valid_seed_matrix_spreads_seeds_and_records_origins(tmp_path):
    problem = load_problem(
        _problem_dir(tmp_path, "x=1\n", "x=1\n# random\n", "x=1\n# hint\n# more\n")
    )
    origins = ["simple_baseline", "random_construction", "researcher_hint"]
    llm, history, manifest = _run(
        tmp_path,
        problem,
        "matrix",
        initial_program_validity_policy=ALPHAEVOLVE_STRICT,
        n_islands=2,
        seed_island_assignment=SEED_INDEX_MODULO,
        seed_idea_origins=origins,
    )
    runtime = manifest["runtime"]
    assert runtime["stop_reason"] != STRICT_STOP_REASON
    assert "initial_program_validity" not in runtime
    assert runtime["seed_initialization"] == {
        "seed_island_assignment": SEED_INDEX_MODULO,
        "n_islands": 2,
        "topology": "ring",
        "seed_island_ids": [0, 1, 0],
        "seed_idea_origins": origins,
    }
    seeds = _seed_rows(history)
    assert [row["metadata"]["seed_idea_origin"] for row in seeds] == origins
    assert [row["metadata"][SEED_ISLAND_METADATA_KEY]["island_id"] for row in seeds] == [
        0,
        1,
        0,
    ]
    manifest_origins = [
        source["seed_idea_origin"]
        for source in manifest["problem"]["seed_sources"]
    ]
    assert manifest_origins == origins
    seed_ids = {row["id"] for row in seeds}
    seed_islands = [
        row["island_id"]
        for row in _archive_rows(tmp_path, "matrix")
        if row.get("event_type") == "admission" and row["program_id"] in seed_ids
    ]
    assert seed_islands == [0, 1, 0]
    assert llm.call_history


def test_mismatched_origin_count_fails_before_any_evaluation(tmp_path):
    problem = load_problem(_problem_dir(tmp_path, "x=1\n", "x=1\n# b\n"))
    llm = _FakeLLM()
    config = Config(
        max_generations=1,
        log_dir=str(tmp_path / "runs"),
        problem_name="bad-origins",
        seed_idea_origins=["simple_baseline", "random_construction", "researcher_hint"],
    )
    with patch.object(loop_module, "build_llm", return_value=llm):
        with pytest.raises(ValueError, match="3 labels for 2 seeds"):
            evolve(problem, config)
    assert llm.call_history == []
    assert not (tmp_path / "runs" / "bad-origins" / "history.jsonl").exists()
