import json
from collections import ChainMap
from types import MappingProxyType

import numpy as np
import pytest

from libreevolve.problems.abstractions import ConstructorRole
from libreevolve.tools.abstraction_bias_bench import MODES, run_abstraction_bias_comparison


def model(prompt):
    return prompt


def evaluator(witness):
    return {"evaluator": "eval-v1", "valid": witness >= 0, "score": float(witness)}


def trial(mode, seed, access):
    access.model("proposal")
    access.evaluate(seed)
    return {"witness": seed, "model_calls": 1, "evaluations": 1}


def run(callback=trial, verify=evaluator, seeds=(1, 2)):
    return run_abstraction_bias_comparison(
        seeds=seeds, task="task-v1", evaluator_identity="eval-v1",
        model_allowance=1, evaluator_allowance=2,
        trial=callback, model=model, evaluator=verify,
    )


def test_matched_trial_is_deterministic_and_maps_roles():
    def read_only(mode, seed, access):
        return MappingProxyType(trial(mode, seed, access))

    report = run()
    assert report == run()
    assert report == run(read_only)
    assert report == run(verify=lambda w: MappingProxyType(evaluator(w)))
    json.dumps(report, allow_nan=False)
    assert report["schema"] == "libreevolve.abstraction_bias_report.v1"
    assert report["status"] == "comparable"
    assert [report["arms"][mode]["role"] for mode in MODES] == [r.value for r in ConstructorRole]
    for arm in report["arms"].values():
        assert arm["consumption"] == {"model_calls": 2, "inner_evaluations": 2, "outer_evaluations": 2}
        assert [x["score"] for x in arm["trials"]] == [1.0, 2.0]


def test_trial_fields_are_read_once():
    class SingleRead(dict):
        def __getitem__(self, key):
            return self.pop(key)

        def get(self, key, default=None):
            return self.pop(key, default)

    def callback(mode, seed, access):
        return SingleRead(trial(mode, seed, access))

    assert run(callback) == run()


def test_missing_seed_cannot_compare():
    def missing(mode, seed, access):
        if mode == MODES[0] and seed == 2:
            raise LookupError("missing fixture")
        return trial(mode, seed, access)
    report = run(missing)
    assert report["status"] == "not_comparable"
    assert "missing_trial" in report["reasons"]
    assert report["comparison"] is None


@pytest.mark.parametrize("declaration", [
    {"model_calls": 1, "evaluations": 0},
    {"model_calls": 1, "evaluations": 2},
    {"model_calls": 0, "evaluations": 1},
    {"model_calls": 1},
    {"model_calls": 1, "evaluations": True},
    {"model_calls": 1, "evaluations": 1, "extra": 0},
])
def test_hidden_extra_evaluations_are_not_accepted(declaration):
    def hidden(mode, seed, access):
        trial(mode, seed, access)
        return {"witness": seed + 10, **declaration}

    report = run(hidden)
    assert report["reasons"] == ["accounting_mismatch"]
    assert report["comparison"] is None
    for arm in report["arms"].values():
        assert [record["score"] for record in arm["trials"]] == [11.0, 12.0]
        for record in arm["trials"]:
            assert record["consumption"]["outer_evaluations"] == 1
            assert record["reasons"] == ["accounting_mismatch"]


def test_invalid_witness_and_wrong_counts_are_both_reported():
    def hidden(mode, seed, access):
        trial(mode, seed, access)
        return {"witness": -1, "model_calls": 1, "evaluations": 0}

    report = run(hidden, seeds=(1,))
    assert report["comparison"] is None
    for arm in report["arms"].values():
        record = arm["trials"][0]
        assert record["reasons"] == ["accounting_mismatch", "invalid_witness"]
        assert record["consumption"]["outer_evaluations"] == 1
        assert record["score"] is None


