from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from libreevolve.problems.benchmarks.storage_tier import ObjectFeatures, TierSpec


def select_tier(
    obj_features: ObjectFeatures,
    tier_free_bytes: tuple[int, ...],
    tier_specs: tuple[TierSpec, ...],
) -> int:
    """First fit in arrival order, considering only object size."""
    for index, free in enumerate(tier_free_bytes):
        if obj_features.size_bytes <= free:
            return index
    raise ValueError("no tier has enough space")
