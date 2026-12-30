"""Opt-in history queries as prompt inspirations, without provider calls."""

import json
import random

import pytest

from libreevolve.core.config import Config, ConfigError
from libreevolve.core.database import ProgramDatabase, replay_sampling_decision
from libreevolve.core.jsonl import StrictJsonlError
from libreevolve.population.program import Program
from libreevolve.population.resurfacing import eligible_programs
from tests.core.test_loop import TO_2, _generated, _run


def _archive(tmp_path, *, elite_archive_size=1, **options):
    config = Config(
        log_dir=str(tmp_path), n_islands=1, map_elites_bins=1, elite_archive_size=elite_archive_size,
        seed=19, **options,
    )
    rng = random.Random(config.seed)
    db = ProgramDatabase(config, rng=rng, objective_schema={
        "metrics": [
            {"name": name, "primary": index == 0, "direction": "maximize", "bounds": [0, 1]}
            for index, name in enumerate(("speed", "accuracy"))
        ],
        "primary_metric": "speed", "primary_bounds": [0, 1], "metric_count": 2,
    })

    def add(pid, speed, accuracy, *, valid=True, failed=False, reuse=None, root="seed"):
        metrics = {"speed": speed, "accuracy": accuracy}
        program = Program(
            id=pid, code=f"value = {pid!r}", generation=int(root is not None),
            parent_id=root, lineage=[root] if root else [], fitness=speed,
            metrics=metrics, metadata={"normalized_metrics": metrics},
            evaluation={"is_valid": valid, "llm_feedback": [
                {"name": "clarity", "normalized_score": accuracy},
                {"name": "other", "normalized_score": speed},
            ]},
        )
        if reuse:
            program.metadata["duplicate_work_lineage"] = {"original_evaluation": {"program_id": reuse}}
        event = db.admit(program)
        if failed:
            db.log_failure(program, db.logged_program("seed"), "mutation", None, event)
        db.log(program)
        return program

    parent = add("seed", 1.0, 1.0, root=None)
    add("fast", 0.8, 0.2)
    add("mid", 0.7, 0.3)
    add("accurate", 0.1, 0.9, root=None)
    add("reuse", 0.8, 0.2, reuse="fast")
    add("parent-repeat", 1.0, 1.0, reuse="seed")
    add("failed", 0.95, 0.99, failed=True)
    add("invalid", 1.0, 1.0, valid=False)
    add("below", -0.1, 1.0)
    return db, parent, rng


@pytest.mark.parametrize(("strategy", "expected"), [
    ("resurface_metric", ["parent-repeat", "fast", "accurate", "mid"]),
    ("resurface_feedback", ["parent-repeat", "accurate", "mid", "fast"]),
    ("resurface_novelty", ["parent-repeat", "fast", "mid", "accurate"]),
    ("resurface_lineage", ["parent-repeat", "fast", "mid"]),
])
def test_ranked_history_excludes_failures_reuses_and_parent(tmp_path, strategy, expected):
    db, parent, rng = _archive(
        tmp_path, inspiration_strategy=strategy, resurface_feedback_name="clarity",
        resurface_descriptor_name="performance",
    )
    state = rng.getstate()
    archive = db.archive_state_snapshot()
    result = db.sample_inspirations(1, parent=parent)
    assert [p.id for p in result] == expected[:1]
    decision = db.last_sampling_decision()
    assert decision["schema"] == "libreevolve.sampling_decision.v1"
    assert decision["decision_kind"] == "inspiration"
    assert decision["strategy"] == decision["effective_strategy"] == strategy
    assert decision["candidate_pool_ids"] == expected
    assert decision["policy_metadata"] == db.last_sample_metadata()
    assert decision["excluded_program_ids"] == [parent.id]
    assert decision["selected_probability_exact"] == "1/1"
    assert [c["selection_probability_exact"] for c in decision["candidates"]] == [
        "1/1", *(["0/1"] * (len(expected) - 1))
    ]
    assert not decision["rng"]["consumed"]
    assert replay_sampling_decision(decision, rng) == expected[:1]
    decision["selected_program_ids"] = expected[1:2]
    with pytest.raises(ValueError, match="does not match recorded"):
        replay_sampling_decision(decision, rng)
    result[0].metadata.clear()
    assert [p.id for p in db.sample_inspirations(10, parent=parent)] == expected
    assert rng.getstate() == state
    assert db.archive_state_snapshot() == archive


