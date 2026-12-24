"""Multi-metric niche-diverse inspiration sampling (offline, no LLM calls)."""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path
import random

import pytest

from libreevolve.core.config import Config, ConfigError
from libreevolve.core.database import ProgramDatabase, replay_sampling_decision
from libreevolve.core.prompt import (
    PROMPT_CONTEXT_POLICY_INSPIRATION_STRATEGIES,
    PromptSampler,
    PromptTemplateError,
    inspiration_role_provenance,
)
from libreevolve.core.prompt_context_policy import validate_prompt_context_policy
from libreevolve.population.metric_diverse import (
    METRIC_DIVERSE_PLAN_SCHEMA,
    METRIC_DIVERSE_PROBABILITY_MODEL,
    plan_metric_diverse_inspirations,
    replay_metric_diverse_plan,
)
from libreevolve.population.program import ObjectiveScoreVector, Program
from libreevolve.problems.loader import Problem

# A 2-objective trade-off: fitness strongly prefers speed, so scalar
# selection collapses every slot onto the speed niche.
TRADE_OFF_ROWS = [
    ("speed-0", 0.95, 0.10, 0.90),
    ("speed-1", 0.90, 0.15, 0.88),
    ("speed-2", 0.85, 0.20, 0.86),
    ("speed-3", 0.80, 0.22, 0.84),
    ("acc-0", 0.10, 0.95, 0.30),
    ("mid-0", 0.50, 0.50, 0.50),
    ("dom-0", 0.05, 0.05, 0.04),
]


def _schema(metrics: list[tuple[str, str]]) -> dict:
    return {
        "metrics": [
            {
                "name": name,
                "direction": direction,
                "primary": index == 0,
                "bounds": [0.0, 1.0],
            }
            for index, (name, direction) in enumerate(metrics)
        ],
        "primary_metric": metrics[0][0],
        "primary_bounds": [0.0, 1.0],
        "metric_count": len(metrics),
    }


def _db(tmp_path, metrics, seed: int = 42) -> ProgramDatabase:
    return ProgramDatabase(
        Config(log_dir=str(tmp_path / "runs"), problem_name="t", n_islands=1),
        objective_schema=_schema(metrics),
        rng=random.Random(seed),
    )


def _program(index: int, program_id: str, fitness: float, metrics: dict) -> Program:
    return Program(
        id=program_id,
        code="x=" + "1" * (index * 40 + 1),
        fitness=fitness,
        metrics=dict(metrics),
        evaluation={"is_valid": True},
    )


def _trade_off_db(tmp_path, seed: int = 42) -> ProgramDatabase:
    db = _db(tmp_path, [("speed", "maximize"), ("accuracy", "maximize")], seed)
    for index, (program_id, speed, accuracy, fitness) in enumerate(TRADE_OFF_ROWS):
        db.admit(
            _program(index, program_id, fitness, {"speed": speed, "accuracy": accuracy})
        )
    assert len(db._islands._retained_programs()) == len(TRADE_OFF_ROWS)
    return db


def _rng_copy(db: ProgramDatabase) -> random.Random:
    clone = random.Random()
    clone.setstate(db._islands._rng.getstate())
    return clone


def _probabilities(decision: dict) -> dict[str, Fraction]:
    return {
        entry["program_id"]: Fraction(entry["selection_probability_exact"])
        for entry in decision["candidates"]
    }


def _speed_niche(program: Program) -> bool:
    return program.metrics["speed"] > program.metrics["accuracy"]


def test_two_objective_trade_off_avoids_single_metric_collapse(tmp_path):
    db = _trade_off_db(tmp_path)

    scalar = db.sample_diverse(2, strategy="selection")
    assert all(_speed_niche(program) for program in scalar)

    replay_rng = _rng_copy(db)
    diverse = db.sample_diverse(2, strategy="metric_diverse")
    decision = db.last_sampling_decision()

    assert [program.id for program in diverse] == ["speed-0", "acc-0"]
    assert {_speed_niche(program) for program in diverse} == {True, False}
    assert decision["strategy"] == "metric_diverse"
    assert decision["effective_strategy"] == "metric_diverse"
    assert decision["probability_model"] == METRIC_DIVERSE_PROBABILITY_MODEL
    assert decision["probability_kind"] == "inclusion"
    metadata = decision["policy_metadata"]
    assert metadata["distinct_metric_niches_covered"] == ["speed", "accuracy"]
    assert metadata["available_metric_niches"] == ["speed", "accuracy"]
    assert metadata["selected_inspiration_roles"] == [
        {
            "program_id": "speed-0",
            "slot_index": 0,
            "role": "metric_leader",
            "metric_niches": ["speed"],
        },
        {
            "program_id": "acc-0",
            "slot_index": 1,
            "role": "metric_leader",
            "metric_niches": ["accuracy"],
        },
    ]
    assert metadata["target_metrics"] == [
        {"metric": "speed", "program_id": "speed-0"},
        {"metric": "accuracy", "program_id": "acc-0"},
    ]
    assert db.last_sample_metadata() == metadata
    # Both leaders are guaranteed; nothing random was drawn.
    probabilities = _probabilities(decision)
    assert probabilities["speed-0"] == probabilities["acc-0"] == 1
    assert sum(probabilities.values()) == 2
    assert decision["rng"]["consumed"] is False
    assert decision["rng"]["draws"] == []
    assert decision["metric_diverse_plan"]["schema"] == METRIC_DIVERSE_PLAN_SCHEMA
    assert replay_sampling_decision(decision, replay_rng) == ["speed-0", "acc-0"]


