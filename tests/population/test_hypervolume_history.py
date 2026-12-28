"""Generation-level exact hypervolume diagnostics."""

import copy

import pytest

from libreevolve.population.hypervolume_history import hypervolume_history
from libreevolve.population.objective_history import objective_frontier_snapshot
from libreevolve.population.program import Program


def program(name, generation, metrics, *, valid=True, reason="empty_cell"):
    return Program(
        id=name, code="x=1", fitness=0.5, generation=generation,
        evaluation={"is_valid": valid},
        metadata={"normalized_metrics": metrics, "archive_admission": {
            "reason": reason, "evaluation_is_valid": valid,
        }},
    )


def test_two_dimensional_history_groups_generations_and_is_order_independent():
    programs = [
        program("a", 1, {"x": .8, "y": .4}),
        program("b", 2, {"x": .4, "y": .8}),
        program("tie", 2, {"x": .8, "y": .4}),
        program("dominated", 3, {"x": .2, "y": .2}),
    ]
    before = copy.deepcopy(programs)
    history = hypervolume_history(programs, ["x", "y"])
    assert [row.generation for row in history] == [1, 2, 3]
    assert [row.hypervolume for row in history] == pytest.approx([.32, .48, .48])
    assert [row.delta for row in history] == pytest.approx([.32, .16, 0])
    assert hypervolume_history(list(reversed(programs)), ["x", "y"]) == history
    assert programs == before


def test_three_dimensions_and_nonconsecutive_generations():
    programs = [program("a", 0, {"x": .8, "y": .4, "z": .5}),
                program("b", 4, {"x": .4, "y": .8, "z": .5})]
    history = hypervolume_history(programs, ["x", "y", "z"])
    assert [row.generation for row in history] == [0, 4]
    assert [row.hypervolume for row in history] == pytest.approx([.16, .24])
    assert [row.delta for row in history] == pytest.approx([.16, .08])


def test_eligibility_complete_vectors_and_failed_ids():
    programs = [
        program("good", 1, {"x": .5, "y": .5, "extra": 1}),
        program("failed", 2, {"x": 1, "y": 1}),
        program("partial", 3, {"x": 1}),
        program("invalid", 4, {"x": 1, "y": 1}, valid=False),
        program("gated", 5, {"x": 1, "y": 1}, reason="below_threshold"),
        program("bad", 6, {"x": 1.1, "y": 1}),
        program("retention", 7, {"x": .6, "y": .5}, reason="not_improving_cell"),
    ]
    history = hypervolume_history(programs, ["x", "y"], failed_program_ids=iter(["failed"]))
    assert [row.generation for row in history] == [1, 7]
    assert [row.hypervolume for row in history] == pytest.approx([.25, .3])
    assert hypervolume_history(programs, []) == []
    assert hypervolume_history([], ["x", "y"]) == []
    with pytest.raises(ValueError):
        hypervolume_history([], ["x", "x"])


def test_frontier_above_display_limit_contributes_in_full():
    programs = [program(str(i), 1, {"x": i / 101, "y": (101-i) / 101})
                for i in range(1, 101)]
    snapshot = objective_frontier_snapshot(programs, ["x", "y"])
    assert snapshot["frontier_size"] == 100
    assert len(snapshot["programs"]) == 50
    assert hypervolume_history(programs, ["x", "y"])[0].hypervolume == pytest.approx(
        sum((101-i) / 101**2 for i in range(1, 101))
    )


def test_volume_cost_limit_is_not_silently_bypassed():
    programs = [program(str(i), 1, {"x": .5, "y": .5, "z": .5}) for i in range(257)]
    with pytest.raises(ValueError, match="too large or expensive"):
        hypervolume_history(programs, ["x", "y", "z"])


def test_duplicate_work_follows_objective_history_pool():
    original = program("original", 1, {"x": .5, "y": .5})
    duplicate = program("duplicate", 2, {"x": 1, "y": 1})
    duplicate.metadata["duplicate_work_lineage"] = {
        "original_evaluation": {"program_id": "original", "run_id": "run"}
    }
    history = hypervolume_history([duplicate, original], ["x", "y"])
    assert [row.generation for row in history] == [1]
    assert history[0].hypervolume == pytest.approx(.25)
    history = hypervolume_history(
        [duplicate, original], ["x", "y"], failed_program_ids=["original"]
    )
    assert [row.generation for row in history] == [2]
    assert history[0].hypervolume == 1
