"""Public simulator API, shared with the self-contained online covering task.

The implementation ships beside validate.py so scaffolded evaluators and
isolated, hash-pinned reference bundles use the very same arithmetic.
"""

from __future__ import annotations

from collections.abc import Iterable

from libreevolve.problems.examples.online_bin_covering import covering_engine
from libreevolve.problems.examples.online_bin_covering.covering_engine import (
    CoveringResult,
    Item,
    Policy,
)

__all__ = ["CoveringResult", "Item", "Policy", "simulate"]


def simulate(items: Iterable[Item], place_item: Policy) -> CoveringResult:
    """Process positive finite items once, closing bins at unit load.

    The policy receives detached fractions for the item and current open loads.
    It returns an open-bin index or None to open a bin. Invalid items or choices
    raise ValueError; iterator and policy exceptions propagate unchanged.
    """
    return covering_engine.simulate(items, place_item)
