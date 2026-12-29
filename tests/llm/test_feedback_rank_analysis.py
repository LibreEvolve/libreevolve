"""Offline tests for rank and error analysis of calibration reports."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from libreevolve.core.feedback import FEEDBACK_RECORD_SCHEMA
from libreevolve.llm.feedback_calibration import build_feedback_calibration_report
from libreevolve.llm.feedback_rank_analysis import analyze_feedback_calibration_ranks


def make_report(
    pairs: list[tuple[str, float, float]], *, excluded: list[tuple[str, float, float]] | None = None
) -> dict:
    observations = []
    for seed, (task_id, expected, observed) in enumerate(pairs):
        observations.append(
            {
                "task_id": task_id,
                "seed": seed,
                "expected_normalized_score": expected,
                "feedback_record": {
                    "schema": FEEDBACK_RECORD_SCHEMA,
                    "name": "style",
                    "metric": "llm_style",
                    "score_direction": "maximize",
                    "score_bounds": [0.0, 1.0],
                    "normalized_score": observed,
                    "error": None,
                },
            }
        )
    for offset, (task_id, expected, _observed) in enumerate(excluded or (), start=len(observations)):
        observations.append(
            {
                "task_id": task_id,
                "seed": offset,
                "expected_normalized_score": expected,
                "feedback_record": {
                    "schema": FEEDBACK_RECORD_SCHEMA,
                    "name": "style",
                    "metric": "llm_style",
                    "score_direction": "maximize",
                    "score_bounds": [0.0, 1.0],
                    "error": "llm_feedback_failed",
                },
            }
        )
    return build_feedback_calibration_report("rank-fixture", observations)


def test_perfect_and_inverted_rank_correlation() -> None:
    perfect = make_report([("task-a", 0.1, 0.2), ("task-a", 0.4, 0.5), ("task-a", 0.9, 0.8)])
    inverted = make_report([("task-a", 0.1, 0.9), ("task-a", 0.4, 0.6), ("task-a", 0.9, 0.1)])

    assert analyze_feedback_calibration_ranks(perfect)["aggregate"]["spearman_rho"] == pytest.approx(1.0)
    assert analyze_feedback_calibration_ranks(inverted)["aggregate"]["spearman_rho"] == pytest.approx(-1.0)


def test_ties_use_average_ranks() -> None:
    report = make_report(
        [("task-a", 0.0, 0.0), ("task-a", 0.3, 0.5), ("task-a", 0.7, 0.5), ("task-a", 1.0, 1.0)]
    )

    result = analyze_feedback_calibration_ranks(report)
    assert result["aggregate"]["spearman_rho"] == pytest.approx(0.9486832980505138)


def test_constant_ranks_and_single_observation_return_null() -> None:
    constant = make_report([("task-a", 0.5, 0.1), ("task-a", 0.5, 0.9)])
    one = make_report([("task-a", 0.5, 0.5)])

    assert analyze_feedback_calibration_ranks(constant)["aggregate"]["spearman_rho"] is None
    assert analyze_feedback_calibration_ranks(one)["aggregate"]["spearman_rho"] is None


def test_per_task_and_aggregate_mae_cover_multiple_tasks() -> None:
    report = make_report(
        [("task-a", 0.1, 0.2), ("task-a", 0.5, 0.3), ("task-b", 0.2, 0.5), ("task-b", 0.9, 0.8)]
    )

    result = analyze_feedback_calibration_ranks(report)
    assert result["tasks"]["task-a"]["record_count"] == 2
    assert result["tasks"]["task-a"]["mean_absolute_error"] == pytest.approx(0.15)
    assert result["tasks"]["task-b"]["record_count"] == 2
    assert result["tasks"]["task-b"]["mean_absolute_error"] == pytest.approx(0.2)
    assert result["aggregate"]["record_count"] == 4
    assert result["aggregate"]["mean_absolute_error"] == pytest.approx(0.175)
    assert result["graders"]["style"]["record_count"] == 4


def test_excluded_observations_do_not_affect_statistics() -> None:
    report = make_report(
        [("task-a", 0.1, 0.2), ("task-a", 0.8, 0.9)],
        excluded=[("task-a", 0.5, 0.0)],
    )

    result = analyze_feedback_calibration_ranks(report)
    assert result["aggregate"]["record_count"] == 2
    assert result["aggregate"]["mean_absolute_error"] == pytest.approx(0.1)
    assert result["aggregate"]["spearman_rho"] == pytest.approx(1.0)


def test_invalid_report_is_rejected() -> None:
    report = make_report([("task-a", 0.1, 0.2), ("task-a", 0.8, 0.9)])
    invalid = copy.deepcopy(report)
    invalid["records"][0]["absolute_error"] = 0.9

    with pytest.raises(ValueError):
        analyze_feedback_calibration_ranks(invalid)


@pytest.mark.parametrize("as_string", [False, True])
def test_report_path_is_read_once(tmp_path: Path, as_string: bool) -> None:
    path = tmp_path / "report.json"
    report = make_report([("task-a", 0.1, 0.2)])
    path.write_text(json.dumps(report), encoding="utf-8")

    with patch.object(Path, "read_text", wraps=path.read_text) as read:
        result = analyze_feedback_calibration_ranks(str(path) if as_string else path)

    read.assert_called_once()
    assert result == analyze_feedback_calibration_ranks(report)


def test_missing_report_path_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="invalid feedback calibration report"):
        analyze_feedback_calibration_ranks(tmp_path / "missing.json")
