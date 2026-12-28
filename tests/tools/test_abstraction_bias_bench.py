import json

import pytest

from libreevolve.problems.abstractions import ConstructorRole
from libreevolve.tools.abstraction_bias_bench import MODES, run_abstraction_bias_comparison


def model(prompt):
    return prompt


def evaluator(witness):
    return {"evaluator": "eval-v1", "valid": witness >= 0, "score": float(witness)}


def trial(mode, seed, access):
    access.model("proposal")
    access.evaluate(seed, inner=True)
    return {"witness": seed, "model_calls": 1, "evaluations": 1}


def run(callback=trial, verify=evaluator, seeds=(1, 2)):
    return run_abstraction_bias_comparison(
        seeds=seeds, task="task-v1", evaluator_identity="eval-v1",
        model_allowance=1, evaluator_allowance=2,
        trial=callback, model=model, evaluator=verify,
    )


def test_matched_trial_is_deterministic_and_maps_roles():
    report = run()
    assert report == run()
    json.dumps(report, allow_nan=False)
    assert report["schema"] == "libreevolve.abstraction_bias_report.v1"
    assert report["status"] == "comparable"
    assert [report["arms"][mode]["role"] for mode in MODES] == [r.value for r in ConstructorRole]
    for arm in report["arms"].values():
        assert arm["consumption"] == {"model_calls": 2, "inner_evaluations": 2, "outer_evaluations": 2}
        assert [x["score"] for x in arm["trials"]] == [1.0, 2.0]


def test_missing_seed_cannot_compare():
    def missing(mode, seed, access):
        if mode == MODES[0] and seed == 2:
            raise LookupError("missing fixture")
        return trial(mode, seed, access)
    report = run(missing)
    assert report["status"] == "not_comparable"
    assert "missing_trial" in report["reasons"]
    assert report["comparison"] is None


def test_hidden_extra_evaluations_are_not_accepted():
    def hidden(mode, seed, access):
        result = trial(mode, seed, access)
        result["evaluations"] += 1
        return result
    report = run(hidden)
    assert "accounting_mismatch" in report["reasons"]
    assert report["comparison"] is None


def test_changed_evaluator_identity_and_invalid_witness():
    report = run(verify=lambda w: {"evaluator": "other", "valid": True, "score": 1.0})
    assert "evaluator_identity_mismatch" in report["reasons"]
    report = run(verify=lambda w: {"evaluator": "eval-v1", "valid": False, "score": 1.0})
    assert "invalid_witness" in report["reasons"]
    assert report["comparison"] is None


def test_denied_extra_evaluation_has_no_callback_side_effect():
    seen = []
    def counted(witness):
        seen.append(witness)
        return evaluator(witness)
    def over(mode, seed, access):
        access.evaluate(seed, inner=True)
        access.evaluate(seed, inner=True)
        with pytest.raises(RuntimeError):
            access.evaluate(seed, inner=True)
        return {"witness": seed, "model_calls": 0, "evaluations": 2}
    report = run(over, counted, (1,))
    assert len(seen) == 8
    assert "budget_exceeded" in report["reasons"]


def test_invalid_inputs_do_not_run_callbacks():
    called = []
    with pytest.raises(ValueError):
        run(lambda *args: called.append(args), seeds=(1, 1))
    assert not called


def test_model_denial_and_callback_failures_are_accounted():
    calls = []
    def failing_model(prompt):
        calls.append(prompt)
        raise OSError("offline fixture failure")
    def failed(mode, seed, access):
        access.model("attempt")
    report = run_abstraction_bias_comparison(
        seeds=[1], task="task", evaluator_identity="eval-v1", model_allowance=1,
        evaluator_allowance=1, trial=failed, model=failing_model, evaluator=evaluator,
    )
    assert len(calls) == 4
    assert "trial_failed" in report["reasons"]
    assert all(arm["consumption"]["model_calls"] == 1 for arm in report["arms"].values())

    def too_many(mode, seed, access):
        access.model("one")
        with pytest.raises(RuntimeError):
            access.model("two")
        access.evaluate(seed)
        return {"witness": seed, "model_calls": 1, "evaluations": 1}
    report = run(too_many, seeds=(1,))
    assert "budget_exceeded" in report["reasons"]


def test_nonfinite_score_and_inner_identity_mismatch_fail_closed():
    report = run(verify=lambda w: {"evaluator": "eval-v1", "valid": True, "score": float("nan")})
    assert "invalid_witness" in report["reasons"]
    json.dumps(report, allow_nan=False)
    calls = iter(["other", "eval-v1"] * 4)
    report = run(verify=lambda w: {"evaluator": next(calls), "valid": True, "score": 1}, seeds=(1,))
    assert "evaluator_identity_mismatch" in report["reasons"]
    assert report["comparison"] is None
