"""Offline checks for the streaming bin-covering helper."""
from decimal import Decimal
from fractions import Fraction
import random

import numpy as np
import pytest

from libreevolve.problems.benchmarks.online_bin_covering import simulate


def next_fit(item, loads):
    return len(loads) - 1 if loads else None


def test_exact_fill_overshoot_and_closed_bin_removal():
    seen = []

    def place(item, loads):
        seen.append((item, loads))
        return 0 if loads else None

    result = simulate([0.1, 0.2, 0.7, 0.8, 0.4, 0.1], place)
    assert result.covered_loads == (Fraction(1), Fraction(6, 5))
    assert result.open_loads == (Fraction(1, 10),)
    assert result.covered_count == 2
    assert result.volume_bound == 2
    assert result.ratio == 1
    assert seen[3][1] == () and seen[5][1] == ()


def test_fixed_width_fraction_components_do_not_overflow():
    item = Fraction(np.int64(2**62), 2**62 + 1)
    result = simulate([item, item], next_fit)
    expected = Fraction(2**63, 2**62 + 1)
    assert result.covered_loads == (expected,)
    assert result.open_loads == ()
    assert result.total_volume == expected
    assert result.volume_bound == 1
    assert result.ratio == 1


def test_policy_receives_fraction_with_unbounded_integers():
    def place(item, loads):
        assert type(item.numerator) is int
        assert type(item.denominator) is int
        return None

    simulate([Fraction(np.int64(1), np.int64(3))], place)


def test_callback_snapshots_can_be_reused_as_items():
    seen = []

    def save(item, loads):
        seen.append((item, loads))
        return next_fit(item, loads)

    simulate([Fraction(2, 5), Fraction(1, 5)], save)
    result = simulate([seen[0][0], seen[1][1][0], seen[1][0]], next_fit)
    assert result.covered_loads == (Fraction(1),)
    assert result.total_volume == Fraction(1)


def test_fraction_subclass_components_are_normalized_and_validated():
    class FractionSubclass(Fraction):
        pass

    item = FractionSubclass(np.int64(2**62), 2**62 + 1)
    result = simulate([item, item], next_fit)
    assert result.covered_loads == (Fraction(2**63, 2**62 + 1),)
    assert type(result.total_volume.numerator) is int
    assert type(result.total_volume.denominator) is int
    with pytest.raises(ValueError, match='positive and finite'):
        simulate([FractionSubclass(0)], next_fit)


def test_empty_and_subthreshold_volume_have_defined_ratio():
    for items, loads in [([], ()), ([0.2], (Fraction(1, 5),))]:
        result = simulate(items, next_fit)
        assert result.covered_count == result.volume_bound == 0
        assert result.ratio == 1
        assert result.open_loads == loads


def test_can_open_several_bins_and_select_index():
    choices = iter([None, None, 0, 0])
    result = simulate([0.4, 0.5, 0.7, 0.5], lambda *_: next(choices))
    assert result.covered_loads == (Fraction(11, 10), Fraction(1))
    assert result.open_loads == ()


@pytest.mark.parametrize('choice', [-1, 1, True, False, 0.0, '0'])
def test_invalid_decisions_stop_consumption(choice):
    consumed = []

    def stream():
        for item in [0.2, 0.3, 0.4]:
            consumed.append(item)
            yield item

    calls = []

    def place(item, loads):
        calls.append((item, loads))
        return None if len(calls) == 1 else choice

    with pytest.raises(ValueError):
        simulate(stream(), place)
    assert consumed == [0.2, 0.3]
    assert len(calls) == 2


@pytest.mark.parametrize('bad', [0, -1, float('nan'), float('inf'), True, '0.5', None])
def test_invalid_item_never_reaches_callback(bad):
    calls = []
    with pytest.raises(ValueError):
        simulate([bad], lambda *args: calls.append(args))
    assert calls == []


def test_policy_can_compare_items_and_loads_with_floats():
    def place(item, loads):
        if not loads:
            assert item == 0.25
            return None
        assert item > 0.5
        assert loads[0] == 0.25
        return 0 if loads[0] < 0.5 else None

    result = simulate([0.25, 0.75], place)
    assert result.covered_loads == (Fraction(1),)
    assert result.open_loads == ()


