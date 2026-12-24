"""Offline tests for lossless multi-objective score vectors (issue #278)."""
from __future__ import annotations

import json
import math
import tempfile
from pathlib import Path

import pytest

from libreevolve.core.config import Config
from libreevolve.core.database import ProgramDatabase
from libreevolve.population.program import (
    OBJECTIVE_SCORE_VECTOR_POLICY,
    ObjectiveScore,
    ObjectiveScoreVector,
    Program,
    objective_scores_dominate,
    program_objective_scores,
)
from libreevolve.problems.problem_spec import ObjectiveSpec

OBJECTIVES = (
    {"name": "score", "direction": "maximize", "bounds": [0.0, 1.0]},
    {"name": "latency", "direction": "minimize", "bounds": [0.0, 10.0]},
    {"name": "coverage", "direction": "maximize", "bounds": [0.0, 100.0]},
)


def _vector(score: float, latency: float, coverage: float) -> ObjectiveScoreVector:
    return ObjectiveScoreVector.from_metrics(
        {"score": score, "latency": latency, "coverage": coverage}, OBJECTIVES
    )


# --- construction and normalization -------------------------------------------------


def test_from_metrics_preserves_every_raw_value_in_declared_order():
    vector = ObjectiveScoreVector.from_metrics(
        {"coverage": 40, "latency": 2.5, "score": 0.75, "unrelated": 9.0},
        OBJECTIVES,
    )

    assert vector.names == ("score", "latency", "coverage")
    assert vector.raw_metrics() == {"score": 0.75, "latency": 2.5, "coverage": 40.0}
    assert all(isinstance(value, float) for value in vector.raw_metrics().values())
    assert vector.normalized_metrics() == {
        "score": 0.75,
        "latency": 0.75,
        "coverage": 0.4,
    }
    assert vector.oriented_values() == (0.75, -2.5, 40.0)
    assert vector.clamped_names() == ()


def test_out_of_bounds_values_keep_magnitude_while_normalized_score_saturates():
    vector = _vector(score=1.7, latency=-4.0, coverage=250.0)

    assert vector.raw_metrics() == {"score": 1.7, "latency": -4.0, "coverage": 250.0}
    assert vector.normalized_metrics() == {"score": 1.0, "latency": 1.0, "coverage": 1.0}
    assert vector.clamped_names() == ("score", "latency", "coverage")


def test_minimize_normalization_inverts_polarity():
    low = ObjectiveScore("latency", "minimize", 1.0, (0.0, 10.0))
    high = ObjectiveScore("latency", "minimize", 9.0, (0.0, 10.0))

    assert low.normalized == pytest.approx(0.9)
    assert high.normalized == pytest.approx(0.1)
    assert low.oriented > high.oriented


def test_objective_spec_declarations_are_accepted():
    specs = (
        ObjectiveSpec(name="score", direction="maximize", bounds=(0.0, 1.0)),
        ObjectiveSpec(name="latency", direction="minimize", bounds=(0.0, 10.0)),
    )
    vector = ObjectiveScoreVector.from_metrics({"score": 0.5, "latency": 3.0}, specs)

    assert vector.names == ("score", "latency")
    assert [score.direction for score in vector.scores] == ["maximize", "minimize"]
    assert vector.scores[1].bounds == (0.0, 10.0)


@pytest.mark.parametrize(
    "bad_value",
    [math.nan, math.inf, -math.inf, True, False, "0.5", None, 10**400],
    ids=["nan", "inf", "-inf", "true", "false", "string", "none", "overflow-int"],
)
def test_nonfinite_or_non_numeric_objective_values_are_rejected(bad_value):
    with pytest.raises(ValueError, match="finite number"):
        _vector(score=0.5, latency=bad_value, coverage=10.0)


def test_missing_declared_objective_is_rejected_not_dropped():
    with pytest.raises(ValueError, match="'coverage' is missing"):
        ObjectiveScoreVector.from_metrics({"score": 0.5, "latency": 1.0}, OBJECTIVES)


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"direction": "up"}, "direction"),
        ({"bounds": (1.0, 1.0)}, "strictly increasing"),
        ({"bounds": (0.0, math.inf)}, "finite number"),
        ({"bounds": (0.0,)}, "pair"),
        ({"name": "is_valid"}, "reserved"),
        ({"name": "bad name"}, "manifest-safe"),
    ],
)
def test_objective_declaration_validation(kwargs, message):
    fields = {"name": "score", "direction": "maximize", "value": 0.5, "bounds": (0.0, 1.0)}
    fields.update(kwargs)
    with pytest.raises(ValueError, match=message):
        ObjectiveScore(**fields)


def test_vector_rejects_empty_and_duplicate_objectives():
    score = ObjectiveScore("score", "maximize", 0.5, (0.0, 1.0))
    with pytest.raises(ValueError, match="non-empty"):
        ObjectiveScoreVector(())
    with pytest.raises(ValueError, match="repeats"):
        ObjectiveScoreVector((score, score))
    with pytest.raises(ValueError, match="non-empty"):
        ObjectiveScoreVector.from_metrics({"score": 0.5}, ())