@pytest.mark.parametrize("field", ["model_calls", "evaluations"])
@pytest.mark.parametrize("error", [ValueError, LookupError])
@pytest.mark.parametrize("witness", [7, -1])
def test_unreadable_count_does_not_discard_witness(field, error, witness):
    class BrokenCount(dict):
        def __getitem__(self, key):
            if key == field:
                raise error("unreadable count")
            return super().__getitem__(key)

    def callback(mode, seed, access):
        trial(mode, seed, access)
        return BrokenCount(witness=witness, model_calls=1, evaluations=1)

    report = run(callback, seeds=(1,))
    assert report["status"] == "not_comparable"
    assert report["comparison"] is None
    for arm in report["arms"].values():
        record = arm["trials"][0]
        assert "accounting_mismatch" in record["reasons"]
        assert ("invalid_witness" in record["reasons"]) == (witness < 0)
        assert record["consumption"]["outer_evaluations"] == 1
        assert record["score"] == (float(witness) if witness >= 0 else None)


@pytest.mark.parametrize("witness, inner, score, reasons", [
    (7, 1, 7.0, ["accounting_mismatch"]),
    (-1, 1, None, ["accounting_mismatch", "invalid_witness"]),
    (7, 2, None, ["accounting_mismatch", "budget_exceeded", "trial_failed"]),
])
def test_unreadable_keys_do_not_discard_witness(witness, inner, score, reasons):
    reads = []

    class Witness(dict):
        def __getitem__(self, key):
            if key == "witness":
                reads.append(key)
            return super().__getitem__(key)

    class LazyCounts(dict):
        def __iter__(self):
            raise ValueError("cannot enumerate counts")

    def callback(mode, seed, access):
        access.model("proposal")
        for _ in range(inner):
            access.evaluate(seed)
        return ChainMap(Witness(witness=witness), LazyCounts(model_calls=1, evaluations=inner))

    report = run(callback, seeds=(1,))
    assert report["status"] == "not_comparable"
    assert report["comparison"] is None
    assert reads == ["witness"] * len(MODES)
    for arm in report["arms"].values():
        record = arm["trials"][0]
        assert record["reasons"] == reasons
        assert record["consumption"]["outer_evaluations"] == 2 - inner
        assert record["score"] == score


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
        access.evaluate(seed)
        access.evaluate(seed)
        with pytest.raises(RuntimeError):
            access.evaluate(seed)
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


def test_verification_reports_the_same_fields_that_were_validated():
    class DivergentResponse(dict):
        def __init__(self, *args):
            super().__init__(*args)
            self.reads = set()

        def get(self, key, default=None):
            assert key not in self.reads
            self.reads.add(key)
            return super().get(key, default)

        def __getitem__(self, key):
            if key == "score":
                return float("nan")
            return super().__getitem__(key)

    inner_scores = []

    def callback(mode, seed, access):
        access.model("proposal")
        inner_scores.append(access.evaluate(seed)["score"])
        return {"witness": seed, "model_calls": 1, "evaluations": 1}

    report = run(callback, verify=lambda w: DivergentResponse(evaluator(w)), seeds=(1,))
    assert inner_scores == [1.0] * len(MODES)
    assert report["status"] == "comparable"
    for mode in MODES:
        assert report["arms"][mode]["trials"][0]["score"] == 1.0
        assert report["comparison"][mode] == [1.0]
    json.dumps(report, allow_nan=False)


@pytest.mark.parametrize("meter", ["model", "evaluate"])
@pytest.mark.parametrize("error, reason", [(LookupError, "missing_trial"), (OSError, "trial_failed")])
def test_caught_fixture_failure_prevents_comparison(meter, error, reason):
    def fixture_model(prompt):
        if meter == "model" and prompt == "missing":
            raise error("fixture failure")
        return prompt

    def fixture_evaluator(witness):
        if meter == "evaluate" and witness == -1:
            raise error("fixture failure")
        return evaluator(witness)

    def fallback(mode, seed, access):
        try:
            access.model("missing" if mode == MODES[0] and meter == "model" else "ok")
            if meter == "evaluate":
                access.evaluate(-1 if mode == MODES[0] else seed)
        except error:
            pass
        return {"witness": seed, "model_calls": 1, "evaluations": int(meter == "evaluate")}

    report = run_abstraction_bias_comparison(
        seeds=[1], task="task", evaluator_identity="eval-v1", model_allowance=1,
        evaluator_allowance=2 if meter == "evaluate" else 1,
        trial=fallback, model=fixture_model, evaluator=fixture_evaluator,
    )
    assert report["status"] == "not_comparable"
    assert report["comparison"] is None
    assert report["reasons"] == [reason]
    assert report["arms"][MODES[0]]["trials"][0]["reasons"] == [reason]
    assert all(not report["arms"][mode]["trials"][0]["reasons"] for mode in MODES[1:])


