"""Pure inspection helpers for persisted LibreEvolve runs.

This module intentionally has no Click dependency.  The CLI owns option parsing,
terminal formatting, and translation of RunInspectionError into Click errors.
"""

from __future__ import annotations

from collections import OrderedDict, deque
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import re
import time
from typing import Callable, Iterator

from libreevolve.core.artifact_schema import validate_non_jsonl_artifact_policy_manifest, validate_quarantine_artifact_policy_manifest, validate_run_artifact_bundle_report
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.proposal_lineage import lineage_from_history_record, lineage_summary_parts
from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.core.seed_policy import (
    ALPHAEVOLVE_STRICT,
    STRICT_SEED_REJECTION_REASON,
    strict_seed_rejection_event,
)
from libreevolve.core.validator_policy import (
    validate_run_artifact_validator_boundary_consistency,
)
from libreevolve.population.program import validate_program_identity, validate_program_metrics


_ARCHIVE_DESCRIPTOR_PREVIEW_LIMIT = 8
_ARCHIVE_DESCRIPTOR_LABEL_DISPLAY_LIMIT = 48
_ARCHIVE_DESCRIPTOR_JSON_DISPLAY_LIMIT = 512
_SHOW_DIAGNOSTIC_LABEL_DISPLAY_LIMIT = 64
_SHOW_DIAGNOSTIC_BUCKET_LIMIT = 5
_SHOW_SOURCE_DISPLAY_LIMIT = 4096


class RunInspectionError(ValueError):
    """Raised for invalid or unreadable persisted inspection data."""


@dataclass(frozen=True)
class MetricElite:
    island_id: int
    cell: tuple[int, int, int]
    program_id: str
    normalized_value: float


@dataclass(frozen=True)
class FailureCounts:
    total: int
    repeated_records: int
    admission_reasons: dict[str, int]
    errors: dict[str, int]


@dataclass(frozen=True)
class InspectionResult:
    total: int
    runtime_status: str
    selection: str | None
    best_line_number: int | None
    best: dict | None
    archive_summary: str | None
    lineage_summary: str | None
    prompt_summary: str | None
    evaluation_summary: str | None
    feedback_summary: str | None
    failure_summary: str | None
    validator_boundary_summary: str | None
    run_artifact_bundle_summary: str | None
    quarantine_summary: str | None
    non_jsonl_artifact_summary: str | None
    metrics: dict | None
    workspace: tuple[str, dict[str, str]] | None
    observability_summary: str | None = None
    metric_elites: tuple[MetricElite, ...] | None = None
    ancestor_chain: tuple[str, ...] | None = None
    failure_counts: FailureCounts | None = None


def inspect_run(
    run_dir: str | Path, *, metric_archive: str | None = None, lineage: str | None = None,
    allow_no_best: bool = False,
) -> InspectionResult:
    """Inspect a saved run, requiring a winner unless failure diagnostics opt out."""
    run_path = Path(run_dir)
    history_path = run_path / "history.jsonl"
    if not history_path.exists():
        raise RunInspectionError(f"No history.jsonl found in {run_dir}")

    total = 0
    has_archive_metadata = False
    strict_stop = False
    first_modern_line = None
    first_legacy_line = None
    winner: tuple[int, dict] | None = None
    archive_cell_upper_bound = _show_archive_cell_upper_bound(run_path)
    parents: dict[str, str | None] = {}
    metric_values: dict[str, float] = {}
    for line_number, record in _iter_history_records(
        history_path,
        archive_cell_upper_bound=archive_cell_upper_bound,
    ):
        total += 1
        if lineage is not None:
            parents[record["id"]] = record.get("parent_id")
        strict_rejection = _is_strict_seed_rejection(record, line_number)
        if strict_rejection or _has_archive_metadata(record):
            if first_modern_line is None:
                first_modern_line = line_number
            if first_legacy_line is not None:
                _raise_mixed_history_schema(
                    line_number, first_legacy_line, first_modern_line
                )
            has_archive_metadata = True
            if strict_rejection:
                strict_stop = True
                continue
            if _is_archive_admitted_valid(record):
                if metric_archive is not None:
                    vector = record["metadata"].get("normalized_metrics")
                    value = vector.get(metric_archive) if isinstance(vector, dict) else None
                    if type(value) in (int, float) and 0 <= value <= 1:
                        metric_values[record["id"]] = value
                winner = _select_better_record(
                    winner,
                    (line_number, record),
                    lambda item: _record_selection_key(item[1]),
                )
        else:
            if first_legacy_line is None:
                first_legacy_line = line_number
            if first_modern_line is not None:
                _raise_mixed_history_schema(
                    line_number, first_legacy_line, first_modern_line
                )
            winner = _select_better_record(
                winner,
                (line_number, record),
                lambda item: float(item[1].get("fitness", float("-inf"))),
            )

    if total == 0:
        raise RunInspectionError("history.jsonl is empty")
    if winner is None and not allow_no_best:
        raise RunInspectionError("No archive-retained valid programs found")
    # A retained sibling is diagnostic evidence, not a recoverable run winner
    # for callers such as alpha export after a strict stop.
    if strict_stop and not allow_no_best:
        raise RunInspectionError("Strict seed rejection stopped the run without a best program")

    runtime_status = _show_runtime_status(run_path, total)
    if winner is None:
        selection = best_line_number = best = None
        archive_summary = lineage_summary = prompt_summary = None
        evaluation_summary = feedback_summary = workspace = None
    else:
        best_line_number, best = winner
        selection = "archive-retained valid" if has_archive_metadata else "legacy highest-fitness"
        _validate_display_record(best, best_line_number)
        archive_summary = _archive_summary(
            best,
            best_line_number,
            archive_cell_upper_bound=archive_cell_upper_bound,
        )
        workspace = _history_record_workspace(best, best_line_number)
        lineage_summary = _lineage_summary(best)
        prompt_summary = _prompt_summary(best, best_line_number)
        evaluation_summary = _evaluation_diagnostics_summary(best, best_line_number)
        feedback_summary = _feedback_summary(best, best_line_number)
    counts = _failure_counts(run_path)
    return InspectionResult(
        total=total,
        runtime_status=runtime_status,
        selection=selection,
        best_line_number=best_line_number,
        best=best,
        archive_summary=archive_summary,
        lineage_summary=lineage_summary,
        prompt_summary=prompt_summary,
        evaluation_summary=evaluation_summary,
        feedback_summary=feedback_summary,
        failure_summary=_failure_statistics_summary(counts) if counts is not None else None,
        failure_counts=counts,
        ancestor_chain=_ancestor_chain(parents, lineage) if lineage is not None else None,
        metric_elites=(
            _metric_elites(run_path, metric_archive, metric_values)
            if metric_archive is not None else None
        ),
        validator_boundary_summary=_validator_boundary_artifact_summary(run_path),
        run_artifact_bundle_summary=_run_artifact_bundle_summary(run_path),
        quarantine_summary=_quarantine_stream_summary(run_path),
        non_jsonl_artifact_summary=_non_jsonl_artifact_policy_summary(run_path),
        metrics=best.get("metrics") if best is not None else None,
        workspace=workspace,
        observability_summary=render_observability_summary(
            build_run_observability_metrics(run_path)
        ),
    )


def _ancestor_chain(parents: dict[str, str | None], candidate: str) -> tuple[str, ...]:
    """Follow primary parents only, even when stored lineage tails are truncated."""
    if candidate not in parents:
        raise RunInspectionError("No such lineage candidate in history.jsonl")
    chain: list[str] = []
    seen: set[str] = set()
    current: str | None = candidate
    while current is not None:
        if current in seen:
            raise RunInspectionError("Cycle in history.jsonl parent chain")
        if current not in parents:
            raise RunInspectionError("Incomplete lineage: parent missing from history.jsonl")
        chain.append(current)
        seen.add(current)
        current = parents[current]
    return tuple(reversed(chain))


def _metric_elites(
    run_path: Path, metric: str, metric_values: dict[str, float]
) -> tuple[MetricElite, ...]:
    """Read the saved cell overlays, not a ranking of historical attempts."""
    from libreevolve.core.database import validate_archive_state_snapshot
    from libreevolve.population.map_elites import _validate_metric_cell_archive_cells

    path = run_path / "manifest.json"
    manifest = _read_show_manifest(path) if path.exists() else {}
    runtime = manifest.get("runtime")
    history = runtime.get("history") if isinstance(runtime, dict) else None
    if not isinstance(history, dict) or "archive_state" not in history:
        raise RunInspectionError("No saved metric archive in manifest.json")
    try:
        validate_program_metrics({metric: 0.0})
    except ValueError as exc:
        raise RunInspectionError("Invalid metric name for --metric-archive") from exc
    elites: list[MetricElite] = []
    try:
        state = validate_archive_state_snapshot(history["archive_state"])
        if "archive_contents" not in state:
            raise RunInspectionError("No saved metric archive in manifest.json")
        for island in state["archive_contents"]["islands"]:
            archive = island["archive"]
            bins = archive["bins"]
            axes = archive["descriptor_axes"]
            overlays = archive.get("metric_cell_archives", [])
            if (
                type(island["island_id"]) is not int
                or archive["schema"] != "libreevolve.map_elites_state.v1"
                or type(bins) is not int
                or bins < 1
                or not isinstance(axes, list)
                or len(axes) != 3
                or not all(isinstance(axis, str) for axis in axes)
                or not isinstance(overlays, list)
            ):
                raise ValueError("invalid archive shape")
            matches = [row for row in overlays if row["metric"] == metric]
            if not matches:
                raise RunInspectionError("Requested metric archive not recorded in manifest.json")
            if len(matches) != 1:
                raise ValueError("duplicate metric archive")
            cells = _validate_metric_cell_archive_cells(
                matches[0]["cells"], bins, "metric_cell_archives", tuple(axes)
            )
            for cell in cells:
                if metric_values.get(cell["program_id"]) != cell["metric_value"]:
                    raise RunInspectionError("Metric archive does not match history.jsonl")
                elites.append(MetricElite(
                    island["island_id"], tuple(cell["cell"]), cell["program_id"], cell["metric_value"]
                ))
    except RunInspectionError:
        raise
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise RunInspectionError("Malformed metric archive in manifest.json") from exc
    return tuple(sorted(elites, key=lambda row: (row.island_id, row.cell)))