# --- Pareto dominance -------------------------------------------------------------


def test_dominance_compares_raw_values_beyond_the_normalized_clamp():
    better = _vector(score=3.0, latency=0.5, coverage=50.0)
    worse = _vector(score=2.0, latency=0.5, coverage=50.0)

    # Both scores normalize to 1.0, so a clamped comparison would tie.
    assert better.normalized_metrics() == worse.normalized_metrics()
    assert better.dominates(worse)
    assert not worse.dominates(better)
    assert objective_scores_dominate(better, worse)


def test_dominance_respects_minimize_direction():
    fast = _vector(score=0.5, latency=1.0, coverage=50.0)
    slow = _vector(score=0.5, latency=4.0, coverage=50.0)

    assert fast.dominates(slow)
    assert not slow.dominates(fast)


def test_tradeoffs_and_equal_vectors_do_not_dominate():
    accurate = _vector(score=0.9, latency=5.0, coverage=50.0)
    fast = _vector(score=0.6, latency=1.0, coverage=50.0)
    same = _vector(score=0.9, latency=5.0, coverage=50.0)

    assert not accurate.dominates(fast)
    assert not fast.dominates(accurate)
    assert not accurate.dominates(same)
    assert not same.dominates(accurate)


def test_dominance_rejects_incomparable_vectors():
    three = _vector(score=0.5, latency=1.0, coverage=1.0)
    flipped = ObjectiveScoreVector.from_metrics(
        {"score": 0.5, "latency": 1.0, "coverage": 1.0},
        (
            OBJECTIVES[0],
            {"name": "latency", "direction": "maximize", "bounds": [0.0, 10.0]},
            OBJECTIVES[2],
        ),
    )
    two = ObjectiveScoreVector.from_metrics(
        {"score": 0.5, "latency": 1.0}, OBJECTIVES[:2]
    )

    for other in (flipped, two):
        with pytest.raises(ValueError, match="same objectives and directions"):
            three.dominates(other)
    with pytest.raises(ValueError, match="ObjectiveScoreVector"):
        objective_scores_dominate(three, {"score": 0.5})  # type: ignore[arg-type]


# --- persistence records ----------------------------------------------------------


def test_record_round_trips_through_strict_json():
    vector = _vector(score=1.25, latency=3.0, coverage=12.5)
    record = vector.to_record()
    restored = ObjectiveScoreVector.from_record(
        json.loads(json.dumps(record, allow_nan=False))
    )

    assert record["policy"] == OBJECTIVE_SCORE_VECTOR_POLICY
    assert record["metric_order"] == ["score", "latency", "coverage"]
    assert record["objectives"][0] == {
        "name": "score",
        "direction": "maximize",
        "value": 1.25,
        "bounds": [0.0, 1.0],
        "normalized": 1.0,
        "clamped": True,
    }
    assert restored == vector


def _tampered(mutate):
    record = _vector(score=0.5, latency=3.0, coverage=12.5).to_record()
    mutate(record)
    return record


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda r: r.update(policy="normalized_declared_metric_vector_v1"), "policy"),
        (lambda r: r.update(extra=1), "unsupported fields"),
        (lambda r: r.update(metric_order=["latency", "score", "coverage"]), "metric_order"),
        (lambda r: r["objectives"][1].update(value=math.nan), "finite number"),
        (lambda r: r["objectives"][1].update(value=math.inf), "finite number"),
        (lambda r: r["objectives"][1].update(value=True), "finite number"),
        (lambda r: r["objectives"][1].update(normalized=0.5), "normalized does not match"),
        (lambda r: r["objectives"][1].update(clamped=True), "clamped does not match"),
        (lambda r: r["objectives"][1].pop("bounds"), "fields must be"),
        (lambda r: r["objectives"].append(dict(r["objectives"][0])), "repeats"),
        (lambda r: r.update(objectives={}), "must be a list"),
    ],
)
def test_record_restore_fails_closed(mutate, message):
    with pytest.raises(ValueError, match=message):
        ObjectiveScoreVector.from_record(_tampered(mutate))


# --- database admission, archive events and history -------------------------------


def _multi_objective_schema() -> dict:
    return {
        "metrics": [
            {"name": "score", "direction": "maximize", "primary": True, "bounds": [0.0, 1.0]},
            {"name": "latency", "direction": "minimize", "bounds": [0.0, 10.0]},
            {"name": "coverage", "direction": "maximize", "bounds": [0.0, 100.0]},
        ],
        "primary_metric": "score",
        "primary_bounds": [0.0, 1.0],
        "metric_count": 3,
    }


