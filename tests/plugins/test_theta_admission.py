"""Offline tests for the fictional duplicate-admission replay policy."""

from types import SimpleNamespace

import pytest

from libreevolve.plugins.theta_admission import Child, replay_admission
from libreevolve.plugins.ttt_rl import TTTRLPlugin


def replay_and_collect(arrivals, plugin=None):
    """Join admission to inference-only collection using slot-local evidence."""
    initial = ["already-present"]
    replay = replay_admission(initial, 2, 2, arrivals)
    scores = {(0, 1): 4, (1, 0): 2, (1, 1): 1}
    penalties = {(0, 1): 0, (1, 0): 1, (1, 1): 4}
    if plugin is None:
        plugin = TTTRLPlugin(opt_in=True, clip_min=-2, clip_max=3)

    for decision in replay.decisions:
        slot = (decision.parent, decision.response)
        if decision.reason == "invalid":
            continue
        program = SimpleNamespace(
            id=decision.identity,
            parent_id=f"parent-{decision.parent}",
            generation=1,
            evaluation={},
            metadata={
                "prompt": f"public prompt for slot {slot}",
                "diff": f"public response for slot {slot}",
                "duplicate_work": {"applied_penalty": penalties[slot]},
            },
        )
        plugin.on_evaluated(program, scores[slot])

    trajectories = plugin.get_trajectories()
    slot_results = {
        (record["parent_id"], record["response"]): (
            record["raw_score"], record["duplicate_penalty"], record["reward"]
        )
        for record in trajectories
    }
    return replay, plugin, trajectories, slot_results


def test_shuffled_arrivals_replay_in_parent_then_response_order():
    children = [
        Child(1, 1, "new", True),
        Child(0, 1, "old", True),
        Child(1, 0, "fresh", True),
        Child(0, 0, "new", True),
    ]
    initial = ["old"]
    result = replay_admission(initial, 2, 2, children)
    assert [(d.parent, d.response, d.identity, d.reason) for d in result.decisions] == [
        (0, 0, "new", "admitted"),
        (0, 1, "old", "previously_present"),
        (1, 0, "fresh", "admitted"),
        (1, 1, "new", "duplicate_in_batch"),
    ]
    assert result.identities == ("old", "new", "fresh")
    assert initial == ["old"]
    assert replay_admission(initial, 2, 2, list(reversed(children))) == result


def test_invalid_child_does_not_reserve_identity_even_if_already_present():
    result = replay_admission(["old"], 1, 4, [
        Child(0, 0, "new", False), Child(0, 1, "new", True),
        Child(0, 2, "old", False), Child(0, 3, "new", True),
    ])
    assert [d.reason for d in result.decisions] == [
        "invalid", "admitted", "invalid", "duplicate_in_batch",
    ]
    assert result.identities == ("old", "new")


@pytest.mark.parametrize("children", [
    [Child(0, 0, "a", True), Child(0, 0, "b", True)],
    [Child(0, 0, "a", True)],
    [Child(0, 0, "a", True), Child(1, 0, "b", True)],
    [Child(0, 0, "a", True), Child(0, -1, "b", True)],
    [Child(0, 0, "a", True), Child(0, True, "b", True)],
    [Child(0, 0, "a", True), Child(0, 1, "", True)],
    [Child(0, 0, "a", True), Child(0, 1, "b", 1)],
])
def test_invalid_batches_leave_initial_population_untouched(children):
    initial = ["old"]
    with pytest.raises(ValueError):
        replay_admission(initial, 1, 2, children)
    assert initial == ["old"]


@pytest.mark.parametrize("parents,responses", [(0, 1), (1, 0), (-1, 1), (True, 1), (1, 1.0)])
def test_invalid_dimensions(parents, responses):
    with pytest.raises(ValueError):
        replay_admission([], parents, responses, [])


@pytest.mark.parametrize("initial", [["a", "a"], [""], [None]])
def test_invalid_initial_identities(initial):
    with pytest.raises(ValueError):
        replay_admission(initial, 1, 1, [Child(0, 0, "a", True)])


def test_replay_admission_collects_slot_scored_inference_trajectories():
    arrivals = [
        Child(1, 1, "copy", True),
        Child(0, 1, "copy", True),
        Child(1, 0, "already-present", True),
        Child(0, 0, "copy", False),
    ]
    replay, plugin, trajectories, results = replay_and_collect(arrivals)
    reversed_replay, _, _, reversed_results = replay_and_collect(list(reversed(arrivals)))

    assert replay == reversed_replay
    assert results == reversed_results == {
        ("parent-0", "public response for slot (0, 1)"): (4, 0, 3),
        ("parent-1", "public response for slot (1, 0)"): (2, 1, 1),
        ("parent-1", "public response for slot (1, 1)"): (1, 4, -2),
    }
    assert [decision.reason for decision in replay.decisions] == [
        "invalid", "admitted", "previously_present", "duplicate_in_batch",
    ]
    assert [record["program_id"] for record in trajectories] == [
        "copy", "already-present", "copy",
    ]
    assert [record["reward"] for record in trajectories] == [3, 1, -2]
    metadata = plugin.run_artifacts_metadata()
    assert metadata["collected_trajectories"] == 3
    assert metadata["clipped_trajectories"] == 2
    assert replay.identities == ("already-present", "copy")


def test_malformed_replay_batch_collects_nothing():
    plugin = TTTRLPlugin(opt_in=True, clip_min=-2, clip_max=3)
    malformed = [Child(0, 0, "copy", False), Child(0, 1, "copy", True),
                 Child(1, 0, "already-present", True)]

    with pytest.raises(ValueError, match="incomplete batch"):
        replay_and_collect(malformed, plugin)

    assert plugin.get_trajectories() == []
    assert plugin.run_artifacts_metadata()["collected_trajectories"] == 0