def test_quarantined_history_is_never_a_candidate(tmp_path):
    db, parent, _ = _archive(tmp_path, inspiration_strategy="resurface_metric")
    candidate = Program(
        id="quarantined", code="x = 7", fitness=0.99, evaluation={"is_valid": True},
        metrics={"speed": 0.99}, metadata={"normalized_metrics": {"speed": 0.99}},
    )
    db.admit(candidate)
    candidate.generation = -1
    with pytest.raises(StrictJsonlError, match="generation"):
        db.log(candidate)
    db.sample_inspirations(10, parent=parent)
    assert candidate.id not in db.last_sampling_decision()["candidate_pool_ids"]


def test_failed_source_reuses_share_one_deterministic_candidate(tmp_path):
    db, parent, _ = _archive(tmp_path, inspiration_strategy="resurface_metric")
    reuses = []
    for pid in ("reuse-z", "reuse-a"):
        program = Program(
            id=pid, code=f"value = {pid!r}", fitness=0.95,
            metrics={"speed": 0.95}, evaluation={"is_valid": True},
            metadata={"normalized_metrics": {"speed": 0.95},
                      "duplicate_work_lineage": {"original_evaluation": {"program_id": "failed"}}},
        )
        db.admit(program)
        db.log(program)
        reuses.append(program)

    selected = db.sample_inspirations(10, parent=parent)
    assert [p.id for p in selected].count("reuse-a") == 1
    assert "reuse-z" not in [p.id for p in selected]
    assert "failed" not in db.last_sampling_decision()["candidate_pool_ids"]
    assert [p.id for p in eligible_programs(reuses)] == ["reuse-a"]
    assert [p.id for p in eligible_programs(reuses[::-1])] == ["reuse-a"]


@pytest.mark.parametrize("scope", ["lineage", "cell_occupants"])
def test_failed_source_reuse_matches_parent_lineage_or_live_cell(tmp_path, scope):
    options = {"sampling_eligibility_scope": "cell_occupants"} if scope == "cell_occupants" else {}
    db, parent, _ = _archive(tmp_path, **options)
    for pid, root, fitness in (("reuse-a", "other", 0.95), ("reuse-z", "seed", 1.1)):
        program = Program(
            id=pid, code=f"value = {pid!r}", fitness=fitness, generation=1,
            parent_id=root, lineage=[root], metrics={"speed": 0.95},
            evaluation={"is_valid": True},
            metadata={"normalized_metrics": {"speed": 0.95},
                      "duplicate_work_lineage": {"original_evaluation": {"program_id": "failed"}}},
        )
        db.admit(program)
        db.log(program)

    strategy = "resurface_lineage" if scope == "lineage" else "resurface_metric"
    selected = db.sample_inspirations(10, parent=parent, strategy=strategy)
    assert "reuse-z" in [p.id for p in selected]
    assert "reuse-a" not in [p.id for p in selected]
    assert "failed" not in db.last_sampling_decision()["candidate_pool_ids"]


def test_interleaved_metrics_collapse_reuses_matching_different_metrics(tmp_path):
    db, parent, _ = _archive(tmp_path)
    for pid, metric in (("reuse-a", "speed"), ("reuse-z", "accuracy")):
        program = Program(
            id=pid, code=f"value = {pid!r}", fitness=0.99,
            metrics={metric: 0.99}, evaluation={"is_valid": True},
            metadata={"normalized_metrics": {metric: 0.99},
                      "duplicate_work_lineage": {"original_evaluation": {"program_id": "failed"}}},
        )
        db.admit(program)
        db.log(program)
    selected = db.sample_inspirations(10, parent=parent, strategy="resurface_metric")
    ids = [p.id for p in selected]
    assert "reuse-a" in ids
    assert "reuse-z" not in ids


