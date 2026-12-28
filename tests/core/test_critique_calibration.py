"""Offline calibrated feedback checks with scripted responses."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import EvaluationResult
from libreevolve.core.feedback import (
    CalibratedFeedbackGrader,
    FeedbackGrader,
    measure_false_rejections,
)
from libreevolve.llm.feedback_calibration import build_feedback_calibration_report
from libreevolve.problems.loader import Problem


class ScriptedGrader:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0
        self.last_call = None

    def generate(self, prompt, role):
        self.calls += 1
        item, usage = self.responses.pop(0)
        self.last_call = {"usage": usage, "cost_estimate": None}
        if isinstance(item, Exception):
            raise item
        return item, 0


@pytest.fixture
def setup(tmp_path):
    grader = FeedbackGrader.from_mapping(
        {"name": "critic", "weight": 0.5, "min_score": 0.5, "failure_retries": 1,
         "failure_policy": "discard"}, default_name="critic"
    )
    record = {"schema": "libreevolve.llm_feedback_record.v1", "name": grader.name,
              "metric": grader.metric, "score_bounds": [0.0, 1.0],
              "score_direction": "maximize", "normalized_score": 0.8}
    observations = [{"task_id": task, "seed": 0, "expected_normalized_score": 0.8,
                     "feedback_record": record} for task in ("a", "b")]
    report = build_feedback_calibration_report(
        "fixture", observations,
        artifacts=[{"kind": "raw_records", "path": "records.json", "sha256": "a" * 64, "bytes": 1}],
    )
    (tmp_path / "validate.py").write_text("def validate(path):\n    return {}\n", encoding="utf-8")
    problem = Problem(name="test", task_description="test",
                      metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}], primary_metric="score",
                      primary_bounds=(0, 1), validate_path=tmp_path / "validate.py",
                      initial_programs=[], problem_dir=tmp_path, context_files={})
    return grader, report, problem, CandidateWorkspace(files={"main.py": "pass"})


def result():
    return EvaluationResult(fitness=0.5, metrics={"score": 0.5}, is_valid=True)


def test_retry_then_grade_and_usage(setup):
    grader, report, problem, workspace = setup
    llm = ScriptedGrader([("bad", {"total_tokens": 10}), ('{"score": 0.8}', {"total_tokens": 5})])
    calibrated = CalibratedFeedbackGrader(grader, report, llm, attempt_allowance=2)
    updated = calibrated.grade(result(), workspace, problem)
    assert updated.fitness == pytest.approx(0.9)
    assert updated.metrics[grader.metric] == 0.8
    record = updated.metadata["calibrated_feedback"]
    assert record["attempt_count"] == 2
    assert [a["usage"] for a in record["attempts"]] == [{"total_tokens": 10}, {"total_tokens": 5}]
    assert all(a["cost_estimate"] is None for a in record["attempts"])
    assert calibrated.attempts_used == 2


def test_exhausted_parse_quarantines_without_score_changes(setup):
    grader, report, problem, workspace = setup
    llm = ScriptedGrader([("bad", None), ("{", None)])
    calibrated = CalibratedFeedbackGrader(grader, report, llm, attempt_allowance=2)
    original = result()
    updated = calibrated.grade(original, workspace, problem)
    assert (updated.fitness, updated.metrics, updated.is_valid) == (original.fitness, original.metrics, original.is_valid)
    record = updated.metadata["calibrated_feedback"]
    assert record["status"] == "quarantined" and record["reason"] == "invalid_json"
    assert record["attempt_count"] == 2 and record["attempts"][0]["usage"] is None
    denied = calibrated.grade(original, workspace, problem)
    assert denied.metadata["calibrated_feedback"]["reason"] == "attempt_allowance_exhausted"
    assert llm.calls == 2


def test_unmatched_and_invalid_evidence_denies_without_calls(setup):
    grader, report, problem, workspace = setup
    report["graders"][0]["metric"] = "other"
    llm = ScriptedGrader([])
    calibrated = CalibratedFeedbackGrader(grader, report, llm, attempt_allowance=1)
    output = calibrated.grade(result(), workspace, problem)
    assert output.metadata["calibrated_feedback"]["reason"] == "calibration_mismatch"
    assert llm.calls == calibrated.attempts_used == 0
    report["schema"] = "wrong"
    output = CalibratedFeedbackGrader(grader, report, llm, attempt_allowance=1).grade(result(), workspace, problem)
    assert output.metadata["calibrated_feedback"]["reason"] == "invalid_calibration"


def test_false_rejection_uses_independent_labels_and_excludes_ungraded():
    measured = measure_false_rejections([(True, {"status": "graded", "discard": True}),
                                         (True, {"status": "quarantined"}),
                                         (True, {"status": "graded", "discard": False}),
                                         (False, {"status": "graded", "discard": True})])
    assert measured == {"false_rejections": 1, "eligible_graded": 2, "eligible_ungraded": 1,
                        "false_rejection_rate": 0.5}
    assert measure_false_rejections([(True, {"status": "quarantined"})])["false_rejection_rate"] is None
    with pytest.raises(ValueError):
        measure_false_rejections([(1, {"status": "graded", "discard": True})])


def test_attempt_limit_shared_across_concurrent_calls(setup):
    grader, report, problem, workspace = setup
    llm = ScriptedGrader([('{"score": 0.8}', None)])
    calibrated = CalibratedFeedbackGrader(grader, report, llm, attempt_allowance=1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outputs = list(pool.map(lambda _: calibrated.grade(result(), workspace, problem), range(2)))
    assert sorted(o.metadata["calibrated_feedback"]["status"] for o in outputs) == ["graded", "quarantined"]
    assert llm.calls == calibrated.attempts_used == 1


def test_scripted_false_rejection_and_provider_failure(setup):
    grader, report, problem, workspace = setup
    llm = ScriptedGrader([('{"score": 0.2}', None), (RuntimeError("unavailable"), None),
                          (RuntimeError("unavailable"), None)])
    calibrated = CalibratedFeedbackGrader(grader, report, llm, attempt_allowance=3)
    rejected = calibrated.grade(result(), workspace, problem)
    assert not rejected.is_valid
    failed = calibrated.grade(result(), workspace, problem)
    assert failed.is_valid and failed.fitness == result().fitness
    assert failed.metadata["calibrated_feedback"]["reason"] == "provider_error"
    assert measure_false_rejections([(True, rejected.metadata["calibrated_feedback"]),
                                     (True, failed.metadata["calibrated_feedback"])]) == {
        "false_rejections": 1, "eligible_graded": 1, "eligible_ungraded": 1,
        "false_rejection_rate": 1.0,
    }
