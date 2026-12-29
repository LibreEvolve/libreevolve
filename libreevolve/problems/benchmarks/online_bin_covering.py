"""Single-pass online bin covering with exact, unit-capacity arithmetic.

A policy sees detached, read-only Fraction values for the current item and a
tuple of open loads, in index order. Python-level guards can be bypassed, but
mutating a callback value cannot change the simulator's own values.
It returns an existing index or None to open a bin. Covered bins are removed
immediately, with their full load (including overshoot) retained in the result.
This in-process callback interface is not a sandbox for untrusted code: callers
must ensure the policy cannot independently access the stream or simulator.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
import math

Item = int | float | Fraction
Policy = Callable[[Fraction, tuple[Fraction, ...]], int | None]


class _SnapshotFraction(Fraction):
    """A detached Fraction that rejects ordinary attribute changes."""

    __slots__ = ()

    def __new__(cls, *args: object, **kwargs: object) -> _SnapshotFraction:
        value = Fraction(*args, **kwargs)
        result = object.__new__(cls)
        object.__setattr__(result, '_numerator', value.numerator)
        object.__setattr__(result, '_denominator', value.denominator)
        return result

    # Python 3.12's Fraction factories assign slots directly, including
    # when a comparison converts a float. Wrap their results via __new__.
    @classmethod
    def from_float(cls, f: float) -> _SnapshotFraction:
        return cls(Fraction.from_float(f))

    @classmethod
    def from_decimal(cls, dec: Decimal | int) -> _SnapshotFraction:
        return cls(Fraction.from_decimal(dec))

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError('snapshot values are read-only')

    def __delattr__(self, name: str) -> None:
        raise AttributeError('snapshot values are read-only')


@dataclass(frozen=True)
class CoveringResult:
    """Exact loads and volume-bound score for one completed stream.

    The upper bound is floor(total item volume), since each covered bin has
    load at least one. If it is zero, the ratio is defined as one: no bin
    could have been covered, including for an empty stream.
    """

    covered_loads: tuple[Fraction, ...]
    open_loads: tuple[Fraction, ...]
    total_volume: Fraction

    @property
    def covered_count(self) -> int:
        return len(self.covered_loads)

    @property
    def volume_bound(self) -> int:
        return self.total_volume.numerator // self.total_volume.denominator

    @property
    def ratio(self) -> Fraction:
        return Fraction(self.covered_count, self.volume_bound) if self.volume_bound else Fraction(1)


def _item_fraction(item: Item) -> Fraction:
    # Float input is interpreted by its shortest decimal representation, so
    # common decimal inputs such as 0.1 + 0.2 + 0.7 fill exactly.
    if type(item) is float:
        if not math.isfinite(item):
            raise ValueError("item size must be positive and finite")
        value = Fraction(str(item))
    elif isinstance(item, Fraction):
        # Fraction(item) can retain fixed-width integers that overflow on addition.
        value = Fraction(int(item.numerator), int(item.denominator))
    elif type(item) is int:
        value = Fraction(item)
    else:
        raise ValueError("item size must be an int, float, or Fraction")
    if value <= 0:
        raise ValueError("item size must be positive and finite")
    return value


def simulate(items: Iterable[Item], place_item: Policy) -> CoveringResult:
    """Process an iterable once; invalid items or choices raise ValueError.

    Sizes must be positive finite ints, floats or Fractions. A size may exceed
    one and cover a new or existing bin on its own. Only plain int indices
    are accepted; indices refer to the current snapshot, not persistent IDs.
    Callback and iterator exceptions propagate without returning a result.
    """
    open_loads: list[Fraction] = []
    covered_loads: list[Fraction] = []
    total = Fraction(0)
    for raw_item in items:
        item = _item_fraction(raw_item)
        index = place_item(_SnapshotFraction(item), tuple(_SnapshotFraction(load) for load in open_loads))
        if index is not None and (type(index) is not int or not 0 <= index < len(open_loads)):
            raise ValueError("decision must be None or an index into open loads")
        total += item
        if index is None:
            load = item
        else:
            load = open_loads.pop(index) + item
        if load >= 1:
            covered_loads.append(load)
        elif index is None:
            open_loads.append(load)
        else:
            open_loads.insert(index, load)
    return CoveringResult(tuple(covered_loads), tuple(open_loads), total)
