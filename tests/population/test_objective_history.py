"""Objective history snapshots and their validation (offline, no LLM calls)."""

from __future__ import annotations

import copy
import json

import pytest

from libreevolve.population.objective_history import (
    OBJECTIVE_FRONTIER_SCHEMA,
    objective_frontier_snapshot,
    objective_history_snapshot,
    objective_metric_archives_snapshot,
    objective_metric_leaders_snapshot,
    validate_objective_history_summary,
)
from libreevolve.population.program import Program

METRICS = ["speed", "accuracy"]


def _program(
    program_id: str,
    speed: float | None,
    accuracy: float | None,
    *,
    selection_score: float | None = None,
    generation: int = 1,
    is_valid: bool = True,
    reason: str = "empty_cell",
) -> Program:
    normalized = {
        name: value
        for name, value in (("speed", speed), ("accuracy", accuracy))
        if value is not None
    }
    metadata: dict = {
        "normalized_metrics": normalized,
        "archive_admission": {
            "reason": reason,
            "evaluation_is_valid": is_valid,
            "descriptors": {},
        },
    }
    if selection_score is not None:
        metadata["selection_score"] = selection_score
    return Program(
        id=program_id,
        code="x=1",
        fitness=0.5,
        generation=generation,
        metadata=metadata,
        evaluation={"is_valid": is_valid},
    )


def _programs() -> list[Program]:
    return [
        _program("fast", 0.9, 0.2, selection_score=0.55),
        _program("accurate", 0.2, 0.9, selection_score=0.55),
        _program("balanced", 0.6, 0.6, selection_score=0.6),
        _program("dominated", 0.5, 0.5, selection_score=0.5),
        _program("partial", 0.99, None, selection_score=0.99),
        _program("invalid", 1.0, 1.0, is_valid=False),
        _program("gated", 1.0, 1.0, reason="below_threshold"),
    ]


def test_frontier_keeps_only_eligible_non_dominated_complete_vectors():
    snapshot = objective_frontier_snapshot(_programs(), METRICS)
    assert snapshot["schema"] == OBJECTIVE_FRONTIER_SCHEMA
    assert snapshot["program_count_considered"] == 4
    assert snapshot["frontier_size"] == 3
    # Highest selection score first, then program id.
    assert [record["program_id"] for record in snapshot["programs"]] == [
        "balanced",
        "accurate",
        "fast",
    ]
    reversed_snapshot = objective_frontier_snapshot(list(reversed(_programs())), METRICS)
    assert reversed_snapshot == snapshot


def test_frontier_is_bounded_and_reports_true_size():
    snapshot = objective_frontier_snapshot(_programs(), METRICS, limit=1)
    assert snapshot["frontier_size"] == 3
    assert snapshot["retained_frontier_size"] == 1
    assert snapshot["retention_limit"] == 1
    with pytest.raises(ValueError, match="limit"):
        objective_frontier_snapshot(_programs(), METRICS, limit=-1)


def test_frontier_excludes_failed_program_ids():
    snapshot = objective_frontier_snapshot(
        _programs(), METRICS, failed_program_ids={"balanced"}
    )
    ids = [record["program_id"] for record in snapshot["programs"]]
    assert "balanced" not in ids
    assert "dominated" in ids  # no longer dominated once "balanced" is gone


def test_leaders_and_archives_rank_per_metric():
    leaders = objective_metric_leaders_snapshot(_programs(), METRICS)
    assert [(r["metric"], r["program_id"]) for r in leaders["leaders"]] == [
        ("speed", "partial"),
        ("accuracy", "accurate"),
    ]
    archives = objective_metric_archives_snapshot(_programs(), METRICS, limit=2)
    speed, accuracy = archives["archives"]
    assert speed["program_count_considered"] == 5
    assert [r["program_id"] for r in speed["programs"]] == ["partial", "fast"]
    assert [r["program_id"] for r in accuracy["programs"]] == ["accurate", "balanced"]
    assert speed["programs"][0]["normalized_metrics"] == {"speed": 0.99}


def test_selection_score_outside_unit_interval_is_recorded_as_null():
    program = _program("loud", 0.5, 0.5, selection_score=3.0)
    snapshot = objective_frontier_snapshot([program], METRICS)
    assert snapshot["programs"][0]["selection_score"] is None
    assert validate_objective_history_summary(
        objective_history_snapshot([program], METRICS)
    ).ok


