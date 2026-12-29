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
    max_report = _comparison(4.0, 5.0).report
    assert max_report["retuning_comparison"] == {
        "baseline_score": 4.0, "evolved_score": 5.0, "evaluations": 7,
        "evolved_exceeds_baseline": True,
        "direction": "maximize",
        "comparability_note": "Caller must use the same objective, data, and evaluation protocol; this was not verified.",
    }
    min_analysis = _comparison(5.0, 4.0, maximize=False)
    assert min_analysis.report["retuning_comparison"]["evolved_exceeds_baseline"] is True
    assert "Baseline score: 5.0" in min_analysis.markdown()
    assert "Evolved score: 4.0" in min_analysis.markdown()
    assert "Evaluations: 7" in min_analysis.markdown()
    assert "strictly exceeds baseline: yes" in min_analysis.markdown()
    assert "same objective, data, and evaluation protocol" in min_analysis.markdown()


def test_ties_do_not_exceed_for_both_directions():
    for maximize in (True, False):
        report = _comparison(3, 3, maximize).report
        assert report["retuning_comparison"]["evolved_exceeds_baseline"] is False


def test_missing_scores_are_unavailable():
    analysis = _comparison(None, 2)
    comparison = analysis.report["retuning_comparison"]
    assert comparison["baseline_score"] == "unavailable"
    assert comparison["evolved_exceeds_baseline"] is None
    assert "Baseline score: unavailable" in analysis.markdown()
    assert "strictly exceeds baseline: unavailable" in analysis.markdown()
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
