from copy import deepcopy

import pytest

from libreevolve.population.program import Program
from libreevolve.plugins.ttt_discover_parents import ParentSelector


def program(identifier, *, code=None):
    return Program(id=identifier, code=code or f"def value(): return '{identifier}'", generation=2)


def test_selector_tracks_multiple_rewards_and_returns_original_programs():
    a, b = program("a"), program("b")
    before = deepcopy((a.__dict__, b.__dict__))
    selector = ParentSelector([a, b], {"a": 0.5, "b": 0.5})

    assert selector.select() in (a, b)
    selector.record_reward("a", 2)
    selector.record_reward("b", 1)
    assert selector.select() is a
    selector.record_reward("a", -1)
    selector.record_reward("b", 3)
    assert selector.select() is b
    assert selector.stats["a"].visits == 2
    assert selector.stats["b"].visits == 2
    assert (a.__dict__, b.__dict__) == before


def test_exploration_and_max_mean_modes():
    a, b = program("a"), program("b")
    selector = ParentSelector([a, b], {"a": 0.5, "b": 0.5}, c_puct=50)
    selector.record_reward("a", 10)
    assert selector.select() is b
    selector.record_reward("b", 1)
    selector.record_reward("b", 1)
    selector.record_reward("a", 9)
    max_selector = ParentSelector([a, b], {"a": 0.5, "b": 0.5}, c_puct=0, value="max")
    mean_selector = ParentSelector([a, b], {"a": 0.5, "b": 0.5}, c_puct=0, value="mean")
    for s in (max_selector, mean_selector):
        for key, reward in (("a", 10), ("a", 0), ("b", 6), ("b", 6)):
            s.record_reward(key, reward)
    assert max_selector.select() is a
    assert mean_selector.select() is b


def test_eligibility_changes_and_empty_pool():
    a, b = program("a"), program("b")
    selector = ParentSelector([a, b], {"a": 1, "b": 1})
    assert selector.select(eligible=[b]) is b
    assert selector.select(eligible=[]) is None
    with pytest.raises(ValueError):
        selector.select(eligible=[program("missing")])
    assert ParentSelector([], {}).select() is None


def test_duplicate_ids_and_bad_inputs_are_rejected_atomically():
    a = program("a")
    with pytest.raises(ValueError):
        ParentSelector([a, program("a")], {"a": 1})
    with pytest.raises(ValueError):
        ParentSelector([a, program("b")], {"a": 1})
    selector = ParentSelector([a], {"a": 1})
    before = dict(selector.stats)
    for reward in (float("nan"), float("inf"), True):
        with pytest.raises(ValueError):
            selector.record_reward("a", reward)
        assert selector.stats == before
    with pytest.raises(ValueError):
        selector.record_reward("unknown", 1)
    assert selector.stats == before
