"""Opt-in retuning comparison for EvoTrace reports (#443)."""
from __future__ import annotations

import json
import sys

import pytest

from libreevolve.tools.constant_retuning_baseline import RetuningResult, retune
from libreevolve.tools.evotrace import analyze_history_rows, write_outputs


def _analysis():
    return analyze_history_rows([{"id": "root", "generation": 0, "source": "x = 1\n"}])


def _comparison(baseline, evolved, maximize=True):
    result = RetuningResult(best_source=None, best_score=baseline, evaluations=7,
                            evolved_better=None)
    return _analysis().with_retuning_comparison(
        result, evolved_score=evolved, maximize=maximize
    )


def test_maximize_and_minimize_strict_comparison_in_json_and_markdown():
    max_analysis = _comparison(4.0, 5.0)
    max_report = json.loads(max_analysis.report_json())
    assert max_report["retuning_comparison"] == {
        "baseline_score": 4.0, "evolved_score": 5.0, "evaluations": 7,
        "evolved_better_than_baseline": True,
        "direction": "maximize",
        "comparability_note": "Caller must use the same objective, data, and evaluation protocol; this was not verified.",
    }
    assert "Direction: maximize" in max_analysis.markdown()
    assert "strictly better than baseline: yes" in max_analysis.markdown()
    min_analysis = _comparison(5.0, 4.0, maximize=False)
    assert min_analysis.report["retuning_comparison"]["evolved_better_than_baseline"] is True
    assert json.loads(min_analysis.report_json())["retuning_comparison"]["direction"] == "minimize"
    assert "Direction: minimize" in min_analysis.markdown()
    assert "Baseline score: 5.0" in min_analysis.markdown()
    assert "Evolved score: 4.0" in min_analysis.markdown()
    assert "Evaluations: 7" in min_analysis.markdown()
    assert "strictly better than baseline: yes" in min_analysis.markdown()
    assert "same objective, data, and evaluation protocol" in min_analysis.markdown()
    for maximize, baseline, evolved in ((True, 5, 4), (False, 4, 5)):
        analysis = _comparison(baseline, evolved, maximize)
        assert json.loads(analysis.report_json())["retuning_comparison"]["evolved_better_than_baseline"] is False
        assert "strictly better than baseline: no" in analysis.markdown()


def test_ties_are_not_better_for_both_directions():
    for maximize in (True, False):
        report = _comparison(3, 3, maximize).report
        assert report["retuning_comparison"]["evolved_better_than_baseline"] is False


def test_missing_scores_are_unavailable():
    analysis = _comparison(None, 2)
    comparison = analysis.report["retuning_comparison"]
    assert comparison["baseline_score"] == "unavailable"
    assert comparison["evolved_better_than_baseline"] is None
    assert "Baseline score: unavailable" in analysis.markdown()
    assert "strictly better than baseline: unavailable" in analysis.markdown()
    analysis = _comparison(2, None)
    assert analysis.report["retuning_comparison"]["evolved_score"] == "unavailable"


def test_serialization_is_deterministic_and_default_output_is_unchanged():
    original = _analysis()
    original_json = original.report_json()
    original_markdown = original.markdown()
    assert "retuning_comparison" not in json.loads(original_json)
    assert original.with_retuning_comparison(
        RetuningResult(None, 1, 7, None), evolved_score=2, maximize=True
    ).report_json() == original.with_retuning_comparison(
        RetuningResult(None, 1, 7, None), evolved_score=2, maximize=True
    ).report_json()
    assert original.report_json() == original_json
    assert original.markdown() == original_markdown


def test_numeric_subclasses_are_normalized_before_comparison_and_serialization():
    class HostileInt(int):
        def __gt__(self, other):
            raise AssertionError("subclass comparison used")

        def __lt__(self, other):
            raise AssertionError("subclass comparison used")

    class HostileFloat(float):
        def __gt__(self, other):
            raise AssertionError("subclass comparison used")

        def __lt__(self, other):
            raise AssertionError("subclass comparison used")

    for score_type in (HostileInt, HostileFloat):
        for maximize, baseline, evolved in ((True, 4, 5), (False, 5, 4)):
            analysis = _comparison(score_type(baseline), score_type(evolved), maximize)
            comparison = analysis.report["retuning_comparison"]
            assert type(comparison["baseline_score"]) is (int if score_type is HostileInt else float)
            assert type(comparison["evolved_score"]) is (int if score_type is HostileInt else float)
            assert comparison["evolved_better_than_baseline"] is True
            assert json.loads(analysis.report_json())["retuning_comparison"]["evolved_score"] == evolved


@pytest.fixture
def decimal_limit():
    previous = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(4300)
        yield 4300
    finally:
        sys.set_int_max_str_digits(previous)


@pytest.mark.parametrize("oversized_baseline", [True, False])
def test_oversized_scores_in_saved_reports(decimal_limit, oversized_baseline, tmp_path):
    huge = 10**decimal_limit
    baseline, evolved = (huge, huge - 1) if oversized_baseline else (-huge + 1, -huge)
    result = retune("x = 1", lambda _: baseline, budget=1, maximize=False)
    analysis = _analysis().with_retuning_comparison(
        result, evolved_score=evolved, maximize=False
    )
    paths = write_outputs(analysis, tmp_path)
    assert len(paths) == 4 and all(path.is_file() for path in paths)
    report = json.loads((tmp_path / "evotrace_report.json").read_text(encoding="utf-8"))
    comparison = report["retuning_comparison"]
    expected_baseline = hex(baseline) if oversized_baseline else baseline
    expected_evolved = evolved if oversized_baseline else hex(evolved)
    assert comparison["baseline_score"] == expected_baseline
    assert comparison["evolved_score"] == expected_evolved
    assert comparison["evolved_better_than_baseline"] is True
    markdown = (tmp_path / "evotrace_summary.md").read_text(encoding="utf-8")
    assert f"Baseline score: {expected_baseline}." in markdown
    assert f"Evolved score: {expected_evolved}." in markdown
    assert "strictly better than baseline: yes" in markdown


def test_oversized_evaluation_count(decimal_limit):
    count = 10**decimal_limit
    analysis = _analysis().with_retuning_comparison(
        RetuningResult(None, 1, count, None), evolved_score=2, maximize=True
    )
    assert json.loads(analysis.report_json())["retuning_comparison"]["evaluations"] == hex(count)
    assert f"Evaluations: {hex(count)}." in analysis.markdown()
