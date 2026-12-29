"""Pure, deterministic migration and island allocation recommendations.

The functions in this module return decisions only. Callers own topology
changes, migration execution, configuration, and event persistence.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from typing import TypeAlias

from libreevolve.population.diversity_monitor import DiversityMetrics, DiversityObservation

IslandId: TypeAlias = str | int
DiversitySummary: TypeAlias = DiversityMetrics | DiversityObservation


@dataclass(frozen=True)
class MigrationRecommendation:
    """A deterministic recommendation for the caller's next migration phase.

    ``cadence_multiplier`` multiplies the normal interval between migrations;
    0.5 therefore recommends twice the normal frequency. A hub is selected by
    highest token novelty, with island IDs breaking ties in stable order.
    """

    topology: str
    cadence_multiplier: float
    hub_island_id: IslandId | None
    stagnant_islands: tuple[IslandId, ...]
    reason: str


def recommend_migration(
    diversity_summaries: Mapping[IslandId, DiversitySummary],
    rolling_fitness_gains: Mapping[IslandId, Sequence[float]],
    *,
    stagnation_window: int = 3,
    fitness_epsilon: float = 0.0,
    novelty_threshold: float = 0.1,
) -> MigrationRecommendation:
    """Recommend ring or hub migration from complete per-island observations.

    An island is stagnant when every gain in its trailing window is at most
    ``fitness_epsilon`` and its token novelty is at most ``novelty_threshold``.
    The topology escalates to ``star_hub`` only when every island is stagnant
    and there are at least two islands. Any improving or sufficiently novel
    island returns the recommendation to the normal ring cadence.
    """
    _positive_int(stagnation_window, "stagnation_window")
    _finite_nonnegative(fitness_epsilon, "fitness_epsilon")
    _unit_interval(novelty_threshold, "novelty_threshold")
    summaries, gains, ids = _validated_observations(
        diversity_summaries, rolling_fitness_gains
    )

    stagnant = tuple(
        island_id
        for island_id in ids
        if len(gains[island_id]) >= stagnation_window
        and all(value <= fitness_epsilon for value in gains[island_id][-stagnation_window:])
        and summaries[island_id] <= novelty_threshold
    )
    if len(ids) > 1 and len(stagnant) == len(ids):
        hub = min(ids, key=lambda island_id: (-summaries[island_id], _stable_id(island_id)))
        return MigrationRecommendation(
            topology="star_hub",
            cadence_multiplier=0.5,
            hub_island_id=hub,
            stagnant_islands=stagnant,
            reason="sustained_stagnation",
        )
    reason = "recovery_or_insufficient_stagnation" if stagnant else "normal"
    return MigrationRecommendation("ring", 1.0, None, stagnant, reason)


def rebalance_island_weights(
    diversity_summaries: Mapping[IslandId, DiversitySummary],
    rolling_fitness_gains: Mapping[IslandId, Sequence[float]],
    *,
    min_island_share: float = 0.0,
) -> dict[IslandId, float]:
    """Allocate normalized deterministic shares from improvement and novelty.

    Each island first receives ``min_island_share``. The remaining share is
    split in proportion to ``max(0, mean_gain) + token_novelty``. If all
    evidence scores are zero, surplus is split equally. Output keys follow
    stable island ID order, independent of mapping insertion order.
    """
    _finite_nonnegative(min_island_share, "min_island_share")
    summaries, gains, ids = _validated_observations(
        diversity_summaries, rolling_fitness_gains
    )
    if min_island_share * len(ids) > 1.0 + 1e-12:
        raise ValueError("minimum island shares exceed the available total")

    floor_total = min_island_share * len(ids)
    surplus = max(0.0, 1.0 - floor_total)
    scores = {
        island_id: max(
            0.0,
            math.fsum(value / len(gains[island_id]) for value in gains[island_id]),
        ) + summaries[island_id]
        for island_id in ids
    }
    scale = max(scores.values())
    if scale == 0.0:
        shares = {island_id: surplus / len(ids) for island_id in ids}
    else:
        scaled_scores = {island_id: scores[island_id] / scale for island_id in ids}
        score_total = math.fsum(scaled_scores.values())
        shares = {
            island_id: surplus * scaled_scores[island_id] / score_total
            for island_id in ids
        }
    result = {island_id: min_island_share + shares[island_id] for island_id in ids}
    # Correct only floating point summation drift, deterministically at last ID.
    last_id = ids[-1]
    result[last_id] += 1.0 - math.fsum(result.values())
    return result


def _validated_observations(
    diversity_summaries: Mapping[IslandId, DiversitySummary],
    rolling_fitness_gains: Mapping[IslandId, Sequence[float]],
) -> tuple[dict[IslandId, float], dict[IslandId, tuple[float, ...]], tuple[IslandId, ...]]:
    if not isinstance(diversity_summaries, Mapping) or not isinstance(
        rolling_fitness_gains, Mapping
    ):
        raise ValueError("island observations must be mappings")
    if not diversity_summaries:
        raise ValueError("at least one island observation is required")
    if set(diversity_summaries) != set(rolling_fitness_gains):
        raise ValueError("diversity and fitness observations must cover the same island IDs")
    ids = tuple(sorted(diversity_summaries, key=_stable_id))
    novelty: dict[IslandId, float] = {}
    gains: dict[IslandId, tuple[float, ...]] = {}
    for island_id in ids:
        _validate_id(island_id)
        summary = diversity_summaries[island_id]
        metrics = summary.metrics if isinstance(summary, DiversityObservation) else summary
        if not isinstance(metrics, DiversityMetrics):
            raise ValueError("each island needs a diversity monitor summary")
        for field_name, field_value in (
            ("cell entropy", metrics.cell_entropy),
            ("token diversity", metrics.token_diversity),
        ):
            if field_value is not None:
                _finite_number(field_value, field_name)
        if metrics.cell_churn is not None:
            _finite_number(metrics.cell_churn, "cell churn")
        value = metrics.token_diversity
        if value is None:
            raise ValueError("each island needs a measured novelty observation")
        _unit_interval(value, "token diversity")
        novelty[island_id] = float(value)
        raw_gains = rolling_fitness_gains[island_id]
        if isinstance(raw_gains, (str, bytes)) or not isinstance(raw_gains, Sequence) or not raw_gains:
            raise ValueError("each island needs rolling fitness gain observations")
        values = tuple(_finite_number(value, "fitness gain") for value in raw_gains)
        gains[island_id] = values
    return novelty, gains, ids


def _validate_id(value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, (str, int)) or value == "":
        raise ValueError("island IDs must be non-empty strings or integers")


def _stable_id(value: IslandId) -> tuple[str, str]:
    return type(value).__name__, str(value)


def _finite_number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} values must be finite numbers")
    return float(value)


def _finite_nonnegative(value: object, name: str) -> None:
    number = _finite_number(value, name)
    if number < 0:
        raise ValueError(f"{name} must be non-negative")


def _unit_interval(value: object, name: str) -> None:
    number = _finite_number(value, name)
    if not 0 <= number <= 1:
        raise ValueError(f"{name} must be between 0 and 1")


def _positive_int(value: object, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")
