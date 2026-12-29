import math
import xml.etree.ElementTree as ET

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


@pytest.mark.parametrize(('low', 'high'), [
    (2**53, 2**53 + 1), (1.0000001, 1.0000002), (1, 10**309),
    (-(10**640 - 1), 10**640 - 1),
], ids=["adjacent", "close", "beyond-float", "integer-limits"])
def test_pareto_preserves_exact_large_integers_and_close_floats(low, high):
    rows = [{"id": "low", "metrics": {"quality": low, "cost": 1}},
            {"id": "high", "metrics": {"quality": high, "cost": 1}}]
    html = render_pareto(rows, ("quality", "maximize"), ("cost", "minimize"))
    assert f'<td>low</td><td>{low}</td><td>1</td><td>Dominated</td>' in html
    assert f'<td>high</td><td>{high}</td><td>1</td><td>Pareto</td>' in html
    circles = ET.fromstring(html).findall('.//circle')
    assert [circle.get('cx') for circle in circles] == ['30.000', '370.000']


@pytest.mark.parametrize("value", [10**640, -(10**640)], ids=["positive", "negative"])
def test_pareto_rejects_oversized_integer_metrics(value):
    rows = [{"id": "a", "metrics": {"x": 1, "y": value}}]
    with pytest.raises(ValueError, match="640 digits"):
        render_pareto(rows, ("x", "maximize"), ("y", "maximize"))


@pytest.mark.parametrize("size", [4, 200])
def test_lineage_overlapping_links_have_separate_visible_lanes(size):
    rows = [{"id": str(i)} for i in range(size)]
    rows[-2]["parent_id"] = "0"
    rows[-1]["parent_id"] = "1"
    svg = ET.fromstring(render_lineage(rows)).find("svg")
    first, second = svg.findall("path")
    a, b = (path.get("d").split() for path in (first, second))
    assert float(a[2]) < float(b[2]) < float(a[6]) < float(b[6])
    x1, x2 = float(a[4]), float(b[4])
    r1, r2 = (float(path.get("stroke-width", "1")) / 2 for path in (first, second))
    assert abs(x2 - x1) > r1 + r2
    assert max(x1 + r1, x2 + r2) < float(svg.get("viewBox").split()[2])


def test_lineage_missing_parent_and_cycles_do_not_invent_ancestry():
    rows = [{"id": "root", "parent_id": None}, {"id": "child", "parent_id": "root"},
            {"id": "orphan", "parent_id": "absent"}, {"id": "loop", "parent_id": "loop"}]
    html = render_lineage(rows)
    assert html.count('<path ') == 2
    assert '<td>absent</td><td>Missing</td>' in html
    assert '<table>' in html and 'root' in html
    assert html == render_lineage(rows)


def test_lineage_keeps_literal_parent_ids_separate_from_status():
    rows = [
        {"id": "None", "parent_id": None},
        {"id": "child", "parent_id": "None"},
        {"id": "A (missing)"},
        {"id": "linked", "parent_id": "A (missing)"},
        {"id": "orphan", "parent_id": "A"},
    ]
    table = ET.fromstring(render_lineage(rows)).find("table")
    assert [th.text for th in table.findall('thead/tr/th[@scope="col"]')] == [
        "Program", "Parent ID", "Parent status",
    ]
    assert [[td.text for td in tr] for tr in table.findall("tbody/tr")] == [
        ["None", None, "Root"],
        ["child", "None", "Resolved"],
        ["A (missing)", None, "Root"],
        ["linked", "A (missing)", "Resolved"],
        ["orphan", "A", "Missing"],
    ]


def test_lineage_routes_skips_branches_and_self_links_with_arrows():
    rows = [{"id": "A"}, {"id": "B"}, {"id": "C", "parent_id": "A"},
            {"id": "D", "parent_id": "A"}, {"id": "E", "parent_id": "E"}]
    svg = ET.fromstring(render_lineage(rows)).find('svg')
    paths = [path.get('d') for path in svg.findall('path')]
    assert paths == ['M 254 25 H 282 V 73 H 258',
                     'M 254 25 H 288 V 97 H 258',
                     'M 254 119 H 294 V 129 H 258 V 121']
    arrows = [polygon.get('points') for polygon in svg.findall('polygon')]
    assert arrows == ['254,73 260,70 260,76', '254,97 260,94 260,100',
                      '254,121 260,118 260,124']
    assert all('250' not in path for path in paths)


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


