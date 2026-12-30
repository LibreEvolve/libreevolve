"""Read-only resurfacing queries (offline, no LLM calls)."""

from __future__ import annotations

import copy

import pytest

from libreevolve.core import database as database_module
from libreevolve.population import resurfacing
from libreevolve.population.program import Program
from libreevolve.population.resurfacing import (
    GATE_REJECTION_REASONS,
    MAX_RESURFACING_COUNT,
    eligible_programs,
    is_resurfacing_eligible,
    lineage_root_id,
    resurface_by_descriptor,
    resurface_by_feedback,
    resurface_by_lineage,
    resurface_by_metric,
    resurface_by_novelty,
)

METRICS = ["speed", "accuracy"]


def _program(
    program_id: str,
    *,
    fitness: float = 0.5,
    generation: int = 1,
    speed: float | None = None,
    accuracy: float | None = None,
    selection_score: float | None = None,
    reason: str = "empty_cell",
    is_valid: bool = True,
    descriptors: dict | None = None,
    lineage: list[str] | None = None,
    feedback: list[dict] | None = None,
    duplicate_of: str | None = None,
) -> Program:
    normalized = {
        name: value
        for name, value in (("speed", speed), ("accuracy", accuracy))
        if value is not None
    }
    metadata: dict = {
        "archive_admission": {
            "program_id": program_id,
            "reason": reason,
            "evaluation_is_valid": is_valid,
            "descriptors": dict(descriptors or {}),
        }
    }
    if normalized:
        metadata["normalized_metrics"] = normalized
    if selection_score is not None:
        metadata["selection_score"] = selection_score
    if duplicate_of is not None:
        metadata["duplicate_work_lineage"] = {
            "original_evaluation": {"program_id": duplicate_of, "run_id": "run"}
        }
    evaluation: dict = {"is_valid": is_valid}
    if feedback is not None:
        evaluation["metadata"] = {"llm_feedback": feedback}
    lineage = list(lineage or [])
    return Program(
        id=program_id,
        code=f"x = {program_id!r}",
        fitness=fitness,
        generation=generation,
        parent_id=lineage[-1] if lineage else None,
        lineage=lineage,
        metadata=metadata,
        evaluation=evaluation,
    )


def _ids(programs):
    return [program.id for program in programs]


def test_eligibility_rejects_invalid_gate_rejected_failed_and_unadmitted():
    valid = _program("ok")
    assert is_resurfacing_eligible(valid)
    assert is_resurfacing_eligible(_program("kept", reason="not_improving_cell"))
    assert not is_resurfacing_eligible(_program("bad", is_valid=False))
    for reason in GATE_REJECTION_REASONS:
        assert not is_resurfacing_eligible(_program("gate", reason=reason))
    assert not is_resurfacing_eligible(valid, failed_program_ids={"ok"})
    nan = _program("nan")
    nan.fitness = float("nan")
    assert not is_resurfacing_eligible(nan)
    unadmitted = _program("raw")
    unadmitted.metadata = {}
    assert not is_resurfacing_eligible(unadmitted)
    mismatched = _program("mismatch")
    mismatched.metadata["archive_admission"]["evaluation_is_valid"] = False
    assert not is_resurfacing_eligible(mismatched)


def test_duplicate_work_attempts_collapse_into_their_eligible_original():
    original = _program("orig", speed=0.5)
    reuse = _program("reuse", speed=0.9, duplicate_of="orig")
    orphan = _program("orphan", speed=0.8, duplicate_of="elsewhere")
    assert _ids(eligible_programs([original, reuse, orphan])) == ["orig", "orphan"]
    # When the original is not eligible the attempt stands for itself.
    assert _ids(eligible_programs([reuse])) == ["reuse"]


