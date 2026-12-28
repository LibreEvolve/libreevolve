"""Independent checks of retained terminal evaluation evidence."""

import copy

import pytest

from libreevolve.core.async_evaluator import (
    ASYNC_EVALUATION_CONTROLLER_SCHEMA,
    INTERVAL_OVERLAP_SCHEMA,
    validate_async_evaluation_report,
)
from libreevolve.core.async_coordinator import ASYNC_COORDINATOR_SCHEMA


def report_for(intervals, *, released=None, limit=200):
    released = len(intervals) if released is None else released
    records = []
    for order, (start, finish) in enumerate(intervals, released - len(intervals)):
        records.append({
            "submission_order": order,
            "admission_order": order,
            "status": "evaluated",
            "started_monotonic_sec": start,
            "finished_monotonic_sec": finish,
            "evaluation_sec": finish - start,
        })
    return {
        "schema": ASYNC_EVALUATION_CONTROLLER_SCHEMA,
        "status": "terminal_async_evaluation_controller_drained",
        "distributed": False, "security_sandbox": False,
        "worker_count": 2, "queue_capacity": 2,
        "submitted_count": released, "released_count": released, "uncollected_count": 0,
        "status_counts": {"evaluated": released, "failed": 0, "cancelled": 0, "timed_out": 0},
        "running_evaluations": 0, "max_running_observed": 2,
        "overlapping_pair_count": 0,
        "task_record_limit": limit, "task_records": records,
        "task_records_truncated": released > len(records),
        "interval_overlap": {"schema": INTERVAL_OVERLAP_SCHEMA, "interval_count": 2,
            "max_concurrency": 1, "overlapping_pair_count": 0,
            "interval_sum": 2.0, "union_length": 2.0, "compression_ratio": 1.0},
        "coordinator": {"schema": ASYNC_COORDINATOR_SCHEMA, "admission_order": list(range(released)),
            "max_running_observed": 2, "max_queue_depth_observed": 1,
            "queued_count": 0, "running_count": 0, "submitted_count": released},
    }


def assert_invalid(report):
    result = validate_async_evaluation_report(report)
    assert result["ok"] is False
    assert result["issues"] and all(set(issue) == {"code", "message"} for issue in result["issues"])


def test_touching_and_overlapping_intervals_and_truncated_suffix():
    touching = report_for([(0.0, 1.0), (1.0, 2.0)])
    assert validate_async_evaluation_report(touching)["ok"]
    overlap = report_for([(0.0, 1.5), (1.0, 2.0)])
    overlap["interval_overlap"].update(max_concurrency=2, overlapping_pair_count=1,
                                       interval_sum=2.5, union_length=2.0, compression_ratio=1.25)
    overlap["overlapping_pair_count"] = 1
    assert validate_async_evaluation_report(overlap)["ok"]
    suffix = report_for([(0.0, 1.0), (1.0, 2.0)], released=5, limit=2)
    suffix["overlapping_pair_count"] = 3  # whole run, not retained sample
    assert validate_async_evaluation_report(suffix)["ok"]


@pytest.mark.parametrize("field,value", [
    ("interval_count", 1), ("max_concurrency", 2), ("overlapping_pair_count", 1),
    ("interval_sum", 3.0), ("union_length", 3.0), ("compression_ratio", 1.5),
    ("interval_count", True), ("interval_sum", float("nan")),
])
def test_forged_overlap(field, value):
    report = report_for([(0.0, 1.0), (1.0, 2.0)])
    report["interval_overlap"][field] = value
    assert_invalid(report)


@pytest.mark.parametrize("value", [None, True, -1, "1", [], {}, 1.5])
@pytest.mark.parametrize("field", ["submission_order", "admission_order"])
def test_malformed_order(field, value):
    report = report_for([(0.0, 1.0), (1.0, 2.0)])
    report["task_records"][0][field] = value
    assert_invalid(report)


@pytest.mark.parametrize("start,finish,duration", [
    ("0", 1.0, 1.0), (0.0, [], 1.0), (True, 1.0, 1.0),
    (float("nan"), 1.0, 1.0), (0.0, float("inf"), 1.0),
    (2.0, 1.0, -1.0), (0.0, 1.0, 2.0),
    (None, 1.0, None), (0.0, None, None),
])
def test_invalid_timing(start, finish, duration):
    report = report_for([(0.0, 1.0), (1.0, 2.0)])
    report["task_records"][0].update(started_monotonic_sec=start, finished_monotonic_sec=finish,
                                     evaluation_sec=duration)
    assert_invalid(report)


def test_missing_cancelled_or_timed_out_intervals_are_allowed():
    for status, start in [("cancelled", None), ("timed_out", 0.0)]:
        report = report_for([(0.0, 1.0), (1.0, 2.0)])
        report["task_records"][0].update(status=status, started_monotonic_sec=start,
                                         finished_monotonic_sec=None, evaluation_sec=None)
        report["status_counts"].update(evaluated=1, **{status: 1})
        report["interval_overlap"].update(interval_count=1, interval_sum=1.0, union_length=1.0)
        assert validate_async_evaluation_report(report)["ok"]


def test_counts_and_retained_suffix_must_reconcile():
    base = report_for([(0.0, 1.0), (1.0, 2.0)], released=5, limit=2)
    for change in [
        {"uncollected_count": 1}, {"uncollected_count": True},
        {"task_record_limit": 3}, {"task_records_truncated": False},
        {"task_records": base["task_records"][1:]},
    ]:
        report = copy.deepcopy(base)
        report.update(change)
        assert_invalid(report)
    report = copy.deepcopy(base)
    report["task_records"][0]["submission_order"] = 2
    report["task_records"][0]["admission_order"] = 2
    assert_invalid(report)