def read_manifest(path: Path) -> dict:
    return _read_show_manifest(path)


def validate_manifest_run_artifact_bundle_report(
    manifest: dict,
    *,
    error_prefix: str,
) -> None:
    _validate_manifest_run_artifact_bundle_report(
        manifest,
        error_prefix=error_prefix,
    )


def render_source(
    source: str,
    *,
    path: str | None = None,
    display_limit: int | None = _SHOW_SOURCE_DISPLAY_LIMIT,
    redact: bool = False,
) -> str:
    return _show_source_text(
        source,
        path=path,
        display_limit=display_limit,
        redact=redact,
    )


def bounded_redacted_text(text: str, limit: int = 1000) -> str:
    rendered = redact_sensitive_text(text)
    if len(rendered) <= limit:
        return rendered
    return rendered[:limit] + "...<truncated>"


def _show_runtime_status(run_dir: Path, history_rows: int) -> str:
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.exists():
        return "legacy history-only (manifest.json missing)"
    manifest = _read_show_manifest(manifest_path)
    runtime = manifest.get("runtime")
    if runtime is None:
        return "partial best-so-far (manifest runtime missing)"
    if not isinstance(runtime, dict):
        raise RunInspectionError("Malformed manifest.json: runtime must be an object")
    status = runtime.get("status")
    if not isinstance(status, str) or status not in {"completed", "aborted"}:
        raise RunInspectionError(
            "Malformed manifest.json: runtime.status must be 'completed' or 'aborted'"
        )
    stop_reason = runtime.get("stop_reason")
    if not _is_manifest_runtime_label(stop_reason):
        raise RunInspectionError(
            "Malformed manifest.json: runtime.stop_reason must be a manifest-safe label"
        )
    _validate_show_manifest_history(runtime.get("history"), history_rows)
    if status == "completed":
        return f"completed (stop_reason: {stop_reason})"
    return f"aborted best-so-far (stop_reason: {stop_reason})"


def _validator_boundary_artifact_summary(run_dir: Path) -> str | None:
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.exists():
        return None
    validation = validate_run_artifact_validator_boundary_consistency(run_dir)
    if not validation.manifest_policy_present and not validation.issues:
        return None
    if not validation.ok:
        issue = validation.issues[0]
        location = issue.stream or "run artifacts"
        if issue.line_number is not None:
            location = f"{location} line {issue.line_number}"
        raise RunInspectionError(
            "Validator boundary artifact validation failed: "
            f"{location}: {issue.code}: {issue.message}"
        )
    streams = ",".join(validation.checked_streams) or "none"
    return (
        "Validator boundary: "
        f"checked_attempts={validation.checked_attempts}; streams={streams}"
    )


def _run_artifact_bundle_summary(run_dir: Path) -> str | None:
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.exists():
        return None
    manifest = _read_show_manifest(manifest_path)
    _validate_manifest_run_artifact_bundle_report(
        manifest,
        error_prefix="Run artifact bundle validation failed",
    )
    artifact_schema = manifest.get("artifact_schema")
    if not isinstance(artifact_schema, dict):
        return None
    accepted_streams = _present_schema_jsonl_streams(run_dir, artifact_schema)
    quarantine = _validate_quarantine_streams(run_dir, artifact_schema)
    non_jsonl_checked = 0
    if "non_jsonl_artifacts" in artifact_schema:
        validation = validate_non_jsonl_artifact_policy_manifest(manifest)
        if not validation["ok"]:
            issue = validation["issues"][0]
            raise RunInspectionError(
                "Run artifact bundle validation failed: "
                "Non-JSONL artifact policy validation failed: "
                f"{issue['code']}: {issue['message']}"
            )
        non_jsonl_checked = validation["checked_artifact_count"]
    if (
        not accepted_streams
        and quarantine["stream_count"] == 0
        and non_jsonl_checked == 0
    ):
        return None
    return (
        "Run artifact bundle: "
        f"accepted_streams={len(accepted_streams)}; "
        f"quarantine_streams={quarantine['stream_count']}; "
        f"quarantine_records={quarantine['record_count']}; "
        f"non_jsonl_checked={non_jsonl_checked}; "
    )


def _present_schema_jsonl_streams(run_dir: Path, artifact_schema: dict) -> list[str]:
    jsonl_schema = artifact_schema.get("jsonl_records")
    if not isinstance(jsonl_schema, dict):
        return []
    streams = []
    for stream_name in sorted(jsonl_schema):
        if not isinstance(stream_name, str) or not stream_name:
            raise RunInspectionError(
                "Malformed manifest.json: JSONL stream names must be "
                "non-empty strings"
            )
        if (run_dir / stream_name).exists():
            streams.append(stream_name)
    return streams


def _quarantine_stream_summary(run_dir: Path) -> str | None:
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.exists():
        return None
    manifest = _read_show_manifest(manifest_path)
    artifact_schema = manifest.get("artifact_schema")
    if (
        not isinstance(artifact_schema, dict)
        or "quarantine_jsonl_records" not in artifact_schema
    ):
        return None
    quarantine = _validate_quarantine_streams(run_dir, artifact_schema)
    if quarantine["stream_count"] == 0:
        return None
    streams = ",".join(quarantine["streams"])
    return (
        "Quarantine streams: "
        f"checked={quarantine['stream_count']}; "
        f"records={quarantine['record_count']}; "
        f"streams={streams}"
    )


def _validate_quarantine_streams(run_dir: Path, artifact_schema: dict) -> dict:
    validation = validate_quarantine_artifact_policy_manifest(
        {"artifact_schema": artifact_schema},
        run_dir=run_dir,
    )
    if not validation["ok"]:
        issue = validation["issues"][0]
        raise RunInspectionError(
            "Quarantine stream validation failed: "
            f"{issue['code']}: {bounded_redacted_text(issue['message'])}"
        )
    return {
        "stream_count": validation["checked_stream_count"],
        "record_count": validation["record_count"],
        "streams": validation["present_streams"],
    }


def _non_jsonl_artifact_policy_summary(run_dir: Path) -> str | None:
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.exists():
        return None
    manifest = _read_show_manifest(manifest_path)
    artifact_schema = manifest.get("artifact_schema")
    if (
        not isinstance(artifact_schema, dict)
        or "non_jsonl_artifacts" not in artifact_schema
    ):
        return None
    validation = validate_non_jsonl_artifact_policy_manifest(manifest)
    if not validation["ok"]:
        issue = validation["issues"][0]
        raise RunInspectionError(
            "Non-JSONL artifact policy validation failed: "
            f"{issue['code']}: {issue['message']}"
        )
    return (
        "Non-JSONL artifacts: "
        f"checked={validation['checked_artifact_count']}"
    )


def run_artifacts_doc_text() -> str | None:
    """Read the checkout guide when present; installed packages may omit it."""
    doc_path = Path(__file__).resolve().parents[2] / "docs" / "run-artifacts.md"
    try:
        return doc_path.read_text(encoding="utf-8")
    except OSError:
        return None


def _show_archive_cell_upper_bound(run_dir: Path) -> int | None:
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.exists():
        return None
    manifest = _read_show_manifest(manifest_path)
    config = manifest.get("config")
    if config is None:
        return None
    if not isinstance(config, dict):
        raise RunInspectionError("Malformed manifest.json: config must be an object")
    bins = config.get("map_elites_bins")
    if bins is None:
        return None
    if isinstance(bins, bool) or not isinstance(bins, int) or bins < 1:
        raise RunInspectionError(
            "Malformed manifest.json: config.map_elites_bins must be a positive integer"
        )
    return bins