@pytest.mark.parametrize("query", ["lineage", "metric", "descriptor", "novelty", "feedback"])
def test_reuse_representative_matches_query_before_collapsing(query):
    first = _program("reuse-a", duplicate_of="failed", lineage=["other"])
    matching = _program(
        "reuse-z", duplicate_of="failed", lineage=["root"], speed=0.8,
        descriptors={"diversity": 0.8},
        feedback=[{"name": "style", "normalized_score": 0.8}],
    )
    queries = {
        "lineage": lambda ps: resurface_by_lineage(ps, "root", k=5),
        "metric": lambda ps: resurface_by_metric(ps, "speed", metric_order=METRICS, k=5),
        "descriptor": lambda ps: resurface_by_descriptor(ps, "diversity", k=5),
        "novelty": lambda ps: resurface_by_novelty(ps, k=5),
        "feedback": lambda ps: resurface_by_feedback(ps, "style", k=5),
    }
    for programs in ([first, matching], [matching, first]):
        assert _ids(queries[query](programs)) == ["reuse-z"]


def test_excluded_reuse_or_original_does_not_hide_matching_reuse():
    original = _program("source", speed=0.9)
    first = _program("reuse-a", speed=0.8, duplicate_of="source")
    matching = _program("reuse-z", speed=0.7, duplicate_of="source")
    for programs in ([original, first, matching], [matching, first, original]):
        assert _ids(resurface_by_metric(
            programs, "speed", metric_order=METRICS, k=5,
            exclude_ids={"source", "reuse-a"},
        )) == ["reuse-z"]


@pytest.mark.parametrize(
    ("source_run_id", "original_reason", "expected"),
    [
        pytest.param(
            "other-run", "empty_cell", ["replay", "orig", "peer"], id="cross-run"
        ),
        pytest.param("current-run", "empty_cell", ["orig", "peer"], id="same-run"),
        pytest.param("current-run", None, ["replay", "peer"], id="missing-original"),
        pytest.param(
            "current-run", "below_threshold", ["replay", "peer"], id="ineligible-original"
        ),
    ],
)
def test_metric_resurfacing_collapses_only_eligible_local_sources(
    source_run_id, original_reason, expected
):
    replay = _program("replay", speed=0.9)
    replay.metadata["duplicate_work_lineage"] = {
        "attempt": {"run_id": "current-run", "program_id": "replay"},
        "original_evaluation": {"run_id": source_run_id, "program_id": "orig"},
    }
    programs = [_program("peer", speed=0.5), replay]
    if original_reason is not None:
        programs.append(_program("orig", speed=0.5, reason=original_reason))

    for order in (programs, list(reversed(programs))):
        ranked = resurface_by_metric(order, "speed", metric_order=METRICS, k=3)
        assert _ids(ranked) == expected


def test_metric_query_ranks_by_value_then_deterministic_ties():
    programs = [
        _program("b", speed=0.9, selection_score=0.4),
        _program("a", speed=0.9, selection_score=0.4),
        _program("c", speed=0.9, selection_score=0.6),
        _program("d", speed=0.95, selection_score=0.1),
        _program("e", accuracy=1.0),
        _program("bad", speed=1.0, is_valid=False),
        _program("gate", speed=1.0, reason="below_threshold"),
    ]
    ranked = resurface_by_metric(programs, "speed", metric_order=METRICS, k=10)
    assert _ids(ranked) == ["d", "c", "a", "b"]
    shuffled = list(reversed(programs))
    assert _ids(resurface_by_metric(shuffled, "speed", metric_order=METRICS, k=10)) == [
        "d",
        "c",
        "a",
        "b",
    ]
    assert _ids(
        resurface_by_metric(programs, "speed", metric_order=METRICS, k=2, exclude_ids={"d"})
    ) == ["c", "a"]


def test_generation_and_fitness_break_remaining_ties_newest_first():
    programs = [
        _program("old", speed=0.5, generation=1, fitness=0.5),
        _program("new", speed=0.5, generation=4, fitness=0.5),
        _program("fit", speed=0.5, generation=1, fitness=0.7),
    ]
    assert _ids(resurface_by_metric(programs, "speed", metric_order=METRICS, k=3)) == [
        "fit",
        "new",
        "old",
    ]


