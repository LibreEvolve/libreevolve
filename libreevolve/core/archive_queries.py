"""Read-only archive views over logged programs and their failure status."""

from __future__ import annotations

import copy
from collections.abc import Iterable, Sequence

from libreevolve.population import resurfacing
from libreevolve.population.lineage import PhylogenyGraph
from libreevolve.population.program import (
    Program,
    validate_program_evaluation,
    validate_program_metadata,
    validate_program_metrics,
)


def _program_snapshot(program: Program) -> Program:
    return Program(
        id=program.id,
        code=program.code,
        fitness=program.fitness,
        generation=program.generation,
        parent_id=program.parent_id,
        lineage=list(program.lineage),
        metadata=copy.deepcopy(validate_program_metadata(program.metadata)),
        metrics=validate_program_metrics(program.metrics),
        evaluation=copy.deepcopy(validate_program_evaluation(program.evaluation)),
        files=dict(program.files),
        primary_file=program.primary_file,
        allowed_reserved_paths=program.allowed_reserved_paths,
        static_files=program.static_files,
    )


def _snapshots(programs: list[Program]) -> list[Program]:
    return [_program_snapshot(program) for program in programs]


def resurface_by_metric(
    programs: Sequence[Program], metric: str, k: int, *,
    metric_order: Sequence[str], exclude_ids: set[str] | None,
    failed_program_ids: Iterable[str],
) -> list[Program]:
    return _snapshots(
        resurfacing.resurface_by_metric(
            programs, metric, metric_order=metric_order, k=k, exclude_ids=exclude_ids,
            failed_program_ids=failed_program_ids,
        )
    )


def resurface_by_lineage(
    programs: Sequence[Program], root: str, k: int, *,
    exclude_ids: set[str] | None, failed_program_ids: Iterable[str],
) -> list[Program]:
    return _snapshots(
        resurfacing.resurface_by_lineage(
            programs, root, k=k, exclude_ids=exclude_ids,
            failed_program_ids=failed_program_ids,
        )
    )


def resurface_by_descriptor(
    programs: Sequence[Program], descriptor: str, k: int, *,
    exclude_ids: set[str] | None, failed_program_ids: Iterable[str],
) -> list[Program]:
    return _snapshots(
        resurfacing.resurface_by_descriptor(
            programs, descriptor, k=k, exclude_ids=exclude_ids,
            failed_program_ids=failed_program_ids,
        )
    )


def resurface_by_novelty(
    programs: Sequence[Program], k: int, *, descriptor: str,
    exclude_ids: set[str] | None, failed_program_ids: Iterable[str],
) -> list[Program]:
    return _snapshots(
        resurfacing.resurface_by_novelty(
            programs, k=k, descriptor=descriptor, exclude_ids=exclude_ids,
            failed_program_ids=failed_program_ids,
        )
    )


def resurface_by_feedback(
    programs: Sequence[Program], feedback_name: str, k: int, *,
    exclude_ids: set[str] | None, failed_program_ids: Iterable[str],
) -> list[Program]:
    return _snapshots(
        resurfacing.resurface_by_feedback(
            programs, feedback_name, k=k, exclude_ids=exclude_ids,
            failed_program_ids=failed_program_ids,
        )
    )


def phylogeny_graph(
    programs: Sequence[Program], *, failed_program_ids: Iterable[str],
) -> PhylogenyGraph:
    """Build the graph from all logged programs, including rejected ones."""
    return PhylogenyGraph.from_programs(
        programs, failed_program_ids=failed_program_ids, strict=False
    )
