"""Read-only resurfacing queries over a run's logged programs.

Resurfacing brings back earlier candidates that the search may have moved
past: the best programs for one declared metric, one lineage, one archive
descriptor, the novelty descriptor, or one LLM feedback grader.

Every query here is a pure function of the programs it is given:

* it never mutates a program, the archive or any accounting state;
* it only returns *resurfacing-eligible* programs (see
  :func:`is_resurfacing_eligible`): a valid evaluation, a finite fitness, and
  an archive admission event that passed the pre-admission gate. Programs
  rejected by that gate (invalid evaluation, non-finite or below-threshold
  fitness, missing fixed descriptor) or recorded as failures never surface.
  Valid programs that MAP-Elites retention declined (for example
  ``reason="not_improving_cell"``) are eligible: revisiting them is the
  point of resurfacing;
* ties break deterministically on selection score, fitness, generation
  (newer first) and finally program id;
* results are bounded by ``k`` and by :data:`MAX_RESURFACING_COUNT`;
* local attempts that reused the same evaluation (see
  ``duplicate_work_lineage`` metadata) are collapsed after query and exclusion
  filters, into the matching original or the matching reuse with the smallest id.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence

from libreevolve.population.map_elites import (
    MISSING_FIXED_DESCRIPTOR_REASON,
    _selection_score,
)
from libreevolve.population.program import Program
from libreevolve.population.sampling import (
    _PROGRAM_ID_RE,
    validate_exclude_ids,
    validate_sample_count,
)

RESURFACING_ELIGIBILITY_POLICY = "valid_finite_admission_gate_passed_not_failed"
MAX_RESURFACING_COUNT = 256
DEFAULT_NOVELTY_DESCRIPTOR = "diversity"
DUPLICATE_WORK_LINEAGE_METADATA_KEY = "duplicate_work_lineage"

#: Archive admission reasons that mean the program never passed the
#: pre-admission eligibility gate.
GATE_REJECTION_REASONS = frozenset(
    {
        "invalid_evaluation",
        "invalid_fitness_type",
        "non_finite_fitness",
        "below_threshold",
        MISSING_FIXED_DESCRIPTOR_REASON,
    }
)

_QUERY_KEY_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,127}")

RankKey = tuple


def is_resurfacing_eligible(
    program: Program,
    *,
    failed_program_ids: Iterable[str] = (),
) -> bool:
    """Whether ``program`` may be returned by a non-failure query."""
    if not isinstance(program, Program):
        return False
    evaluation = program.evaluation if isinstance(program.evaluation, Mapping) else {}
    if evaluation.get("is_valid") is not True:
        return False
    if not _finite(program.fitness):
        return False
    failed = (
        failed_program_ids
        if isinstance(failed_program_ids, (set, frozenset))
        else frozenset(failed_program_ids)
    )
    if program.id in failed:
        return False
    metadata = program.metadata if isinstance(program.metadata, Mapping) else {}
    admission = metadata.get("archive_admission")
    if not isinstance(admission, Mapping):
        return False
    if admission.get("evaluation_is_valid") is not True:
        return False
    reason = admission.get("reason")
    if not isinstance(reason, str) or reason in GATE_REJECTION_REASONS:
        return False
    return True


def eligible_programs(
    programs: Sequence[Program],
    *,
    failed_program_ids: Iterable[str] = (),
) -> list[Program]:
    """Eligible programs in input order, with duplicate-work reuses collapsed."""
    failed = frozenset(failed_program_ids)
    eligible = [
        program
        for program in programs
        if is_resurfacing_eligible(program, failed_program_ids=failed)
    ]
    eligible_ids = {program.id for program in eligible}
    representatives: dict[str, str] = {}
    for program in eligible:
        source = _duplicate_work_source_id(program)
        if source is None:
            continue
        representative = source if source in eligible_ids else program.id
        previous = representatives.get(source)
        if previous is None or representative < previous:
            representatives[source] = representative
    return [
        program
        for program in eligible
        if (source := _duplicate_work_source_id(program)) is None
        or representatives[source] == program.id
    ]


def lineage_root_id(program: Program) -> str:
    """The root of a program's lineage: its oldest ancestor, or itself."""
    return program.lineage[0] if program.lineage else program.id