def _read_show_manifest(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise RunInspectionError(
            f"Malformed manifest.json: invalid UTF-8 ({exc.reason})"
        ) from exc
    except OSError as exc:
        raise RunInspectionError(f"Failed to read manifest.json: {exc}") from exc
    try:
        manifest = json.loads(text, object_pairs_hook=_reject_duplicate_history_json_names)
    except _DuplicateHistoryJsonNameError as exc:
        raise RunInspectionError(f"Malformed manifest.json: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise RunInspectionError(f"Malformed manifest.json: {exc.msg}") from exc
    except (ValueError, RecursionError) as exc:
        raise RunInspectionError(
            "Malformed manifest.json: JSON decoder limit exceeded"
        ) from exc
    if not isinstance(manifest, dict):
        raise RunInspectionError("Malformed manifest.json: expected JSON object")
    return manifest


def _validate_show_manifest_history(history: object, history_rows: int) -> None:
    if history is None:
        return
    if not isinstance(history, dict):
        raise RunInspectionError("Malformed manifest.json: runtime.history must be an object")
    programs_logged = history.get("programs_logged")
    if programs_logged is None:
        return
    if (
        isinstance(programs_logged, bool)
        or not isinstance(programs_logged, int)
        or programs_logged < 0
    ):
        raise RunInspectionError(
            "Malformed manifest.json: runtime.history.programs_logged "
            "must be a non-negative integer"
        )
    if programs_logged != history_rows:
        raise RunInspectionError(
            "Inconsistent manifest.json/runtime history: "
            f"programs_logged={programs_logged} but history.jsonl has {history_rows} row(s)"
        )


def _is_manifest_runtime_label(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if redact_sensitive_text(value) != value:
        return False
    return re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value) is not None

def _validate_manifest_run_artifact_bundle_report(
    manifest: dict,
    *,
    error_prefix: str,
) -> None:
    runtime = manifest.get("runtime")
    if not isinstance(runtime, dict):
        return
    report = runtime.get("run_artifact_bundle_report")
    if report is None:
        return
    validation = validate_run_artifact_bundle_report(report)
    if validation["ok"]:
        return
    issue = validation["issues"][0]
    raise RunInspectionError(
        f"{error_prefix}: run artifact bundle report validation failed: "
        f"{issue['code']}: {issue['message']}"
    )


def _is_strict_seed_rejection(record: dict, line_number: int) -> bool:
    """Strict rejections bypass admit(); only the seed failure carries the event."""
    metadata = record.get("metadata")
    if not isinstance(metadata, dict):
        return False
    validation = metadata.get("seed_validation")
    failure = metadata.get("failure_record")
    event = failure.get("archive_admission") if isinstance(failure, dict) else None
    strict_invalid = (
        isinstance(validation, dict)
        and validation.get("policy") == ALPHAEVOLVE_STRICT
        and validation.get("ok") is False
    )
    failure_reason = failure.get("admission_reason") if isinstance(failure, dict) else None
    event_reason = event.get("reason") if isinstance(event, dict) else None
    if not strict_invalid and STRICT_SEED_REJECTION_REASON not in (failure_reason, event_reason):
        return False

    # Inconsistent rejection evidence must not fall back to legacy fitness selection.
    code = validation.get("code") if isinstance(validation, dict) else None
    if not (
        strict_invalid and isinstance(code, str) and code
        and metadata.get("candidate_type") == "seed"
        and "archive_admission" not in metadata
        and isinstance(failure, dict) and failure.get("record_type") == "seed"
        and failure.get("program_id") == record["id"]
        and failure_reason == STRICT_SEED_REJECTION_REASON
        and isinstance(event, dict) and event.get("admitted") is False
        and event == strict_seed_rejection_event(record["id"], code)
    ):
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: inconsistent strict seed rejection"
        )
    return True


def _has_archive_metadata(record: dict) -> bool:
    return isinstance(record.get("metadata"), dict) and "archive_admission" in record["metadata"]


def _raise_mixed_history_schema(
    line_number: int, first_legacy_line: int, first_modern_line: int
) -> None:
    raise RunInspectionError(
        "Malformed history.jsonl at line "
        f"{line_number}: mixed legacy/current history schemas "
        f"(first legacy row line {first_legacy_line}, "
        f"first archive_admission row line {first_modern_line})"
    )


def _iter_history_records(path: Path, *, archive_cell_upper_bound: int | None = None):
    try:
        handle = path.open("rb")
    except OSError as exc:
        raise RunInspectionError(f"Failed to read history.jsonl: {exc}") from exc
    seen_ids: dict[str, int] = {}
    with handle:
        for line_number, raw_line in enumerate(handle, start=1):
            try:
                line = raw_line.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise RunInspectionError(
                    "Malformed history.jsonl at line "
                    f"{line_number}: invalid UTF-8 ({exc.reason})"
                ) from exc
            if not line.strip():
                continue
            try:
                record = json.loads(
                    line,
                    object_pairs_hook=_reject_duplicate_history_json_names,
                )
            except _DuplicateHistoryJsonNameError as exc:
                raise RunInspectionError(
                    f"Malformed history.jsonl at line {line_number}: {exc}"
                ) from exc
            except json.JSONDecodeError as exc:
                raise RunInspectionError(
                    f"Malformed history.jsonl at line {line_number}: {exc.msg}"
                ) from exc
            except (ValueError, RecursionError) as exc:
                raise RunInspectionError(
                    f"Malformed history.jsonl at line {line_number}: JSON decoder limit exceeded"
                ) from exc
            if not isinstance(record, dict):
                raise RunInspectionError(
                    f"Malformed history.jsonl at line {line_number}: expected JSON object"
                )
            _validate_history_fitness(record, line_number)
            _validate_history_generation(record, line_number)
            _validate_history_identity(record, line_number, seen_ids)
            _validate_history_metrics(record, line_number)
            _validate_history_display_payload(record, line_number)
            if _has_archive_metadata(record):
                _validate_current_history_record(
                    record,
                    line_number,
                    archive_cell_upper_bound=archive_cell_upper_bound,
                )
            yield line_number, record


class _DuplicateHistoryJsonNameError(ValueError):
    pass


def _reject_duplicate_history_json_names(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateHistoryJsonNameError(
                f"duplicate JSON object name {key!r}"
            )
        result[key] = value
    return result


def _validate_history_fitness(record: dict, line_number: int) -> None:
    fitness = record.get("fitness")
    try:
        finite = (
            not isinstance(fitness, bool)
            and isinstance(fitness, (int, float))
            and math.isfinite(float(fitness))
        )
    except OverflowError:
        finite = False
    if not finite:
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: fitness must be a finite number"
        )


def _validate_history_generation(record: dict, line_number: int) -> None:
    generation = record.get("generation")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: generation must be a non-negative integer"
        )


def _validate_history_identity(
    record: dict, line_number: int, seen_ids: dict[str, int]
) -> None:
    try:
        validate_program_identity(record.get("id"), record.get("parent_id"), record.get("lineage"))
    except ValueError as exc:
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: {exc}"
        ) from exc
    program_id = record["id"]
    if program_id in seen_ids:
        raise RunInspectionError(
            "Malformed history.jsonl at line "
            f"{line_number}: duplicate program id {program_id!r} "
            f"(first seen at line {seen_ids[program_id]})"
        )
    seen_ids[program_id] = line_number


def _validate_history_metrics(record: dict, line_number: int) -> None:
    metrics = record.get("metrics")
    if metrics is None:
        return
    if not isinstance(metrics, dict):
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: metrics must be an object"
        )
    try:
        record["metrics"] = validate_program_metrics(metrics)
    except ValueError as exc:
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: {exc}"
        ) from exc


def _validate_history_display_payload(record: dict, line_number: int) -> None:
    _history_record_workspace(record, line_number)


def _validate_current_history_record(
    record: dict,
    line_number: int,
    *,
    archive_cell_upper_bound: int | None = None,
) -> None:
    metadata = record.get("metadata")
    assert isinstance(metadata, dict)
    admission = metadata.get("archive_admission")
    if not isinstance(admission, dict):
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: archive_admission must be an object"
        )
    _validate_archive_admission_program_id(record, admission, line_number)
    evaluation = record.get("evaluation")
    if evaluation is not None and not isinstance(evaluation, dict):
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: evaluation must be an object"
        )
    if isinstance(evaluation, dict) and "is_valid" in evaluation and not isinstance(
        evaluation["is_valid"], bool
    ):
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: evaluation.is_valid must be a boolean"
        )
    admitted = _archive_bool(admission, "admitted", line_number)
    cell_admitted = _archive_bool(
        admission,
        "cell_admitted",
        line_number,
        fallback=admission.get("entered_cell"),
    )
    elite_retained = _archive_bool(
        admission,
        "elite_retained",
        line_number,
        fallback=admission.get("entered_elite"),
    )
    search_state_changed = _archive_bool(
        admission,
        "search_state_changed",
        line_number,
    )
    sampling_eligible = _archive_bool(
        admission,
        "sampling_eligible",
        line_number,
    )
    flags = [
        cell_admitted,
        elite_retained,
        search_state_changed,
        sampling_eligible,
    ]
    if admitted is True and any(flag is not None for flag in flags) and not any(
        flag is True for flag in flags
    ):
        raise RunInspectionError(
            "Malformed history.jsonl at line "
            f"{line_number}: archive_admission.admitted is true but no "
            "retention/search-state flag is true"
        )
    _archive_summary(
        record,
        line_number,
        archive_cell_upper_bound=archive_cell_upper_bound,
    )


def _validate_archive_admission_program_id(
    record: dict, admission: dict, line_number: int
) -> None:
    admission_program_id = admission.get("program_id")
    if admission_program_id is None:
        return
    try:
        validate_program_identity(admission_program_id)
    except ValueError as exc:
        raise RunInspectionError(
            "Malformed history.jsonl at line "
            f"{line_number}: archive_admission.program_id must be a "
            "manifest-safe identifier"
        ) from exc
    if admission_program_id != record["id"]:
        raise RunInspectionError(
            "Malformed history.jsonl at line "
            f"{line_number}: archive_admission.program_id must match history row id"
        )


def _validate_display_record(record: dict, line_number: int) -> None:
    program_id = record.get("id")
    if not isinstance(program_id, str) or not program_id:
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: id must be a non-empty string"
        )
    generation = record.get("generation")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: generation must be a non-negative integer"
        )
    metrics = record.get("metrics")
    if metrics is not None and not isinstance(metrics, dict):
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: metrics must be an object"
        )


def _history_record_workspace(record: dict, line_number: int) -> tuple[str, dict[str, str]] | None:
    files = record.get("files")
    if files is None:
        code = record.get("code")
        if not isinstance(code, str):
            raise RunInspectionError(
                f"Malformed history.jsonl at line {line_number}: code must be a string"
            )
        return None
    if not isinstance(files, dict):
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: files must be an object"
        )
    primary_file = record.get("primary_file", "main.py")
    if not isinstance(primary_file, str):
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: primary_file must be a string"
        )
    if primary_file not in files:
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: primary_file missing from files"
        )
    normalized: dict[str, str] = {}
    for path, content in files.items():
        if not isinstance(path, str) or not isinstance(content, str):
            raise RunInspectionError(
                f"Malformed history.jsonl at line {line_number}: files must map strings to strings"
            )
        normalized[path] = content
    path_policy = record.get("workspace_path_policy")
    allowed_reserved_paths = []
    if isinstance(path_policy, dict):
        raw_allowed = path_policy.get("allowed_reserved_paths", [])
        if isinstance(raw_allowed, list) and all(isinstance(item, str) for item in raw_allowed):
            allowed_reserved_paths = raw_allowed
    try:
        workspace = CandidateWorkspace(
            normalized,
            primary_file,
            allowed_reserved_paths=frozenset(allowed_reserved_paths),
        )
    except ValueError as exc:
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: {exc}"
        ) from exc
    return workspace.primary_file, dict(workspace.files)


