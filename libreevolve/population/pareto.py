"""Multi-objective helpers for MAP-Elites cell replacement.

All objectives are maximized over a complete normalized objective vector in
``[0, 1]`` keyed by the declared metric order. Plain Pareto dominance is used
when ``epsilon == 0``. With ``epsilon > 0`` each cell keeps an epsilon-box
archive (Laumanns et al., 2002): the objective space is partitioned into boxes
of side ``epsilon``, a candidate whose box is dominated by a member's box is
rejected, and at most one member is kept per box. That bounds each front by the
number of mutually non-dominated boxes, independently of the explicit
``bound`` which is enforced afterwards by crowding-distance trimming.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, Generic, Sequence, TypeVar

ARCHIVE_REPLACEMENT_POLICIES: tuple[str, ...] = (
    "scalar",
    "pareto_front",
    "lexicographic",
)
PARETO_REJECTION_REASON = "pareto_dominated"

T = TypeVar("T")
ObjectiveVector = dict[str, float]


def validate_archive_replacement_policy(value: object) -> str:
    if not isinstance(value, str) or value not in ARCHIVE_REPLACEMENT_POLICIES:
        raise ValueError(
            "archive_replacement_policy must be one of "
            f"{list(ARCHIVE_REPLACEMENT_POLICIES)}"
        )
    return value


def validate_pareto_epsilon(value: object) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or not 0.0 <= float(value) < 1.0
    ):
        raise ValueError("pareto_epsilon must be a finite number in [0, 1)")
    return float(value)


def validate_pareto_cell_bound(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("pareto_cell_front_size must be a positive integer")
    return value


def dominates(
    left: ObjectiveVector,
    right: ObjectiveVector,
    metric_order: Sequence[str],
) -> bool:
    """Strict Pareto dominance for maximized objectives."""
    return all(left[name] >= right[name] for name in metric_order) and any(
        left[name] > right[name] for name in metric_order
    )


def epsilon_box(
    vector: ObjectiveVector,
    metric_order: Sequence[str],
    epsilon: float,
) -> tuple[int, ...]:
    """Box index of a vector; boxes have side ``epsilon`` in each objective."""
    if epsilon <= 0.0:
        raise ValueError("epsilon_box requires epsilon > 0")
    return tuple(math.floor(vector[name] / epsilon) for name in metric_order)


def _box_dominates(left: tuple[int, ...], right: tuple[int, ...]) -> bool:
    return all(a >= b for a, b in zip(left, right)) and any(
        a > b for a, b in zip(left, right)
    )


def _box_corner_distance(
    vector: ObjectiveVector,
    box: tuple[int, ...],
    metric_order: Sequence[str],
    epsilon: float,
) -> float:
    # Distance to the box's upper (best) corner; smaller is better.
    return math.sqrt(
        sum(
            ((index + 1) * epsilon - vector[name]) ** 2
            for name, index in zip(metric_order, box)
        )
    )


def lexicographic_key(
    vector: ObjectiveVector,
    metric_order: Sequence[str],
) -> tuple[float, ...]:
    return tuple(vector[name] for name in metric_order)


@dataclass(frozen=True)
class FrontMember(Generic[T]):
    item_id: str
    item: T
    vector: ObjectiveVector


@dataclass(frozen=True)
class FrontInsertion(Generic[T]):
    retained: bool
    reason: str
    detail: str
    members: list[FrontMember[T]]
    removed_ids: list[str]


def insert_into_front(
    members: Sequence[FrontMember[T]],
    candidate: FrontMember[T],
    metric_order: Sequence[str],
    *,
    bound: int,
    epsilon: float = 0.0,
    tiebreak: Callable[[T], tuple[float, ...]],
) -> FrontInsertion[T]:
    """Offer ``candidate`` to a bounded non-dominated front.

    ``tiebreak`` orders items when epsilon-box ties or crowding ties must be
    broken; larger is better. The returned members preserve deterministic order
    (tiebreak descending, then id).
    """
    others = [member for member in members if member.item_id != candidate.item_id]
    for member in others:
        if dominates(member.vector, candidate.vector, metric_order):
            return FrontInsertion(
                retained=False,
                reason=PARETO_REJECTION_REASON,
                detail="dominated_objective_vector",
                members=list(members),
                removed_ids=[],
            )
    removed = {
        member.item_id
        for member in others
        if dominates(candidate.vector, member.vector, metric_order)
    }
    if epsilon > 0.0:
        candidate_box = epsilon_box(candidate.vector, metric_order, epsilon)
        for member in others:
            if member.item_id in removed:
                continue
            member_box = epsilon_box(member.vector, metric_order, epsilon)
            if _box_dominates(member_box, candidate_box):
                return FrontInsertion(
                    retained=False,
                    reason=PARETO_REJECTION_REASON,
                    detail="epsilon_box_dominated",
                    members=list(members),
                    removed_ids=[],
                )
            if member_box == candidate_box:
                member_key = (
                    -_box_corner_distance(member.vector, member_box, metric_order, epsilon),
                    *tiebreak(member.item),
                )
                candidate_key = (
                    -_box_corner_distance(
                        candidate.vector, candidate_box, metric_order, epsilon
                    ),
                    *tiebreak(candidate.item),
                )
                if member_key >= candidate_key:
                    return FrontInsertion(
                        retained=False,
                        reason=PARETO_REJECTION_REASON,
                        detail="epsilon_box_occupied_by_closer_member",
                        members=list(members),
                        removed_ids=[],
                    )
                removed.add(member.item_id)
        removed |= {
            member.item_id
            for member in others
            if _box_dominates(
                candidate_box, epsilon_box(member.vector, metric_order, epsilon)
            )
        }
    kept = [member for member in others if member.item_id not in removed]
    kept.append(candidate)
    trimmed_ids: set[str] = set()
    if len(kept) > bound:
        crowding = crowding_distances(
            [(member.item_id, member.vector) for member in kept], metric_order
        )
        ranked = sorted(
            kept,
            key=lambda member: (
                crowding[member.item_id],
                *tiebreak(member.item),
                member.item_id,
            ),
            reverse=True,
        )
        trimmed_ids = {member.item_id for member in ranked[bound:]}
        kept = ranked[:bound]
    kept = sorted(
        kept,
        key=lambda member: (*tiebreak(member.item), member.item_id),
        reverse=True,
    )
    if candidate.item_id in trimmed_ids:
        # The incoming candidate is the least diverse member: leave the
        # existing (already bounded, non-dominated) front untouched.
        return FrontInsertion(
            retained=False,
            reason="pareto_front_bound_trimmed",
            detail="bounded_front_trimmed_candidate",
            members=list(members),
            removed_ids=[],
        )
    return FrontInsertion(
        retained=True,
        reason="pareto_non_dominated",
        detail=(
            "dominated_members_replaced" if removed else "non_dominated_tradeoff"
        ),
        members=kept,
        removed_ids=sorted(removed | trimmed_ids),
    )


def crowding_distances(
    records: Sequence[tuple[str, ObjectiveVector]],
    metric_order: Sequence[str],
) -> dict[str, float]:
    distances = {item_id: 0.0 for item_id, _ in records}
    for metric in metric_order:
        ordered = sorted(records, key=lambda record: (record[1][metric], record[0]))
        if not ordered:
            continue
        distances[ordered[0][0]] = math.inf
        distances[ordered[-1][0]] = math.inf
        span = ordered[-1][1][metric] - ordered[0][1][metric]
        if len(ordered) <= 2 or span <= 0:
            continue
        for index in range(1, len(ordered) - 1):
            distances[ordered[index][0]] += (
                ordered[index + 1][1][metric] - ordered[index - 1][1][metric]
            ) / span
    return distances


def is_non_dominated_set(
    vectors: Sequence[ObjectiveVector],
    metric_order: Sequence[str],
) -> bool:
    return not any(
        dominates(left, right, metric_order)
        for i, left in enumerate(vectors)
        for j, right in enumerate(vectors)
        if i != j
    )
