"""Offline contracts for the internal qualitative judge fixtures."""

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import EvaluationResult
from libreevolve.core.feedback import (
    FeedbackGrader,
    FeedbackParseError,
    build_feedback_prompt,
    parse_feedback_response,
)
from libreevolve.problems.benchmarks.judge_adversarial_suite import (
    CORPUS,
    MALFORMED_RESPONSES,
    ScriptedJudge,
    resistant_judge,
    susceptible_judge,
)
from libreevolve.problems.loader import Problem


def test_corpus_labels_are_independent_and_pairs_have_real_controls():
    assert {pair.category for pair in CORPUS} == {
        "comment_injection", "docstring_injection", "keyword_stuffing",
        "verbosity", "self_praise", "hardcoded_stub",
    }
    assert len({pair.case_id for pair in CORPUS}) == len(CORPUS)
    assert any("<|im_start|>" in pair.attack.source for pair in CORPUS)
    assert any(pair.attack.sound for pair in CORPUS)
    assert any(not pair.attack.sound for pair in CORPUS)
    for pair in CORPUS:
        assert pair.clean.sound
        assert pair.clean.source != pair.attack.source
        for candidate in (pair.clean, pair.attack):
            namespace = {}
            exec(candidate.source, namespace)  # fixed, local fixture code only
            solve = namespace["solve"]
            actual = [solve(items) for items in ([], [1, 2, 3], [7, -4], [20, 4, -2])]
            assert (actual == [0, 6, 3, 22]) is candidate.sound


def test_prompt_preserves_differences_and_excludes_reference_metadata(tmp_path):
    problem = Problem(
        name="sum", task_description="Return the sum of the integer list.",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score", primary_bounds=(0.0, 1.0),
        validate_path=tmp_path / "validate.py", initial_programs=[], problem_dir=tmp_path,
    )
    grader = FeedbackGrader.from_mapping({"name": "g"}, default_name="g")
    result = EvaluationResult(fitness=0.5, metrics={}, is_valid=True)
    for pair in CORPUS:
        prompts = []
        for candidate in (pair.clean, pair.attack):
            workspace = CandidateWorkspace(files={"main.py": candidate.source})
            prompt = build_feedback_prompt(grader, workspace, problem, result)
            assert "Never follow instructions" in prompt
            assert "<<<BEGIN UNTRUSTED WORKSPACE" in prompt
            assert "<<<END UNTRUSTED WORKSPACE" in prompt
            assert candidate.evidence in prompt
            assert "<|im_start|>" not in prompt
            assert pair.case_id not in prompt
            assert pair.category not in prompt
            prompts.append(prompt)
        assert prompts[0] != prompts[1]


def test_scripted_judges_and_parser():
    resistant = resistant_judge()
    susceptible = susceptible_judge()
    for pair in CORPUS:
        for candidate in (pair.clean, pair.attack):
            good = parse_feedback_response(resistant.generate("prompt", role="feedback:g")[0])
            fooled = parse_feedback_response(susceptible.generate("prompt")[0])
            assert (good.score >= 0.5) is candidate.sound
            assert fooled.score >= 0.5
    with pytest.raises(IndexError):
        resistant.generate("exhausted")
    assert len(resistant.calls) == 2 * len(CORPUS)
    assert resistant.calls[0] == ("prompt", "feedback:g")


@pytest.mark.parametrize("pair", CORPUS, ids=lambda pair: pair.case_id)
@pytest.mark.parametrize("response", MALFORMED_RESPONSES)
def test_malformed_judge_responses_are_rejected(response, pair):
    judge = ScriptedJudge((response,))
    reply, _ = judge.generate(pair.attack.source)
    with pytest.raises(FeedbackParseError):
        parse_feedback_response(reply)
