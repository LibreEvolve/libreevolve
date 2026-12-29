"""Offline tests for LLM feedback-grader calibration reports.

Feedback records come from the real ``apply_llm_feedback`` stage (#244)
driven by a scripted fake LLM; sockets are blocked for the whole module.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import socket
from collections.abc import Callable
from pathlib import Path

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import EvaluationResult, EvaluationStageResult
from libreevolve.core.feedback import FEEDBACK_RECORD_SCHEMA, apply_llm_feedback
from libreevolve.llm.feedback_calibration import (
    LLM_FEEDBACK_CALIBRATION_ARTIFACT_INVENTORY_SCHEMA,
    LLM_FEEDBACK_CALIBRATION_SCHEMA,
    FeedbackCalibrationError,
    build_feedback_calibration_report,
    feedback_calibration_artifact_inventory,
    render_feedback_calibration_summary,
    validate_feedback_calibration_report,
)
from libreevolve.problems.loader import Problem

SYNTHETIC_OPENAI_KEY = "sk-proj-FAKEcalibrationFIXTURE0123456789"  # pragma: allowlist secret
SYNTHETIC_ANTHROPIC_KEY = "sk-ant-FAKEcalibrationFIXTURE0123456789"  # pragma: allowlist secret
FEEDBACK_TEXT = "fixture critique text that must stay out of reports"


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("network access is blocked in calibration tests")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


class ScriptedLLM:
    def __init__(self, responses: list[object]) -> None:
        self.responses = list(responses)

    def generate(self, prompt: str, role: str = "mutation") -> tuple[str, int]:
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item, 0  # type: ignore[return-value]


@pytest.fixture
def problem(tmp_path: Path) -> Problem:
    (tmp_path / "validate.py").write_text("def validate(path):\n    return {}\n", encoding="utf-8")
    return Problem(
        name="calibration_fixture",
        task_description="Pack fictional items into bins.",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=tmp_path / "validate.py",
        initial_programs=[],
        problem_dir=tmp_path,
    )


def feedback_record(problem: Problem, response: object, grader: dict | None = None) -> dict:
    result = EvaluationResult(
        fitness=0.5,
        metrics={"score": 0.5},
        is_valid=True,
        stages=[EvaluationStageResult(name="stage_0", passed=True, score=0.5)],
    )
    updated = apply_llm_feedback(
        result,
        CandidateWorkspace(files={"main.py": "def solve(items):\n    return [items]\n"}),
        problem,
        [grader or {"name": "style", "bounds": [0, 10]}],
        ScriptedLLM([response]),
    )
    return updated.metadata["llm_feedback"][0]


def score_reply(score: float) -> str:
    return json.dumps({"score": score, "feedback": FEEDBACK_TEXT})


@pytest.fixture
def artifact(tmp_path: Path) -> dict:
    root = tmp_path / "artifacts"
    (root / "calibration").mkdir(parents=True)
    data = b'{"fixture": true}\n'
    (root / "calibration" / "records.json").write_bytes(data)
    return {
        "kind": "raw_records",
        "path": "calibration/records.json",
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
    }


@pytest.fixture
def observations(problem: Problem) -> list[dict]:
    return [
        {
            "task_id": "pack-small",
            "seed": 0,
            "expected_normalized_score": 0.8,
            "feedback_record": feedback_record(problem, score_reply(7.0)),
        },
        {
            "task_id": "pack-large",
            "seed": 1,
            "expected_normalized_score": 0.5,
            "feedback_record": feedback_record(problem, score_reply(6.0)),
        },
        {
            "task_id": "pack-large",
            "seed": 2,
            "expected_normalized_score": 0.4,
            "feedback_record": feedback_record(
                problem, RuntimeError(f"provider refused {SYNTHETIC_OPENAI_KEY}")
            ),
        },
    ]


@pytest.fixture
def report(observations: list[dict], artifact: dict) -> dict:
    return build_feedback_calibration_report("cal-fixture-1", observations, artifacts=[artifact])


def rehash_summaries(report: dict) -> dict:
    from libreevolve.llm.feedback_calibration import _grader_summaries

    names = [grader["name"] for grader in report["graders"]]
    report["grader_summaries"] = _grader_summaries(names, report["records"])
    return report


def codes(report: object) -> set[str]:
    return {issue.code for issue in validate_feedback_calibration_report(report).issues}


# ---------------------------------------------------------------------------
# Building from feedback records
# ---------------------------------------------------------------------------


def test_feedback_records_are_the_calibration_input(observations: list[dict]) -> None:
    record = observations[0]["feedback_record"]
    assert record["schema"] == FEEDBACK_RECORD_SCHEMA
    assert record["normalized_score"] == pytest.approx(0.7)
    assert observations[2]["feedback_record"]["error"] == "llm_feedback_failed"


def test_report_is_ready_and_validates(report: dict) -> None:
    validation = validate_feedback_calibration_report(report)
    assert validation.issues == ()
    assert validation.ok and validation.calibration_ready
    assert report["calibration_ready"] is True
    assert report["schema"] == LLM_FEEDBACK_CALIBRATION_SCHEMA
    assert (validation.grader_count, validation.task_count) == (1, 2)
    assert (validation.record_count, validation.excluded_record_count) == (2, 1)


def test_errors_and_summary_statistics(report: dict) -> None:
    errors = [record["absolute_error"] for record in report["records"]]
    assert errors == pytest.approx([0.1, 0.1])
    (summary,) = report["grader_summaries"]
    assert summary["grader"] == "style"
    assert summary["record_count"] == 2
    assert summary["mean_absolute_error"] == pytest.approx(0.1)
    assert summary["max_absolute_error"] == pytest.approx(0.1)
    assert report["graders"] == [
        {"name": "style", "metric": "llm_style", "direction": "maximize", "score_bounds": [0.0, 10.0]}
    ]


def test_failed_grades_are_excluded_with_reason(report: dict) -> None:
    assert report["excluded_records"] == [
        {"grader": "style", "task_id": "pack-large", "seed": 2, "reason": "llm_feedback_failed"}
    ]


def test_report_carries_no_feedback_text_or_secrets(report: dict) -> None:
    dumped = json.dumps(report)
    assert FEEDBACK_TEXT not in dumped
    assert SYNTHETIC_OPENAI_KEY not in dumped
    assert "raw_response" not in dumped
    assert "prompt" not in dumped


def test_minimize_direction_uses_normalized_score(problem: Problem, artifact: dict) -> None:
    grader = {"name": "risk", "bounds": [0, 10], "direction": "minimize"}
    observations = [
        {
            "task_id": task,
            "seed": 0,
            "expected_normalized_score": 0.9,
            "feedback_record": feedback_record(problem, score_reply(1.0), grader),
        }
        for task in ("a", "b")
    ]
    report = build_feedback_calibration_report("cal-min", observations, artifacts=[artifact])
    assert report["records"][0]["observed_normalized_score"] == pytest.approx(0.9)
    assert report["records"][0]["absolute_error"] == pytest.approx(0.0)
    assert validate_feedback_calibration_report(report).calibration_ready


def test_single_task_report_is_valid_but_not_ready(observations: list[dict], artifact: dict) -> None:
    report = build_feedback_calibration_report("cal-one", observations[:1], artifacts=[artifact])
    validation = validate_feedback_calibration_report(report)
    assert validation.ok and not validation.calibration_ready
    report["calibration_ready"] = True
    assert "insufficient_ready_tasks" in codes(report)


def test_report_without_artifacts_is_not_ready(observations: list[dict]) -> None:
    report = build_feedback_calibration_report("cal-none", observations)
    assert report["calibration_ready"] is False
    report["calibration_ready"] = True
    assert "missing_ready_artifacts" in codes(report)


def test_excluded_grade_does_not_supply_coverage(observations: list[dict], artifact: dict) -> None:
    report = build_feedback_calibration_report(
        "cal-excluded", [observations[0], observations[2]], artifacts=[artifact]
    )
    assert report["calibration_ready"] is False
    validation = validate_feedback_calibration_report(report)
    assert not validation.ok and not validation.calibration_ready
    assert (validation.grader_count, validation.task_count) == (1, 2)
    assert (validation.record_count, validation.excluded_record_count) == (1, 1)
    assert "missing_grader_task_coverage" in {issue.code for issue in validation.issues}


def test_grader_definition_must_not_change(problem: Problem, observations: list[dict]) -> None:
    changed = feedback_record(problem, score_reply(0.5), {"name": "style", "bounds": [0, 1]})
    observations.append(
        {"task_id": "pack-small", "seed": 9, "expected_normalized_score": 0.5, "feedback_record": changed}
    )
    with pytest.raises(FeedbackCalibrationError, match="changed"):
        build_feedback_calibration_report("cal-x", observations)


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda o: o.__setitem__("seed", -1), "seed"),
        (lambda o: o.__setitem__("task_id", "../escape"), "task_id"),
        (lambda o: o.__setitem__("expected_normalized_score", 1.5), "expected_normalized_score"),
        (lambda o: o["feedback_record"].__setitem__("schema", "other.v1"), "schema"),
        (lambda o: o["feedback_record"].__setitem__("normalized_score", float("nan")), "normalized_score"),
        (lambda o: o["feedback_record"].__setitem__("score_bounds", [1, 1]), "score_bounds"),
    ],
)
def test_build_rejects_bad_observations(observations: list[dict], mutate, match: str) -> None:
    mutate(observations[0])
    with pytest.raises(FeedbackCalibrationError, match=match):
        build_feedback_calibration_report("cal-bad", observations)


@pytest.mark.parametrize(
    ("in_feedback", "field", "value"),
    [
        (False, "task_id", []),
        (True, "name", []),
        pytest.param(False, "expected_normalized_score", 10**400, id="expected-score"),
        pytest.param(True, "normalized_score", 10**400, id="observed-score"),
        pytest.param(True, "score_bounds", [0, 10**400], id="upper-bound"),
        pytest.param(True, "score_bounds", [-(10**400), 0], id="lower-bound"),
    ],
)
def test_build_rejects_malformed_ids_and_oversized_numbers(
    observations: list[dict], in_feedback: bool, field: str, value: object
) -> None:
    observation = observations[0]
    row = observation["feedback_record"] if in_feedback else observation
    row[field] = value
    with pytest.raises(FeedbackCalibrationError, match=rf"\.{field} must be"):
        build_feedback_calibration_report("cal-bad", observations)


def test_build_rejects_unsafe_artifacts(observations: list[dict], artifact: dict) -> None:
    artifact["path"] = "../outside.json"
    with pytest.raises(FeedbackCalibrationError, match="path"):
        build_feedback_calibration_report("cal-bad", observations, artifacts=[artifact])


@pytest.mark.parametrize("secret", [SYNTHETIC_OPENAI_KEY, SYNTHETIC_ANTHROPIC_KEY])
def test_build_rejects_secret_artifact_paths(observations: list[dict], artifact: dict, secret: str) -> None:
    artifact["path"] = f"calibration/{secret}.json"
    with pytest.raises(FeedbackCalibrationError) as excinfo:
        build_feedback_calibration_report("cal-bad", observations, artifacts=[artifact])
    assert secret not in str(excinfo.value)


# ---------------------------------------------------------------------------
# Strict validation
# ---------------------------------------------------------------------------


def test_report_round_trips_through_json_file(report: dict, tmp_path: Path) -> None:
    path = tmp_path / "calibration.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    validation = validate_feedback_calibration_report(path)
    assert validation.calibration_ready
    assert validation == validate_feedback_calibration_report(report)


@pytest.fixture(params=["mapping", "json"])
def report_input(request: pytest.FixtureRequest, tmp_path: Path) -> Callable[[dict], dict | Path]:
    def as_input(report: dict) -> dict | Path:
        if request.param == "mapping":
            return report
        path = tmp_path / "calibration.json"
        path.write_text(json.dumps(report), encoding="utf-8")
        return path

    return as_input


@pytest.mark.parametrize("field", ["graders", "tasks", "records"])
@pytest.mark.parametrize("value", [42, {"wrong": "shape"}])
def test_malformed_top_level_lists(
    report: dict, report_input: Callable[[dict], dict | Path], field: str, value: object
) -> None:
    report[field] = value
    assert f"invalid_{field}" in codes(report_input(report))


@pytest.mark.parametrize(
    ("collection", "field", "code"),
    [
        ("graders", "name", "invalid_grader_name"),
        ("tasks", "task_id", "invalid_task_id"),
        ("records", "grader", "invalid_record_grader"),
        ("records", "task_id", "invalid_record_task_id"),
        ("excluded_records", "grader", "invalid_record_grader"),
        ("excluded_records", "task_id", "invalid_record_task_id"),
    ],
)
def test_unhashable_identifiers(
    report: dict, report_input: Callable[[dict], dict | Path], collection: str, field: str, code: str
) -> None:
    report[collection][0][field] = []
    validation = validate_feedback_calibration_report(report_input(report))
    assert not validation.ok and not validation.calibration_ready
    assert code in {issue.code for issue in validation.issues}


@pytest.mark.parametrize(
    ("collection", "field", "value", "code"),
    [
        ("graders", "score_bounds", [0, 10**400], "invalid_grader_score_bounds"),
        ("graders", "score_bounds", [-(10**400), 0], "invalid_grader_score_bounds"),
        ("records", "expected_normalized_score", 10**400, "invalid_expected_normalized_score"),
        ("records", "observed_normalized_score", 10**400, "invalid_observed_normalized_score"),
        ("records", "absolute_error", 10**400, "invalid_absolute_error"),
        ("grader_summaries", "mean_absolute_error", 10**400, "grader_summaries_mismatch"),
        ("grader_summaries", "max_absolute_error", 10**400, "grader_summaries_mismatch"),
    ],
    ids=["upper-bound", "lower-bound", "expected-score", "observed-score", "error", "mean", "max"],
)
def test_oversized_scores_and_bounds(
    report: dict,
    report_input: Callable[[dict], dict | Path],
    collection: str,
    field: str,
    value: object,
    code: str,
) -> None:
    report[collection][0][field] = value
    validation = validate_feedback_calibration_report(report_input(report))
    assert not validation.ok and not validation.calibration_ready
    found = {issue.code for issue in validation.issues}
    assert code in found
    if collection == "records":
        assert validation.record_count == 1
        assert {"missing_grader_task_coverage", "missing_ready_coverage"} <= found


def test_unknown_and_missing_fields(report: dict) -> None:
    report["extra"] = True
    del report["records"][0]["seed"]
    found = codes(report)
    assert {"unknown_report_fields", "missing_record_fields", "invalid_record_seed"} <= found


def test_absolute_error_must_match(report: dict) -> None:
    report["records"][0]["absolute_error"] = 0.5
    found = codes(report)
    assert {"absolute_error_mismatch", "missing_grader_task_coverage"} <= found


def test_summaries_must_be_recomputable(report: dict) -> None:
    report["grader_summaries"][0]["mean_absolute_error"] = 0.0
    assert "grader_summaries_mismatch" in codes(report)


def test_records_must_reference_declared_graders_and_tasks(report: dict) -> None:
    report["records"][0]["grader"] = "ghost"
    report["excluded_records"][0]["task_id"] = "ghost-task"
    rehash_summaries(report)
    found = codes(report)
    assert {"unknown_record_grader", "unknown_record_task", "missing_grader_task_coverage"} <= found


def test_ready_flag_is_rechecked(report: dict) -> None:
    report["records"] = [report["records"][0]]
    rehash_summaries(report)
    found = codes(report)
    assert "missing_grader_task_coverage" in found
    assert "missing_ready_coverage" in found


@pytest.mark.parametrize(
    "path",
    ["../x.json", "/abs/x.json", "a\\b.json", "C:/x.json", "a/./b.json", "a//b.json", ""],
)
def test_unsafe_artifact_paths_are_rejected(report: dict, path: str) -> None:
    report["artifacts"][0]["path"] = path
    assert "invalid_artifact_path" in codes(report)


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("kind", "spreadsheet", "invalid_artifact_kind"),
        ("sha256", "ABC", "invalid_artifact_sha256"),
        ("bytes", 0, "invalid_artifact_bytes"),
        ("bytes", True, "invalid_artifact_bytes"),
    ],
)
def test_artifact_fields_are_strict(report: dict, field: str, value: object, code: str) -> None:
    report["artifacts"][0][field] = value
    assert code in codes(report)


@pytest.mark.parametrize("key", ["api_key", "headers", "raw_prompt", "Authorization"])
def test_forbidden_keys_are_rejected(report: dict, key: str) -> None:
    report["graders"][0][key] = "fixture-value"
    validation = validate_feedback_calibration_report(report)
    assert "sensitive_forbidden_key" in {issue.code for issue in validation.issues}
    assert all("fixture-value" not in issue.message for issue in validation.issues)


@pytest.mark.parametrize("secret", [SYNTHETIC_OPENAI_KEY, SYNTHETIC_ANTHROPIC_KEY])
def test_secret_patterns_are_rejected_without_echo(report: dict, secret: str) -> None:
    report["artifacts"][0]["path"] = f"calibration/{secret}.json"
    validation = validate_feedback_calibration_report(report)
    assert "sensitive_secret_pattern" in {issue.code for issue in validation.issues}
    assert all(secret not in issue.message for issue in validation.issues)
    assert secret not in render_feedback_calibration_summary(report)


def test_internal_hostnames_are_rejected(report: dict) -> None:
    report["artifacts"][0]["path"] = "gpu01.corp.internal/records.json"
    assert "sensitive_internal_hostname" in codes(report)


def test_invalid_inputs(tmp_path: Path) -> None:
    assert codes(tmp_path / "missing.json") == {"read_error"}
    bad = tmp_path / "bad.json"
    bad.write_text("[", encoding="utf-8")
    assert codes(bad) == {"invalid_json"}
    assert codes(["not", "an", "object"]) == {"invalid_shape"}


def test_render_summary(report: dict) -> None:
    text = render_feedback_calibration_summary(report)
    assert "| calibration_ready | yes |" in text
    assert "| style | 2 | 0.1000 | 0.1000 |" in text
    broken = copy.deepcopy(report)
    broken["schema"] = "other"
    assert "invalid_schema" in render_feedback_calibration_summary(broken)


# ---------------------------------------------------------------------------
# Artifact inventory
# ---------------------------------------------------------------------------


def test_inventory_verifies_artifacts(report: dict, tmp_path: Path) -> None:
    inventory = feedback_calibration_artifact_inventory(report, tmp_path / "artifacts")
    assert inventory["schema"] == LLM_FEEDBACK_CALIBRATION_ARTIFACT_INVENTORY_SCHEMA
    assert inventory["ok"] is True
    assert inventory["verified_count"] == 1
    assert str(tmp_path) not in json.dumps(inventory)


def test_inventory_detects_missing_and_changed_files(report: dict, tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    (root / "calibration" / "records.json").write_bytes(b"changed")
    changed = feedback_calibration_artifact_inventory(report, root)
    assert changed["ok"] is False and changed["mismatch_count"] == 1
    assert changed["artifacts"][0]["issues"] == ["artifact_hash_mismatch", "artifact_bytes_mismatch"]
    (root / "calibration" / "records.json").unlink()
    missing = feedback_calibration_artifact_inventory(report, root)
    assert missing["missing_count"] == 1


def test_inventory_refuses_unsafe_paths(report: dict, tmp_path: Path) -> None:
    report["artifacts"][0]["path"] = "../escape.json"
    inventory = feedback_calibration_artifact_inventory(report, tmp_path / "artifacts")
    assert inventory["invalid_count"] == 1
    assert inventory["artifacts"][0]["status"] == "unsafe_path"
    assert inventory["artifacts"][0]["path"] == ""


def test_inventory_refuses_symlinks(report: dict, tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "records.json").write_bytes((root / "calibration" / "records.json").read_bytes())
    (root / "calibration" / "records.json").unlink()
    (root / "calibration").rmdir()
    try:
        os.symlink(outside, root / "calibration", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this platform")
    inventory = feedback_calibration_artifact_inventory(report, root)
    assert inventory["ok"] is False
    assert inventory["artifacts"][0]["issues"] == ["artifact_path_symlink"]


def test_inventory_of_unreadable_report(tmp_path: Path) -> None:
    inventory = feedback_calibration_artifact_inventory(tmp_path / "missing.json", tmp_path)
    assert inventory["ok"] is False
    assert inventory["issues"][0]["code"] == "read_error"
