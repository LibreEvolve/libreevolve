"""Offline synthetic diagnostics; no model calls or evaluator modification."""

import json

import pytest

from libreevolve.plugins.base import PluginBase
from libreevolve.plugins.gzero_coevolution import GZeroCoevolutionPlugin


def proposal():
    return [{"case": "synthetic case", "hint": "synthetic hint"}]


def generator(case, hint, probe):
    if probe == "pass":
        return True
    if probe == "fail":
        return False
    return hint is not None


def test_positive_negative_and_reset():
    plugin = GZeroCoevolutionPlugin(proposal, generator)
    assert isinstance(plugin, PluginBase)
    assert plugin.on_candidate_evaluated(object(), 0.37) == 0.37
    meta = plugin.run_artifacts_metadata()
    assert meta["hint_delta"] == 1
    assert meta["paired_cases"] == 1 and meta["coverage"] == 1
    assert "synthetic" not in json.dumps(meta)
    plugin.on_run_start(None)
    assert plugin.run_artifacts_metadata()["hint_delta"] is None
    plugin = GZeroCoevolutionPlugin(proposal, lambda c, h, p: generator(c, None if h else "hint", p))
    plugin.on_evaluated(object(), -2)
    assert plugin.run_artifacts_metadata()["hint_delta"] == -1


def test_cumulative_hint_delta_across_unequal_batches_and_restart():
    scripted_proposals = iter([
        [{"case": "positive one", "hint": "hint one"}],
        [
            {"case": "positive two", "hint": "hint two"},
            {"case": "negative", "hint": "negative hint"},
            {"case": "case callback secret", "hint": "unstable hint"},
        ],
        RuntimeError("private proposer callback text"),
        [{"case": "fresh negative", "hint": "fresh hint"}],
    ])

    def propose():
        result = next(scripted_proposals)
        if isinstance(result, Exception):
            raise result
        return result

    def generate(case, hint, probe):
        if probe == "pass":
            return True
        if probe == "fail":
            return False
        if case in {"negative", "fresh negative"}:
            return hint is None
        if case == "case callback secret" and hint is not None:
            generate.hinted_calls += 1
            return generate.hinted_calls == 1
        return hint is not None

    generate.hinted_calls = 0
    plugin = GZeroCoevolutionPlugin(propose, generate)
    plugin.on_run_start(None)
    first_score = 0.375
    second_score = -2.25
    assert plugin.on_candidate_evaluated(object(), first_score) == first_score
    first_snapshot = plugin.run_artifacts_metadata()
    assert plugin.on_candidate_evaluated(object(), second_score) == second_score
    plugin.on_run_end(None)

    accumulated = plugin.run_artifacts_metadata()
    assert accumulated["proposed_cases"] == 4
    assert accumulated["paired_cases"] == 3
    assert accumulated["coverage"] == 0.75
    assert accumulated["hint_delta"] == pytest.approx(1 / 3)
    assert accumulated["rejections"] == {"inconsistent": 1}
    assert first_snapshot["proposed_cases"] == 1
    assert first_snapshot["paired_cases"] == 1
    assert first_snapshot["hint_delta"] == 1
    assert first_snapshot["rejections"] == {}

    error_score = 9.125
    assert plugin.on_candidate_evaluated(object(), error_score) == error_score
    after_error = plugin.run_artifacts_metadata()
    assert after_error["proposed_cases"] == 4
    assert after_error["paired_cases"] == 3
    assert after_error["hint_delta"] == pytest.approx(1 / 3)
    assert after_error["rejections"] == {"inconsistent": 1, "proposer_error": 1}
    assert accumulated["rejections"] == {"inconsistent": 1}
    assert "private proposer callback text" not in json.dumps(after_error)

    plugin.on_run_start(None)
    reset = plugin.run_artifacts_metadata()
    assert reset["proposed_cases"] == 0
    assert reset["paired_cases"] == 0
    assert reset["coverage"] == 0
    assert reset["hint_delta"] is None
    assert reset["rejections"] == {}
    clean_score = 0.625
    assert plugin.on_candidate_evaluated(object(), clean_score) == clean_score
    plugin.on_run_end(None)
    restarted = plugin.run_artifacts_metadata()
    assert restarted["proposed_cases"] == 1
    assert restarted["paired_cases"] == 1
    assert restarted["coverage"] == 1
    assert restarted["hint_delta"] == -1
    assert restarted["rejections"] == {}
    assert reset["proposed_cases"] == 0
    assert reset["hint_delta"] is None
    serialized = json.dumps([first_snapshot, accumulated, after_error, reset, restarted])
    for callback_text in (
        "positive one", "hint one", "positive two", "hint two",
        "negative", "negative hint", "case callback secret", "unstable hint",
        "fresh negative", "fresh hint", "private proposer callback text",
    ):
        assert callback_text not in serialized


@pytest.mark.parametrize("answer", [True, False, 'true', None, {"label": True}])
def test_constant_or_invalid_labels_are_rejected(answer):
    plugin = GZeroCoevolutionPlugin(proposal, lambda c, h, p: answer)
    assert plugin.on_evaluated(object(), 9) == 9
    meta = plugin.run_artifacts_metadata()
    assert meta["paired_cases"] == 0 and meta["coverage"] == 0
    assert meta["hint_delta"] is None
    reason = "failed_control" if isinstance(answer, bool) else "invalid_label"
    assert meta["rejections"] == {reason: 1}