def test_frontier_overflow_records_exact_inclusion_and_replays(tmp_path):
    db = _trade_off_db(tmp_path)
    replay_rng = _rng_copy(db)

    selected = db.sample_diverse(3, strategy="metric_diverse")
    decision = db.last_sampling_decision()
    plan = decision["metric_diverse_plan"]

    # Leaders fill two slots; the third is a uniform draw from the four
    # remaining non-dominated programs (dom-0 is dominated by mid-0).
    assert plan["deterministic_prefix_ids"] == ["speed-0", "acc-0"]
    assert plan["sample_pool"] == "pareto_frontier"
    assert sorted(plan["sample_pool_ids"]) == ["mid-0", "speed-1", "speed-2", "speed-3"]
    assert plan["sample_size"] == 1
    assert "dom-0" not in plan["frontier_program_ids"]
    probabilities = _probabilities(decision)
    assert probabilities["speed-0"] == probabilities["acc-0"] == 1
    for program_id in plan["sample_pool_ids"]:
        assert probabilities[program_id] == Fraction(1, 4)
    assert probabilities["dom-0"] == 0
    assert sum(probabilities.values()) == 3
    assert Fraction(decision["selected_probability_exact"]) == Fraction(1, 4)
    assert decision["rng"]["consumed"] is True
    assert decision["rng"]["draws"] == [
        {
            "method": "random.sample",
            "population_size": 4,
            "sample_size": 1,
            "pool": "pareto_frontier",
        }
    ]
    roles = decision["policy_metadata"]["selected_inspiration_roles"]
    assert [role["role"] for role in roles] == [
        "metric_leader",
        "metric_leader",
        "pareto_frontier",
    ]
    assert roles[2]["program_id"] == selected[2].id
    assert replay_sampling_decision(decision, replay_rng) == [
        program.id for program in selected
    ]
    assert replay_rng.getstate() == db._islands._rng.getstate()


def test_leader_overflow_samples_leaders_uniformly(tmp_path):
    metrics = [("a", "maximize"), ("b", "maximize"), ("c", "maximize")]
    db = _db(tmp_path, metrics)
    rows = [
        ("lead-a", {"a": 0.9, "b": 0.1, "c": 0.1}, 0.9),
        ("lead-b", {"a": 0.1, "b": 0.9, "c": 0.1}, 0.5),
        ("lead-c", {"a": 0.1, "b": 0.1, "c": 0.9}, 0.4),
    ]
    for index, (program_id, values, fitness) in enumerate(rows):
        db.admit(_program(index, program_id, fitness, values))
    replay_rng = _rng_copy(db)

    selected = db.sample_diverse(2, strategy="metric_diverse")
    decision = db.last_sampling_decision()

    assert decision["metric_diverse_plan"]["sample_pool"] == "metric_leaders"
    assert all(
        probability == Fraction(2, 3)
        for probability in _probabilities(decision).values()
    )
    assert Fraction(decision["selected_probability_exact"]) == Fraction(1, 6)
    covered = decision["policy_metadata"]["distinct_metric_niches_covered"]
    assert len(covered) == 2
    assert replay_sampling_decision(decision, replay_rng) == [
        program.id for program in selected
    ]


def test_selection_fill_only_after_every_leader_and_frontier_member(tmp_path):
    db = _trade_off_db(tmp_path)

    selected = db.sample_diverse(10, exclude_ids={"speed-1"}, strategy="metric_diverse")
    decision = db.last_sampling_decision()

    ids = [program.id for program in selected]
    assert "speed-1" not in ids
    assert ids[:2] == ["speed-0", "acc-0"]
    assert ids[-1] == "dom-0"
    assert len(ids) == len(TRADE_OFF_ROWS) - 1
    roles = {
        role["program_id"]: role["role"]
        for role in decision["policy_metadata"]["selected_inspiration_roles"]
    }
    assert roles["dom-0"] == "selection_fill"
    assert {roles[name] for name in ("speed-2", "speed-3", "mid-0")} == {
        "pareto_frontier"
    }
    assert decision["rng"]["draws"] == []
    assert all(probability == 1 for probability in _probabilities(decision).values())


