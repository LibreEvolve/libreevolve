"""Offline call attribution for standalone feedback, not Config/evolve wiring."""

from pathlib import Path

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import EvaluationResult
from libreevolve.core.feedback import LLMFeedbackStage, build_critique_prompt
from libreevolve.llm.ensemble import LLMEnsemble
from libreevolve.problems.loader import Problem


class ScriptedBackend:
    name = "scripted"

    def __init__(self, *responses: str | Exception) -> None:
        self.responses = iter(responses)
        self.roles: list[str] = []

    def generate(self, prompt: str, role: str) -> str:
        self.roles.append(role)
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


@pytest.fixture
def problem(tmp_path: Path) -> Problem:
    return Problem(
        name="feedback",
        task_description="Return the input unchanged.",
        metrics=[{"name": "score", "primary": True, "bounds": [0, 1]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=tmp_path / "validate.py",
        initial_programs=[],
        problem_dir=tmp_path,
    )


@pytest.mark.parametrize("intervening_critique", [False, True])
def test_denied_grade_does_not_borrow_the_previous_call(
    problem: Problem, intervening_critique: bool
) -> None:
    backend = ScriptedBackend('{"score": 2}', "return value")
    ensemble = LLMEnsemble(
        [backend], role_routes={"feedback": {"backends": [0], "max_calls": 1}}
    )
    grade = LLMFeedbackStage(
        [{"name": "quality", "weight": 0.2, "bounds": [0, 4], "failure_retries": 1}],
        ensemble,
    )
    result = EvaluationResult(fitness=0.5, metrics={"score": 0.5}, is_valid=True)
    workspace = CandidateWorkspace(files={"main.py": "def solve(value): return value\n"})
    first = grade(result, workspace, problem)
    assert first.fitness == pytest.approx(0.6)
    assert first.metadata["llm_feedback"][0]["llm_call"]["id"] == ensemble.last_call["id"]

    # The previous dispatch may be the same grader on another candidate or
    # a different role entirely. Neither belongs to the denied grade.
    expected_roles = ["feedback:quality"]
    if intervening_critique:
        prompt = build_critique_prompt(problem.task_description, "return value + 1")
        ensemble.generate(prompt, role="critique")
        expected_roles.append("critique")

    denied = grade(result, workspace, problem)
    assert backend.roles == expected_roles
    assert [call["role"] for call in ensemble.call_history] == expected_roles
    assert denied.is_valid and denied.fitness == result.fitness
    assert "llm_quality" not in denied.metrics
    record = denied.metadata["llm_feedback"][0]
    assert record["exception"] == "LLMRoleCallLimitError"
    assert record["backend_idx"] is None
    assert record["llm_call"] is None


@pytest.mark.parametrize("retries", [0, 1])
def test_dispatched_grader_failure_keeps_its_own_call(problem: Problem, retries: int) -> None:
    backend = ScriptedBackend(RuntimeError("offline failure"))
    ensemble = LLMEnsemble([backend], max_calls_by_role={"feedback:*": 1})
    grade = LLMFeedbackStage([{"name": "quality", "failure_retries": retries}], ensemble)
    graded = grade(
        EvaluationResult(fitness=0.5, metrics={"score": 0.5}, is_valid=True),
        CandidateWorkspace(files={"main.py": "def solve(value): return value\n"}),
        problem,
    )
    record = graded.metadata["llm_feedback"][0]
    assert record["error"] == "llm_feedback_failed"
    assert backend.roles == ["feedback:quality"]
    if retries:
        assert record["exception"] == "LLMRoleCallLimitError"
    assert record["llm_call"]["role"] == "feedback:quality"
    assert record["llm_call"]["id"] == ensemble.last_call["id"]
