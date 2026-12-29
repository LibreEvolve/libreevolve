"""Offline examples and policy boundary checks for the cache simulator."""

import pytest

from libreevolve.problems.benchmarks.cache_policy import simulator
from libreevolve.problems.benchmarks.cache_policy.simulator import (
    CacheConfig, Decision, LRU, Way, simulate,
)


def test_lru_reuse_conflict_and_empty_trace():
    config = CacheConfig(sets=1, ways=2, line_size=4, state_bits=1)
    result = simulate([0, 1, 4, 0, 8, 4], config, LRU())
    assert (result.hits, result.misses, result.evictions) == (2, 4, 2)
    assert result.hit_rate == pytest.approx(2 / 6)
    assert simulate([], config, LRU()).hit_rate == 0.0


def test_independent_sets_and_fresh_runs():
    config = CacheConfig(sets=2, ways=2, line_size=1, state_bits=1)
    trace = [0, 1, 2, 3, 0, 4, 1, 2, 3]
    expected = (3, 6, 2)
    for _ in range(2):
        result = simulate(trace, config, LRU())
        assert (result.hits, result.misses, result.evictions) == expected


@pytest.mark.parametrize('set_count', [16, 4096])
def test_way_construction_scales_with_touched_sets(monkeypatch, set_count):
    config = CacheConfig(set_count, 2, 1, 1)
    constructed = 0

    def count_way(valid, tag, state):
        nonlocal constructed
        constructed += 1
        return Way(valid, tag, state)

    monkeypatch.setattr(simulator, 'Way', count_way)
    assert simulate([], config, LRU()) == simulator.Result(0, 0, 0)
    assert constructed == 0

    last_set = set_count - 1
    trace = [0, last_set, 0, last_set]
    assert simulate(trace, config, LRU()) == simulator.Result(2, 2, 0)
    # Allow one initial snapshot per touched set and one replacement per access.
    assert constructed <= config.ways * (2 + len(trace))


def test_sparse_sets_keep_conflicts_local_across_fresh_runs():
    config = CacheConfig(4096, 2, 1, 1)
    trace = [0, 4095, 4096, 8192, 4095, 4096, 0]
    policy = LRU()
    for _ in range(2):
        assert simulate(trace, config, policy) == simulator.Result(2, 5, 2)


def test_policy_sees_only_current_set_and_access():
    seen = []
    def policy(access, ways):
        seen.append((access, ways))
        return Decision(access.hit_way if access.hit_way is not None else
                        next((i for i, w in enumerate(ways) if not w.valid), 0),
                        (1, 0))
    simulate([0, 1, 2], CacheConfig(2, 2, 1, 2), policy)
    assert [a.set_index for a, _ in seen] == [0, 1, 0]
    assert [a.tag for a, _ in seen] == [0, 0, 1]
    assert seen[0][1] == seen[1][1] == (Way(False, None, 0), Way(False, None, 0))
    assert seen[2][1] == (Way(True, 0, 1), Way(False, None, 0))


@pytest.mark.parametrize('decision', [
    Decision(-1, (0, 0)), Decision(2, (0, 0)), Decision(True, (0, 0)),
    Decision(0, (0,)), Decision(0, (0, 4)), Decision(0, (-1, 0)),
    Decision(0, (0, True)), Decision(0, (0, 1.0)), None,
])
def test_invalid_decisions_are_rejected(decision):
    with pytest.raises(ValueError):
        simulate([0], CacheConfig(1, 2, 1, 2), lambda access, ways: decision)


def test_hit_and_empty_way_selection_are_enforced():
    config = CacheConfig(1, 2, 1, 1)
    with pytest.raises(ValueError):
        simulate([0], config, lambda a, w: Decision(1, (0, 0)))
    def wrong_on_hit(a, w):
        return Decision(1 if a.hit_way is not None else 0, (0, 0))
    with pytest.raises(ValueError):
        simulate([0, 0], config, wrong_on_hit)


@pytest.mark.parametrize('args', [(0, 1, 1, 1), (1, 0, 1, 1), (1, 1, 0, 1),
                                  (1, 1, 1, -1), (True, 1, 1, 1)])
def test_invalid_configuration(args):
    with pytest.raises(ValueError):
        CacheConfig(*args)


@pytest.mark.parametrize('address', [-1, True, 1.0])
def test_invalid_addresses_do_not_call_policy(address):
    def forbidden(*args):
        pytest.fail('policy was called')
    with pytest.raises(ValueError):
        simulate([address], CacheConfig(1, 1, 1, 0), forbidden)


def test_lru_rejects_insufficient_state_bits():
    with pytest.raises(ValueError):
        simulate([0, 1], CacheConfig(1, 2, 1, 0), LRU())