def test_mutating_original_seeds_does_not_change_trials():
    seeds = [2, 1]

    def consuming(mode, seed, access):
        if seeds:
            seeds.pop(0)
        return trial(mode, seed, access)

    report = run(consuming, seeds=seeds)
    assert seeds == []
    assert report["status"] == "comparable"
    assert report["seeds"] == [1, 2]
    for arm in report["arms"].values():
        assert [record["seed"] for record in arm["trials"]] == [1, 2]
        assert [record["score"] for record in arm["trials"]] == [1.0, 2.0]


@pytest.mark.parametrize("inner_result", [
    {"evaluator": "eval-v1"},
    {"evaluator": "eval-v1", "valid": 1, "score": 1},
    {"evaluator": "eval-v1", "valid": True, "score": float("inf")},
    {"evaluator": "eval-v1", "valid": True, "score": True},
])
def test_malformed_inner_evaluation_cannot_be_hidden_by_verification(inner_result):
    calls = iter([inner_result, evaluator(1)] * len(MODES))
    report = run(verify=lambda witness: next(calls), seeds=(1,))
    assert report["status"] == "not_comparable"
    assert report["comparison"] is None
    for arm in report["arms"].values():
        record = arm["trials"][0]
        assert "malformed_evaluation" in record["reasons"]
        assert record["score"] == 1.0
        assert record["consumption"]["outer_evaluations"] == 1


def test_trial_cannot_classify_evaluation_as_outer():
    def callback(mode, seed, access):
        access.model("proposal")
        with pytest.raises(TypeError):
            access.evaluate(seed, inner=False)
        access.evaluate(seed)
        return {"witness": seed, "model_calls": 1, "evaluations": 1}

    report = run(callback, seeds=(1,))
    assert report["status"] == "comparable"
    for arm in report["arms"].values():
        assert arm["consumption"] == {"model_calls": 1, "inner_evaluations": 1, "outer_evaluations": 1}


@pytest.mark.parametrize("size", [1, 2])
@pytest.mark.parametrize("outer", [False, True])
def test_array_identity_cannot_match_evaluator(size, outer):
    def verify(witness):
        result = evaluator(witness)
        if witness == (1 if outer else 0):
            result["evaluator"] = np.array(["eval-v1"] * size)
        return result

    def fallback(mode, seed, access):
        access.model("proposal")
        try:
            access.evaluate(0)
        except ValueError:
            pass
        return {"witness": seed, "model_calls": 1, "evaluations": 1}

    report = run(fallback, verify, (1,))
    assert report["status"] == "not_comparable"
    assert report["comparison"] is None
    for arm in report["arms"].values():
        record = arm["trials"][0]
        assert record["reasons"] == ["evaluator_identity_mismatch"]
        assert record["score"] == (None if outer else 1.0)


def test_caught_response_validation_error_survives_successful_verification():
    class BrokenResponse(dict):
        def get(self, key, default=None):
            if key == "score":
                raise ValueError("unreadable score")
            return super().get(key, default)

    def fallback(mode, seed, access):
        access.model("proposal")
        with pytest.raises(ValueError, match="unreadable score"):
            access.evaluate(0)
        return {"witness": seed, "model_calls": 1, "evaluations": 1}

    def verify(witness):
        return BrokenResponse(evaluator(0)) if witness == 0 else evaluator(witness)

    report = run(fallback, verify, (1,))
    assert report["status"] == "not_comparable"
    assert report["comparison"] is None
    for arm in report["arms"].values():
        record = arm["trials"][0]
        assert record["reasons"] == ["malformed_evaluation"]
        assert record["score"] == 1.0
        assert record["consumption"] == {"model_calls": 1, "inner_evaluations": 1, "outer_evaluations": 1}