def test_default_keeps_retained_draw_and_seed_state(tmp_path):
    old, parent, old_rng = _archive(tmp_path / "retained", elite_archive_size=6)
    new, _, new_rng = _archive(tmp_path / "prompt", elite_archive_size=6)
    expected = old.sample_diverse(2, exclude_ids={parent.id})
    assert len(expected) == 2
    selected = new.sample_inspirations(2, parent=parent)
    assert [p.id for p in selected] == [p.id for p in expected]
    assert old.last_sampling_decision() == new.last_sampling_decision()
    assert old_rng.getstate() == new_rng.getstate()


def test_explicit_cell_policy_and_missing_grader_do_not_fall_back(tmp_path):
    db, parent, rng = _archive(tmp_path, sampling_eligibility_scope="cell_occupants")
    assert db.sample_inspirations(5, parent=parent, strategy="resurface_metric") == []
    assert replay_sampling_decision(db.last_sampling_decision(), rng) == []
    db, parent, _ = _archive(tmp_path / "other", resurface_feedback_name="absent")
    assert db.sample_inspirations(5, parent=parent, strategy="resurface_feedback") == []
    assert db.last_sample_metadata()["selected_program_ids"] == []
    assert db.sample_inspirations(0, parent=parent, strategy="resurface_novelty") == []
    assert db.last_sample_metadata()["resurfacing_query"] == {"descriptor": "diversity"}


@pytest.mark.parametrize("options", [
    {"inspiration_strategy": "resurface_feedback"},
    {"resurface_feedback_name": ""},
    {"resurface_descriptor_name": "not an axis"},
])
def test_invalid_query_configuration_is_rejected(options):
    with pytest.raises(ConfigError, match="resurface_"):
        Config(**options)


@pytest.mark.parametrize("strategy", ["resurface_metric", "resurface_novelty"])
def test_scripted_run_revisits_valid_losing_cell_in_prompt(tmp_path, strategy):
    config = Config(
        log_dir=str(tmp_path / "runs"), problem_name="history", mutation_mode="diff",
        seed=11, n_islands=1, map_elites_bins=1, elite_archive_size=1,
        max_generations=4, max_evaluations=5, max_llm_calls=4, max_llm_provider_attempts=4,
        parent_selection_strategy="exploit", inspiration_strategy=strategy,
        num_inspirations=1,
    )
    # Make the rejected child's code distinct even with the shared workspace header.
    novel = f"x=3\nnovel_candidate = sum({list(range(128))})"
    responses = [TO_2] + [
        f"<<<SEARCH\nx=2\n===\n{replacement}\n>>>REPLACE"
        for replacement in ("INVALID=1", novel, "x=4")
    ]
    _, run_dir, llm, _ = _run(tmp_path, config, responses)
    winner, invalid, rejected, last = _generated(run_dir)
    admission = rejected["metadata"]["archive_admission"]
    assert admission["reason"] == "not_improving_cell"
    assert not admission["admitted"] and not admission["sampling_eligible"]
    assert admission["descriptors"]["diversity"] > 0.5
    assert last["parent_id"] == winner["id"]
    assert "novel_candidate = sum(" in llm.prompts[-1]
    selection = last["metadata"]["inspiration_selection"]
    assert selection["selected_program_ids"] == [rejected["id"]]
    assert selection["strategy_source"] == "config"
    decision = selection["sampling_decision"]
    assert decision["selected_program_ids"] == selection["selected_program_ids"]
    assert invalid["id"] not in decision["candidate_pool_ids"]
    assert winner["id"] not in decision["candidate_pool_ids"]
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["config"]["inspiration_strategy"] == strategy
