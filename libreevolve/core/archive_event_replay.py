"""Deterministic replay of ``archive_events.jsonl`` into a fresh island model.

:class:`ProgramDatabase` writes one ``libreevolve.archive_event.v1`` row per
admission decision and per migration placement. This module rebuilds archive
state from those rows and the corresponding history snapshots:

* rows are validated against the frozen row shapes before any model exists;
* each admission row that reached the archive is re-admitted from its checked
  ``history.jsonl`` Program snapshot, and the replayed outcome (island, cell,
  descriptors, retention flags) must equal the persisted outcome;
* each admission decision, including a rejection, counts one offspring when its
  history snapshot names a parent;
* each migration round is re-run with the configured-topology migration and its
  placements must equal the persisted rows;
* an optional producer commitment (see
  :meth:`ProgramDatabase.admission_stream_commitment`) proves the admission
  rows are complete and unaltered;
* an optional expected archive state must equal the replayed island state
  and, when present, the hypervolume diagnostics recomputed from history.

Descriptor drift and outcome divergence raise
:class:`ArchiveEventReplayMismatchError`. Replay never writes, repairs or
renames run files, never mutates caller-owned ``Program`` objects, makes no
model requests and starts no subprocesses.

Relation to other replay helpers: ``libreevolve.tools.ordered_archive_replay``
replays an abstract event model and ``libreevolve.core.replay_audit`` compares
two saved runs. This engine is the one that re-executes real archive rows.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from libreevolve.core.artifact_schema import (
    ARCHIVE_EVENT_RECORD_SCHEMA,
    ARTIFACT_SCHEMA_VERSION,
    HISTORY_RECORD_SCHEMA,
)
from libreevolve.core.database import (
    ARCHIVE_ADMISSION_COMMITMENT_FIELDS,
    ARCHIVE_ADMISSION_COMMITMENT_SCHEMA,
    HistoryRestoreError,
    _archive_admission_event_record,
    _metric_order_from_objective_schema,
    _program_from_history_record,
    admission_stream_commitment_record,
    admission_stream_line,
    load_failure_history_records,
    validate_objective_schema,
)
from libreevolve.core.jsonl import (
    StrictJsonlError,
    iter_strict_jsonl_objects,
    strict_json_loads_object,
)
from libreevolve.population.hypervolume_history import hypervolume_snapshot
from libreevolve.population.islands import IslandModel
from libreevolve.population.program import Program, validate_program_identity

ARCHIVE_EVENT_REPLAY_SCHEMA = "libreevolve.archive_event_replay.v1"

# Admission rows rejected before the archive is consulted. They carry no
# island, cell or archive sequence and do not change archive contents.
PRE_ARCHIVE_REJECTION_REASONS = frozenset(
    {
        "invalid_evaluation",
        "invalid_fitness_type",
        "non_finite_fitness",
        "below_threshold",
    }
)

_ENVELOPE_FIELDS = frozenset({"schema_version", "record_schema"})
_ADMISSION_REQUIRED_FIELDS = _ENVELOPE_FIELDS | frozenset(
    {
        "event_type",
        "admission_sequence",
        "program_id",
        "canonical_program_id",
        "archive_sequence",
        "island_id",
        "admitted",
        "reason",
        "cell",
        "selection_score",
        "threshold",
        "evaluation_is_valid",
        "cell_admitted",
        "elite_retained",
        "sampling_eligible",
        "search_state_changed",
    }
)
_ADMISSION_OPTIONAL_FIELDS = frozenset(
    {
        "previous_occupant_id",
        "objective_vector",
        "objective_scores",
        "objective_scores_reason",
        "descriptors",
    }
)
_ADMISSION_BOOL_FIELDS = (
    "admitted",
    "evaluation_is_valid",
    "cell_admitted",
    "elite_retained",
    "sampling_eligible",
    "search_state_changed",
)
# Fields a replay re-derives from archive behaviour. Objective scores depend on
# the run's objective schema, not on archive state, so they are not compared.
_ADMISSION_OUTCOME_FIELDS = (
    "canonical_program_id",
    "archive_sequence",
    "island_id",
    "admitted",
    "reason",
    "cell",
    "selection_score",
    "cell_admitted",
    "elite_retained",
    "sampling_eligible",
    "search_state_changed",
    "previous_occupant_id",
    "objective_vector",
)
_MIGRATION_FIELDS = _ENVELOPE_FIELDS | frozenset(
    {
        "event_type",
        "migration_sequence",
        "program_id",
        "canonical_program_id",
        "source_island",
        "target_island",
        "identity_policy",
        "clone_id",
        "admitted",
        "reason",
        "cell",
        "selection_score",
        "objective_vector",
    }
)
# Metadata the archive and database write onto a Program after it is first
# admitted. A history snapshot carries them; the original add did not see them.
_POST_ADMISSION_METADATA_KEYS = (
    "archive_admission",
    "archive_sequence",
    "migration_placements",
)
_MAX_DETAIL_CHARS = 512


class ArchiveEventReplayError(ValueError):
    """Archive event replay could not run or could not verify its inputs."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        event_index: int | None = None,
        details: Mapping[str, object] | None = None,
    ) -> None:
        self.code = code
        self.event_index = event_index
        self.details = dict(details or {})
        prefix = code if event_index is None else f"{code} at event index {event_index}"
        super().__init__(f"{prefix}: {message}")


