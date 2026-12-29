"""Read-only policy inputs and the standalone reference candidate worker.

The worker has no stream generator, case metadata or scoring logic.
"""
from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from fractions import Fraction
import json
import os
import runpy
import sys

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


def checked_placement(policy: Policy, item: Fraction, loads: tuple[Fraction, ...]) -> int | None:
    """Reject changed snapshots and non-plain indices before JSON coercion."""
    before = [value.as_integer_ratio() for value in (item, *loads)]
    decision = policy(item, loads)
    if before != [value.as_integer_ratio() for value in (item, *loads)]:
        raise ValueError("modified snapshot")
    if decision is not None and type(decision) is not int:
        raise ValueError("expected a plain integer or None")
    return decision


def _serve() -> None:
    # Keep policy prints and reads off the request/response channel.
    with os.fdopen(os.dup(0), encoding="utf-8") as requests, os.fdopen(
        os.dup(1), "w", encoding="utf-8"
    ) as responses:
        sink = os.open(os.devnull, os.O_RDWR)
        os.dup2(sink, 0)
        os.dup2(sink, 1)
        os.close(sink)
        sys.path.append(os.getcwd())
        policy = runpy.run_path(sys.argv[1], run_name="_libreevolve_candidate")["place_item"]
        for line in requests:
            item, *loads = (_SnapshotFraction(*pair) for pair in json.loads(line))
            decision = checked_placement(policy, item, tuple(loads))
            print(json.dumps(decision), file=responses, flush=True)


if __name__ == "__main__":
    _serve()