def _select_better_record(current, candidate, key):
    if current is None or key(candidate) > key(current):
        return candidate
    return current


def _is_archive_admitted_valid(record: dict) -> bool:
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    admission = metadata.get("archive_admission") if isinstance(metadata, dict) else None
    evaluation = record.get("evaluation") if isinstance(record.get("evaluation"), dict) else {}
    return (
        isinstance(admission, dict)
        and admission.get("admitted") is True
        and evaluation.get("is_valid") is True
    )


def _record_selection_key(record: dict) -> tuple[float, float]:
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    admission = metadata.get("archive_admission") if isinstance(metadata, dict) else {}
    raw = None
    if isinstance(admission, dict):
        raw = admission.get("selection_score")
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        raw = metadata.get("selection_score") if isinstance(metadata, dict) else None
    selection_score = (
        float(raw)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw))
        else None
    )
    if selection_score is None:
        selection_score = float(record.get("fitness", float("-inf")))
    return (selection_score, float(record.get("fitness", float("-inf"))))


def _archive_summary(
    record: dict,
    line_number: int,
    *,
    archive_cell_upper_bound: int | None = None,
) -> str | None:
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    admission = metadata.get("archive_admission") if isinstance(metadata, dict) else None
    if not isinstance(admission, dict):
        return None
    parts = []
    raw_selection_score = admission.get("selection_score")
    if raw_selection_score is not None and (
        isinstance(raw_selection_score, bool)
        or not isinstance(raw_selection_score, (int, float))
        or not math.isfinite(float(raw_selection_score))
    ):
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: archive_admission.selection_score must be a finite number"
        )
    if (
        isinstance(raw_selection_score, (int, float))
        and not isinstance(raw_selection_score, bool)
        and math.isfinite(float(raw_selection_score))
    ):
        parts.append(f"selection_score={float(raw_selection_score):.6f}")
    cell_admitted = _archive_bool(
        admission,
        "cell_admitted",
        line_number,
        fallback=admission.get("entered_cell"),
    )
    if cell_admitted is not None:
        parts.append(f"cell_admitted={cell_admitted}")
    elite_retained = _archive_bool(
        admission,
        "elite_retained",
        line_number,
        fallback=admission.get("entered_elite"),
    )
    if elite_retained is not None:
        parts.append(f"elite_retained={elite_retained}")
    search_state_changed = _archive_bool(
        admission,
        "search_state_changed",
        line_number,
        fallback=admission.get("admitted"),
    )
    if search_state_changed is not None:
        parts.append(f"search_state_changed={search_state_changed}")
    sampling_eligible = _archive_bool(
        admission,
        "sampling_eligible",
        line_number,
        fallback=admission.get("entered_cell"),
    )
    if sampling_eligible is not None:
        parts.append(f"sampling_eligible={sampling_eligible}")
    island_id = admission.get("island_id")
    if island_id is not None:
        if isinstance(island_id, bool) or not isinstance(island_id, int) or island_id < 0:
            raise RunInspectionError(
                f"Malformed history.jsonl at line {line_number}: archive_admission.island_id must be a non-negative integer"
            )
        parts.append(f"island={island_id}")
    cell = admission.get("cell")
    if cell is not None:
        if (
            not isinstance(cell, list)
            or len(cell) != 3
            or any(
                isinstance(value, bool) or not isinstance(value, int) or value < 0
                for value in cell
            )
        ):
            raise RunInspectionError(
                f"Malformed history.jsonl at line {line_number}: archive_admission.cell must be a list of three non-negative integers"
            )
        if archive_cell_upper_bound is not None and any(
            value >= archive_cell_upper_bound for value in cell
        ):
            raise RunInspectionError(
                "Malformed history.jsonl at line "
                f"{line_number}: archive_admission.cell values must be less "
                "than manifest config.map_elites_bins "
                f"({archive_cell_upper_bound})"
            )
        parts.append(f"cell={cell}")
    descriptors = _validate_archive_descriptors(
        admission.get("descriptors"), line_number
    )
    if descriptors:
        parts.extend(_archive_descriptor_parts(descriptors))
    parts.extend(
        _archive_objective_vector_parts(
            admission.get("objective_vector"),
            line_number,
        )
    )
    return f"Archive:        {'; '.join(parts)}" if parts else None


def _archive_objective_vector_parts(value: object, line_number: int) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, dict):
        raise RunInspectionError(
            "Malformed history.jsonl at line "
            f"{line_number}: archive_admission.objective_vector must be an object or null"
        )
    allowed = {"policy", "normalized_metrics", "selection_policy"}
    unsupported = sorted(set(value) - allowed)
    if unsupported:
        raise RunInspectionError(
            "Malformed history.jsonl at line "
            f"{line_number}: archive_admission.objective_vector has unsupported fields: {unsupported}"
        )
    if value.get("policy") != "normalized_declared_metric_vector_v1":
        raise RunInspectionError(
            "Malformed history.jsonl at line "
            f"{line_number}: archive_admission.objective_vector.policy is unsupported"
        )
    raw_metrics = value.get("normalized_metrics")
    if not isinstance(raw_metrics, dict):
        raise RunInspectionError(
            "Malformed history.jsonl at line "
            f"{line_number}: archive_admission.objective_vector.normalized_metrics must be an object"
        )
    metrics: dict[str, float] = {}
    for name, score in raw_metrics.items():
        try:
            validate_program_metrics({name: 0.0})
        except ValueError as exc:
            raise RunInspectionError(
                "Malformed history.jsonl at line "
                f"{line_number}: archive_admission.objective_vector metric names must be manifest-safe metric names"
            ) from exc
        if (
            isinstance(score, bool)
            or not isinstance(score, (int, float))
            or not math.isfinite(float(score))
            or not 0.0 <= float(score) <= 1.0
        ):
            raise RunInspectionError(
                "Malformed history.jsonl at line "
                f"{line_number}: archive_admission.objective_vector metric values must be finite normalized scores"
            )
        metrics[name] = float(score)
    selection_policy = value.get("selection_policy")
    if selection_policy is not None and not isinstance(selection_policy, dict):
        raise RunInspectionError(
            "Malformed history.jsonl at line "
            f"{line_number}: archive_admission.objective_vector.selection_policy must be an object"
        )
    parts = _objective_metric_vector_parts(metrics)
    if isinstance(selection_policy, dict):
        policy_type = selection_policy.get("type")
        if policy_type is not None:
            if not _is_manifest_runtime_label(policy_type):
                raise RunInspectionError(
                    "Malformed history.jsonl at line "
                    f"{line_number}: archive_admission.objective_vector.selection_policy.type must be a manifest-safe label"
                )
            parts.append(f"objective_policy={policy_type}")
    return parts


def _objective_metric_vector_parts(metrics: dict[str, float]) -> list[str]:
    rendered = json.dumps(metrics, sort_keys=True, allow_nan=False)
    if (
        len(metrics) <= _ARCHIVE_DESCRIPTOR_PREVIEW_LIMIT
        and len(rendered) <= _ARCHIVE_DESCRIPTOR_JSON_DISPLAY_LIMIT
        and all(
            len(name) <= _ARCHIVE_DESCRIPTOR_LABEL_DISPLAY_LIMIT
            for name in metrics
        )
    ):
        return [f"objective_metrics={rendered}"]
    canonical = json.dumps(
        metrics,
        sort_keys=True,
        allow_nan=False,
        separators=(",", ":"),
    )
    preview = {
        _descriptor_preview_label(name): value
        for name, value in sorted(metrics.items())[:_ARCHIVE_DESCRIPTOR_PREVIEW_LIMIT]
    }
    omitted = max(0, len(metrics) - len(preview))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return [
        f"objective_metrics_count={len(metrics)}",
        f"objective_metrics_preview={json.dumps(preview, sort_keys=True, allow_nan=False)}",
        f"objective_metrics_omitted={omitted}",
        f"objective_metrics_sha256={digest}",
    ]


def _validate_archive_descriptors(
    descriptors: object, line_number: int
) -> dict[str, int | float] | None:
    if descriptors is None:
        return None
    if not isinstance(descriptors, dict):
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: archive_admission.descriptors must map strings to finite numbers"
        )
    normalized: dict[str, int | float] = {}
    for name, value in descriptors.items():
        try:
            validate_program_metrics({name: 0.0})
        except ValueError as exc:
            raise RunInspectionError(
                "Malformed history.jsonl at line "
                f"{line_number}: archive_admission.descriptor names must be "
                "manifest-safe metric names"
            ) from exc
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
        ):
            raise RunInspectionError(
                f"Malformed history.jsonl at line {line_number}: archive_admission.descriptors must map strings to finite numbers"
            )
        normalized[name] = value
    return normalized


def _archive_descriptor_parts(descriptors: dict[str, int | float]) -> list[str]:
    rendered = json.dumps(descriptors, sort_keys=True, allow_nan=False)
    if (
        len(descriptors) <= _ARCHIVE_DESCRIPTOR_PREVIEW_LIMIT
        and len(rendered) <= _ARCHIVE_DESCRIPTOR_JSON_DISPLAY_LIMIT
        and all(
            len(name) <= _ARCHIVE_DESCRIPTOR_LABEL_DISPLAY_LIMIT
            for name in descriptors
        )
    ):
        return [f"descriptors={rendered}"]
    canonical = json.dumps(
        descriptors,
        sort_keys=True,
        allow_nan=False,
        separators=(",", ":"),
    )
    preview = {
        _descriptor_preview_label(name): value
        for name, value in sorted(descriptors.items())[
            :_ARCHIVE_DESCRIPTOR_PREVIEW_LIMIT
        ]
    }
    omitted = max(0, len(descriptors) - len(preview))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return [
        f"descriptors_count={len(descriptors)}",
        f"descriptors_preview={json.dumps(preview, sort_keys=True, allow_nan=False)}",
        f"descriptors_omitted={omitted}",
        f"descriptors_sha256={digest}",
    ]


