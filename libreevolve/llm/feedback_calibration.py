"""Calibration reports for qualitative LLM feedback graders.

A calibration report compares what a feedback grader scored (the
``normalized_score`` of a :mod:`libreevolve.core.feedback` record) with a
reference score chosen by a person for the same task and seed.  It answers
"how far off is this grader, per task?" before anyone trusts the grader's
``weight`` in fitness.

Only scalar fields are copied out of feedback records: grader name, metric,
direction, bounds and the normalized score.  Retained grader replies,
feedback text and prompts never enter a report, and the validator rejects
reports that carry credential keys, secret-shaped strings or internal
hostnames (see :func:`libreevolve.llm.diagnostics_policy.find_sensitive_material`).

Building and validating a report runs no grader and makes no model request.
:func:`feedback_calibration_artifact_inventory` hashes the report's
referenced files under a caller-given root to check they exist unchanged.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from libreevolve.core.feedback import FEEDBACK_RECORD_SCHEMA
from libreevolve.llm.diagnostics_policy import find_sensitive_material, redact_text

LLM_FEEDBACK_CALIBRATION_SCHEMA = "libreevolve.llm_feedback_calibration.v1"
LLM_FEEDBACK_CALIBRATION_ARTIFACT_INVENTORY_SCHEMA = (
    "libreevolve.llm_feedback_calibration_artifact_inventory.v1"
)
CALIBRATION_NORMALIZATION = "configured_bounds_to_unit_interval"
ARTIFACT_KINDS = frozenset({"calibration_report", "raw_records", "grader_config", "plot"})
MIN_READY_TASKS = 2
_ERROR_TOLERANCE = 1e-9
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_REASON_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_MAX_PATH_CHARS = 512

_REPORT_FIELDS = frozenset(
    {
        "schema",
        "report_id",
        "calibration_ready",
        "source_record_schema",
        "normalization",
        "graders",
        "tasks",
        "records",
        "excluded_records",
        "grader_summaries",
        "artifacts",
    }
)
_GRADER_FIELDS = frozenset({"name", "metric", "direction", "score_bounds"})
_TASK_FIELDS = frozenset({"task_id"})
_RECORD_FIELDS = frozenset(
    {
        "grader",
        "task_id",
        "seed",
        "expected_normalized_score",
        "observed_normalized_score",
        "absolute_error",
    }
)
_EXCLUDED_FIELDS = frozenset({"grader", "task_id", "seed", "reason"})
_SUMMARY_FIELDS = frozenset(
    {"grader", "record_count", "mean_absolute_error", "max_absolute_error"}
)
_ARTIFACT_FIELDS = frozenset({"kind", "path", "sha256", "bytes"})


class FeedbackCalibrationError(ValueError):
    """Calibration inputs are inconsistent or unsafe to record."""


@dataclass(frozen=True)
class FeedbackCalibrationIssue:
    code: str
    message: str


@dataclass(frozen=True)
class FeedbackCalibrationValidation:
    ok: bool
    calibration_ready: bool
    grader_count: int
    task_count: int
    record_count: int
    excluded_record_count: int
    issues: tuple[FeedbackCalibrationIssue, ...]


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------


def build_feedback_calibration_report(
    report_id: str,
    observations: Sequence[Mapping[str, Any]],
    *,
    artifacts: Sequence[Mapping[str, Any]] = (),
) -> dict:
    """Build a calibration report from LLM feedback records.

    Each observation is ``{"task_id", "seed", "expected_normalized_score",
    "feedback_record"}`` where ``feedback_record`` is one entry of an
    evaluation's ``metadata["llm_feedback"]``.  Failed or skipped grader
    records are listed under ``excluded_records`` with their reason code.
    ``calibration_ready`` is computed, never taken from the caller.
    """
    if not isinstance(report_id, str) or _ID_RE.fullmatch(report_id) is None:
        raise FeedbackCalibrationError("report_id must be a stable identifier")
    graders: dict[str, dict] = {}
    tasks: set[str] = set()
    records: list[dict] = []
    excluded: list[dict] = []
    for index, observation in enumerate(observations):
        label = f"observations[{index}]"
        if not isinstance(observation, Mapping):
            raise FeedbackCalibrationError(f"{label} must be a mapping")
        task_id = _require_id(observation.get("task_id"), f"{label}.task_id")
        seed = observation.get("seed")
        if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
            raise FeedbackCalibrationError(f"{label}.seed must be a non-negative integer")
        feedback = observation.get("feedback_record")
        if not isinstance(feedback, Mapping):
            raise FeedbackCalibrationError(f"{label}.feedback_record must be a mapping")
        if feedback.get("schema") != FEEDBACK_RECORD_SCHEMA:
            raise FeedbackCalibrationError(
                f"{label}.feedback_record.schema must be {FEEDBACK_RECORD_SCHEMA!r}"
            )
        grader = _grader_from_feedback(feedback, label)
        known = graders.setdefault(grader["name"], grader)
        if known != grader:
            raise FeedbackCalibrationError(
                f"{label}: grader {grader['name']!r} changed metric, direction or bounds"
            )
        tasks.add(task_id)
        error = feedback.get("error")
        if error is not None:
            reason = error if isinstance(error, str) and _REASON_RE.fullmatch(error) else (
                "llm_feedback_failed"
            )
            excluded.append(
                {"grader": grader["name"], "task_id": task_id, "seed": seed, "reason": reason}
            )
            continue
        expected = _unit(observation.get("expected_normalized_score"))
        observed = _unit(feedback.get("normalized_score"))
        if expected is None:
            raise FeedbackCalibrationError(
                f"{label}.expected_normalized_score must be a finite number in [0, 1]"
            )
        if observed is None:
            raise FeedbackCalibrationError(
                f"{label}.feedback_record.normalized_score must be a finite number in [0, 1]"
            )
        records.append(
            {
                "grader": grader["name"],
                "task_id": task_id,
                "seed": seed,
                "expected_normalized_score": expected,
                "observed_normalized_score": observed,
                "absolute_error": abs(expected - observed),
            }
        )
    artifact_records = [_artifact_record(item, f"artifacts[{i}]") for i, item in enumerate(artifacts)]
    report = {
        "schema": LLM_FEEDBACK_CALIBRATION_SCHEMA,
        "report_id": report_id,
        "calibration_ready": False,
        "source_record_schema": FEEDBACK_RECORD_SCHEMA,
        "normalization": CALIBRATION_NORMALIZATION,
        "graders": [graders[name] for name in sorted(graders)],
        "tasks": [{"task_id": task_id} for task_id in sorted(tasks)],
        "records": records,
        "excluded_records": excluded,
        "grader_summaries": _grader_summaries(sorted(graders), records),
        "artifacts": artifact_records,
    }
    if find_sensitive_material(report):
        raise FeedbackCalibrationError("calibration inputs carry sensitive material")
    coverage = _coverage_complete(graders.keys(), tasks, records)
    report["calibration_ready"] = not _readiness_gaps(
        len(graders), len(tasks), records, artifact_records, coverage
    )
    return report


def _grader_from_feedback(feedback: Mapping[str, Any], label: str) -> dict:
    name = _require_id(feedback.get("name"), f"{label}.feedback_record.name")
    metric = _require_id(feedback.get("metric"), f"{label}.feedback_record.metric")
    direction = feedback.get("score_direction")
    if direction not in ("maximize", "minimize"):
        raise FeedbackCalibrationError(
            f"{label}.feedback_record.score_direction must be maximize or minimize"
        )
    bounds = _bounds(feedback.get("score_bounds"))
    if bounds is None:
        raise FeedbackCalibrationError(
            f"{label}.feedback_record.score_bounds must be two finite increasing numbers"
        )
    return {"name": name, "metric": metric, "direction": direction, "score_bounds": bounds}


def _artifact_record(item: object, label: str) -> dict:
    if not isinstance(item, Mapping):
        raise FeedbackCalibrationError(f"{label} must be a mapping")
    issues: list[FeedbackCalibrationIssue] = []
    _validate_artifact(item, label, issues)
    if issues:
        raise FeedbackCalibrationError(f"{label}: {issues[0].message}")
    return {key: item[key] for key in ("kind", "path", "sha256", "bytes")}


def _grader_summaries(graders: Sequence[str], records: Sequence[Mapping[str, Any]]) -> list[dict]:
    summaries = []
    for grader in graders:
        errors = [float(r["absolute_error"]) for r in records if r.get("grader") == grader]
        summaries.append(
            {
                "grader": grader,
                "record_count": len(errors),
                "mean_absolute_error": math.fsum(errors) / len(errors) if errors else None,
                "max_absolute_error": max(errors) if errors else None,
            }
        )
    return summaries


def _require_id(value: object, label: str) -> str:
    if not isinstance(value, str) or _ID_RE.fullmatch(value) is None:
        raise FeedbackCalibrationError(f"{label} must be a stable identifier")
    return value


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def validate_feedback_calibration_report(
    report: object | str | Path,
) -> FeedbackCalibrationValidation:
    """Strictly validate a calibration report without running any grader."""
    data, read_issues = _load_report(report)
    if data is None:
        return FeedbackCalibrationValidation(False, False, 0, 0, 0, 0, tuple(read_issues))
    issues: list[FeedbackCalibrationIssue] = []
    for finding in find_sensitive_material(data):
        issues.append(
            FeedbackCalibrationIssue(
                f"sensitive_{finding.code}",
                f"{finding.path} carries sensitive material ({finding.code})",
            )
        )
    _fields(data, _REPORT_FIELDS, "report", "report", issues)
    for field, expected in (
        ("schema", LLM_FEEDBACK_CALIBRATION_SCHEMA),
        ("source_record_schema", FEEDBACK_RECORD_SCHEMA),
        ("normalization", CALIBRATION_NORMALIZATION),
    ):
        if data.get(field) != expected:
            issues.append(FeedbackCalibrationIssue(f"invalid_{field}", f"{field} must be {expected!r}"))
    _id(data.get("report_id"), "report_id", "report_id", issues)
    declared_ready = data.get("calibration_ready")
    if not isinstance(declared_ready, bool):
        issues.append(
            FeedbackCalibrationIssue("invalid_calibration_ready", "calibration_ready must be boolean")
        )
        declared_ready = False
    graders = _validate_graders(data.get("graders"), issues)
    tasks = _validate_tasks(data.get("tasks"), issues)
    records = _validate_records(data.get("records"), graders, tasks, issues)
    excluded = _validate_excluded(data.get("excluded_records"), graders, tasks, issues)
    _validate_summaries(data.get("grader_summaries"), graders, records, issues)
    artifacts = _validate_artifacts(data.get("artifacts"), issues)
    coverage = _coverage_complete(graders, tasks, records)
    if graders and tasks and not coverage:
        issues.append(
            FeedbackCalibrationIssue(
                "missing_grader_task_coverage",
                "each grader needs at least one scored record for each task",
            )
        )
    if declared_ready:
        for code, message in _readiness_gaps(len(graders), len(tasks), records, artifacts, coverage):
            issues.append(FeedbackCalibrationIssue(code, message))
    ok = not issues
    return FeedbackCalibrationValidation(
        ok=ok,
        calibration_ready=ok and declared_ready,
        grader_count=len(graders),
        task_count=len(tasks),
        record_count=len(records),
        excluded_record_count=len(excluded),
        issues=tuple(issues),
    )


def _readiness_gaps(
    grader_count: int,
    task_count: int,
    records: Sequence[object],
    artifacts: Sequence[object],
    coverage: bool,
) -> list[tuple[str, str]]:
    gaps = []
    if grader_count == 0:
        gaps.append(("missing_ready_graders", "calibration-ready reports need a grader"))
    if task_count < MIN_READY_TASKS:
        gaps.append(
            ("insufficient_ready_tasks", f"calibration-ready reports need {MIN_READY_TASKS}+ tasks")
        )
    if not records:
        gaps.append(("missing_ready_records", "calibration-ready reports need scored records"))
    if not coverage:
        gaps.append(("missing_ready_coverage", "calibration-ready reports need full coverage"))
    if not artifacts:
        gaps.append(("missing_ready_artifacts", "calibration-ready reports need artifact references"))
    return gaps


def _coverage_complete(
    graders: Set[str], tasks: Set[str], records: Sequence[Mapping[str, Any]]
) -> bool:
    covered = {(record["grader"], record["task_id"]) for record in records}
    return bool(graders and tasks) and all(
        (grader, task_id) in covered for grader in graders for task_id in tasks
    )


def render_feedback_calibration_summary(report: object | str | Path) -> str:
    """Render a Markdown summary; every rendered string is redacted."""
    data, _ = _load_report(report)
    validation = validate_feedback_calibration_report(data if data is not None else report)
    report_id = data.get("report_id") if data is not None else None
    lines = [
        f"LLM feedback calibration: {redact_text(str(report_id or '<unknown>'))}",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| schema_status | {'ok' if validation.ok else 'invalid'} |",
        f"| calibration_ready | {'yes' if validation.calibration_ready else 'no'} |",
        f"| grader_count | {validation.grader_count} |",
        f"| task_count | {validation.task_count} |",
        f"| record_count | {validation.record_count} |",
        f"| excluded_record_count | {validation.excluded_record_count} |",
    ]
    if data is not None and validation.ok:
        lines.extend(["", "| Grader | Records | Mean abs. error | Max abs. error |", "|---|---|---|---|"])
        for summary in data["grader_summaries"]:
            mean, peak = summary["mean_absolute_error"], summary["max_absolute_error"]
            lines.append(
                f"| {redact_text(summary['grader'])} | {summary['record_count']} | "
                f"{'n/a' if mean is None else f'{mean:.4f}'} | "
                f"{'n/a' if peak is None else f'{peak:.4f}'} |"
            )
    if validation.issues:
        lines.extend(["", "Issues:"])
        lines.extend(f"- {item.code}: {item.message}" for item in validation.issues)
    return "\n".join(lines)


def _load_report(
    report: object | str | Path,
) -> tuple[dict[str, Any] | None, list[FeedbackCalibrationIssue]]:
    if isinstance(report, Mapping):
        return dict(report), []
    if isinstance(report, (str, Path)):
        try:
            loaded = json.loads(
                Path(report).read_text(encoding="utf-8"), parse_constant=_reject_constant
            )
        except OSError as exc:
            return None, [
                FeedbackCalibrationIssue(
                    "read_error",
                    f"failed to read feedback calibration report ({exc.__class__.__name__})",
                )
            ]
        except ValueError:
            return None, [
                FeedbackCalibrationIssue("invalid_json", "feedback calibration report is not strict JSON")
            ]
        if isinstance(loaded, dict):
            return loaded, []
    return None, [
        FeedbackCalibrationIssue("invalid_shape", "feedback calibration report must be a JSON object")
    ]


def _reject_constant(token: str) -> float:
    raise ValueError(f"non-finite JSON constant {token}")


def _fields(
    data: Mapping[str, Any],
    allowed: frozenset[str],
    scope: str,
    label: str,
    issues: list[FeedbackCalibrationIssue],
) -> None:
    unknown = [key for key in data if key not in allowed]
    if unknown:
        issues.append(
            FeedbackCalibrationIssue(
                f"unknown_{scope}_fields", f"{label} has {len(unknown)} unsupported field(s)"
            )
        )
    missing = sorted(allowed - set(data))
    if missing:
        issues.append(
            FeedbackCalibrationIssue(f"missing_{scope}_fields", f"{label} is missing {missing}")
        )


def _id(value: object, code_field: str, label: str, issues: list[FeedbackCalibrationIssue]) -> str | None:
    if not isinstance(value, str) or _ID_RE.fullmatch(value) is None:
        issues.append(
            FeedbackCalibrationIssue(f"invalid_{code_field}", f"{label} must be a stable identifier")
        )
        return None
    return value


def _seed(value: object, label: str, issues: list[FeedbackCalibrationIssue]) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        issues.append(
            FeedbackCalibrationIssue("invalid_record_seed", f"{label}.seed must be a non-negative integer")
        )


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _unit(value: object) -> float | None:
    number = _finite_number(value)
    if number is None or not 0.0 <= number <= 1.0:
        return None
    return number


def _bounds(value: object) -> list[float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    lo, hi = _finite_number(value[0]), _finite_number(value[1])
    if lo is None or hi is None or lo >= hi:
        return None
    return [lo, hi]


def _list(value: object, field: str, issues: list[FeedbackCalibrationIssue], *, allow_empty: bool) -> list:
    if not isinstance(value, list) or (not value and not allow_empty):
        issues.append(
            FeedbackCalibrationIssue(
                f"invalid_{field}",
                f"{field} must be a {'' if allow_empty else 'non-empty '}list",
            )
        )
        return []
    return value


def _validate_graders(value: object, issues: list[FeedbackCalibrationIssue]) -> set[str]:
    graders: set[str] = set()
    names: list[str] = []
    for index, item in enumerate(_list(value, "graders", issues, allow_empty=False)):
        label = f"graders[{index}]"
        if not isinstance(item, Mapping):
            issues.append(FeedbackCalibrationIssue("invalid_grader", f"{label} must be an object"))
            continue
        _fields(item, _GRADER_FIELDS, "grader", label, issues)
        name = _id(item.get("name"), "grader_name", f"{label}.name", issues)
        _id(item.get("metric"), "grader_metric", f"{label}.metric", issues)
        if item.get("direction") not in ("maximize", "minimize"):
            issues.append(
                FeedbackCalibrationIssue(
                    "invalid_grader_direction", f"{label}.direction must be maximize or minimize"
                )
            )
        if _bounds(item.get("score_bounds")) is None:
            issues.append(
                FeedbackCalibrationIssue(
                    "invalid_grader_score_bounds",
                    f"{label}.score_bounds must be two finite increasing numbers",
                )
            )
        if name is None:
            continue
        if name in graders:
            issues.append(FeedbackCalibrationIssue("duplicate_grader", "grader names must be unique"))
        graders.add(name)
        names.append(name)
    if names != sorted(names):
        issues.append(FeedbackCalibrationIssue("unsorted_graders", "graders must be sorted by name"))
    return graders


def _validate_tasks(value: object, issues: list[FeedbackCalibrationIssue]) -> set[str]:
    tasks: set[str] = set()
    ids: list[str] = []
    for index, item in enumerate(_list(value, "tasks", issues, allow_empty=False)):
        label = f"tasks[{index}]"
        if not isinstance(item, Mapping):
            issues.append(FeedbackCalibrationIssue("invalid_task", f"{label} must be an object"))
            continue
        _fields(item, _TASK_FIELDS, "task", label, issues)
        task_id = _id(item.get("task_id"), "task_id", f"{label}.task_id", issues)
        if task_id is None:
            continue
        if task_id in tasks:
            issues.append(FeedbackCalibrationIssue("duplicate_task", "task ids must be unique"))
        tasks.add(task_id)
        ids.append(task_id)
    if ids != sorted(ids):
        issues.append(FeedbackCalibrationIssue("unsorted_tasks", "tasks must be sorted by task_id"))
    return tasks


def _check_refs(
    item: Mapping[str, Any],
    label: str,
    graders: set[str],
    tasks: set[str],
    issues: list[FeedbackCalibrationIssue],
) -> tuple[str | None, str | None]:
    grader = _id(item.get("grader"), "record_grader", f"{label}.grader", issues)
    task_id = _id(item.get("task_id"), "record_task_id", f"{label}.task_id", issues)
    if grader is not None and grader not in graders:
        issues.append(
            FeedbackCalibrationIssue("unknown_record_grader", f"{label} references an undeclared grader")
        )
    if task_id is not None and task_id not in tasks:
        issues.append(
            FeedbackCalibrationIssue("unknown_record_task", f"{label} references an undeclared task")
        )
    _seed(item.get("seed"), label, issues)
    return grader, task_id


def _validate_records(
    value: object,
    graders: set[str],
    tasks: set[str],
    issues: list[FeedbackCalibrationIssue],
) -> list[dict]:
    records: list[dict] = []
    for index, item in enumerate(_list(value, "records", issues, allow_empty=True)):
        label = f"records[{index}]"
        if not isinstance(item, Mapping):
            issues.append(FeedbackCalibrationIssue("invalid_record", f"{label} must be an object"))
            continue
        issue_count = len(issues)
        _fields(item, _RECORD_FIELDS, "record", label, issues)
        grader, task_id = _check_refs(item, label, graders, tasks, issues)
        scores: dict[str, float | None] = {}
        for field in ("expected_normalized_score", "observed_normalized_score", "absolute_error"):
            number = _unit(item.get(field))
            if number is None:
                issues.append(
                    FeedbackCalibrationIssue(
                        f"invalid_{field}", f"{label}.{field} must be a finite number in [0, 1]"
                    )
                )
            scores[field] = number
        expected = scores["expected_normalized_score"]
        observed = scores["observed_normalized_score"]
        error = scores["absolute_error"]
        if expected is None or observed is None or error is None:
            continue
        diff = abs(expected - observed)
        if abs(diff - error) > _ERROR_TOLERANCE:
            issues.append(
                FeedbackCalibrationIssue(
                    "absolute_error_mismatch",
                    f"{label}.absolute_error must equal the normalized score difference",
                )
            )
        if len(issues) == issue_count:
            records.append({"grader": grader, "task_id": task_id, "absolute_error": error})
    return records


def _validate_excluded(
    value: object,
    graders: set[str],
    tasks: set[str],
    issues: list[FeedbackCalibrationIssue],
) -> list[object]:
    items = _list(value, "excluded_records", issues, allow_empty=True)
    for index, item in enumerate(items):
        label = f"excluded_records[{index}]"
        if not isinstance(item, Mapping):
            issues.append(FeedbackCalibrationIssue("invalid_excluded_record", f"{label} must be an object"))
            continue
        _fields(item, _EXCLUDED_FIELDS, "excluded_record", label, issues)
        _check_refs(item, label, graders, tasks, issues)
        reason = item.get("reason")
        if not isinstance(reason, str) or _REASON_RE.fullmatch(reason) is None:
            issues.append(
                FeedbackCalibrationIssue(
                    "invalid_excluded_reason", f"{label}.reason must be a snake_case reason code"
                )
            )
    return items


def _validate_summaries(
    value: object,
    graders: set[str],
    records: list[dict],
    issues: list[FeedbackCalibrationIssue],
) -> None:
    items = _list(value, "grader_summaries", issues, allow_empty=True)
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            issues.append(
                FeedbackCalibrationIssue("invalid_grader_summary", f"grader_summaries[{index}] must be an object")
            )
            continue
        _fields(item, _SUMMARY_FIELDS, "grader_summary", f"grader_summaries[{index}]", issues)
    expected = _grader_summaries(sorted(graders), records)
    if not _summaries_match(items, expected):
        issues.append(
            FeedbackCalibrationIssue(
                "grader_summaries_mismatch",
                "grader_summaries must match one recomputed summary per grader, sorted by name",
            )
        )


def _summaries_match(actual: list, expected: list[dict]) -> bool:
    if len(actual) != len(expected):
        return False
    for got, want in zip(actual, expected):
        if not isinstance(got, Mapping) or set(got) != _SUMMARY_FIELDS:
            return False
        if got["grader"] != want["grader"] or got["record_count"] != want["record_count"]:
            return False
        if isinstance(got["record_count"], bool):
            return False
        for field in ("mean_absolute_error", "max_absolute_error"):
            if want[field] is None:
                if got[field] is not None:
                    return False
            else:
                number = _unit(got[field])
                if number is None or abs(number - want[field]) > _ERROR_TOLERANCE:
                    return False
    return True


def _validate_artifact(item: Mapping[str, Any], label: str, issues: list[FeedbackCalibrationIssue]) -> None:
    _fields(item, _ARTIFACT_FIELDS, "artifact", label, issues)
    if item.get("kind") not in ARTIFACT_KINDS:
        issues.append(
            FeedbackCalibrationIssue(
                "invalid_artifact_kind", f"{label}.kind must be one of {sorted(ARTIFACT_KINDS)}"
            )
        )
    if not _safe_relative_path(item.get("path")):
        issues.append(
            FeedbackCalibrationIssue(
                "invalid_artifact_path", f"{label}.path must be a safe relative POSIX path"
            )
        )
    sha = item.get("sha256")
    if not isinstance(sha, str) or _SHA256_RE.fullmatch(sha) is None:
        issues.append(
            FeedbackCalibrationIssue(
                "invalid_artifact_sha256", f"{label}.sha256 must be a lowercase SHA-256 hex digest"
            )
        )
    size = item.get("bytes")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        issues.append(
            FeedbackCalibrationIssue("invalid_artifact_bytes", f"{label}.bytes must be a positive integer")
        )


def _validate_artifacts(value: object, issues: list[FeedbackCalibrationIssue]) -> list[object]:
    items = _list(value, "artifacts", issues, allow_empty=True)
    paths: set[str] = set()
    for index, item in enumerate(items):
        label = f"artifacts[{index}]"
        if not isinstance(item, Mapping):
            issues.append(FeedbackCalibrationIssue("invalid_artifact", f"{label} must be an object"))
            continue
        _validate_artifact(item, label, issues)
        path = item.get("path")
        if isinstance(path, str):
            if path in paths:
                issues.append(
                    FeedbackCalibrationIssue("duplicate_artifact_path", "artifact paths must be unique")
                )
            paths.add(path)
    return items


def _safe_relative_path(value: object) -> bool:
    if not isinstance(value, str) or not value or len(value) > _MAX_PATH_CHARS:
        return False
    if "\\" in value or "\x00" in value or value.startswith("/") or ":" in value:
        return False
    # Split the raw text: PurePosixPath would silently drop "." and "//".
    return all(part not in ("", ".", "..") for part in value.split("/"))


# ---------------------------------------------------------------------------
# Artifact inventory
# ---------------------------------------------------------------------------


def feedback_calibration_artifact_inventory(
    report: object | str | Path,
    artifact_root: str | Path,
) -> dict[str, Any]:
    """Check each referenced artifact exists under ``artifact_root`` unchanged.

    Paths must be safe relative paths; symlinked files or directories are
    refused, so a reference cannot escape the root.  The root's location is
    not recorded.
    """
    data, read_issues = _load_report(report)
    root = Path(artifact_root)
    issues = [{"code": item.code, "message": item.message} for item in read_issues]
    records: list[dict[str, Any]] = []
    if data is not None:
        artifacts = data.get("artifacts")
        if isinstance(artifacts, list):
            records = [_inventory_record(item, root) for item in artifacts]
        else:
            issues.append({"code": "invalid_artifacts", "message": "artifacts must be a list"})
        if not records and isinstance(artifacts, list):
            issues.append(
                {"code": "empty_artifact_inventory", "message": "no artifacts were available to verify"}
            )
    counts = {status: 0 for status in ("verified", "missing", "mismatch", "invalid")}
    for record in records:
        status = record["status"]
        if status == "verified":
            counts["verified"] += 1
        elif status == "missing_file":
            counts["missing"] += 1
        elif status in ("hash_mismatch", "bytes_mismatch"):
            counts["mismatch"] += 1
        else:
            counts["invalid"] += 1
    payload = json.dumps(records, sort_keys=True, separators=(",", ":"))
    return {
        "schema": LLM_FEEDBACK_CALIBRATION_ARTIFACT_INVENTORY_SCHEMA,
        "report_schema": _safe_id(data.get("schema")) if data is not None else None,
        "report_id": _safe_id(data.get("report_id")) if data is not None else None,
        "artifact_root_policy": "safe_relative_paths_under_artifact_root_no_symlinks",
        "artifact_count": len(records),
        "verified_count": counts["verified"],
        "missing_count": counts["missing"],
        "mismatch_count": counts["mismatch"],
        "invalid_count": counts["invalid"],
        "records_sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        "ok": not issues and bool(records) and counts["verified"] == len(records),
        "issues": issues,
        "artifacts": records,
    }


def _safe_id(value: object) -> str | None:
    if isinstance(value, str) and _ID_RE.fullmatch(value) and not find_sensitive_material(value):
        return value
    return None


def _inventory_record(artifact: object, root: Path) -> dict[str, Any]:
    if not isinstance(artifact, Mapping):
        return {"kind": "unknown", "path": "", "status": "invalid_artifact", "issues": ["invalid_artifact"]}
    issues: list[FeedbackCalibrationIssue] = []
    _validate_artifact(artifact, "artifact", issues)
    path = artifact.get("path")
    safe_path = path if _safe_relative_path(path) and not find_sensitive_material(path) else ""
    record: dict[str, Any] = {
        "kind": artifact.get("kind") if artifact.get("kind") in ARTIFACT_KINDS else "unknown",
        "path": safe_path,
        "status": "verified",
        "issues": [],
    }
    if issues:
        record["status"] = "unsafe_path" if not safe_path else "invalid_artifact"
        record["issues"] = sorted({item.code for item in issues})
        return record
    current = root
    for part in PurePosixPath(str(path)).parts:
        current = current / part
        if current.is_symlink():
            record["status"] = "unsafe_path"
            record["issues"].append("artifact_path_symlink")
            return record
    if not current.exists():
        record["status"] = "missing_file"
        record["issues"].append("missing_artifact_file")
        return record
    if not current.is_file():
        record["status"] = "unsafe_path"
        record["issues"].append("artifact_path_not_regular_file")
        return record
    try:
        raw = current.read_bytes()
    except OSError:
        record["status"] = "read_error"
        record["issues"].append("artifact_read_error")
        return record
    actual_sha = hashlib.sha256(raw).hexdigest()
    record["actual_sha256"] = actual_sha
    record["actual_bytes"] = len(raw)
    if actual_sha != artifact["sha256"]:
        record["status"] = "hash_mismatch"
        record["issues"].append("artifact_hash_mismatch")
    if len(raw) != artifact["bytes"]:
        if record["status"] == "verified":
            record["status"] = "bytes_mismatch"
        record["issues"].append("artifact_bytes_mismatch")
    return record


__all__ = [
    "ARTIFACT_KINDS",
    "CALIBRATION_NORMALIZATION",
    "LLM_FEEDBACK_CALIBRATION_ARTIFACT_INVENTORY_SCHEMA",
    "LLM_FEEDBACK_CALIBRATION_SCHEMA",
    "MIN_READY_TASKS",
    "FeedbackCalibrationError",
    "FeedbackCalibrationIssue",
    "FeedbackCalibrationValidation",
    "build_feedback_calibration_report",
    "feedback_calibration_artifact_inventory",
    "render_feedback_calibration_summary",
    "validate_feedback_calibration_report",
]