def normalized_metric_value(program: Program, metric: str) -> float | None:
    """A declared, direction-adjusted normalized metric in ``[0, 1]``."""
    metadata = program.metadata if isinstance(program.metadata, Mapping) else {}
    normalized = metadata.get("normalized_metrics")
    if not isinstance(normalized, Mapping):
        return None
    return _unit_interval(normalized.get(metric))


def archive_descriptor_value(program: Program, descriptor: str) -> float | None:
    """The program's insertion-time archive descriptor coordinate, if finite."""
    metadata = program.metadata if isinstance(program.metadata, Mapping) else {}
    admission = metadata.get("archive_admission")
    if not isinstance(admission, Mapping):
        return None
    descriptors = admission.get("descriptors")
    if not isinstance(descriptors, Mapping):
        return None
    value = descriptors.get(descriptor)
    return float(value) if _finite(value) else None


def feedback_score(program: Program, feedback_name: str) -> float | None:
    """Best successful normalized score from the named LLM feedback grader.

    Records with an error, a discard verdict or no finite normalized score in
    ``[0, 1]`` do not count.
    """
    best: float | None = None
    for record in _feedback_records(program):
        if record.get("name") != feedback_name:
            continue
        if record.get("error") is not None or record.get("discard") is True:
            continue
        score = _unit_interval(record.get("normalized_score"))
        if score is not None and (best is None or score > best):
            best = score
    return best


def selection_score(program: Program) -> float | None:
    value = _selection_score(program)
    return value if math.isfinite(value) else None


def tie_break_key(program: Program) -> RankKey:
    """Deterministic ascending tail key shared by every query."""
    score = selection_score(program)
    return (
        -score if score is not None else math.inf,
        -float(program.fitness),
        -int(program.generation),
        program.id,
    )


def resurface_by_metric(
    programs: Sequence[Program],
    metric: object,
    *,
    metric_order: Sequence[str],
    k: object,
    exclude_ids: object = None,
    failed_program_ids: Iterable[str] = (),
) -> list[Program]:
    """Top eligible programs for one declared normalized metric."""
    k, excluded = _validate_common(k, exclude_ids, "metric")
    if not isinstance(metric, str) or metric not in list(metric_order):
        raise ValueError(
            "metric resurfacing metric must be a declared objective metric"
        )
    return _rank(
        programs,
        lambda program: _optional_rank(normalized_metric_value(program, metric)),
        k=k,
        exclude_ids=excluded,
        failed_program_ids=failed_program_ids,
    )


def resurface_by_lineage(
    programs: Sequence[Program],
    root_id: object,
    *,
    k: object,
    exclude_ids: object = None,
    failed_program_ids: Iterable[str] = (),
) -> list[Program]:
    """Best eligible programs descended from (or equal to) ``root_id``."""
    k, excluded = _validate_common(k, exclude_ids, "lineage")
    if not isinstance(root_id, str) or _PROGRAM_ID_RE.fullmatch(root_id) is None:
        raise ValueError(
            "lineage resurfacing root_id must be a manifest-safe program id"
        )
    return _rank(
        programs,
        lambda program: () if lineage_root_id(program) == root_id else None,
        k=k,
        exclude_ids=excluded,
        failed_program_ids=failed_program_ids,
    )


def resurface_by_descriptor(
    programs: Sequence[Program],
    descriptor: object,
    *,
    k: object,
    exclude_ids: object = None,
    failed_program_ids: Iterable[str] = (),
) -> list[Program]:
    """Eligible programs with the highest value on one archive descriptor."""
    k, excluded = _validate_common(k, exclude_ids, "descriptor")
    descriptor = validate_query_key(descriptor, "descriptor resurfacing descriptor")
    return _rank(
        programs,
        lambda program: _optional_rank(archive_descriptor_value(program, descriptor)),
        k=k,
        exclude_ids=excluded,
        failed_program_ids=failed_program_ids,
    )


