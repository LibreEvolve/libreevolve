"""Offline evaluation-count patience and resume behavior."""

from enum import IntEnum
import json
import math

import pytest

from libreevolve.core.evaluation_patience import EvaluationPatience
from libreevolve.core.stopping_policy import ScoreDirection, StopReason, StoppingController, parse_stopping_policy


def test_baseline_ties_invalid_results_and_latching():
    tracker = EvaluationPatience(3, ScoreDirection.MAXIMIZE)
    for score, valid in [(None, False), (math.nan, True), (1.0, True)]:
        assert not tracker.observe(score, valid=valid)
    assert tracker.best_score == 1.0
    assert tracker.count == 0
    assert not tracker.observe(1.0)
    assert not tracker.observe(2.0, valid=False)
    assert tracker.observe(math.inf)
    assert tracker.count == 3
    assert tracker.observe(100.0)
    assert tracker.best_score == 1.0
    assert tracker.count == 3


def test_minimize_strict_improvement_resets_count():
    tracker = EvaluationPatience(2, "minimize")
    for score in [5, 5, 4, 4]:
        assert not tracker.observe(score)
    assert tracker.best_score == 4
    assert tracker.count == 1
    assert tracker.observe(6)


def test_nonfinite_and_invalid_after_baseline_count():
    tracker = EvaluationPatience(4, "maximize")
    assert not tracker.observe(0)
    for score in [math.nan, math.inf, -math.inf]:
        assert not tracker.observe(score)
    assert tracker.observe(None, valid=False)


@pytest.mark.parametrize("patience", [0, -1, True, 1.5, "2", None])
def test_invalid_patience(patience):
    with pytest.raises(ValueError):
        EvaluationPatience(patience, "maximize")


@pytest.mark.parametrize("direction", ["up", None, True, 1])
def test_invalid_direction(direction):
    with pytest.raises(ValueError):
        EvaluationPatience(2, direction)


def test_invalid_valid_flag_has_no_side_effect():
    tracker = EvaluationPatience(2, "maximize")
    tracker.observe(1)
    before = tracker.snapshot()
    with pytest.raises(ValueError):
        tracker.observe(2, valid=1)
    assert tracker.snapshot() == before


@pytest.mark.parametrize("change", [
    {"schema": "other"}, {"patience": 0}, {"patience": True},
    {"direction": "up"}, {"best_score": math.nan}, {"best_score": True},
    {"count": -1}, {"count": True}, {"count": 4}, {"latched": 1},
    {"count": 1, "best_score": None}, {"latched": True, "count": 0},
    {"latched": False, "count": 3}, {"extra": 1},
])
def test_malformed_state_rejected(change):
    state = EvaluationPatience(3, "maximize").snapshot()
    state.update(change)
    with pytest.raises(ValueError):
        EvaluationPatience.restore(state, 3, "maximize")


def test_missing_or_mismatched_state_rejected():
    state = EvaluationPatience(3, "maximize").snapshot()
    with pytest.raises(ValueError):
        EvaluationPatience.restore({}, 3, "maximize")
    with pytest.raises(ValueError):
        EvaluationPatience.restore(state, 4, "maximize")
    with pytest.raises(ValueError):
        EvaluationPatience.restore(state, 3, "minimize")


def test_intenum_patience_restores_directly_from_snapshot():
    class Patience(IntEnum):
        SHORT = 2

    tracker = EvaluationPatience(Patience.SHORT, "maximize")
    tracker.observe(1)
    tracker.observe(1)
    state = tracker.snapshot()
    resumed = EvaluationPatience.restore(state, Patience.SHORT, "maximize")
    assert type(state["patience"]) is int
    assert resumed.count == 1
    assert resumed.observe(1)


@pytest.mark.parametrize("split", range(9))
def test_resume_matches_uninterrupted_sequence(split):
    sequence = [(None, False), (5, True), (5, True), (6, True),
                (math.nan, True), (4, True), (6, True), (10, True)]
    uninterrupted = EvaluationPatience(3, "maximize")
    expected = [uninterrupted.observe(score, valid=valid) for score, valid in sequence]
    tracker = EvaluationPatience(3, "maximize")
    actual = [tracker.observe(score, valid=valid) for score, valid in sequence[:split]]
    state = json.loads(json.dumps(tracker.snapshot(), allow_nan=False))
    tracker = EvaluationPatience.restore(state, 3, "maximize")
    actual += [tracker.observe(score, valid=valid) for score, valid in sequence[split:]]
    assert actual == expected
    assert tracker.snapshot() == uninterrupted.snapshot()


def test_latched_result_can_be_reported_to_stopping_controller():
    tracker = EvaluationPatience(1, "maximize")
    controller = StoppingController(parse_stopping_policy({"wall_clock_seconds": 10}))
    tracker.observe(1)
    if tracker.observe(1):
        decision = controller.record_external_stop(StopReason.STAGNATION_PATIENCE)
        assert decision.reason is StopReason.STAGNATION_PATIENCE