def test_metric_query_rejects_undeclared_metric_and_bad_bounds():
    programs = [_program("a", speed=0.5)]
    with pytest.raises(ValueError, match="declared objective metric"):
        resurface_by_metric(programs, "latency", metric_order=METRICS, k=1)
    with pytest.raises(ValueError, match="non-negative"):
        resurface_by_metric(programs, "speed", metric_order=METRICS, k=-1)
    with pytest.raises(ValueError, match="non-negative"):
        resurface_by_metric(programs, "speed", metric_order=METRICS, k=True)
    with pytest.raises(ValueError, match="at most"):
        resurface_by_metric(
            programs, "speed", metric_order=METRICS, k=MAX_RESURFACING_COUNT + 1
        )
    with pytest.raises(ValueError, match="manifest-safe"):
        resurface_by_metric(
            programs, "speed", metric_order=METRICS, k=1, exclude_ids={"../x"}
        )
    assert resurface_by_metric(programs, "speed", metric_order=METRICS, k=0) == []


def test_lineage_query_groups_by_root():
    programs = [
        _program("root", fitness=0.2),
        _program("child", fitness=0.6, lineage=["root"]),
        _program("grandchild", fitness=0.4, lineage=["root", "child"]),
        _program("other", fitness=0.9),
        _program("bad", fitness=0.99, lineage=["root"], is_valid=False),
    ]
    assert lineage_root_id(programs[2]) == "root"
    assert _ids(resurface_by_lineage(programs, "root", k=5)) == [
        "child",
        "grandchild",
        "root",
    ]
    assert _ids(resurface_by_lineage(programs, "missing", k=5)) == []
    with pytest.raises(ValueError, match="root_id"):
        resurface_by_lineage(programs, "bad id", k=1)


def test_descriptor_and_novelty_queries_use_admission_descriptors():
    programs = [
        _program("low", descriptors={"diversity": 0.1, "metric:speed": 0.9}),
        _program("high", descriptors={"diversity": 0.8, "metric:speed": 0.2}),
        _program("none", descriptors={}),
        _program("text", descriptors={"diversity": "high"}),
        _program("bad", descriptors={"diversity": 1.0}, is_valid=False),
    ]
    assert _ids(resurface_by_novelty(programs, k=5)) == ["high", "low"]
    assert _ids(resurface_by_descriptor(programs, "metric:speed", k=5)) == [
        "low",
        "high",
    ]
    assert _ids(resurface_by_novelty(programs, k=5, descriptor="metric:speed")) == [
        "low",
        "high",
    ]
    with pytest.raises(ValueError, match="manifest-safe label"):
        resurface_by_descriptor(programs, "", k=1)


def test_feedback_query_uses_best_successful_grade():
    def grade(name, score, **extra):
        return {"name": name, "normalized_score": score, **extra}

    programs = [
        _program("a", feedback=[grade("style", 0.4), grade("style", 0.7)]),
        _program("b", feedback=[grade("style", 0.6), grade("clarity", 1.0)]),
        _program("errored", feedback=[grade("style", 0.99, error="timeout")]),
        _program("discarded", feedback=[grade("style", 0.99, discard=True)]),
        _program("out_of_range", feedback=[grade("style", 1.5)]),
        _program("bad", feedback=[grade("style", 1.0)], is_valid=False),
    ]
    top_level = _program("top")
    top_level.evaluation["llm_feedback"] = [grade("style", 0.65)]
    programs.append(top_level)
    assert _ids(resurface_by_feedback(programs, "style", k=10)) == ["a", "top", "b"]
    assert _ids(resurface_by_feedback(programs, "clarity", k=10)) == ["b"]


def test_queries_do_not_mutate_inputs():
    programs = [
        _program("a", speed=0.3, descriptors={"diversity": 0.2}, lineage=["r"]),
        _program("r", speed=0.6, feedback=[{"name": "g", "normalized_score": 0.5}]),
    ]
    before = copy.deepcopy([program.__dict__ for program in programs])
    resurface_by_metric(programs, "speed", metric_order=METRICS, k=2)
    resurface_by_lineage(programs, "r", k=2)
    resurface_by_novelty(programs, k=2)
    resurface_by_feedback(programs, "g", k=2)
    assert [program.__dict__ for program in programs] == before


def test_duplicate_work_metadata_key_matches_database():
    assert (
        resurfacing.DUPLICATE_WORK_LINEAGE_METADATA_KEY
        == database_module.DUPLICATE_WORK_LINEAGE_METADATA_KEY
    )
