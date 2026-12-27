import math

import pytest

from libreevolve.report_render import (
    render_edit_counts,
    render_lineage,
    render_pareto,
)


def test_pareto_directions_ties_and_accessible_table():
    rows = [
        {"id": "a", "metrics": {"quality": 2, "cost": 3}},
        {"id": "b", "metrics": {"quality": 2, "cost": 3}},
        {"id": "c", "metrics": {"quality": 1, "cost": 4}},
        {"id": "d", "metrics": {"quality": 3, "cost": 5}},
    ]
    html = render_pareto(rows, ("quality", "maximize"), ("cost", "minimize"))
    assert html == render_pareto(rows, ("quality", "maximize"), ("cost", "minimize"))
    assert html.count('<circle ') == 4
    assert html.count('>Pareto</td>') == 3
    assert '>Dominated</td>' in html
    assert '<table>' in html and 'quality (maximize)' in html and 'cost (minimize)' in html


def test_pareto_missing_invalid_constant_and_extreme_values():
    rows = [
        {"id": "a", "metrics": {"x": 1, "y": -1e308}},
        {"id": "b", "metrics": {"x": 1, "y": 1e308}},
        {"id": "missing", "metrics": {"x": 2}},
        {"id": "invalid", "metrics": {"x": math.nan, "y": 1}},
    ]
    html = render_pareto(rows, ("x", "maximize"), ("y", "maximize"))
    assert html.count('<circle ') == 2
    assert 'missing' not in html and 'invalid' not in html
    assert 'nan' not in html.lower() and 'inf' not in html.lower()
    assert 'No complete' in render_pareto(rows[2:], ("x", "maximize"), ("y", "maximize"))
    with pytest.raises(ValueError):
        render_pareto(rows, ("x", "sideways"), ("y", "minimize"))


def test_lineage_missing_parent_and_cycles_do_not_invent_ancestry():
    rows = [{"id": "root", "parent_id": None}, {"id": "child", "parent_id": "root"},
            {"id": "orphan", "parent_id": "absent"}, {"id": "loop", "parent_id": "loop"}]
    html = render_lineage(rows)
    assert html.count('<line ') == 2
    assert 'absent (missing)' in html
    assert '<table>' in html and 'root' in html
    assert html == render_lineage(rows)


def test_evo_counts_and_untrusted_fields_are_escaped_and_ignored():
    evil = '\"/><script>alert(1)</script>'
    rows = [{"id": evil, "parent_id": None, "metrics": {"x": 1, "y": 2},
             "code": "SECRET_CODE", "prompt": "SECRET_PROMPT"}]
    report = {"class_counts": {evil: 2, "bugfix": 1}, "prompt": "SECRET_PROMPT"}
    html = (render_pareto(rows, ("x", "maximize"), ("y", "minimize"))
            + render_lineage(rows) + render_edit_counts(report))
    assert '<script>' not in html and '&lt;script&gt;' in html and '&quot;' in html
    assert 'SECRET_CODE' not in html and 'SECRET_PROMPT' not in html
    assert 'http:' not in html and 'https:' not in html and '<script' not in html
    assert '>bugfix</td><td>1</td>' in html
    assert render_edit_counts({}) == render_edit_counts({})


def test_bounds_and_input_validation():
    with pytest.raises(ValueError):
        render_lineage([{"id": str(i)} for i in range(201)])
    with pytest.raises(ValueError):
        render_lineage([{"id": "x"}, {"id": "x"}])
    with pytest.raises(ValueError):
        render_edit_counts({"class_counts": {"bad": -1}})
    with pytest.raises(ValueError):
        render_pareto([], ("x" * 121, "maximize"), ("y", "minimize"))


def test_subnormal_ranges_and_actual_evotrace_summary():
    from libreevolve.tools.evotrace import analyze_history_rows

    tiny = math.ulp(0.0)
    rows = [
        {"id": "seed", "parent_id": None, "generation": 0,
         "code": "x = 1\n", "fitness": 1, "metrics": {"x": 0.0, "y": tiny}},
        {"id": "next", "parent_id": "seed", "generation": 1,
         "code": "x = 2\n", "fitness": 2, "metrics": {"x": tiny, "y": 0.0}},
    ]
    assert render_pareto(rows, ("x", "maximize"), ("y", "maximize")).count('<circle ') == 2
    summary = analyze_history_rows(rows).report
    html = render_edit_counts(summary)
    assert '>hyperparameter_tweak</td><td>1</td>' in html
    assert 'x = 1' not in html and 'x = 2' not in html
