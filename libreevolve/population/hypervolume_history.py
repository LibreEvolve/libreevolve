"""Read-only cumulative hypervolume diagnostics over eligible history."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from libreevolve.population.objective_history import _builder_metric_order
from libreevolve.population.pareto import ObjectiveVector, pareto_hypervolume
from libreevolve.population.program import Program
from libreevolve.population.resurfacing import eligible_programs, normalized_metric_value


@dataclass(frozen=True)
class HypervolumeGeneration:
    """Cumulative volume and its change since the preceding recorded generation."""

    generation: int
    hypervolume: float
    delta: float


def hypervolume_history(
    programs: Sequence[Program],
    metric_order: Sequence[str],
    *,
    failed_program_ids: Iterable[str] = (),
) -> list[HypervolumeGeneration]:
    """Calculate exact cumulative volume at generations with complete vectors.

    Uses the same eligible pool and declared normalized coordinates as objective
    frontier history, including duplicate-work collapse. All eligible programs in
    a generation enter together. The origin is the reference and the first delta
    is measured from zero. Generations without a complete eligible vector are
    omitted. The underlying volume function's cost limits raise ValueError;
    no points are truncated to fit them.
    """
    order = _builder_metric_order(metric_order)
    if not order:
        return []
    groups: dict[int, list[ObjectiveVector]] = {}
    for program in eligible_programs(programs, failed_program_ids=failed_program_ids):
        vector: ObjectiveVector = {}
        for name in order:
            value = normalized_metric_value(program, name)
            if value is None:
                break
            vector[name] = value
        else:
            groups.setdefault(program.generation, []).append(vector)

    vectors: list[ObjectiveVector] = []
    result: list[HypervolumeGeneration] = []
    previous = 0.0
    for generation in sorted(groups):
        vectors.extend(groups[generation])
        vectors.sort(key=lambda vector: tuple(vector[name] for name in order))
        volume = pareto_hypervolume(vectors, order)
        result.append(HypervolumeGeneration(generation, volume, volume - previous))
        previous = volume
    return result
