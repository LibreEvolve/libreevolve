"""Read saved async evaluator telemetry without modifying it.

Ratios describe the observed evaluator intervals, not an independently
measured speedup against a serial run. Partial telemetry is explicitly marked
and only exposes a sample ratio, never a whole-report ratio.
"""

from collections.abc import Mapping
import math
from typing import Any

from libreevolve.core.async_evaluator import (
    interval_overlap_summary,
    validate_async_evaluation_report,
)


def summarize_evaluation_parallelism(report: object) -> dict[str, Any]:
    """Summarize complete start/finish pairs from one controller report.

    Elapsed span runs from the first recorded start to the last finish and
    includes idle gaps. Missing, invalid, truncated or unreleased records make
    the report partial. A zero-length interval is counted but has no work.
    """
    issues: list[str] = []
    intervals: list[tuple[float, float]] = []
    missing = invalid = zero = 0
    source = report if isinstance(report, Mapping) else {}
    records = source.get("task_records")
    if not isinstance(records, list):
        records = []
        issues.append("invalid_task_records")
    for record in records:
        if not isinstance(record, Mapping):
            invalid += 1
            continue
        start = record.get("started_monotonic_sec")
        finish = record.get("finished_monotonic_sec")
        if start is None or finish is None:
            missing += 1
            continue
        try:
            interval_overlap_summary([(start, finish)])
            start, finish = float(start), float(finish)
            if not math.isfinite(finish - start):
                raise ValueError("duration overflow")
        except (ValueError, TypeError, OverflowError):
            invalid += 1
            continue
        intervals.append((start, finish))
        zero += start == finish

    if missing:
        issues.append("missing_timing")
    if invalid:
        issues.append("invalid_timing")
    truncated = source.get("task_records_truncated")
    if truncated is True:
        issues.append("truncated_records")
    elif truncated is not False:
        issues.append("invalid_truncation_flag")
    submitted, released = source.get("submitted_count"), source.get("released_count")
    if (
        isinstance(submitted, bool) or not isinstance(submitted, int)
        or isinstance(released, bool) or not isinstance(released, int)
        or submitted != released or released != len(records)
    ):
        issues.append("incomplete_records")
    if any(
        not isinstance(record, Mapping) or record.get("submission_order") != i
        for i, record in enumerate(records)
    ):
        issues.append("incomplete_records")
    try:
        validation = validate_async_evaluation_report(report)
        if not validation.get("ok"):
            issues.append("invalid_report")
    except (TypeError, ValueError, OverflowError):
        validation = {"ok": False, "issues": []}
        issues.append("invalid_report")

    overlap = interval_overlap_summary(intervals)
    elapsed = (
        max(f for _, f in intervals) - min(s for s, _ in intervals)
        if intervals else 0.0
    )
    if (not math.isfinite(elapsed) or not math.isfinite(overlap["interval_sum"])
            or not math.isfinite(overlap["union_length"])):
        issues.append("invalid_timing")
        intervals = []
        overlap = interval_overlap_summary([])
        elapsed = 0.0
    if not intervals:
        issues.append("no_complete_intervals")
    if intervals and elapsed == 0:
        issues.append("zero_elapsed_span")
    if zero:
        issues.append("zero_duration")
    ratio = overlap["interval_sum"] / elapsed if elapsed > 0 else None
    if ratio is not None and not math.isfinite(ratio):
        issues.append("invalid_timing")
        ratio = None
    complete = not any(issue not in {"zero_duration"} for issue in issues)
    return {
        "complete": complete,
        "issues": issues,
        "validation": validation,
        "record_count": len(records),
        "complete_interval_count": len(intervals),
        "missing_timing_count": missing,
        "invalid_timing_count": invalid,
        "zero_duration_count": zero,
        "worker_time_sec": overlap["interval_sum"],
        "active_time_sec": overlap["union_length"],
        "elapsed_span_sec": elapsed,
        "active_time_compression": overlap["compression_ratio"],
        "sample_work_to_elapsed_ratio": ratio,
        "work_to_elapsed_ratio": ratio if complete else None,
        "interval_overlap": overlap,
    }