class ArchiveEventReplayMismatchError(ArchiveEventReplayError):
    """Replayed outcomes, descriptors, commitment or final state differ."""


class ArchiveEventReplayEngine:
    """Replays archive event rows with one archive configuration."""

    def __init__(
        self,
        config: Any,
        *,
        perf_bounds: tuple[float, float] = (0.0, 1.0),
        metric_order: Sequence[str] | None = None,
    ) -> None:
        self.config = config
        self.perf_bounds = (float(perf_bounds[0]), float(perf_bounds[1]))
        self.metric_order = list(metric_order) if metric_order is not None else []

    def replay(
        self,
        records: Sequence[Mapping[str, object]],
        programs_by_id: Mapping[str, Program] | Sequence[Program],
        *,
        expected_state: Mapping[str, object] | None = None,
        failed_program_ids: Iterable[str] = (),
        admission_stream_commitment: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        """Replay already-loaded rows against checked Program snapshots."""
        rows = validate_archive_event_stream(records)
        programs = _checked_program_snapshots(programs_by_id)
        if admission_stream_commitment is not None:
            check_admission_stream_commitment(rows, admission_stream_commitment)
        comparison_state = (
            _json_normalized(expected_state, "expected archive state")
            if expected_state is not None
            else None
        )
        model = IslandModel(
            self.config,
            perf_bounds=self.perf_bounds,
            metric_order=list(self.metric_order),
        )
        groups = _migration_groups(rows)
        leading_empty_rounds = _leading_empty_rounds(groups, comparison_state)
        for _ in range(leading_empty_rounds):
            _run_empty_migration_round(model)

        admission_count = 0
        unverified_rejections = 0
        migration_event_count = 0
        cursor = 0
        while cursor < len(rows):
            row = rows[cursor]
            if row["event_type"] == "admission":
                verified = _replay_admission(model, row, programs, cursor)
                admission_count += 1
                unverified_rejections += 0 if verified else 1
                cursor += 1
                continue
            sequence = row["migration_sequence"]
            end = cursor
            while end < len(rows) and rows[end].get("migration_sequence") == sequence:
                end += 1
            _replay_migration_round(model, rows[cursor:end], programs, cursor)
            migration_event_count += end - cursor
            cursor = end

        actual_state = _json_normalized(model.state_snapshot(), "replayed archive state")
        state_match: bool | None = None
        if comparison_state is not None:
            # Old manifests and bare IslandModel snapshots have no diagnostics.
            # When present, recompute them rather than trusting the manifest.
            if "pareto_hypervolume" in comparison_state:
                actual_state.update(
                    hypervolume_snapshot(
                        list(programs.values()),
                        self.metric_order,
                        failed_program_ids=failed_program_ids,
                    )
                )
            _compare_final_state(comparison_state, actual_state)
            state_match = True
        committed = admission_stream_commitment is not None
        return {
            "schema": ARCHIVE_EVENT_REPLAY_SCHEMA,
            "status": "verified" if state_match and committed else "diagnostic",
            "event_count": len(rows),
            "admission_event_count": admission_count,
            "unverified_rejection_count": unverified_rejections,
            "migration_event_count": migration_event_count,
            "migration_round_count": len(groups) + leading_empty_rounds,
            "empty_migration_round_count": leading_empty_rounds,
            "admission_stream_committed": committed,
            "admission_stream_commitment": build_admission_stream_commitment(rows),
            "archive_state_match": state_match,
            "archive_state": actual_state,
        }

    def replay_paths(
        self,
        event_path: str | Path,
        history_path: str | Path,
        **kwargs: Any,
    ) -> dict[str, object]:
        """Strictly load a run's event and history streams, then replay them."""
        return self.replay(
            load_archive_event_records(event_path),
            load_history_program_snapshots(history_path),
            **kwargs,
        )

    def replay_run_dir(self, run_dir: str | Path) -> dict[str, object]:
        """Replay a saved run directory against its persisted manifest evidence.

        Uses ``runtime.history.archive_state`` and
        ``runtime.history.archive_admission_stream_commitment`` from
        ``manifest.json`` when present, so the result is ``verified`` only when
        the run persisted both.
        """
        run_path = Path(run_dir)
        manifest = _load_manifest(run_path / "manifest.json")
        history = _manifest_runtime_history(manifest)
        state = history.get("archive_state")
        has_volume = isinstance(state, Mapping) and "pareto_hypervolume" in state
        engine = self
        if has_volume and not self.metric_order:
            problem = manifest.get("problem")
            schema = problem.get("objective_schema") if isinstance(problem, Mapping) else None
            try:
                order = _metric_order_from_objective_schema(validate_objective_schema(schema))
            except (TypeError, ValueError, OverflowError) as exc:
                raise ArchiveEventReplayError(
                    "manifest.json needs a valid objective schema for hypervolume replay",
                    code="manifest_unreadable",
                ) from exc
            engine = ArchiveEventReplayEngine(
                self.config, perf_bounds=self.perf_bounds, metric_order=order
            )
        failed_ids: set[str] = set()
        failures = run_path / "failure_history.jsonl"
        if has_volume and failures.exists():
            try:
                failed_ids = {row["program_id"] for row in load_failure_history_records(failures)}
            except (HistoryRestoreError, OSError) as exc:
                raise ArchiveEventReplayError(
                    _bounded_text(str(exc)), code="failure_history_unreadable"
                ) from exc
        return engine.replay_paths(
            run_path / "archive_events.jsonl",
            run_path / "history.jsonl",
            expected_state=state,
            failed_program_ids=failed_ids,
            admission_stream_commitment=history.get(
                "archive_admission_stream_commitment"
            ),
        )


def replay_archive_events(
    records: Sequence[Mapping[str, object]],
    programs_by_id: Mapping[str, Program] | Sequence[Program],
    config: Any,
    *,
    perf_bounds: tuple[float, float] = (0.0, 1.0),
    metric_order: Sequence[str] | None = None,
    expected_state: Mapping[str, object] | None = None,
    failed_program_ids: Iterable[str] = (),
    admission_stream_commitment: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Replay archive event rows into a fresh island model and verify them."""
    engine = ArchiveEventReplayEngine(
        config, perf_bounds=perf_bounds, metric_order=metric_order
    )
    return engine.replay(
        records,
        programs_by_id,
        expected_state=expected_state,
        failed_program_ids=failed_program_ids,
        admission_stream_commitment=admission_stream_commitment,
    )


def load_archive_event_records(path: str | Path) -> list[dict]:
    """Load ``archive_events.jsonl`` strictly, without repairing a torn tail."""
    try:
        return list(iter_strict_jsonl_objects(Path(path), stream_name="archive_events.jsonl"))
    except (StrictJsonlError, OSError) as exc:
        raise ArchiveEventReplayError(
            _bounded_text(str(exc)), code="event_stream_unreadable"
        ) from exc


def load_history_program_snapshots(path: str | Path) -> dict[str, Program]:
    """Restore Program snapshots from ``history.jsonl`` without writing."""
    programs: dict[str, Program] = {}
    try:
        for line_number, record in enumerate(
            iter_strict_jsonl_objects(Path(path), stream_name="history.jsonl"), start=1
        ):
            if (
                record.get("schema_version") != ARTIFACT_SCHEMA_VERSION
                or record.get("record_schema") != HISTORY_RECORD_SCHEMA
            ):
                raise ArchiveEventReplayError(
                    f"history.jsonl line {line_number} has an unsupported record schema",
                    code="history_unreadable",
                )
            program = _program_from_history_record(record, line_label=str(line_number))
            if program.id in programs:
                raise ArchiveEventReplayError(
                    f"history.jsonl line {line_number} repeats program id {program.id!r}",
                    code="history_unreadable",
                )
            programs[program.id] = program
    except (StrictJsonlError, HistoryRestoreError, OSError) as exc:
        raise ArchiveEventReplayError(
            _bounded_text(str(exc)), code="history_unreadable"
        ) from exc
    return programs


def build_admission_stream_commitment(
    records: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    """Commitment over the admission rows of ``records``, in stream order.

    This describes a stream as read. It is not evidence of completeness: only
    a commitment persisted by the producer, apart from the stream, is.
    """
    digest = hashlib.sha256()
    count = 0
    last_sequence: int | None = None
    for record in records:
        if record.get("event_type") != "admission":
            continue
        digest.update(admission_stream_line(record))
        count += 1
        sequence = record.get("admission_sequence")
        last_sequence = sequence if isinstance(sequence, int) else None
    return admission_stream_commitment_record(
        count=count, last_sequence=last_sequence, sha256=digest.hexdigest()
    )


def check_admission_stream_commitment(
    records: Sequence[Mapping[str, object]],
    commitment: Mapping[str, object],
) -> None:
    """Require the admission rows to match a producer commitment exactly."""
    validated = validate_admission_stream_commitment(commitment)
    observed = build_admission_stream_commitment(records)
    if observed != validated:
        changed = [
            field
            for field in ARCHIVE_ADMISSION_COMMITMENT_FIELDS
            if observed.get(field) != validated.get(field)
        ]
        raise ArchiveEventReplayMismatchError(
            "admission stream differs from the producer commitment",
            code="admission_stream_mismatch",
            details={
                "fields": changed,
                "expected": validated,
                "observed": observed,
            },
        )


def validate_admission_stream_commitment(commitment: object) -> dict[str, object]:
    """Check the shape of an ``archive_admission_stream_commitment.v1`` record."""

    def invalid(message: str) -> ArchiveEventReplayError:
        return ArchiveEventReplayError(message, code="invalid_admission_stream_commitment")

    if not isinstance(commitment, Mapping):
        raise invalid("admission stream commitment must be an object")
    if set(commitment) != set(ARCHIVE_ADMISSION_COMMITMENT_FIELDS):
        raise invalid(
            "admission stream commitment fields must be "
            f"{list(ARCHIVE_ADMISSION_COMMITMENT_FIELDS)}"
        )
    if commitment["schema"] != ARCHIVE_ADMISSION_COMMITMENT_SCHEMA:
        raise invalid("admission stream commitment schema is unsupported")
    if commitment["complete"] is not True:
        raise invalid("admission stream commitment must be complete")
    count = commitment["count"]
    if not _is_int(count) or count < 0:
        raise invalid("admission stream commitment count must be a non-negative integer")
    first, last = commitment["first_sequence"], commitment["last_sequence"]
    if count == 0:
        if first is not None or last is not None:
            raise invalid("an empty admission stream commitment has null sequences")
    elif first != 1 or last != count:
        raise invalid("admission stream commitment sequences must run from 1 to count")
    digest = commitment["sha256"]
    if not (
        isinstance(digest, str)
        and len(digest) == 64
        and all(character in "0123456789abcdef" for character in digest)
    ):
        raise invalid("admission stream commitment sha256 must be lowercase hex")
    return dict(commitment)


def validate_archive_event_stream(
    records: Sequence[Mapping[str, object]],
) -> list[dict[str, object]]:
    """Check row shapes and ordering; return independent row copies."""
    if isinstance(records, (str, bytes)) or not isinstance(records, Sequence):
        raise ArchiveEventReplayError(
            "records must be a sequence of event objects", code="invalid_event_stream"
        )
    rows: list[dict[str, object]] = []
    last_admission = 0
    closed_rounds: set[int] = set()
    current_round: int | None = None
    for index, raw in enumerate(records):
        if not isinstance(raw, Mapping):
            raise ArchiveEventReplayError(
                "event row must be an object", code="invalid_event_row", event_index=index
            )
        row = copy.deepcopy(dict(raw))
        if (
            row.get("schema_version") != ARTIFACT_SCHEMA_VERSION
            or row.get("record_schema") != ARCHIVE_EVENT_RECORD_SCHEMA
        ):
            raise ArchiveEventReplayError(
                f"row must be a {ARCHIVE_EVENT_RECORD_SCHEMA} record",
                code="invalid_event_row",
                event_index=index,
            )
        event_type = row.get("event_type")
        if event_type == "admission":
            _validate_admission_row(row, index)
            sequence = row["admission_sequence"]
            if sequence != last_admission + 1:
                raise ArchiveEventReplayError(
                    "admission_sequence must be contiguous from 1",
                    code="invalid_event_order",
                    event_index=index,
                    details={"expected": last_admission + 1, "observed": sequence},
                )
            last_admission = sequence
            if current_round is not None:
                closed_rounds.add(current_round)
                current_round = None
        elif event_type == "migration":
            _validate_migration_row(row, index)
            sequence = row["migration_sequence"]
            if sequence != current_round:
                if current_round is not None:
                    closed_rounds.add(current_round)
                if sequence in closed_rounds or (
                    closed_rounds and sequence < max(closed_rounds)
                ):
                    raise ArchiveEventReplayError(
                        "migration rounds must be contiguous and increasing",
                        code="invalid_event_order",
                        event_index=index,
                        details={"migration_sequence": sequence},
                    )
                current_round = sequence
        else:
            raise ArchiveEventReplayError(
                "event_type must be 'admission' or 'migration'",
                code="invalid_event_row",
                event_index=index,
            )
        rows.append(row)
    return rows


def _validate_admission_row(row: dict[str, object], index: int) -> None:
    _validate_field_set(
        row, _ADMISSION_REQUIRED_FIELDS, _ADMISSION_OPTIONAL_FIELDS, index
    )
    _validate_identity(row, index)
    _require(_is_int(row["admission_sequence"]) and row["admission_sequence"] >= 1,
             "admission_sequence must be a positive integer", index)
    for field in _ADMISSION_BOOL_FIELDS:
        _require(isinstance(row[field], bool), f"{field} must be a boolean", index)
    _require(isinstance(row["reason"], str) and bool(row["reason"]),
             "reason must be a non-empty string", index)
    _require(_is_finite(row["threshold"]), "threshold must be finite", index)
    _require(row["selection_score"] is None or _is_finite(row["selection_score"]),
             "selection_score must be finite or null", index)
    if row["archive_sequence"] is None:
        _require(row["reason"] in PRE_ARCHIVE_REJECTION_REASONS,
                 "a row without archive_sequence must carry a pre-archive reason", index)
        _require(row["island_id"] is None and row["cell"] is None,
                 "a pre-archive rejection has no island or cell", index)
        for field in _ADMISSION_BOOL_FIELDS:
            if field != "evaluation_is_valid":
                _require(row[field] is False,
                         f"a pre-archive rejection has {field} false", index)
    else:
        _require(_is_int(row["archive_sequence"]) and row["archive_sequence"] >= 1,
                 "archive_sequence must be a positive integer or null", index)
        _require(_is_int(row["island_id"]) and row["island_id"] >= 0,
                 "island_id must be a non-negative integer", index)
    _require(_is_cell(row["cell"]), "cell must be a list of integers or null", index)
    previous = row.get("previous_occupant_id")
    if previous is not None:
        _require(isinstance(previous, str), "previous_occupant_id must be a string", index)
    descriptors = row.get("descriptors")
    if descriptors is not None:
        _require(
            isinstance(descriptors, Mapping)
            and all(isinstance(k, str) and _is_finite(v) for k, v in descriptors.items()),
            "descriptors must map names to finite numbers",
            index,
        )


def _validate_migration_row(row: dict[str, object], index: int) -> None:
    _validate_field_set(row, _MIGRATION_FIELDS, frozenset(), index)
    _validate_identity(row, index)
    _require(_is_int(row["migration_sequence"]) and row["migration_sequence"] >= 1,
             "migration_sequence must be a positive integer", index)
    for field in ("source_island", "target_island"):
        _require(_is_int(row[field]) and row[field] >= 0,
                 f"{field} must be a non-negative integer", index)
    _require(row["identity_policy"] == "canonical_id_reference",
             "identity_policy must be 'canonical_id_reference'", index)
    _require(row["clone_id"] is None, "clone_id must be null", index)
    _require(isinstance(row["admitted"], bool), "admitted must be a boolean", index)
    _require(_is_cell(row["cell"]), "cell must be a list of integers or null", index)


def _validate_field_set(
    row: Mapping[str, object],
    required: frozenset[str],
    optional: frozenset[str],
    index: int,
) -> None:
    missing = sorted(required - set(row))
    unsupported = sorted(set(row) - required - optional)
    if missing or unsupported:
        raise ArchiveEventReplayError(
            "row fields do not match the archive event shape",
            code="invalid_event_row",
            event_index=index,
            details={"missing": missing, "unsupported": unsupported},
        )


def _validate_identity(row: Mapping[str, object], index: int) -> None:
    program_id = row["program_id"]
    try:
        validate_program_identity(program_id)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ArchiveEventReplayError(
            _bounded_text(str(exc)), code="invalid_event_row", event_index=index
        ) from exc
    _require(row["canonical_program_id"] == program_id,
             "canonical_program_id must equal program_id", index)


def _require(condition: bool, message: str, index: int) -> None:
    if not condition:
        raise ArchiveEventReplayError(message, code="invalid_event_row", event_index=index)


def _checked_program_snapshots(
    programs_by_id: Mapping[str, Program] | Sequence[Program],
) -> dict[str, Program]:
    if isinstance(programs_by_id, Mapping):
        items = list(programs_by_id.items())
    elif isinstance(programs_by_id, Sequence) and not isinstance(programs_by_id, (str, bytes)):
        items = [(getattr(program, "id", None), program) for program in programs_by_id]
    else:
        raise ArchiveEventReplayError(
            "programs must be a mapping or sequence of Program objects",
            code="invalid_program_snapshots",
        )
    programs: dict[str, Program] = {}
    for key, program in items:
        if not isinstance(program, Program) or program.id != key:
            raise ArchiveEventReplayError(
                "each Program snapshot must be keyed by its own id",
                code="invalid_program_snapshots",
                details={"key": _bounded_value(key)},
            )
        if key in programs:
            raise ArchiveEventReplayError(
                "Program snapshots repeat an id",
                code="invalid_program_snapshots",
                details={"program_id": key},
            )
        programs[key] = program
    return programs


def _replay_snapshot(program: Program) -> Program:
    metadata = copy.deepcopy(program.metadata) if isinstance(program.metadata, dict) else {}
    for key in _POST_ADMISSION_METADATA_KEYS:
        metadata.pop(key, None)
    return Program(
        id=program.id,
        code=program.code,
        fitness=program.fitness,
        generation=program.generation,
        parent_id=program.parent_id,
        lineage=list(program.lineage),
        metadata=metadata,
        metrics=copy.deepcopy(program.metrics),
        evaluation=copy.deepcopy(program.evaluation),
        files=copy.deepcopy(program.files),
        primary_file=program.primary_file,
        allowed_reserved_paths=program.allowed_reserved_paths,
        static_files=copy.deepcopy(program.static_files),
    )


def _replay_admission(
    model: IslandModel,
    row: dict[str, object],
    programs: Mapping[str, Program],
    index: int,
) -> bool:
    """Apply one admission row. Returns False for an unverifiable rejection."""
    program_id = str(row["program_id"])
    source = programs.get(program_id)
    if row["archive_sequence"] is None:
        if source is None:
            # Rejected candidates are not always written to history.jsonl.
            return False
        expected_reason = _pre_archive_reason(source, row["threshold"])
        if expected_reason != row["reason"]:
            raise ArchiveEventReplayMismatchError(
                "replayed pre-archive decision differs from the persisted row",
                code="admission_outcome_mismatch",
                event_index=index,
                details={
                    "path": "reason",
                    "expected": expected_reason,
                    "persisted": row["reason"],
                },
            )
        model.record_offspring(source.parent_id)
        return True
    if source is None:
        raise ArchiveEventReplayError(
            "an archived admission has no history Program snapshot",
            code="missing_program_snapshot",
            event_index=index,
            details={"program_id": program_id},
        )
    program = _replay_snapshot(source)
    try:
        event = model.add(program)
    except (TypeError, ValueError) as exc:
        raise ArchiveEventReplayMismatchError(
            f"archive rejected the replayed Program: {_bounded_text(str(exc))}",
            code="admission_outcome_mismatch",
            event_index=index,
        ) from exc
    event["threshold"] = row["threshold"]
    event["evaluation_is_valid"] = row["evaluation_is_valid"]
    expected = _archive_admission_event_record(
        program, event, admission_sequence=int(row["admission_sequence"])  # type: ignore[arg-type]
    )
    expected_descriptors = expected.get("descriptors")
    if expected_descriptors != row.get("descriptors"):
        raise ArchiveEventReplayMismatchError(
            "replayed descriptors differ from the persisted admission row",
            code="descriptor_drift",
            event_index=index,
            details={
                "program_id": program_id,
                "expected": _bounded_value(expected_descriptors),
                "persisted": _bounded_value(row.get("descriptors")),
            },
        )
    for field in _ADMISSION_OUTCOME_FIELDS:
        if expected.get(field) != row.get(field):
            raise ArchiveEventReplayMismatchError(
                f"replayed admission outcome differs at {field}",
                code="admission_outcome_mismatch",
                event_index=index,
                details={
                    "path": field,
                    "program_id": program_id,
                    "expected": _bounded_value(expected.get(field)),
                    "persisted": _bounded_value(row.get(field)),
                },
            )
    model.record_offspring(source.parent_id)
    return True


def _pre_archive_reason(program: Program, threshold: object) -> str | None:
    evaluation = program.evaluation if isinstance(program.evaluation, Mapping) else {}
    if evaluation.get("is_valid") is not True:
        return "invalid_evaluation"
    fitness = program.fitness
    if isinstance(fitness, bool) or not isinstance(fitness, (int, float)):
        return "invalid_fitness_type"
    if not _is_finite(fitness):
        return "non_finite_fitness"
    if fitness < threshold:  # type: ignore[operator]
        return "below_threshold"
    return None


def _migration_groups(rows: Sequence[Mapping[str, object]]) -> list[int]:
    groups: list[int] = []
    for row in rows:
        if row["event_type"] == "migration":
            sequence = int(row["migration_sequence"])  # type: ignore[arg-type]
            if not groups or groups[-1] != sequence:
                groups.append(sequence)
    return groups


def _leading_empty_rounds(
    groups: Sequence[int], expected_state: Mapping[str, object] | None
) -> int:
    """Rounds the stream has no rows for, placed where they could have run.

    A ring migration round writes no rows only while every elite archive is
    empty, which can only happen before the first archived admission. Such
    rounds change nothing but the round counter, so they are replayed first.
    A missing round between or after observed rounds cannot be empty.
    """
    expected_rounds: int | None = None
    if expected_state is not None:
        value = expected_state.get("migration_sequence")
        if not _is_int(value) or value < 0:
            raise ArchiveEventReplayError(
                "expected archive state migration_sequence must be a non-negative integer",
                code="invalid_expected_state",
            )
        expected_rounds = value
    if not groups:
        return expected_rounds or 0
    for previous, current in zip(groups, groups[1:]):
        if current != previous + 1:
            raise ArchiveEventReplayMismatchError(
                "a migration round between observed rounds has no rows",
                code="missing_migration_round",
                details={"after": previous, "next": current},
            )
    if expected_rounds is not None and expected_rounds != groups[-1]:
        raise ArchiveEventReplayMismatchError(
            "expected archive state and stream disagree on the last migration round",
            code="missing_migration_round",
            details={"expected": expected_rounds, "last_observed": groups[-1]},
        )
    return groups[0] - 1


def _run_empty_migration_round(model: IslandModel) -> None:
    events = model.migrate()
    if events:
        raise ArchiveEventReplayMismatchError(
            "a migration round without rows produced placements",
            code="missing_migration_round",
        )


def _replay_migration_round(
    model: IslandModel,
    persisted: Sequence[Mapping[str, object]],
    programs: Mapping[str, Program],
    start: int,
) -> None:
    sequence = persisted[0]["migration_sequence"]
    events = model.migrate()
    if not events or events[0].get("migration_sequence") != sequence:
        raise ArchiveEventReplayMismatchError(
            "replayed migration round number differs from the persisted rows",
            code="migration_outcome_mismatch",
            event_index=start,
            details={
                "persisted": sequence,
                "replayed": events[0].get("migration_sequence") if events else None,
            },
        )
    if len(events) != len(persisted):
        raise ArchiveEventReplayMismatchError(
            "replayed migration round has a different number of placements",
            code="migration_outcome_mismatch",
            event_index=start,
            details={"persisted": len(persisted), "replayed": len(events)},
        )
    for offset, (row, event) in enumerate(zip(persisted, events)):
        expected = _json_normalized(
            {
                "schema_version": ARTIFACT_SCHEMA_VERSION,
                "record_schema": ARCHIVE_EVENT_RECORD_SCHEMA,
                "event_type": "migration",
                **event,
            },
            "replayed migration row",
        )
        difference = _first_difference(expected, dict(row))
        if difference is not None:
            path, expected_value, persisted_value = difference
            raise ArchiveEventReplayMismatchError(
                f"replayed migration placement differs at {path}",
                code="migration_outcome_mismatch",
                event_index=start + offset,
                details={
                    "path": path,
                    "expected": _bounded_value(expected_value),
                    "persisted": _bounded_value(persisted_value),
                },
            )
        if row["program_id"] not in programs:
            raise ArchiveEventReplayError(
                "a migrated Program has no history snapshot",
                code="missing_program_snapshot",
                event_index=start + offset,
                details={"program_id": row["program_id"]},
            )


def _compare_final_state(
    expected: Mapping[str, object], actual: Mapping[str, object]
) -> None:
    expected_policies = _descriptor_policies(expected)
    actual_policies = _descriptor_policies(actual)
    if expected_policies != actual_policies:
        raise ArchiveEventReplayMismatchError(
            "replayed descriptor policies differ from the expected archive state",
            code="descriptor_drift",
            details={
                "expected": _bounded_value(expected_policies),
                "actual": _bounded_value(actual_policies),
            },
        )
    difference = _first_difference(expected, actual)
    if difference is not None:
        path, expected_value, actual_value = difference
        code = "descriptor_drift" if "descriptor" in path else "archive_state_mismatch"
        raise ArchiveEventReplayMismatchError(
            f"replayed archive state differs at {path}",
            code=code,
            details={
                "path": path,
                "expected": _bounded_value(expected_value),
                "actual": _bounded_value(actual_value),
            },
        )


def _descriptor_policies(state: Mapping[str, object]) -> list[object]:
    contents = state.get("archive_contents")
    islands = contents.get("islands") if isinstance(contents, Mapping) else None
    if not isinstance(islands, list):
        return []
    policies: list[object] = []
    for island in islands:
        archive = island.get("archive") if isinstance(island, Mapping) else None
        if isinstance(archive, Mapping):
            policies.append(
                {
                    "descriptor_axes": archive.get("descriptor_axes"),
                    "descriptor_policy": archive.get("descriptor_policy"),
                    "fixed_descriptor_model": archive.get("fixed_descriptor_model"),
                }
            )
        else:
            policies.append(None)
    return policies


def _first_difference(
    expected: object, actual: object, path: str = "$"
) -> tuple[str, object, object] | None:
    if isinstance(expected, Mapping) and isinstance(actual, Mapping):
        for key in sorted(set(expected) | set(actual), key=str):
            if key not in expected or key not in actual:
                return (
                    f"{path}.{key}",
                    expected.get(key, "<missing>"),
                    actual.get(key, "<missing>"),
                )
            difference = _first_difference(expected[key], actual[key], f"{path}.{key}")
            if difference is not None:
                return difference
        return None
    if isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            return f"{path}.length", len(expected), len(actual)
        for position, (left, right) in enumerate(zip(expected, actual)):
            difference = _first_difference(left, right, f"{path}[{position}]")
            if difference is not None:
                return difference
        return None
    if type(expected) is not type(actual) or expected != actual:
        return path, expected, actual
    return None


def _load_manifest(path: Path) -> dict[str, object]:
    try:
        manifest = strict_json_loads_object(
            path.read_text(encoding="utf-8"), source="manifest.json"
        )
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ArchiveEventReplayError(
            f"manifest.json is unreadable: {_bounded_text(str(exc))}",
            code="manifest_unreadable",
        ) from exc
    return manifest


def _manifest_runtime_history(manifest: dict[str, object]) -> dict[str, object]:
    if "runtime" not in manifest:
        return {}
    runtime = manifest["runtime"]
    if not isinstance(runtime, dict):
        raise ArchiveEventReplayError(
            "manifest.json is unreadable: runtime must be an object",
            code="manifest_unreadable",
        )
    if "history" not in runtime:
        return {}
    history = runtime["history"]
    if not isinstance(history, dict):
        raise ArchiveEventReplayError(
            "manifest.json is unreadable: runtime.history must be an object",
            code="manifest_unreadable",
        )
    return history


def _json_normalized(value: object, label: str) -> Any:
    try:
        return json.loads(json.dumps(value, allow_nan=False, sort_keys=True))
    except (TypeError, ValueError) as exc:
        raise ArchiveEventReplayError(
            f"{label} is not strict JSON: {_bounded_text(str(exc))}",
            code="invalid_expected_state",
        ) from exc


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _is_cell(value: object) -> bool:
    return value is None or (
        isinstance(value, list) and all(_is_int(item) for item in value)
    )


def _bounded_text(text: str) -> str:
    return text if len(text) <= _MAX_DETAIL_CHARS else text[: _MAX_DETAIL_CHARS - 3] + "..."


def _bounded_value(value: object) -> object:
    try:
        text = json.dumps(value, sort_keys=True, default=repr)
    except (TypeError, ValueError):
        text = repr(value)
    if len(text) <= _MAX_DETAIL_CHARS:
        return value
    return _bounded_text(text)
