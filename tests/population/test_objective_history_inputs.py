"""Input boundary regressions for saved objective history."""

import json
from pathlib import Path

import pytest

from libreevolve.population.objective_history import (
    objective_history_snapshot,
    validate_objective_history_summary,
)
from tests.population.test_objective_history import METRICS, _programs


def assert_issue(value, code):
    result = validate_objective_history_summary(value)
    assert not result.ok
    assert not result.diagnostic_ready
    assert code in {issue.code for issue in result.issues}


def test_generated_history_and_manifest_are_valid_from_objects_and_files(tmp_path):
    history = objective_history_snapshot(_programs(), METRICS)
    for value in (history, {"runtime": {"history": history}}):
        assert validate_objective_history_summary(value).diagnostic_ready
        path = tmp_path / "summary.json"
        path.write_text(json.dumps(value), encoding="utf-8")
        assert validate_objective_history_summary(path).diagnostic_ready


def test_json_string_is_not_followed_as_another_path(tmp_path, monkeypatch):
    target = tmp_path / "valid.json"
    target.write_text(json.dumps(objective_history_snapshot(_programs(), METRICS)))
    source = tmp_path / "source.json"
    source.write_text(json.dumps(str(target)))
    original = Path.read_text
    reads = []

    def track_read(path, *args, **kwargs):
        reads.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", track_read)
    assert_issue(source, "invalid_shape")
    assert reads == [source]


@pytest.mark.parametrize("document", ["null", "true", "123", "[]"])
def test_scalar_and_array_documents_are_invalid(tmp_path, document):
    path = tmp_path / "scalar.json"
    path.write_text(document)
    assert_issue(path, "invalid_shape")


def test_nested_duplicate_names_are_invalid(tmp_path):
    history = objective_history_snapshot(_programs(), METRICS)
    data = json.dumps(history)
    data = data.replace('"speed": 0.6', '"speed": 0.6, "speed": 0.7', 1)
    assert '"speed": 0.6, "speed": 0.7' in data
    path = tmp_path / "duplicate.json"
    path.write_text(data)
    assert_issue(path, "invalid_json")


def test_invalid_utf8_is_reported(tmp_path):
    path = tmp_path / "bad.json"
    path.write_bytes(b'{"bad": "\xff"}')
    assert_issue(path, "invalid_json")


@pytest.mark.parametrize("row,field,code", [
    ("leader", "normalized_metric", "invalid_objective_metric_leaders_leaders_0_normalized_metric"),
    ("leader", "selection_score", "invalid_objective_metric_leaders_leaders_0_selection_score"),
    ("leader", "vector", "invalid_objective_metric_leaders_leaders_0_metric_value"),
    ("frontier", "selection_score", "invalid_objective_frontier_programs_0_selection_score"),
    ("frontier", "vector", "invalid_objective_frontier_programs_0_metric_value"),
    ("archive", "normalized_metric", "invalid_objective_metric_archives_archives_0_programs_0_normalized_metric"),
])
def test_huge_scores_are_invalid(tmp_path, row, field, code):
    history = objective_history_snapshot(_programs(), METRICS)
    records = {
        "leader": history["objective_metric_leaders"]["leaders"],
        "frontier": history["objective_frontier"]["programs"],
        "archive": history["objective_metric_archives"]["archives"][0]["programs"],
    }
    record = records[row][0]
    if field == "vector":
        record["normalized_metrics"]["speed"] = 10**1000
    else:
        record[field] = 10**1000
    assert_issue(history, code)
    path = tmp_path / "huge.json"
    path.write_text(json.dumps(history), encoding="utf-8")
    assert_issue(path, code)