@pytest.mark.parametrize('source', [0.1, Decimal('0.1')])
def test_snapshot_conversions_are_exact_and_read_only(source):
    def place(item, loads):
        convert = item.from_float if isinstance(source, float) else item.from_decimal
        value = convert(source)
        assert value == Fraction(source)
        with pytest.raises(AttributeError):
            value._numerator = 9
        return None

    simulate([0.1], place)


def test_snapshot_and_its_values_are_immutable_and_detached():
    snapshots = []

    def place(item, loads):
        snapshots.append(loads)
        if loads:
            with pytest.raises(TypeError):
                loads[0] = 99
            with pytest.raises(AttributeError):
                loads.clear()
        return 0 if loads else None

    result = simulate([0.4, 0.4, 0.4], place)
    assert snapshots == [(), (Fraction(2, 5),), (Fraction(4, 5),)]
    assert result.covered_loads == (Fraction(6, 5),)


def test_callback_values_reject_assignment_and_cannot_corrupt_simulation():
    def place(item, loads):
        for value in (item, *loads):
            with pytest.raises(AttributeError):
                value._numerator = 9
            with pytest.raises(AttributeError):
                value._denominator = 1
            with pytest.raises(AttributeError):
                del value._numerator
        # Even bypassing the normal attribute guard must only alter copies.
        object.__setattr__(item, '_numerator', 9)
        if loads:
            object.__setattr__(loads[0], '_numerator', 9)
        return 0 if loads else None

    result = simulate([0.4, 0.4, 0.4], place)
    assert result.covered_loads == (Fraction(6, 5),)
    assert result.open_loads == ()
    assert result.total_volume == Fraction(6, 5)
    assert result.volume_bound == 1
    assert result.ratio == 1


def test_mutated_callback_copies_do_not_change_open_loads_or_volume():
    def place(item, loads):
        object.__setattr__(item, '_denominator', 1)
        if loads:
            object.__setattr__(loads[0], '_numerator', 9)
        return 0 if loads else None

    result = simulate([0.4, 0.4], place)
    assert result.covered_loads == ()
    assert result.open_loads == (Fraction(4, 5),)
    assert result.total_volume == Fraction(4, 5)
    assert result.volume_bound == 0


def test_identical_prefixes_give_identical_observations_without_reading_future():
    def run(future):
        consumed = []
        seen = []

        def source():
            for item in [0.3, 0.4, *future]:
                consumed.append(item)
                yield item

        def place(item, loads):
            seen.append((item, loads, len(consumed)))
            return next_fit(item, loads)

        simulate(source(), place)
        return seen

    a, b = run([0.3]), run([0.9, 0.8])
    assert a[:2] == b[:2]
    assert [entry[2] for entry in a] == [1, 2, 3]


@pytest.mark.parametrize('family', ['uniform', 'weibull'])
def test_seeded_next_fit_streams_match_independent_reference(family):
    rng = random.Random(42)
    values = [min(1.0, rng.random() if family == 'uniform' else rng.weibullvariate(0.4, 1.5))
              for _ in range(500)]
    items = [Fraction(str(x)) for x in values]
    load = Fraction(0)
    closed = []
    for item in items:
        load += item
        if load >= 1:
            closed.append(load)
            load = Fraction(0)
    result = simulate(iter(values), next_fit)
    assert result.covered_loads == tuple(closed)
    assert result.open_loads == ((load,) if load else ())
    assert result.volume_bound == sum(items) // 1
    assert result.ratio == Fraction(len(closed), result.volume_bound)
    assert result == simulate(iter(values), next_fit)


def test_large_item_covers_immediately_and_contributes_full_volume():
    result = simulate([2.5, 0.5, 0.5], next_fit)
    assert result.covered_loads == (Fraction(5, 2), Fraction(1))
    assert result.total_volume == Fraction(7, 2)
    assert result.volume_bound == 3
    assert result.ratio == Fraction(2, 3)


def test_policy_failure_propagates_without_consuming_the_future():
    consumed = []

    def source():
        for item in [0.2, 0.3]:
            consumed.append(item)
            yield item

    def fail(*args):
        raise RuntimeError('policy failed')

    with pytest.raises(RuntimeError, match='policy failed'):
        simulate(source(), fail)
    assert consumed == [0.2]