def _descriptor_preview_label(name: str) -> str:
    if len(name) <= _ARCHIVE_DESCRIPTOR_LABEL_DISPLAY_LIMIT:
        return name
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
    prefix_len = _ARCHIVE_DESCRIPTOR_LABEL_DISPLAY_LIMIT - len(digest) - 4
    return f"{name[:prefix_len]}...{digest}"


def _archive_bool(
    admission: dict, field: str, line_number: int, *, fallback: object = None
) -> bool | None:
    raw = admission.get(field, fallback)
    if raw is None:
        return None
    if not isinstance(raw, bool):
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: archive_admission.{field} must be a boolean"
        )
    return raw


def _lineage_summary(record: dict) -> str | None:
    parent_id = record.get("parent_id")
    lineage = record.get("lineage")
    if parent_id is None and lineage is None:
        return None
    parts = [f"parent={parent_id if parent_id is not None else '<root>'}"]
    if isinstance(lineage, list):
        parts.append(f"lineage_depth={len(lineage)}")
        if lineage:
            tail = lineage[-3:]
            prefix = "..." if len(lineage) > len(tail) else ""
            parts.append(f"lineage_tail={prefix}{'->'.join(tail)}")
    try:
        parts.extend(lineage_summary_parts(lineage_from_history_record(record)))
    except ValueError:
        parts.append("proposal_lineage=unreadable")
    return f"Lineage:       {'; '.join(parts)}"


def _prompt_summary(record: dict, line_number: int) -> str | None:
    metadata = record.get("metadata")
    if not isinstance(metadata, dict):
        return None
    parts: list[str] = []
    prompt_program_id = metadata.get("prompt_program_id")
    if prompt_program_id is not None:
        try:
            validate_program_identity(prompt_program_id)
        except ValueError as exc:
            raise RunInspectionError(
                f"Malformed history.jsonl at line {line_number}: prompt_program_id must be a manifest-safe identifier"
            ) from exc
        parts.append(f"prompt_program_id={prompt_program_id}")
    parent_selection = metadata.get("parent_selection")
    if parent_selection is not None:
        if not isinstance(parent_selection, dict):
            raise RunInspectionError(
                f"Malformed history.jsonl at line {line_number}: parent_selection must be an object"
            )
        strategy = parent_selection.get("strategy")
        if strategy is not None:
            if not _is_manifest_runtime_label(strategy):
                raise RunInspectionError(
                    f"Malformed history.jsonl at line {line_number}: parent_selection.strategy must be a manifest-safe label"
                )
            parts.append(f"parent_strategy={strategy}")
        selected = parent_selection.get("selected_program_id")
        if selected is not None:
            try:
                validate_program_identity(selected)
            except ValueError as exc:
                raise RunInspectionError(
                    f"Malformed history.jsonl at line {line_number}: parent_selection.selected_program_id must be a manifest-safe identifier"
                ) from exc
            parts.append(f"selected_parent={selected}")
        target_metric = parent_selection.get("target_metric")
        if target_metric is not None:
            try:
                validate_program_metrics({target_metric: 0.0})
            except ValueError as exc:
                raise RunInspectionError(
                    f"Malformed history.jsonl at line {line_number}: parent_selection.target_metric must be a manifest-safe metric name"
                ) from exc
            parts.append(f"target_metric={target_metric}")
    return f"Prompt:        {'; '.join(parts)}" if parts else None


def _evaluation_diagnostics_summary(record: dict, line_number: int) -> str | None:
    evaluation = record.get("evaluation")
    if not isinstance(evaluation, dict):
        return None
    parts: list[str] = []
    if "is_valid" in evaluation:
        parts.append(f"is_valid={evaluation['is_valid']}")
    stages = evaluation.get("stages")
    if stages is not None:
        if not isinstance(stages, list):
            raise RunInspectionError(
                f"Malformed history.jsonl at line {line_number}: evaluation.stages must be a list"
            )
        failed = []
        for index, stage in enumerate(stages):
            if not isinstance(stage, dict):
                raise RunInspectionError(
                    f"Malformed history.jsonl at line {line_number}: evaluation.stages[{index}] must be an object"
                )
            passed = stage.get("passed")
            if passed is not None and not isinstance(passed, bool):
                raise RunInspectionError(
                    f"Malformed history.jsonl at line {line_number}: evaluation.stages[{index}].passed must be a boolean"
                )
            if passed is False:
                failed.append(_stage_failure_label(stage, index))
        parts.append(f"stages={len(stages)}")
        parts.append(f"failed={len(failed)}")
        if failed:
            parts.append(
                "failed_stages="
                + ",".join(failed[:_SHOW_DIAGNOSTIC_BUCKET_LIMIT])
            )
    accounting = evaluation.get("accounting")
    if accounting is not None:
        if not isinstance(accounting, dict):
            raise RunInspectionError(
                f"Malformed history.jsonl at line {line_number}: evaluation.accounting must be an object"
            )
        for key in (
            "configured_stage_samples",
            "subprocess_attempts",
            "retry_attempts",
            "timeout_count",
            "sample_budget_exhaustions",
            "stage_budget_exhaustions",
        ):
            value = accounting.get(key)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise RunInspectionError(
                    f"Malformed history.jsonl at line {line_number}: evaluation.accounting.{key} must be a non-negative integer"
                )
            parts.append(f"{key}={value}")
    return f"Evaluation:    {'; '.join(parts)}" if parts else None


def _stage_failure_label(stage: dict, index: int) -> str:
    name = stage.get("name")
    if not isinstance(name, str) or not name:
        name = f"stage_{index}"
    error = stage.get("error")
    if isinstance(error, str) and error:
        return (
            f"{_diagnostic_label(name)}:{_diagnostic_label(error)}"
        )
    return _diagnostic_label(name)


def _feedback_summary(record: dict, line_number: int) -> str | None:
    evaluation = record.get("evaluation")
    if not isinstance(evaluation, dict):
        return None
    metadata = evaluation.get("metadata")
    if not isinstance(metadata, dict):
        return None
    feedback = metadata.get("llm_feedback")
    if feedback is None:
        return None
    if not isinstance(feedback, list):
        raise RunInspectionError(
            f"Malformed history.jsonl at line {line_number}: evaluation.metadata.llm_feedback must be a list"
        )
    applied: list[str] = []
    failed: list[str] = []
    weighted_delta = 0.0
    for index, item in enumerate(feedback):
        if not isinstance(item, dict):
            raise RunInspectionError(
                f"Malformed history.jsonl at line {line_number}: evaluation.metadata.llm_feedback[{index}] must be an object"
            )
        name = _diagnostic_label(str(item.get("name", f"feedback_{index}")))
        error = item.get("error")
        if isinstance(error, str) and error:
            failed.append(f"{name}:{_diagnostic_label(error)}")
        else:
            applied.append(name)
        delta = item.get("weighted_delta")
        if isinstance(delta, (int, float)) and not isinstance(delta, bool) and math.isfinite(float(delta)):
            weighted_delta += float(delta)
    parts = [f"llm_feedback={len(feedback)}"]
    if applied:
        parts.append(
            "applied=" + ",".join(applied[:_SHOW_DIAGNOSTIC_BUCKET_LIMIT])
        )
    if failed:
        parts.append(
            "failed=" + ",".join(failed[:_SHOW_DIAGNOSTIC_BUCKET_LIMIT])
        )
    if weighted_delta:
        parts.append(f"weighted_delta={weighted_delta:.6f}")
    return f"Feedback:      {'; '.join(parts)}"


def _failure_counts(run_dir: Path) -> FailureCounts | None:
    failure_path = run_dir / "failure_history.jsonl"
    if not failure_path.exists():
        return None
    try:
        from libreevolve.core.database import (
            HistoryRestoreError,
            load_failure_history_records,
        )

        records = load_failure_history_records(failure_path)
    except HistoryRestoreError as exc:
        raise RunInspectionError(str(exc)) from exc
    admission_reasons: dict[str, int] = {}
    errors: dict[str, int] = {}
    repeated_records = 0
    for record in records:
        reason = record.get("admission_reason")
        safe_reasons = {
            "invalid_evaluation", "below_threshold", "non_finite_fitness",
            "missing_fixed_descriptor", "not_improving_cell",
            STRICT_SEED_REJECTION_REASON,
        }
        reason_label = reason if isinstance(reason, str) and reason in safe_reasons else (
            "<none>" if not reason else "other"
        )
        error = record.get("error")
        error_label = "error" if isinstance(error, str) and error else "<none>"
        _increment_bucket(admission_reasons, reason_label)
        _increment_bucket(errors, error_label)
        repetition_count = record.get("repetition_count")
        if (
            isinstance(repetition_count, int)
            and not isinstance(repetition_count, bool)
            and repetition_count > 1
        ):
            repeated_records += 1
    return FailureCounts(len(records), repeated_records, admission_reasons, errors)


def _failure_statistics_summary(counts: FailureCounts) -> str:
    parts = [f"total={counts.total}"]
    rendered_admission = _render_count_buckets(counts.admission_reasons)
    if rendered_admission:
        parts.append(f"admission_reasons={rendered_admission}")
    rendered_errors = _render_count_buckets(counts.errors)
    if rendered_errors:
        parts.append(f"errors={rendered_errors}")
    if counts.repeated_records:
        parts.append(f"repeated_records={counts.repeated_records}")
    return f"Failures:      {'; '.join(parts)}"


def _increment_bucket(buckets: dict[str, int], value: object) -> None:
    if not isinstance(value, str) or not value:
        value = "<none>"
    buckets[_diagnostic_label(value)] = buckets.get(_diagnostic_label(value), 0) + 1


