"""Opt-in retuning comparison for EvoTrace reports (#443)."""
from __future__ import annotations

import json

from libreevolve.tools.constant_retuning_baseline import RetuningResult
from libreevolve.tools.evotrace import analyze_history_rows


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