def test_builders_reject_bad_metric_order():
    with pytest.raises(ValueError, match="unique"):
        objective_frontier_snapshot([], ["speed", "speed"])
    with pytest.raises(ValueError, match="sequence"):
        objective_frontier_snapshot([], "speed")
    with pytest.raises(ValueError, match="safe metric"):
        objective_metric_leaders_snapshot([], ["bad name"])


def test_builders_do_not_mutate_programs():
    programs = _programs()
    before = copy.deepcopy([program.__dict__ for program in programs])
    objective_history_snapshot(programs, METRICS)
    assert [program.__dict__ for program in programs] == before


def test_generated_history_validates(tmp_path):
    history = objective_history_snapshot(_programs(), METRICS)
    result = validate_objective_history_summary(history)
    assert result.ok, result.issues
    assert result.diagnostic_ready
    assert result.primary_archive_policy_ready is False
    assert result.metric_order == METRICS
    assert result.frontier_program_count == 3
    assert result.leader_count == 2
    assert result.archive_count == 2

    manifest = {"runtime": {"history": history}}
    assert validate_objective_history_summary(manifest).ok
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    assert validate_objective_history_summary(path).ok
    assert validate_objective_history_summary(str(path)).ok


def test_empty_history_validates():
    assert validate_objective_history_summary(objective_history_snapshot([], METRICS)).ok


def _codes(history) -> set[str]:
    return {issue.code for issue in validate_objective_history_summary(history).issues}


def test_validator_reports_dominated_and_duplicate_frontier_programs():
    history = objective_history_snapshot(_programs(), METRICS)
    dominated = copy.deepcopy(history)
    dominated["objective_frontier"]["programs"].append(
        {
            "program_id": "dominated",
            "generation": 1,
            "selection_score": 0.5,
            "normalized_metrics": {"speed": 0.5, "accuracy": 0.5},
        }
    )
    dominated["objective_frontier"]["retained_frontier_size"] += 1
    dominated["objective_frontier"]["frontier_size"] += 1
    assert "objective_frontier_contains_dominated_program" in _codes(dominated)

    duplicate = copy.deepcopy(history)
    frontier = duplicate["objective_frontier"]
    frontier["programs"].append(copy.deepcopy(frontier["programs"][0]))
    frontier["retained_frontier_size"] += 1
    frontier["frontier_size"] += 1
    assert "objective_frontier_duplicate_program" in _codes(duplicate)


def test_validator_reports_count_schema_and_order_mismatches():
    history = objective_history_snapshot(_programs(), METRICS)
    broken = copy.deepcopy(history)
    broken["objective_frontier"]["retained_frontier_size"] = 99
    broken["objective_frontier"]["schema"] = "libreevolve.objective_frontier.v0"
    broken["objective_metric_leaders"]["metric_order"] = ["accuracy", "speed"]
    broken["objective_metric_archives"]["archive_count"] = 7
    broken["objective_metric_archives"]["archives"][0]["retention_limit"] = 0
    codes = _codes(broken)
    assert {
        "objective_frontier_retained_count_mismatch",
        "invalid_objective_frontier_schema",
        "objective_metric_leaders_metric_order_mismatch",
        "objective_metric_archives_count_mismatch",
        "objective_metric_archive_retention_limit_exceeded",
    } <= codes


def test_validator_reports_out_of_range_and_unsafe_values():
    history = objective_history_snapshot(_programs(), METRICS)
    broken = copy.deepcopy(history)
    record = broken["objective_frontier"]["programs"][0]
    record["normalized_metrics"]["speed"] = 1.5
    record["program_id"] = "../escape"
    record["generation"] = True
    leader = broken["objective_metric_leaders"]["leaders"][0]
    leader["normalized_metric"] = 0.1  # disagrees with its own vector
    broken["objective_metric_archives"]["limitations"] = []
    codes = _codes(broken)
    assert "invalid_objective_frontier_programs_0_metric_value" in codes
    assert "invalid_objective_frontier_programs_0_program_id" in codes
    assert "invalid_objective_frontier_programs_0_generation" in codes
    assert "objective_metric_leaders_leaders_0_metric_value_mismatch" in codes
    assert "missing_objective_metric_archives_limitations" in codes


def test_validator_reports_unreadable_inputs(tmp_path):
    missing = validate_objective_history_summary(tmp_path / "absent.json")
    assert [issue.code for issue in missing.issues] == ["read_error"]
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert [i.code for i in validate_objective_history_summary(bad).issues] == [
        "invalid_json"
    ]
    for value in (42, [], {"unrelated": 1}):
        result = validate_objective_history_summary(value)
        assert not result.ok
        assert not result.diagnostic_ready
