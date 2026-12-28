"""Offline tests for the fictional duplicate-admission replay policy."""

import pytest

from libreevolve.plugins.theta_admission import Child, replay_admission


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