def _database(tmp_path: Path) -> tuple[ProgramDatabase, Path]:
    log_dir = tempfile.mkdtemp(dir=tmp_path)
    db = ProgramDatabase(
        Config(log_dir=log_dir, problem_name="multi"),
        objective_schema=_multi_objective_schema(),
    )
    return db, Path(log_dir) / "multi"


def _program(fitness: float, metrics: dict, code: str = "x = 1") -> Program:
    return Program(
        code=code,
        fitness=fitness,
        metrics=metrics,
        evaluation={"is_valid": True},
    )


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_admission_persists_full_objective_vector_in_event_archive_and_history(tmp_path):
    db, run_dir = _database(tmp_path)
    metrics = {"score": 0.8, "latency": 25.0, "coverage": 140}
    program = _program(0.8, metrics)

    event = db.admit(program)
    db.log(program)

    expected = ObjectiveScoreVector.from_metrics(metrics, _multi_objective_schema()["metrics"])
    assert event["objective_scores"] == expected.to_record()
    assert "objective_scores_reason" not in event
    assert db.objective_scores(program) == expected
    assert program_objective_scores(program) == expected
    assert expected.raw_metrics()["latency"] == 25.0
    assert expected.clamped_names() == ("latency", "coverage")

    history = _jsonl(run_dir / "history.jsonl")
    assert len(history) == 1
    restored = ObjectiveScoreVector.from_record(
        history[0]["metadata"]["archive_admission"]["objective_scores"]
    )
    assert restored == expected
    assert restored.raw_metrics() == {"score": 0.8, "latency": 25.0, "coverage": 140.0}

    admissions = [
        row for row in _jsonl(run_dir / "archive_events.jsonl")
        if row.get("event_type") == "admission"
    ]
    assert len(admissions) == 1
    assert ObjectiveScoreVector.from_record(admissions[0]["objective_scores"]) == expected


def test_admitted_programs_compare_losslessly_after_history_restore(tmp_path):
    db, run_dir = _database(tmp_path)
    strong = _program(1.0, {"score": 1.0, "latency": 12.0, "coverage": 300}, "x = 1")
    weak = _program(1.0, {"score": 1.0, "latency": 15.0, "coverage": 200}, "x = 2")
    for program in (strong, weak):
        db.admit(program)
        db.log(program)

    restored = {
        row["id"]: ObjectiveScoreVector.from_record(
            row["metadata"]["archive_admission"]["objective_scores"]
        )
        for row in _jsonl(run_dir / "history.jsonl")
    }
    # Clamped normalized vectors tie on every objective ...
    assert (
        restored[strong.id].normalized_metrics()
        == restored[weak.id].normalized_metrics()
        == {"score": 1.0, "latency": 0.0, "coverage": 1.0}
    )
    # ... but the preserved raw vectors still order the candidates.
    assert restored[strong.id].dominates(restored[weak.id])
    assert not restored[weak.id].dominates(restored[strong.id])


def test_incomplete_objective_vector_is_recorded_as_absent_with_reason(tmp_path):
    db, run_dir = _database(tmp_path)
    program = _program(0.6, {"score": 0.6, "latency": 2.0})

    event = db.admit(program)
    db.log(program)

    assert event["objective_scores"] is None
    assert event["objective_scores_reason"] == "incomplete_objective_vector"
    assert program_objective_scores(program) is None
    with pytest.raises(ValueError, match="'coverage' is missing"):
        db.objective_scores(program)
    history = _jsonl(run_dir / "history.jsonl")
    admission = history[0]["metadata"]["archive_admission"]
    assert admission["objective_scores"] is None
    assert admission["objective_scores_reason"] == "incomplete_objective_vector"


def test_overflowing_objective_value_is_rejected_at_admission(tmp_path):
    db, _ = _database(tmp_path)
    program = _program(0.6, {"score": 0.6, "latency": 2.0, "coverage": 10**400})

    event = db.admit(program)

    assert event["objective_scores"] is None
    assert event["objective_scores_reason"] == "nonfinite_objective_value"
    with pytest.raises(ValueError, match="finite number"):
        db.objective_scores(program)


def test_rejected_candidates_still_preserve_their_objective_vector(tmp_path):
    db, _ = _database(tmp_path)
    program = _program(0.2, {"score": 0.2, "latency": 3.0, "coverage": 5.0})

    event = db.admit(program, threshold=0.5)

    assert event["admitted"] is False
    assert event["reason"] == "below_threshold"
    assert ObjectiveScoreVector.from_record(event["objective_scores"]).raw_metrics() == {
        "score": 0.2,
        "latency": 3.0,
        "coverage": 5.0,
    }


def test_program_objective_scores_rejects_tampered_admission_metadata():
    record = _vector(score=0.5, latency=3.0, coverage=12.5).to_record()
    record["objectives"][0]["normalized"] = 0.25
    program = Program(
        code="x = 1",
        fitness=0.5,
        metadata={"archive_admission": {"objective_scores": record}},
    )

    with pytest.raises(ValueError, match="normalized does not match"):
        program_objective_scores(program)
