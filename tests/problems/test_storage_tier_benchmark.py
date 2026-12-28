from dataclasses import FrozenInstanceError

import pytest

from libreevolve.problems.benchmarks.storage_tier import (
    ObjectFeatures, TierSpec, TraceEntry, simulate,
)


TIERS = (
    TierSpec("NVMe", 4, 1.0, 2.0),
    TierSpec("SSD", 4, 5.0, 1.5),
    TierSpec("HDD", 8, 10.0, 1.0),
)


def obj(size=4, reads=1, writes=1, ttl=1):
    return ObjectFeatures(size, reads, writes, ttl)


def test_hand_accounting_expiry_and_same_tick_order():
    seen = []

    def choose(features, free, specs):
        seen.append(free)
        return 0 if free[0] >= features.size_bytes else 1

    trace = (TraceEntry(0, obj(ttl=2)), TraceEntry(1, obj()),
             TraceEntry(2, obj(reads=8, writes=0)))
    result = simulate(trace, TIERS, choose)
    assert seen == [(4, 4, 8), (0, 4, 8), (4, 4, 8)]
    assert result.placements == (0, 1, 0)
    # 14 accesses: 12 at 1 us and 2 at 5 us. 95th percentile is 5.
    # 12 logical write bytes produce 16 + 6 = 22 physical bytes.
    assert result.tail_latency_us == 5
    assert result.write_amplification == pytest.approx(22 / 12)
    assert result.combined_cost == pytest.approx(5 + 22 / 12)


def test_same_tick_preserves_input_order_and_immutable_arguments():
    seen = []
    def choose(features, free, specs):
        with pytest.raises(FrozenInstanceError):
            features.ttl = 9
        with pytest.raises(TypeError):
            free[0] = 10
        with pytest.raises(FrozenInstanceError):
            specs[0].capacity_bytes = 10
        seen.append(features.read_freq)
        return len(seen) - 1
    result = simulate((TraceEntry(0, obj(reads=3)), TraceEntry(0, obj(reads=2))), TIERS, choose)
    assert seen == [3, 2]
    assert result.placements == (0, 1)


@pytest.mark.parametrize("index", [-1, 3, True, 1.0, None])
def test_invalid_index_rejected(index):
    with pytest.raises(ValueError):
        simulate((TraceEntry(0, obj()),), TIERS, lambda *_: index)


def test_capacity_overflow_and_impossible_sizes_rejected():
    with pytest.raises(ValueError, match="capacity"):
        simulate((TraceEntry(0, obj()), TraceEntry(0, obj())), TIERS, lambda *_: 0)
    calls = []
    with pytest.raises(ValueError, match="size"):
        simulate((TraceEntry(0, obj(size=9)),), TIERS, lambda *args: calls.append(args))
    assert calls == []


@pytest.mark.parametrize("entry", [TraceEntry(-1, obj()), TraceEntry(0, obj(size=0)),
                                  TraceEntry(0, obj(ttl=0)), TraceEntry(0, obj(reads=-1)),
                                  TraceEntry(0, obj(writes=0.5))])
def test_bad_trace_rejected(entry):
    with pytest.raises(ValueError):
        simulate((entry,), TIERS, lambda *_: 0)


def test_out_of_order_trace_and_bad_specs_rejected():
    with pytest.raises(ValueError):
        simulate((TraceEntry(1, obj()), TraceEntry(0, obj())), TIERS, lambda *_: 0)
    with pytest.raises(ValueError):
        simulate((), TIERS[:2], lambda *_: 0)
    with pytest.raises(ValueError):
        simulate((), (TierSpec("bad", 4, float("nan"), 1), *TIERS[1:]), lambda *_: 0)


def test_empty_and_no_accesses():
    result = simulate((TraceEntry(0, obj(reads=0, writes=0)),), TIERS, lambda *_: 0)
    assert (result.tail_latency_us, result.write_amplification, result.combined_cost) == (0, 0, 0)
    assert simulate((), TIERS, lambda *_: 0).placements == ()


def test_frequency_aware_beats_naive_on_skewed_trace():
    trace = (TraceEntry(0, obj(reads=1, writes=0, ttl=10)),
             TraceEntry(1, obj(reads=100, writes=1, ttl=9)))
    def naive(features, free, specs):
        return next(i for i, available in enumerate(free) if available >= features.size_bytes)
    def aware(features, free, specs):
        order = (0, 1, 2) if features.read_freq >= 10 else (2, 1, 0)
        return next(i for i in order if free[i] >= features.size_bytes)
    baseline = simulate(trace, TIERS, naive)
    improved = simulate(trace, TIERS, aware)
    assert baseline.placements == (0, 1)
    assert improved.placements == (2, 0)
    assert improved.combined_cost < baseline.combined_cost


def test_percentile_boundary_and_equal_latency_ties():
    tiers = (TierSpec("a", 4, 1, 1), TierSpec("b", 4, 1, 1),
             TierSpec("c", 4, 10, 1))
    trace = (TraceEntry(0, obj(reads=94, writes=0)),
             TraceEntry(0, obj(reads=1, writes=0)),
             TraceEntry(0, obj(reads=5, writes=0)))
    picks = iter((0, 1, 2))
    assert simulate(trace, tiers, lambda *_: next(picks)).tail_latency_us == 1


def test_validation_precedes_all_policy_calls_and_policy_errors_propagate():
    calls = []
    with pytest.raises(ValueError):
        simulate((TraceEntry(0, obj()), TraceEntry(1, obj(ttl=0))), TIERS,
                 lambda *args: calls.append(args))
    assert not calls
    def fail(*args):
        raise RuntimeError("policy failed")
    with pytest.raises(RuntimeError, match="policy failed"):
        simulate((TraceEntry(0, obj()),), TIERS, fail)


def test_numeric_accounting_overflow_is_rejected():
    tiers = (TierSpec("a", 4, 1, 1e308), *TIERS[1:])
    with pytest.raises(ValueError, match="numeric range"):
        simulate((TraceEntry(0, obj()),), tiers, lambda *_: 0)