def _render_count_buckets(buckets: dict[str, int]) -> str:
    if not buckets:
        return ""
    items = sorted(buckets.items(), key=lambda item: (-item[1], item[0]))
    rendered = ",".join(
        f"{label}:{count}" for label, count in items[:_SHOW_DIAGNOSTIC_BUCKET_LIMIT]
    )
    omitted = len(items) - _SHOW_DIAGNOSTIC_BUCKET_LIMIT
    if omitted > 0:
        rendered += f",+{omitted}_more"
    return rendered


def _diagnostic_label(value: str) -> str:
    safe = redact_sensitive_text(value).strip()
    safe = re.sub(r"\s+", "_", safe)
    if not safe:
        safe = "<empty>"
    if len(safe) <= _SHOW_DIAGNOSTIC_LABEL_DISPLAY_LIMIT:
        return safe
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]
    keep = _SHOW_DIAGNOSTIC_LABEL_DISPLAY_LIMIT - len(digest) - 4
    return f"{safe[:keep]}...{digest}"


def _show_source_text(
    source: str,
    *,
    path: str | None = None,
    display_limit: int | None = _SHOW_SOURCE_DISPLAY_LIMIT,
    redact: bool = False,
) -> str:
    rendered = redact_sensitive_text(source) if redact else source
    if display_limit is None or len(rendered) <= display_limit:
        return rendered
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:16]
    omitted = len(rendered) - display_limit
    label = f" for {path}" if path is not None else ""
    redacted_line = "\nsource_redacted=True" if redact and rendered != source else ""
    notice = (
        "\n\n--- libreevolve show source truncated ---\n"
        f"source_truncated=True{label}{redacted_line}\n"
        f"source_chars={len(source)}\n"
        f"rendered_chars={len(rendered)}\n"
        f"displayed_chars={display_limit}\n"
        f"omitted_chars={omitted}\n"
        f"source_sha256={digest}\n"
        "full_source=history.jsonl"
    )
    return rendered[:display_limit] + notice


# ---------------------------------------------------------------------------
# Observability: per-stage latency, throughput, error taxonomy and budget.
#
# Two entry points share one bounded aggregation model:
#
# * ``RunMetricsCollector`` observes live work through an injected clock.
# * ``build_run_observability_metrics`` replays a saved run directory and joins
#   proposal (history/failure), LLM call, evaluation and archive records into
#   per-program traces.
#
# Both are bounded in memory: latency percentiles use a fixed window of the
# most recent samples (count/total/min/max stay exact), error taxonomies cap
# their distinct labels, and traces are evicted oldest-first.  Error labels are
# coarse categories that never carry raw error text, prompts, keys or host
# paths.  Bounded, redacted excerpts appear only with ``include_sensitive=True``.
# ---------------------------------------------------------------------------

OBSERVABILITY_METRICS_SCHEMA = "libreevolve.run_observability_metrics.v1"
STAGE_PROPOSAL = "proposal"
STAGE_LLM_CALL = "llm_call"
STAGE_EVALUATION = "evaluation"
STAGE_ARCHIVE = "archive"
OBSERVABILITY_STAGES = (STAGE_PROPOSAL, STAGE_LLM_CALL, STAGE_EVALUATION, STAGE_ARCHIVE)
DEFAULT_LATENCY_WINDOW = 256
DEFAULT_MAX_ERROR_LABELS = 16
DEFAULT_MAX_TRACES = 256
DEFAULT_MAX_EVALUATOR_STAGES = 16
_MAX_CALLS_PER_TRACE = 16
_MAX_TRACE_ERRORS = 8
_SENSITIVE_EXCERPT_LIMIT = 200
_OTHER_LABEL = "<other>"
_UNLABELED = "<unlabeled>"
_METRIC_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:\-]{0,63}")
_EXCEPTION_NAME_RE = re.compile(r"\b([A-Z][A-Za-z0-9]{0,62}(?:Error|Exception|Timeout|Exit))\b")
_HOST_PATH_RE = re.compile(
    r"(?:(?<![\w.])[A-Za-z]:[\\/]|\\\\|~[\\/]|(?<![\w.])/)(?:[^\s\"'<>|:;,]+[\\/])*[^\s\"'<>|:;,]*"
)


def _metrics_label(value: object, *, default: str = _UNLABELED) -> str:
    """Return a manifest-safe metric label, or ``default`` for unsafe values."""
    if not isinstance(value, str):
        return default
    candidate = value.strip()
    if _METRIC_LABEL_RE.fullmatch(candidate) is None:
        return default
    if redact_sensitive_text(candidate) != candidate:
        return default
    return candidate


def _trace_label(value: object) -> str:
    label = _metrics_label(value, default="")
    if label:
        return label
    digest = hashlib.sha256(repr(value).encode("utf-8")).hexdigest()[:16]
    return f"trace-{digest}"


def classify_error_text(text: object) -> str:
    """Map raw error text to a coarse, leak-free taxonomy label."""
    if not isinstance(text, str) or not text.strip():
        return "unknown_error"
    lowered = text.lower()
    if "timed out" in lowered or "timeout" in lowered or "deadline" in lowered:
        return "timeout"
    if "memoryerror" in lowered or "out of memory" in lowered:
        return "memory"
    if "cancel" in lowered or "keyboardinterrupt" in lowered:
        return "cancelled"
    if "syntaxerror" in lowered or "indentationerror" in lowered:
        return "syntax_error"
    match = _EXCEPTION_NAME_RE.search(text)
    if match is not None:
        return _metrics_label(match.group(1), default="exception")
    if "diff" in lowered or "patch" in lowered or "search/replace" in lowered:
        return "edit_apply_error"
    if "rate limit" in lowered or "429" in lowered:
        return "rate_limited"
    return "unclassified_error"


def _sensitive_excerpt(text: object) -> str | None:
    """Bounded excerpt for explicit opt-in; secrets and host paths stay scrubbed."""
    if not isinstance(text, str) or not text:
        return None
    scrubbed = _HOST_PATH_RE.sub("<path>", redact_sensitive_text(text))
    if len(scrubbed) > _SENSITIVE_EXCERPT_LIMIT:
        scrubbed = scrubbed[:_SENSITIVE_EXCERPT_LIMIT] + "...[truncated]"
    return scrubbed


