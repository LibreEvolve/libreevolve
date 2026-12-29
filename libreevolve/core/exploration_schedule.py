"""Deterministic, standalone exploration-ratio policies.

Generations are zero-based and must be within the positive horizon. Decay
starts at ``maximum`` and ends at ``minimum``; a one-generation horizon uses
``maximum``. Constant returns the configured ratio exactly, independent of the
decay bounds. Plateau boost returns the larger of ratio and maximum once the
streak reaches the threshold; it returns to ratio as soon as the caller resets
the streak after an improvement. No state is retained between calls, so callers
can resume by supplying the same generation, horizon and improvement streak.
This policy is not wired into the evolution loop or its saved artifacts.
"""

from dataclasses import dataclass
from math import cos, isfinite, pi
from typing import Literal, Sequence, TypedDict


ExplorationMode = Literal["constant", "linear_decay", "cosine_anneal", "plateau_boost"]


class _ExplorationHistoryRow(TypedDict):
    generation: int
    generations_since_improvement: int
    effective_explore_ratio: float


def _ratio(value: float, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite ratio between 0 and 1")
    if not 0 <= value <= 1 or not isfinite(value):
        raise ValueError(f"{name} must be a finite ratio between 0 and 1")


def _count(value: int, name: str, minimum: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")


@dataclass(frozen=True)
class ExplorationScheduler:
    """Validated schedule settings; ``ratio_at`` has no mutable state."""

    mode: ExplorationMode = "constant"
    ratio: float = 0.3
    minimum: float = 0.05
    maximum: float = 0.8
    plateau_generations: int = 5

    def __post_init__(self) -> None:
        if self.mode not in ("constant", "linear_decay", "cosine_anneal", "plateau_boost"):
            raise ValueError("unknown exploration schedule mode")
        for name in ("ratio", "minimum", "maximum"):
            _ratio(getattr(self, name), name)
        if self.minimum > self.maximum:
            raise ValueError("minimum must not exceed maximum")
        _count(self.plateau_generations, "plateau_generations", 1)

    def ratio_at(
        self, generation: int, max_generations: int, generations_since_improvement: int
    ) -> float:
        """Return the ratio for the supplied run position and improvement streak."""
        _count(generation, "generation", 0)
        _count(max_generations, "max_generations", 1)
        _count(generations_since_improvement, "generations_since_improvement", 0)
        if generation >= max_generations:
            raise ValueError("generation must be less than max_generations")
        if self.mode == "constant":
            return self.ratio
        if self.mode == "plateau_boost":
            if generations_since_improvement >= self.plateau_generations:
                return max(self.ratio, self.maximum)
            return self.ratio
        if generation == 0:
            return self.maximum
        if generation == max_generations - 1:
            return self.minimum
        progress = generation / (max_generations - 1)
        if self.mode == "cosine_anneal":
            progress = (1.0 - cos(pi * progress)) / 2.0
        value = self.maximum + (self.minimum - self.maximum) * progress
        return max(self.minimum, min(self.maximum, value))


def _exploration_history(
    scheduler: ExplorationScheduler,
    horizon: int,
    best_training_fitness: Sequence[float],
) -> list[_ExplorationHistoryRow]:
    """Derive schedule rows from ordered end-of-generation best fitnesses."""
    _count(horizon, "horizon", 1)
    if len(best_training_fitness) > horizon:
        raise ValueError("history must not be longer than horizon")

    rows: list[_ExplorationHistoryRow] = []
    best_so_far: float | None = None
    generations_since_improvement = 0
    for generation, fitness in enumerate(best_training_fitness):
        if isinstance(fitness, bool) or not isinstance(fitness, (int, float)):
            raise ValueError("best training fitness values must be finite numbers")
        if isinstance(fitness, float) and not isfinite(fitness):
            raise ValueError("best training fitness values must be finite numbers")
        if best_so_far is not None and fitness < best_so_far:
            raise ValueError("best training fitness values must be cumulative")

        rows.append(
            {
                "generation": generation,
                "generations_since_improvement": generations_since_improvement,
                "effective_explore_ratio": scheduler.ratio_at(
                    generation, horizon, generations_since_improvement
                ),
            }
        )

        if best_so_far is None or fitness > best_so_far:
            best_so_far = fitness
            generations_since_improvement = 0
        else:
            generations_since_improvement += 1
    return rows