def test_minimize_objective_direction_picks_lowest_value_leader(tmp_path):
    db = _db(tmp_path, [("score", "maximize"), ("latency", "minimize")])
    rows = [
        ("best-score", {"score": 0.9, "latency": 0.9}, 0.9),
        ("fast", {"score": 0.2, "latency": 0.05}, 0.2),
        ("slow-mid", {"score": 0.5, "latency": 0.95}, 0.5),
    ]
    for index, (program_id, values, fitness) in enumerate(rows):
        db.admit(_program(index, program_id, fitness, values))

    selected = db.sample_diverse(2, strategy="metric_diverse")

    assert [program.id for program in selected] == ["best-score", "fast"]
    leaders = db.last_sampling_decision()["metric_diverse_plan"]["metric_leaders"]
    assert leaders == [
        {"metric": "score", "program_id": "best-score"},
        {"metric": "latency", "program_id": "fast"},
    ]


def test_single_metric_falls_back_to_selection_and_says_so(tmp_path):
    db = _db(tmp_path, [("score", "maximize")])
    for index, fitness in enumerate([0.2, 0.8, 0.5]):
        db.admit(_program(index, f"p-{index}", fitness, {"score": fitness}))
    replay_rng = _rng_copy(db)

    selected = db.sample_diverse(2, strategy="metric_diverse")
    decision = db.last_sampling_decision()

    assert [program.id for program in selected] == ["p-1", "p-2"]
    assert decision["effective_strategy"] == "selection"
    assert decision["policy_metadata"]["fallback_strategy"] == "selection"
    assert (
        decision["policy_metadata"]["fallback_reason"]
        == "fewer_than_two_comparable_objectives"
    )
    assert decision["policy_metadata"]["distinct_metric_niches_covered"] == []
    assert replay_sampling_decision(decision, replay_rng) == ["p-1", "p-2"]


def test_programs_without_complete_objective_vector_only_fill(tmp_path):
    db = _db(tmp_path, [("speed", "maximize"), ("accuracy", "maximize")])
    db.admit(_program(0, "speed", 0.9, {"speed": 0.9, "accuracy": 0.1}))
    db.admit(_program(1, "acc", 0.2, {"speed": 0.1, "accuracy": 0.9}))
    db.admit(_program(2, "partial", 0.95, {"speed": 0.99}))

    selected = db.sample_diverse(3, strategy="metric_diverse")
    decision = db.last_sampling_decision()

    assert {program.id for program in db._islands._retained_programs()} == {
        "speed",
        "acc",
        "partial",
    }
    # "partial" has the best selection score but no complete objective
    # vector, so it can neither lead a metric nor join the frontier.
    assert [program.id for program in selected] == ["speed", "acc", "partial"]
    plan = decision["metric_diverse_plan"]
    assert plan["programs_without_objective_vector"] == ["partial"]
    assert decision["policy_metadata"]["selected_inspiration_roles"][2]["role"] == (
        "selection_fill"
    )


def test_replay_rejects_tampered_plan(tmp_path):
    db = _trade_off_db(tmp_path)
    replay_rng = _rng_copy(db)
    db.sample_diverse(3, strategy="metric_diverse")
    decision = db.last_sampling_decision()
    decision["metric_diverse_plan"]["deterministic_prefix_ids"] = ["acc-0", "speed-0"]

    with pytest.raises(ValueError, match="does not match recorded"):
        replay_sampling_decision(decision, replay_rng)

    with pytest.raises(ValueError, match="plan record"):
        replay_metric_diverse_plan({"schema": "other"}, random.Random(0))
    with pytest.raises(ValueError, match="sample_size"):
        replay_metric_diverse_plan(
            {
                "schema": METRIC_DIVERSE_PLAN_SCHEMA,
                "deterministic_prefix_ids": [],
                "sample_pool_ids": ["a"],
                "sample_size": 2,
                "deterministic_suffix_ids": [],
            },
            random.Random(0),
        )