def _finite_nonnegative(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _nonnegative_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


class LatencyWindow:
    """Exact count/total/min/max with percentiles over a bounded recent window."""

    def __init__(self, capacity: int = DEFAULT_LATENCY_WINDOW) -> None:
        if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity < 1:
            raise ValueError("latency window capacity must be a positive integer")
        self.capacity = capacity
        self._samples: deque[float] = deque(maxlen=capacity)
        self.count = 0
        self.total = 0.0
        self.minimum: float | None = None
        self.maximum: float | None = None

    def add(self, seconds: float) -> None:
        value = _finite_nonnegative(seconds)
        if value is None:
            raise ValueError("latency samples must be finite non-negative seconds")
        self._samples.append(value)
        self.count += 1
        self.total += value
        self.minimum = value if self.minimum is None else min(self.minimum, value)
        self.maximum = value if self.maximum is None else max(self.maximum, value)

    def percentile(self, fraction: float) -> float | None:
        if not self._samples:
            return None
        ordered = sorted(self._samples)
        rank = max(1, math.ceil(fraction * len(ordered)))
        return ordered[min(rank, len(ordered)) - 1]

    def to_dict(self) -> dict | None:
        if self.count == 0:
            return None
        return {
            "count": self.count,
            "total_sec": self.total,
            "mean_sec": self.total / self.count,
            "min_sec": self.minimum,
            "max_sec": self.maximum,
            "p50_sec": self.percentile(0.50),
            "p95_sec": self.percentile(0.95),
            "percentile_window": len(self._samples),
            "percentile_window_capacity": self.capacity,
        }


class ErrorTaxonomy:
    """Counts error categories with a cap on distinct labels."""

    def __init__(self, max_labels: int = DEFAULT_MAX_ERROR_LABELS) -> None:
        if isinstance(max_labels, bool) or not isinstance(max_labels, int) or max_labels < 1:
            raise ValueError("max_labels must be a positive integer")
        self.max_labels = max_labels
        self._counts: dict[str, int] = {}

    def add(self, category: object, count: int = 1) -> None:
        label = _metrics_label(category)
        if label not in self._counts and len(self._counts) >= self.max_labels:
            label = _OTHER_LABEL
        self._counts[label] = self._counts.get(label, 0) + count

    @property
    def total(self) -> int:
        return sum(self._counts.values())

    def to_dict(self) -> dict[str, int]:
        return dict(sorted(self._counts.items(), key=lambda item: (-item[1], item[0])))


class StageMetrics:
    """Outcome counts, latency and error taxonomy for one pipeline stage."""

    def __init__(
        self,
        *,
        latency_window: int = DEFAULT_LATENCY_WINDOW,
        max_error_labels: int = DEFAULT_MAX_ERROR_LABELS,
    ) -> None:
        self.ok = 0
        self.errors = ErrorTaxonomy(max_error_labels)
        self.latency = LatencyWindow(latency_window)
        self.latency_unknown = 0

    def record(self, *, latency_sec: float | None, error_category: str | None) -> None:
        if error_category is None:
            self.ok += 1
        else:
            self.errors.add(error_category)
        if latency_sec is None:
            self.latency_unknown += 1
        else:
            self.latency.add(latency_sec)

    @property
    def count(self) -> int:
        return self.ok + self.errors.total

    def to_dict(self, *, wall_seconds: float | None) -> dict:
        count = self.count
        busy = self.latency.total if self.latency.count else None
        return {
            "count": count,
            "ok": self.ok,
            "error": self.errors.total,
            "error_rate": (self.errors.total / count) if count else None,
            "errors": self.errors.to_dict(),
            "latency": self.latency.to_dict(),
            "latency_unknown": self.latency_unknown,
            "throughput": {
                "per_wall_second": (
                    count / wall_seconds if wall_seconds and wall_seconds > 0 else None
                ),
                "per_busy_second": (
                    self.latency.count / busy if busy and busy > 0 else None
                ),
            },
        }


class _TraceTable:
    """Insertion-ordered traces with oldest-first eviction."""

    def __init__(self, max_traces: int) -> None:
        if isinstance(max_traces, bool) or not isinstance(max_traces, int) or max_traces < 1:
            raise ValueError("max_traces must be a positive integer")
        self.max_traces = max_traces
        self.traces: OrderedDict[str, dict] = OrderedDict()
        self.evicted = 0

    def get_or_create(self, trace_id: str) -> tuple[dict, list[str]]:
        """Return the trace and the ids evicted to make room for it."""
        evicted: list[str] = []
        trace = self.traces.get(trace_id)
        if trace is None:
            while len(self.traces) >= self.max_traces:
                old_id, _ = self.traces.popitem(last=False)
                evicted.append(old_id)
                self.evicted += 1
            trace = {"trace_id": trace_id, "stages": {}, "errors": []}
            self.traces[trace_id] = trace
        return trace, evicted

    def get(self, trace_id: str) -> dict | None:
        return self.traces.get(trace_id)


def _trace_stage(trace: dict, stage: str, *, latency_sec: float | None, error: str | None) -> None:
    entry = trace["stages"].setdefault(stage, {"count": 0, "error": 0, "latency_sec": None})
    entry["count"] += 1
    if error is not None:
        entry["error"] += 1
        if len(trace["errors"]) < _MAX_TRACE_ERRORS:
            trace["errors"].append({"stage": stage, "category": _metrics_label(error)})
    if latency_sec is not None:
        entry["latency_sec"] = (entry["latency_sec"] or 0.0) + latency_sec


class RunMetricsCollector:
    """Live, bounded per-stage metrics driven by an injected monotonic clock."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        *,
        latency_window: int = DEFAULT_LATENCY_WINDOW,
        max_error_labels: int = DEFAULT_MAX_ERROR_LABELS,
        max_traces: int = DEFAULT_MAX_TRACES,
    ) -> None:
        self._clock = clock
        self._started = clock()
        self._latency_window = latency_window
        self._max_error_labels = max_error_labels
        self._stages: dict[str, StageMetrics] = {
            stage: StageMetrics(
                latency_window=latency_window, max_error_labels=max_error_labels
            )
            for stage in OBSERVABILITY_STAGES
        }
        self._traces = _TraceTable(max_traces)

    def _stage(self, stage: str) -> StageMetrics:
        label = _metrics_label(stage, default="")
        if not label:
            raise ValueError("stage must be a manifest-safe label")
        metrics = self._stages.get(label)
        if metrics is None:
            metrics = StageMetrics(
                latency_window=self._latency_window,
                max_error_labels=self._max_error_labels,
            )
            self._stages[label] = metrics
        return metrics

    def record(
        self,
        stage: str,
        trace_id: object,
        *,
        latency_sec: float | None,
        error_category: str | None = None,
    ) -> None:
        """Record one completed stage occurrence for ``trace_id``."""
        metrics = self._stage(stage)
        if latency_sec is not None and _finite_nonnegative(latency_sec) is None:
            raise ValueError("latency_sec must be finite and non-negative")
        error = None if error_category is None else _metrics_label(error_category)
        metrics.record(latency_sec=latency_sec, error_category=error)
        trace, _ = self._traces.get_or_create(_trace_label(trace_id))
        _trace_stage(trace, _metrics_label(stage), latency_sec=latency_sec, error=error)

    @contextmanager
    def observe(self, stage: str, trace_id: object) -> Iterator[None]:
        """Time a block with the injected clock; exceptions are re-raised unchanged."""
        self._stage(stage)
        started = self._clock()
        try:
            yield
        except BaseException as exc:
            elapsed = max(0.0, self._clock() - started)
            self.record(
                stage,
                trace_id,
                latency_sec=elapsed,
                error_category=_metrics_label(type(exc).__name__, default="exception"),
            )
            raise
        elapsed = max(0.0, self._clock() - started)
        self.record(stage, trace_id, latency_sec=elapsed)

    def snapshot(self) -> dict:
        wall = max(0.0, self._clock() - self._started)
        return {
            "schema": OBSERVABILITY_METRICS_SCHEMA,
            "source": "live_collector",
            "wall_seconds": wall,
            "stages": {
                name: metrics.to_dict(wall_seconds=wall)
                for name, metrics in self._stages.items()
            },
            "traces": {
                "retained": len(self._traces.traces),
                "evicted": self._traces.evicted,
                "max_traces": self._traces.max_traces,
                "items": [_trace_copy(trace) for trace in self._traces.traces.values()],
            },
        }


def _trace_copy(trace: dict) -> dict:
    copied = {
        "trace_id": trace["trace_id"],
        "stages": {name: dict(entry) for name, entry in trace["stages"].items()},
        "errors": [dict(item) for item in trace["errors"]],
    }
    for key in ("generation", "parent_id", "archive", "llm_call_count", "excerpts"):
        if key in trace:
            value = trace[key]
            copied[key] = (
                [dict(item) for item in value]
                if isinstance(value, list)
                else dict(value) if isinstance(value, dict) else value
            )
    return copied


def _iter_jsonl_objects(path: Path, counters: dict[str, int]) -> Iterator[dict]:
    """Stream JSON objects from a JSONL file, counting malformed lines."""
    if not path.is_file():
        return
    name = path.name
    try:
        handle = path.open("rb")
    except OSError:
        counters[name] = counters.get(name, 0) + 1
        return
    with handle:
        for raw in handle:
            line = raw.strip()
            if not line:
                continue
            try:
                value = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                counters[name] = counters.get(name, 0) + 1
                continue
            if not isinstance(value, dict):
                counters[name] = counters.get(name, 0) + 1
                continue
            yield value


def _llm_call_error_category(record: dict) -> str | None:
    status = record.get("status")
    if status == "ok":
        return None
    category = _metrics_label(record.get("provider_failure_category"), default="")
    if category:
        return category
    error_type = _metrics_label(record.get("error_type"), default="")
    if error_type:
        return error_type
    return classify_error_text(record.get("error")) if status == "error" else _metrics_label(
        status, default="unknown_status"
    )


def _evaluation_error_category(evaluation: dict) -> str | None:
    error = evaluation.get("error")
    if isinstance(error, str) and error.strip():
        return classify_error_text(error)
    if evaluation.get("is_valid") is False:
        return "invalid_result"
    return None


def _program_call_ids(record: dict) -> list[str]:
    calls: object = None
    metadata = record.get("metadata")
    if isinstance(metadata, dict):
        calls = metadata.get("llm_calls")
    if calls is None:
        llm = record.get("llm")
        if isinstance(llm, dict):
            calls = llm.get("calls")
    ids: list[str] = []
    if isinstance(calls, list):
        for call in calls[:_MAX_CALLS_PER_TRACE]:
            if isinstance(call, dict):
                call_id = call.get("id", call.get("call_id"))
                if isinstance(call_id, str) and call_id:
                    ids.append(call_id)
    return ids


def _read_manifest_budget(run_dir: Path) -> dict | None:
    path = run_dir / "manifest.json"
    if not path.is_file():
        return None
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    runtime = manifest.get("runtime") if isinstance(manifest, dict) else None
    if not isinstance(runtime, dict):
        return None
    limits = runtime.get("limits")
    consumed = runtime.get("consumed")
    if not isinstance(consumed, dict):
        return None
    limits = limits if isinstance(limits, dict) else {}
    pairs = (
        ("evaluations", "max_evaluations"),
        ("evaluator_seconds", "max_evaluator_seconds"),
        ("llm_calls", "max_llm_calls"),
        ("llm_provider_attempts", "max_llm_provider_attempts"),
        ("llm_tokens", "max_llm_tokens"),
        ("llm_cost_microusd", "max_llm_cost_microusd"),
        ("llm_seconds", "max_llm_seconds"),
        ("runtime_seconds", "max_runtime_seconds"),
        ("generations_completed", "max_generations"),
    )
    dimensions: dict[str, dict] = {}
    for consumed_key, limit_key in pairs:
        used = _finite_nonnegative(consumed.get(consumed_key))
        if used is None:
            continue
        limit = _finite_nonnegative(limits.get(limit_key))
        dimensions[consumed_key] = {
            "consumed": used,
            "limit": limit,
            "utilization": (used / limit) if limit else None,
        }
    stop_reason = runtime.get("stop_reason")
    return {
        "source": "manifest.runtime",
        "stop_reason": stop_reason if _is_manifest_runtime_label(stop_reason) else None,
        "dimensions": dimensions,
        "runtime_seconds": _finite_nonnegative(consumed.get("runtime_seconds")),
    }


def build_run_observability_metrics(
    run_dir: str | Path,
    *,
    include_sensitive: bool = False,
    latency_window: int = DEFAULT_LATENCY_WINDOW,
    max_error_labels: int = DEFAULT_MAX_ERROR_LABELS,
    max_traces: int = DEFAULT_MAX_TRACES,
    max_evaluator_stages: int = DEFAULT_MAX_EVALUATOR_STAGES,
) -> dict:
    """Replay saved run streams into bounded, joined observability metrics.

    Proposal records come from ``history.jsonl`` and pre-admission failures in
    ``failure_history.jsonl``; LLM calls from ``llm_calls.jsonl`` (joined by
    call id); evaluation latency from history ``evaluation.elapsed_sec`` and
    its evaluator stages; archive outcomes from ``archive_events.jsonl``
    (joined by program id).  Malformed lines are counted, never trusted.
    Saved records carry no per-event timestamps, so wall throughput uses the
    manifest's ``consumed.runtime_seconds`` when present and is ``None``
    otherwise.  Missing usage stays unknown and is never reported as zero.
    """
    if include_sensitive is not True and include_sensitive is not False:
        raise ValueError("include_sensitive must be a boolean")
    run_path = Path(run_dir)
    if not run_path.is_dir():
        raise RunInspectionError("run directory does not exist")
    stage_kwargs = {"latency_window": latency_window, "max_error_labels": max_error_labels}
    stages = {stage: StageMetrics(**stage_kwargs) for stage in OBSERVABILITY_STAGES}
    evaluator_stages: dict[str, StageMetrics] = {}
    evaluator_stage_overflow = 0
    traces = _TraceTable(max_traces)
    call_to_trace: dict[str, str] = {}
    malformed: dict[str, int] = {}
    archive_reasons = ErrorTaxonomy(max_error_labels)
    archive_counts = {"admitted": 0, "rejected": 0, "migration": 0, "other": 0}

    def open_trace(trace_id: str) -> dict:
        trace, evicted = traces.get_or_create(trace_id)
        for old in evicted:
            for call_id in [cid for cid, tid in call_to_trace.items() if tid == old]:
                del call_to_trace[call_id]
        return trace

    def link_calls(trace: dict, record: dict) -> None:
        for call_id in _program_call_ids(record):
            call_to_trace[call_id] = trace["trace_id"]

    def add_excerpt(trace: dict, kind: str, text: object) -> None:
        if not include_sensitive:
            return
        excerpt = _sensitive_excerpt(text)
        if excerpt is None:
            return
        excerpts = trace.setdefault("excerpts", [])
        if len(excerpts) < _MAX_TRACE_ERRORS:
            excerpts.append({"kind": kind, "text": excerpt})

    for record in _iter_jsonl_objects(run_path / "history.jsonl", malformed):
        trace = open_trace(_trace_label(record.get("id")))
        generation = _nonnegative_int(record.get("generation"))
        if generation is not None:
            trace["generation"] = generation
        parent_id = record.get("parent_id")
        if isinstance(parent_id, str):
            trace["parent_id"] = _trace_label(parent_id)
        stages[STAGE_PROPOSAL].record(latency_sec=None, error_category=None)
        _trace_stage(trace, STAGE_PROPOSAL, latency_sec=None, error=None)
        link_calls(trace, record)
        evaluation = record.get("evaluation")
        if not isinstance(evaluation, dict):
            continue
        latency = _finite_nonnegative(evaluation.get("elapsed_sec"))
        error = _evaluation_error_category(evaluation)
        stages[STAGE_EVALUATION].record(latency_sec=latency, error_category=error)
        _trace_stage(trace, STAGE_EVALUATION, latency_sec=latency, error=error)
        if error is not None:
            add_excerpt(trace, "evaluation_error", evaluation.get("error"))
        raw_stages = evaluation.get("stages")
        if not isinstance(raw_stages, list):
            continue
        for raw_stage in raw_stages:
            if not isinstance(raw_stage, dict):
                continue
            name = _metrics_label(raw_stage.get("name"))
            if name not in evaluator_stages and len(evaluator_stages) >= max_evaluator_stages:
                evaluator_stage_overflow += 1
                name = _OTHER_LABEL
            metrics = evaluator_stages.get(name)
            if metrics is None:
                metrics = StageMetrics(**stage_kwargs)
                evaluator_stages[name] = metrics
            stage_error = raw_stage.get("error")
            if isinstance(stage_error, str) and stage_error.strip():
                stage_category: str | None = classify_error_text(stage_error)
            elif raw_stage.get("passed") is False:
                stage_category = "stage_failed"
            else:
                stage_category = None
            metrics.record(
                latency_sec=_finite_nonnegative(raw_stage.get("elapsed_sec")),
                error_category=stage_category,
            )

    for record in _iter_jsonl_objects(run_path / "failure_history.jsonl", malformed):
        if isinstance(record.get("archive_admission"), dict):
            # Admission rejections are counted from archive_events.jsonl.
            continue
        trace = open_trace(_trace_label(record.get("program_id")))
        generation = _nonnegative_int(record.get("generation"))
        if generation is not None:
            trace["generation"] = generation
        link_calls(trace, record)
        diff_error = record.get("diff_error")
        if isinstance(diff_error, str) and diff_error.strip():
            stages[STAGE_PROPOSAL].record(latency_sec=None, error_category="edit_apply_error")
            _trace_stage(trace, STAGE_PROPOSAL, latency_sec=None, error="edit_apply_error")
            add_excerpt(trace, "diff_error", diff_error)
            continue
        stages[STAGE_PROPOSAL].record(latency_sec=None, error_category=None)
        _trace_stage(trace, STAGE_PROPOSAL, latency_sec=None, error=None)
        evaluation = record.get("evaluation")
        if isinstance(evaluation, dict):
            error = _evaluation_error_category(evaluation)
            if error is None and record.get("is_valid") is False:
                error = "invalid_result"
            stages[STAGE_EVALUATION].record(latency_sec=None, error_category=error)
            _trace_stage(trace, STAGE_EVALUATION, latency_sec=None, error=error)
            if error is not None:
                add_excerpt(trace, "evaluation_error", evaluation.get("error"))

    tokens_known = 0
    tokens_unknown = 0
    cost_known = 0
    cost_unknown = 0
    reward_records = 0
    for record in _iter_jsonl_objects(run_path / "llm_calls.jsonl", malformed):
        if record.get("record_type", "call") != "call":
            reward_records += 1
            continue
        latency = _finite_nonnegative(record.get("latency_sec"))
        error = _llm_call_error_category(record)
        stages[STAGE_LLM_CALL].record(latency_sec=latency, error_category=error)
        usage = record.get("usage")
        tokens = _nonnegative_int(usage.get("total_tokens")) if isinstance(usage, dict) else None
        if tokens is None:
            tokens_unknown += 1
        else:
            tokens_known += tokens
        estimate = record.get("cost_estimate")
        cost = (
            _nonnegative_int(estimate.get("cost_microusd"))
            if isinstance(estimate, dict)
            else None
        )
        if cost is None:
            cost_unknown += 1
        else:
            cost_known += cost
        call_id = record.get("id")
        trace_id = call_to_trace.get(call_id) if isinstance(call_id, str) else None
        trace = traces.get(trace_id) if trace_id is not None else None
        if trace is not None:
            _trace_stage(trace, STAGE_LLM_CALL, latency_sec=latency, error=error)
            trace["llm_call_count"] = trace.get("llm_call_count", 0) + 1
            if error is not None:
                add_excerpt(trace, "llm_error", record.get("error"))
            if include_sensitive:
                add_excerpt(trace, "llm_prompt", record.get("prompt"))

    for record in _iter_jsonl_objects(run_path / "archive_events.jsonl", malformed):
        event_type = record.get("event_type")
        if event_type == "migration":
            archive_counts["migration"] += 1
            continue
        if event_type != "admission":
            archive_counts["other"] += 1
            continue
        admitted = record.get("admitted")
        reason = record.get("reason")
        error = None if admitted is True else _metrics_label(reason, default="rejected")
        archive_counts["admitted" if admitted is True else "rejected"] += 1
        archive_reasons.add(reason if isinstance(reason, str) else "<none>")
        stages[STAGE_ARCHIVE].record(latency_sec=None, error_category=error)
        trace = traces.get(_trace_label(record.get("program_id")))
        if trace is not None:
            _trace_stage(trace, STAGE_ARCHIVE, latency_sec=None, error=error)
            trace["archive"] = {
                "admitted": admitted is True,
                "reason": _metrics_label(reason, default="<none>"),
                "sampling_eligible": record.get("sampling_eligible") is True,
            }

    budget = _read_manifest_budget(run_path)
    wall_seconds = budget.get("runtime_seconds") if budget else None
    budget_section = {
        "llm_tokens_reported": tokens_known,
        "llm_calls_without_token_usage": tokens_unknown,
        "llm_cost_microusd_estimated": cost_known,
        "llm_calls_without_cost_estimate": cost_unknown,
        "cost_note": "estimates from reported usage only; unknown usage is not zero cost",
        "manifest": budget,
    }
    return {
        "schema": OBSERVABILITY_METRICS_SCHEMA,
        "source": "saved_run",
        "include_sensitive": include_sensitive,
        "wall_seconds": wall_seconds,
        "stages": {
            name: metrics.to_dict(wall_seconds=wall_seconds)
            for name, metrics in stages.items()
        },
        "evaluator_stages": {
            name: metrics.to_dict(wall_seconds=wall_seconds)
            for name, metrics in evaluator_stages.items()
        },
        "evaluator_stage_overflow": evaluator_stage_overflow,
        "archive": {**archive_counts, "reasons": archive_reasons.to_dict()},
        "llm_reward_records": reward_records,
        "budget": budget_section,
        "malformed_records": dict(sorted(malformed.items())),
        "traces": {
            "retained": len(traces.traces),
            "evicted": traces.evicted,
            "max_traces": traces.max_traces,
            "items": [_trace_copy(trace) for trace in traces.traces.values()],
        },
    }


def render_observability_summary(metrics: dict) -> str | None:
    """One-line ``show`` summary built only from taxonomy labels and numbers."""
    stage_metrics = metrics.get("stages")
    if not isinstance(stage_metrics, dict):
        return None
    parts: list[str] = []
    for name in OBSERVABILITY_STAGES:
        entry = stage_metrics.get(name)
        if not isinstance(entry, dict) or not entry.get("count"):
            continue
        part = f"{name} n={entry['count']} err={entry['error']}"
        latency = entry.get("latency")
        if isinstance(latency, dict):
            part += f" p50={latency['p50_sec']:.3g}s p95={latency['p95_sec']:.3g}s"
        parts.append(part)
    if not parts:
        return None
    return f"Observability: {'; '.join(parts)}"
