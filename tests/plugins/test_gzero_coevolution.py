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


@pytest.mark.parametrize("answer", [True, False, 'true', None, {"label": True}])
def test_constant_or_invalid_labels_are_rejected(answer):
    plugin = GZeroCoevolutionPlugin(proposal, lambda c, h, p: answer)
    assert plugin.on_evaluated(object(), 9) == 9
    meta = plugin.run_artifacts_metadata()
    assert meta["paired_cases"] == 0 and meta["coverage"] == 0
    assert meta["hint_delta"] is None
    assert sum(meta["rejections"].values()) == 1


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