def test_planner_is_deterministic_for_equal_rng_state():
    objectives = [
        {"name": "x", "direction": "maximize", "bounds": (0.0, 1.0)},
        {"name": "y", "direction": "maximize", "bounds": (0.0, 1.0)},
    ]
    programs = [
        Program(
            id=f"p{index}",
            code=f"x={index}",
            fitness=0.5,
            metrics={"x": index / 10, "y": 1 - index / 10},
            evaluation={"is_valid": True},
        )
        for index in range(1, 10)
    ]

    def vector(program: Program) -> ObjectiveScoreVector:
        return ObjectiveScoreVector.from_metrics(program.metrics, objectives)

    first = plan_metric_diverse_inspirations(programs, 4, vector, random.Random(3))
    second = plan_metric_diverse_inspirations(programs, 4, vector, random.Random(3))
    assert first.selected_ids == second.selected_ids
    assert first.selected_ids[:2] == ["p9", "p1"]
    assert first.sample_pool == "pareto_frontier"
    assert first.probabilities[first.selected_ids[2]] == Fraction(2, 7)
    rng = random.Random(3)
    assert replay_metric_diverse_plan(first.plan_record(), rng) == first.selected_ids

    with pytest.raises(ValueError, match="non-negative"):
        plan_metric_diverse_inspirations(programs, -1, vector, random.Random(0))


def test_strategy_is_accepted_by_config_and_prompt_context_policy(tmp_path):
    assert "metric_diverse" in PROMPT_CONTEXT_POLICY_INSPIRATION_STRATEGIES
    Config(
        log_dir=str(tmp_path), problem_name="t", inspiration_strategy="metric_diverse"
    ).validate()
    with pytest.raises(ConfigError):
        Config(
            log_dir=str(tmp_path), problem_name="t", inspiration_strategy="nope"
        ).validate()
    policy = validate_prompt_context_policy({"inspiration_strategy": "metric_diverse"})
    assert policy["inspiration_strategy"] == "metric_diverse"


def _problem() -> Problem:
    return Problem(
        name="demo",
        task_description="Improve solve().",
        metrics=[
            {"name": "speed", "primary": True, "bounds": [0.0, 1.0]},
            {"name": "accuracy", "bounds": [0.0, 1.0]},
        ],
        primary_metric="speed",
        primary_bounds=(0.0, 1.0),
        validate_path=Path("validate.py"),
        initial_programs=["x=1"],
        problem_dir=Path("."),
    )


def test_prompt_provenance_records_roles_and_niches(tmp_path):
    db = _trade_off_db(tmp_path)
    parent = db.best()
    inspirations = db.sample_diverse(
        3, exclude_ids={parent.id}, strategy="metric_diverse"
    )
    selection = db.last_sample_metadata()
    sampler = PromptSampler()

    sampler.build(
        parent,
        inspirations,
        _problem(),
        extra_context="",
        inspiration_selection=selection,
    )
    provenance = sampler.last_metadata["inspiration_provenance"]

    assert provenance["schema"] == "libreevolve.inspiration_role_provenance.v1"
    assert provenance["selection_strategy"] == "metric_diverse"
    assert provenance["visible_count"] == 3
    roles = provenance["selected_inspiration_roles"]
    assert [role["program_id"] for role in roles] == [p.id for p in inspirations]
    assert roles[0]["role"] == "metric_leader"
    assert roles[1] == {
        "program_id": "acc-0",
        "visible_index": 1,
        "role": "metric_leader",
        "metric_niches": ["accuracy"],
        "role_source": "selection_metadata.selected_inspiration_roles",
    }
    assert provenance["distinct_metric_niches_covered"] == ["speed", "accuracy"]
    assert provenance["distinct_metric_niche_count"] == 2
    assert provenance["available_metric_niches"] == ["speed", "accuracy"]

    with pytest.raises(PromptTemplateError, match="inspiration_selection"):
        sampler.build(
            parent, inspirations, _problem(), "", inspiration_selection=["bad"]
        )


def test_prompt_provenance_counts_only_visible_inspirations():
    visible = [
        Program(id="lead-speed", code="x=1", fitness=0.9),
    ]
    selection = {
        "strategy": "metric_diverse",
        "metric_order": ["speed", "accuracy"],
        "selected_inspiration_roles": [
            {"program_id": "lead-speed", "role": "metric_leader", "metric_niches": ["speed"]},
            {"program_id": "lead-acc", "role": "metric_leader", "metric_niches": ["accuracy"]},
        ],
    }

    provenance = inspiration_role_provenance(visible, selection)

    assert provenance["distinct_metric_niches_covered"] == ["speed"]
    assert provenance["visible_count"] == 1


def test_prompt_provenance_for_other_strategies():
    visible = [
        Program(id="a", code="x=1", fitness=0.9),
        Program(id="b", code="x=2", fitness=0.5),
    ]
    from_metric = inspiration_role_provenance(
        visible,
        {"strategy": "metric", "target_metrics": [{"metric": "m", "program_id": "a"}]},
    )
    assert [role["role"] for role in from_metric["selected_inspiration_roles"]] == [
        "metric_leader",
        "strategy_selection",
    ]
    assert from_metric["distinct_metric_niches_covered"] == ["m"]

    bare = inspiration_role_provenance(visible, None)
    assert bare["selection_strategy"] is None
    assert bare["distinct_metric_niches_covered"] == []
    assert bare["available_metric_niches"] is None