def test_report_connects_bounded_history_and_separates_recorded_search(tmp_path, monkeypatch):
    import json
    from libreevolve import alpha_report

    (tmp_path / "manifest.json").write_text(json.dumps({
        "config": {"fitness_aggregation": {"objectives": [
            {"name": "quality", "direction": "maximize"},
            {"name": "cost", "direction": "minimize"},
        ]}},
        "runtime": {"status": "completed", "consumed": {"llm_calls": 0}},
    }), encoding="utf-8")
    rows = [
        {"id": 'root<script>alert(1)</script>', "parent_id": None,
         "metrics": {"quality": 2, "cost": 4}, "metadata": {}},
        {"id": "child", "parent_id": 'root<script>alert(1)</script>',
         "metrics": {"quality": 3, "cost": 2},
         "metadata": {"backend_idx": 1, "backend_reward": {"backend_idx": 1, "reward": 0.5}}},
    ]
    (tmp_path / "history.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    (tmp_path / "archive_events.jsonl").write_text(json.dumps({
        "event_type": "migration", "program_id": "child", "source_island": 0,
        "target_island": 1, "admitted": True,
    }) + "\n", encoding="utf-8")
    (tmp_path / "llm_calls.jsonl").write_text("", encoding="utf-8")
    verification_calls = []
    monkeypatch.setattr(alpha_report, "_verify_splits", lambda *args: (verification_calls.append(args) or {
        "training": {"status": "completed", "correctness": True, "score": 1},
        "holdout": {"status": "completed", "correctness": True, "score": 1},
    }))
    report = alpha_report.build_report(tmp_path)
    page = alpha_report.render_html(report)

    panels = report["private_panels"]
    assert panels["history_status"] == "available"
    assert panels["objectives"]["count"] == 2
    assert panels["island_movements"]["attributed"] == 1
    assert panels["backend_rewards"]["denominator"] == 1
    assert panels["backend_rewards"]["status"] == "available"
    assert report["status"] == "no_result"
    assert len(verification_calls) == 1
    assert "Recorded search summaries" in page
    assert "Fresh bundled verification" in page
    assert "Pareto objectives" in page and "Parent lineage" in page
    assert "Attributed rewards" in page and "1 of 1 recorded migration events" in page
    assert "&lt;script&gt;" in page and "<script>alert" not in page
    assert "<script" not in page and "<iframe" not in page
    assert 'href="http:' not in page and 'src="http:' not in page


def test_report_panels_unavailable_when_history_missing_and_support_single_objective(tmp_path, monkeypatch):
    import json
    from libreevolve import alpha_report

    (tmp_path / "manifest.json").write_text(json.dumps({
        "config": {"fitness_aggregation": {"objectives": [
            {"name": "quality", "direction": "maximize"},
        ]}},
    }), encoding="utf-8")
    monkeypatch.setattr(alpha_report, "_verify_splits", lambda *args: {
        "training": {"status": "completed", "correctness": True, "score": 1},
        "holdout": {"status": "completed", "correctness": True, "score": 1},
    })
    report = alpha_report.build_report(tmp_path)
    assert report["private_panels"]["history_status"] == "unavailable"
    assert report["private_panels"]["backend_rewards"]["status"] == "unavailable"
    assert "Unavailable" in alpha_report.render_html(report)

    (tmp_path / "history.jsonl").write_text(json.dumps({
        "id": "one", "metrics": {"quality": 3}, "metadata": {},
    }) + "\n", encoding="utf-8")
    report = alpha_report.build_report(tmp_path)
    assert report["private_panels"]["history_status"] == "available"
    assert report["private_panels"]["objectives"]["count"] == 1
    assert report["private_panels"]["backend_rewards"]["status"] == "unavailable"
    assert "Recorded objective: quality (maximize)" in alpha_report.render_html(report)


def test_report_panels_degrade_on_damaged_optional_streams(tmp_path, monkeypatch):
    import json
    from libreevolve import alpha_report

    (tmp_path / "manifest.json").write_text(json.dumps({"config": {}}), encoding="utf-8")
    (tmp_path / "history.jsonl").write_text("{broken\n", encoding="utf-8")
    (tmp_path / "archive_events.jsonl").write_text("{broken\n", encoding="utf-8")
    monkeypatch.setattr(alpha_report, "_verify_splits", lambda *args: {
        "training": {"status": "completed", "correctness": True, "score": 1},
        "holdout": {"status": "completed", "correctness": True, "score": 1},
    })
    report = alpha_report.build_report(tmp_path)
    assert report["private_panels"]["history_status"] == "unavailable"
    assert report["private_panels"]["island_movements"]["status"] == "unavailable"
    assert report["status"] == "no_result"