def resurface_by_novelty(
    programs: Sequence[Program],
    *,
    k: object,
    exclude_ids: object = None,
    descriptor: object = DEFAULT_NOVELTY_DESCRIPTOR,
    failed_program_ids: Iterable[str] = (),
) -> list[Program]:
    """Eligible programs ranked by a novelty descriptor (default ``diversity``).

    This matches the archive's own novelty ordering: descriptor value first,
    then selection score.
    """
    return resurface_by_descriptor(
        programs,
        descriptor,
        k=k,
        exclude_ids=exclude_ids,
        failed_program_ids=failed_program_ids,
    )


def resurface_by_feedback(
    programs: Sequence[Program],
    feedback_name: object,
    *,
    k: object,
    exclude_ids: object = None,
    failed_program_ids: Iterable[str] = (),
) -> list[Program]:
    """Eligible programs the named feedback grader scored highest."""
    k, excluded = _validate_common(k, exclude_ids, "feedback")
    feedback_name = validate_query_key(
        feedback_name, "feedback resurfacing feedback_name"
    )
    return _rank(
        programs,
        lambda program: _optional_rank(feedback_score(program, feedback_name)),
        k=k,
        exclude_ids=excluded,
        failed_program_ids=failed_program_ids,
    )


def validate_query_key(value: object, label: str) -> str:
    if not isinstance(value, str) or _QUERY_KEY_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a manifest-safe label")
    return value


def _validate_common(
    k: object, exclude_ids: object, label: str
) -> tuple[int, frozenset[str]]:
    count = validate_sample_count(k, f"{label} resurfacing count")
    if count > MAX_RESURFACING_COUNT:
        raise ValueError(
            f"{label} resurfacing count must be at most {MAX_RESURFACING_COUNT}"
        )
    excluded = validate_exclude_ids(exclude_ids, f"{label} resurfacing exclude_ids")
    return count, excluded


def _rank(
    programs: Sequence[Program],
    primary: Callable[[Program], RankKey | None],
    *,
    k: int,
    exclude_ids: frozenset[str],
    failed_program_ids: Iterable[str],
) -> list[Program]:
    if k == 0:
        return []
    failed = frozenset(failed_program_ids)
    candidates = []
    keys: dict[int, RankKey] = {}
    for program in programs:
        if not is_resurfacing_eligible(program, failed_program_ids=failed):
            continue
        if program.id not in exclude_ids and (key := primary(program)) is not None:
            candidates.append(program)
            keys[id(program)] = key
    ranked = [
        ((*keys[id(program)], *tie_break_key(program)), program)
        for program in eligible_programs(candidates, failed_program_ids=failed)
    ]
    ranked.sort(key=lambda item: item[0])
    return [program for _, program in ranked[:k]]


def _optional_rank(value: float | None) -> RankKey | None:
    return None if value is None else (-value,)


def _feedback_records(program: Program) -> list[Mapping]:
    evaluation = program.evaluation if isinstance(program.evaluation, Mapping) else {}
    records = evaluation.get("llm_feedback")
    if records is None:
        metadata = evaluation.get("metadata")
        if isinstance(metadata, Mapping):
            records = metadata.get("llm_feedback")
    if not isinstance(records, list):
        return []
    return [record for record in records if isinstance(record, Mapping)]


def _duplicate_work_source_id(program: Program) -> str | None:
    """Return the local source ID, assuming older records cite the same run."""
    metadata = program.metadata if isinstance(program.metadata, Mapping) else {}
    record = metadata.get(DUPLICATE_WORK_LINEAGE_METADATA_KEY)
    if not isinstance(record, Mapping):
        return None
    original = record.get("original_evaluation")
    if not isinstance(original, Mapping):
        return None
    attempt = record.get("attempt")
    attempt_run_id = attempt.get("run_id") if isinstance(attempt, Mapping) else None
    original_run_id = original.get("run_id")
    if (
        isinstance(attempt_run_id, str)
        and attempt_run_id
        and isinstance(original_run_id, str)
        and original_run_id
        and attempt_run_id != original_run_id
    ):
        return None
    source = original.get("program_id")
    return source if isinstance(source, str) else None


def _finite(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _unit_interval(value: object) -> float | None:
    if not _finite(value):
        return None
    numeric = float(value)
    return numeric if 0.0 <= numeric <= 1.0 else None
