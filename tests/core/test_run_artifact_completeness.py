from __future__ import annotations

from copy import deepcopy
import json
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
from libreevolve.core.artifact_schema import (
    run_artifact_schema,
    validate_run_artifact_bundle_report,
)
from libreevolve.core.config import Config
from libreevolve.core.loop import evolve
from libreevolve.problems.loader import Problem


@pytest.fixture(scope="module")
def saved_report(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("offline")
    problem_dir = tmp_path / "problem"
    problem_dir.mkdir()
    validator = problem_dir / "validate.py"
    validator.write_text(
        "def evaluate(code):\n    return {'score': 1.0, 'is_valid': True}\n",
        encoding="utf-8",
    )
    problem = Problem(
        name="offline", task_description="Improve x.",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score", primary_bounds=(0.0, 1.0),
        validate_path=validator, initial_programs=["x=1\n"], problem_dir=problem_dir,
    )
    config = Config(max_generations=0, log_dir=str(tmp_path / "runs"), problem_name="offline")
    with patch.object(loop_module, "build_llm", side_effect=AssertionError("provider")):
        evolve(problem, config)
    manifest = json.loads((tmp_path / "runs" / "offline" / "manifest.json").read_text())
    return manifest, manifest["runtime"]["run_artifact_bundle_report"]


def test_present_streams_match_manifest_pointers(saved_report):
    manifest, report = saved_report
    schema = run_artifact_schema()
    pointers = manifest["runtime"]["artifacts"]
    assert set(report["accepted_streams"]) == {
        name for name in schema["jsonl_records"] if pointers[name]["present"]
    }
    assert set(report["quarantine_streams"]) == {
        name for name in schema["quarantine_jsonl_records"] if pointers[name]["present"]
    }
    assert report["promotion_gate"]["status"] == "passed"
    assert validate_run_artifact_bundle_report(report)["ok"] is True


@pytest.mark.parametrize(
    ("field", "values", "code"),
    [
        ("accepted_streams", ["unknown.jsonl"], "unknown_accepted_stream"),
        ("accepted_streams", ["history_invalid.jsonl"], "unknown_accepted_stream"),
        ("accepted_streams", ["history.jsonl", "history.jsonl"], "duplicate_accepted_stream"),
        ("accepted_streams", ["history.jsonl", {}], "invalid_accepted_streams"),
        ("quarantine_streams", ["unknown.jsonl"], "unknown_quarantine_stream"),
        ("quarantine_streams", ["history.jsonl"], "unknown_quarantine_stream"),
        ("quarantine_streams", ["history_invalid.jsonl", "history_invalid.jsonl"], "duplicate_quarantine_stream"),
        ("quarantine_streams", ["history_invalid.jsonl", []], "invalid_quarantine_streams"),
    ],
)
def test_bad_inventories_cannot_hide_behind_saved_gate(saved_report, field, values, code):
    _, original = saved_report
    report = deepcopy(original)
    report[field] = values
    report[field.replace("streams", "stream_count")] = len(values)
    result = validate_run_artifact_bundle_report(report)
    codes = {issue["code"] for issue in result["issues"]}
    assert result["ok"] is False
    assert code in codes
    assert "promotion_gate_passed_with_report_issues" in codes


@pytest.mark.parametrize("field", ["quarantine_stream_count", "quarantine_record_count"])
def test_false_quarantine_totals_cannot_hide_behind_saved_gate(saved_report, field):
    _, original = saved_report
    report = deepcopy(original)
    assert report["quarantine_streams"] == []
    report[field] = 1
    result = validate_run_artifact_bundle_report(report)
    codes = {issue["code"] for issue in result["issues"]}
    assert result["ok"] is False
    assert "promotion_gate_passed_with_report_issues" in codes


def test_optional_streams_and_quarantine_diagnostics_are_valid(saved_report):
    _, original = saved_report
    report = deepcopy(original)
    report["accepted_streams"] = []
    report["accepted_stream_count"] = 0
    report["quarantine_streams"] = [next(iter(run_artifact_schema()["quarantine_jsonl_records"]))]
    report["quarantine_stream_count"] = 1
    report["quarantine_record_count"] = 2
    assert validate_run_artifact_bundle_report(report)["ok"] is True


@pytest.mark.parametrize("field", ["accepted_stream_count", "quarantine_stream_count", "quarantine_record_count"])
@pytest.mark.parametrize("value", [-1, True, "1"])
def test_invalid_counts_are_reported(saved_report, field, value):
    _, original = saved_report
    report = deepcopy(original)
    report[field] = value
    result = validate_run_artifact_bundle_report(report)
    codes = {issue["code"] for issue in result["issues"]}
    assert f"invalid_{field}" in codes
    assert "promotion_gate_passed_with_report_issues" in codes


@pytest.mark.parametrize("field", ["accepted_streams", "quarantine_streams"])
def test_inventory_must_be_a_list(saved_report, field):
    _, original = saved_report
    report = deepcopy(original)
    report[field] = None
    result = validate_run_artifact_bundle_report(report)
    codes = {issue["code"] for issue in result["issues"]}
    assert f"invalid_{field}" in codes
    assert "promotion_gate_passed_with_report_issues" in codes
