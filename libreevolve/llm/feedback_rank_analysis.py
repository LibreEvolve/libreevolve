"""Offline rank analysis for validated feedback calibration reports."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from libreevolve.llm.feedback_calibration import validate_feedback_calibration_report


def analyze_feedback_calibration_ranks(report: object) -> dict[str, Any]:
    """Compute deterministic grader, task, and overall MAE and Spearman rho.

    Invalid reports are rejected using the calibration report's canonical
    validator. Excluded observations are absent from the report's scored
    records and therefore never enter these statistics.
    """
    validation = validate_feedback_calibration_report(report)
    if not validation.ok:
        raise ValueError("invalid feedback calibration report")
    if isinstance(report, Mapping):
        data = report
    else:
        # The validator accepts report paths too; use its loader to avoid a
        # second, subtly different JSON parser.
        from libreevolve.llm.feedback_calibration import _load_report

        data, _ = _load_report(report)
        assert data is not None

    records = data["records"]
    grader_names = sorted(item["name"] for item in data["graders"])
    task_ids = sorted(item["task_id"] for item in data["tasks"])

    def stats(subset: list[Mapping[str, Any]]) -> dict[str, Any]:
        errors = [float(row["absolute_error"]) for row in subset]
        return {
            "record_count": len(subset),
            "mean_absolute_error": math.fsum(errors) / len(errors) if errors else None,
            "spearman_rho": _spearman(
                [float(row["expected_normalized_score"]) for row in subset],
                [float(row["observed_normalized_score"]) for row in subset],
            ),
        }

    return {
        "graders": {
            name: stats([row for row in records if row["grader"] == name])
            for name in grader_names
        },
        "tasks": {
            task: stats([row for row in records if row["task_id"] == task])
            for task in task_ids
        },
        "aggregate": stats(list(records)),
    }


def _spearman(expected: list[float], observed: list[float]) -> float | None:
    if len(expected) < 2:
        return None
    left, right = _average_ranks(expected), _average_ranks(observed)
    left_mean = math.fsum(left) / len(left)
    right_mean = math.fsum(right) / len(right)
    left_delta = [rank - left_mean for rank in left]
    right_delta = [rank - right_mean for rank in right]
    left_ss = math.fsum(value * value for value in left_delta)
    right_ss = math.fsum(value * value for value in right_delta)
    if left_ss == 0.0 or right_ss == 0.0:
        return None
    rho = math.fsum(a * b for a, b in zip(left_delta, right_delta)) / math.sqrt(left_ss * right_ss)
    return max(-1.0, min(1.0, rho))


def _average_ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=values.__getitem__)
    ranks = [0.0] * len(values)
    start = 0
    while start < len(order):
        end = start + 1
        while end < len(order) and values[order[end]] == values[order[start]]:
            end += 1
        average = (start + 1 + end) / 2.0
        for position in order[start:end]:
            ranks[position] = average
        start = end
    return ranks