@pytest.mark.parametrize("answer", [True, False])
@pytest.mark.parametrize("size", [1, 2])
def test_uniform_case_labels_are_rejected_even_with_working_controls(answer, size):
    cases = [{"case": f"case {i}", "hint": "h"} for i in range(size)]
    calls = []

    def generate(case, hint, probe):
        calls.append((case, hint, probe))
        return answer if probe == "case" else probe == "pass"

    plugin = GZeroCoevolutionPlugin(lambda: cases, generate)
    assert plugin.on_candidate_evaluated(object(), 0.25) == 0.25
    for item in cases:
        for hint in (None, "h"):
            for probe in ("pass", "fail", "case"):
                assert calls.count((item["case"], hint, probe)) == 2
    meta = plugin.run_artifacts_metadata()
    assert meta["proposed_cases"] == size
    assert meta["paired_cases"] == 0
    assert meta["coverage"] == 0
    assert meta["hint_delta"] is None
    assert meta["rejections"] == {"trivial_batch": size}


def test_mixed_batches_keep_zero_effect_pairs_and_ignore_rejected_evidence():
    batches = iter([
        ("yes", "no"),
        ("yes", "no", "improved"),
        ("yes", "invalid", "yes", "no"),
    ])

    def propose():
        return [{"case": name, "hint": "h"} for name in next(batches)]

    def generate(case, hint, probe):
        if probe != "case":
            return probe == "pass"
        if case == "invalid" and hint is not None:
            return None
        return case == "yes" or (case == "improved" and hint is not None)

    plugin = GZeroCoevolutionPlugin(propose, generate, max_cases=3)
    plugin.on_run_start(None)
    assert plugin.on_candidate_evaluated(object(), 1) == 1
    assert plugin.run_artifacts_metadata()["hint_delta"] == 0
    assert plugin.on_candidate_evaluated(object(), 2) == 2
    before = plugin.run_artifacts_metadata()
    assert before["paired_cases"] == 5
    assert before["hint_delta"] == pytest.approx(1 / 5)

    # Neither a partial pair nor an excess proposal can rescue a uniform batch.
    assert plugin.on_candidate_evaluated(object(), -1) == -1
    plugin.on_run_end(None)
    meta = plugin.run_artifacts_metadata()
    assert meta["proposed_cases"] == 9
    assert meta["paired_cases"] == 5
    assert meta["coverage"] == pytest.approx(5 / 9)
    assert meta["hint_delta"] == before["hint_delta"]
    assert meta["rejections"] == {"invalid_label": 1, "limit": 1, "trivial_batch": 2}
    assert before["rejections"] == {}
    plugin.on_run_start(None)
    assert plugin.run_artifacts_metadata()["rejections"] == {}


def test_noisy_labels_and_bounded_proposals():
    counts = {}

    def noisy(case, hint, probe):
        if probe != "case":
            return probe == "pass"
        key = (case, hint)
        counts[key] = counts.get(key, 0) + 1
        return counts[key] == 1

    cases = [{"case": "x", "hint": "h"}, {"case": "too long", "hint": "h"},
             {"case": "x", "hint": "h"}]
    plugin = GZeroCoevolutionPlugin(lambda: cases, noisy, max_cases=2, max_chars=3)
    plugin.on_evaluated(object(), 1)
    meta = plugin.run_artifacts_metadata()
    assert meta["rejections"] == {"limit": 1, "invalid_case": 1, "inconsistent": 1}
    assert meta["coverage"] == 0 and meta["hint_delta"] is None


def test_failure_and_malformed_proposals_leave_score_authoritative():
    def fail():
        raise RuntimeError("secret output")

    plugin = GZeroCoevolutionPlugin(fail, generator)
    assert plugin.on_evaluated(object(), 0.5) == 0.5
    assert plugin.run_artifacts_metadata()["rejections"] == {"proposer_error": 1}
    plugin = GZeroCoevolutionPlugin(lambda: [None, {"case": "x", "hint": ""}], generator)
    plugin.on_evaluated(object(), 2)
    assert plugin.run_artifacts_metadata()["rejections"] == {"invalid_case": 2}


def test_generator_failure_and_mixed_coverage():
    def sometimes(case, hint, probe):
        if case == "bad":
            raise ValueError("private")
        return generator(case, hint, probe)

    plugin = GZeroCoevolutionPlugin(
        lambda: [{"case": "good", "hint": "h"}, {"case": "bad", "hint": "h"}], sometimes
    )
    plugin.on_evaluated(object(), 1)
    meta = plugin.run_artifacts_metadata()
    assert meta["coverage"] == 0.5 and meta["hint_delta"] == 1
    assert meta["rejections"] == {"generator_error": 1}
    assert "private" not in json.dumps(meta)


@pytest.mark.parametrize("kwargs", [{"max_cases": 0}, {"max_chars": True}, {"max_chars": -1}])
def test_bad_limits(kwargs):
    with pytest.raises(ValueError):
        GZeroCoevolutionPlugin(proposal, generator, **kwargs)
