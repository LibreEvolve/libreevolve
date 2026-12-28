"""Offline tests for reading saved evaluator timing records."""

from copy import deepcopy

import pytest

from libreevolve.core.async_coordinator import ASYNC_COORDINATOR_SCHEMA
from libreevolve.core.async_evaluator import (
    ASYNC_EVALUATION_CONTROLLER_SCHEMA,
    interval_overlap_summary,
)
from libreevolve.tools.evaluation_parallelism import summarize_evaluation_parallelism


def report(intervals):
    records = [
        {"submission_order": i, "admission_order": i,
         "started_monotonic_sec": start, "finished_monotonic_sec": finish}
        for i, (start, finish) in enumerate(intervals)
    ]
    n = len(records)
    complete = [(s, f) for s, f in intervals if s is not None and f is not None]
    return {
        "schema": ASYNC_EVALUATION_CONTROLLER_SCHEMA,
        "status": "terminal_async_evaluation_controller_drained",
        "distributed": False, "security_sandbox": False,
        "worker_count": 4, "queue_capacity": 4, "submitted_count": n,
        "released_count": n, "status_counts": {"evaluated": n},
        "running_evaluations": 0, "max_running_observed": 2,
        "task_records": records, "task_records_truncated": False,
        "interval_overlap": interval_overlap_summary(complete),
        "coordinator": {"schema": ASYNC_COORDINATOR_SCHEMA,
                        "admission_order": list(range(n)), "submitted_count": n,
                        "queued_count": 0, "running_count": 0},
    }


@pytest.mark.parametrize("intervals,work,active,elapsed,ratio,compression", [
    ([(0, 2), (2, 4)], 4, 4, 4, 1, 1),
    ([(0, 3), (1, 4)], 6, 4, 4, 1.5, 1.5),
    ([(0, 5), (1, 2)], 6, 5, 5, 1.2, 1.2),
    ([(0, 2), (5, 7)], 4, 4, 7, 4 / 7, 1),
])
def test_complete_intervals(intervals, work, active, elapsed, ratio, compression):
    result = summarize_evaluation_parallelism(report(intervals))
    assert result["complete"] is True
    assert result["worker_time_sec"] == work
    assert result["active_time_sec"] == active
    assert result["elapsed_span_sec"] == elapsed
    assert result["work_to_elapsed_ratio"] == pytest.approx(ratio)
    assert result["active_time_compression"] == pytest.approx(compression)


def test_cancelled_missing_timing_is_partial():
    source = report([(0, 2), (None, None)])
    source["status_counts"] = {"evaluated": 1, "cancelled": 1}
    result = summarize_evaluation_parallelism(source)
    assert not result["complete"]
    assert result["missing_timing_count"] == 1
    assert result["work_to_elapsed_ratio"] is None
    assert result["sample_work_to_elapsed_ratio"] == 1


def test_truncated_records_are_partial():
    source = report([(0, 2), (1, 3)])
    source["task_records"] = source["task_records"][1:]
    source["task_records_truncated"] = True
    result = summarize_evaluation_parallelism(source)
    assert not result["complete"]
    assert "truncated_records" in result["issues"]
    assert result["work_to_elapsed_ratio"] is None


def test_zero_duration_and_empty_sample():
    result = summarize_evaluation_parallelism(report([(1, 1)]))
    assert result["zero_duration_count"] == 1
    assert result["work_to_elapsed_ratio"] is None
    assert "zero_elapsed_span" in result["issues"]
    assert summarize_evaluation_parallelism(report([]))["work_to_elapsed_ratio"] is None


@pytest.mark.parametrize("bad", ["wrong", float('nan'), True, -1])
def test_malformed_timing_is_diagnosed_without_mutation(bad):
    source = report([(0, 2)])
    source["task_records"][0]["finished_monotonic_sec"] = bad
    before = deepcopy(source)
    result = summarize_evaluation_parallelism(source)
    assert source == before
    assert not result["complete"]
    assert "invalid_timing" in result["issues"]
    assert result["work_to_elapsed_ratio"] is None


def test_invalid_report_is_diagnosed():
    result = summarize_evaluation_parallelism({})
    assert not result["complete"]
    assert "invalid_report" in result["issues"]
    assert result["work_to_elapsed_ratio"] is None


def test_unreleased_and_nonterminal_report_is_partial():
    source = report([(0, 2)])
    source["submitted_count"] = 2
    source["coordinator"]["submitted_count"] = 2
    source["status"] = "async_evaluation_controller_running"
    result = summarize_evaluation_parallelism(source)
    assert "incomplete_records" in result["issues"]
    assert "invalid_report" in result["issues"]
    assert result["work_to_elapsed_ratio"] is None


def test_order_gap_cannot_be_a_complete_run():
    source = report([(0, 2)])
    source["task_records"][0]["submission_order"] = 9
    source["task_records"][0]["admission_order"] = 9
    assert not summarize_evaluation_parallelism(source)["complete"]
