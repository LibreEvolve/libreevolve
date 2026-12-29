"""Offline contracts for read-only MAP-Elites illumination reports."""

import copy
import json
import math
import xml.etree.ElementTree as ET

import pytest

from libreevolve.population.illumination import (
    _island_illumination_html,
    illumination_report,
    report_json,
    render_svg,
)
from libreevolve.population.map_elites import MAPElites
from libreevolve.population.program import Program


def snapshot(cells=()):
    state = MAPElites(bins=2, perf_bounds=(0, 10)).state_snapshot()
    state["cells"] = [
        {"cell": list(cell), "program_id": str(i), "descriptors": {}, "selection_score": score}
        for i, (cell, score) in enumerate(cells)
    ]
    return state


def test_empty_and_partial_grid():
    empty = illumination_report(snapshot())
    assert empty["occupied_cells"] == 0
    assert empty["total_cells"] == 8
    assert empty["coverage_percent"] == 0
    assert empty["qd_score"] == 0
    assert empty["max_selection_score"] is None
    assert empty["entropy"] == 0
    state = snapshot([((0, 0, 0), 0), ((1, 0, 0), 5), ((0, 1, 1), 10)])
    original = copy.deepcopy(state)
    report = illumination_report(state)
    assert report["occupied_cells"] == 3
    assert report["coverage_percent"] == 37.5
    assert report["qd_score"] == 1.5
    assert report["max_selection_score"] == 10
    assert report["entropy"] == pytest.approx(-sum(p * math.log(p) for p in (1/3, 2/3)))
    assert state == original
    assert illumination_report(snapshot([((0, 0, 0), 0)]))["entropy"] == 0


def test_sparse_grid_preserves_subnormal_coverage_percent():
    state = snapshot([((0, 0, 0), 5)])
    state["bins"] = 10**108
    assert illumination_report(state)["coverage_percent"] == 1e-322
    assert json.loads(report_json(state))["coverage_percent"] == 1e-322


def test_report_grid_limit():
    bins = 10**213 - 1
    state = MAPElites(bins=bins).state_snapshot()
    report = illumination_report(state)
    assert report["total_cells"] == bins**3
    assert json.loads(report_json(state)) == report

    for oversized in (bins + 1, 10**1500):
        state = MAPElites(bins=oversized).state_snapshot()
        for generate in (illumination_report, report_json):
            with pytest.raises(ValueError, match="213 decimal digits"):
                generate(state)


def test_real_archive_improvements_and_replacement():
    archive = MAPElites(bins=1, perf_bounds=(0, 10))
    def add(score):
        return archive.add(Program(code=f'x={score}', fitness=score, evaluation={"is_valid": True}))
    before = illumination_report(archive.state_snapshot())
    add(2)
    first = illumination_report(archive.state_snapshot())
    add(1)
    rejected = illumination_report(archive.state_snapshot())
    add(8)
    improved = illumination_report(archive.state_snapshot())
    assert before["qd_score"] < first["qd_score"] < improved["qd_score"]
    assert first == rejected
    assert improved["occupied_cells"] == 1
    assert improved["qd_score"] == 0.8


def test_clamping_and_filling_more_cells():
    one = illumination_report(snapshot([((0, 0, 0), -5)]))
    two = illumination_report(snapshot([((0, 0, 0), -5), ((1, 0, 0), 20)]))
    assert one["qd_score"] == 0
    assert two["qd_score"] == 1
    assert two["max_selection_score"] == 20
    assert two["coverage_percent"] > one["coverage_percent"]


@pytest.mark.parametrize('bounds,score,expected', [
    ((-1e308, 1e308), -1.7e308, 0),
    ((-1e308, 1e308), -1e308, 0),
    ((-1e308, 1e308), 0, 0.5),
    ((-1e308, 1e308), 1e308, 1),
    ((-1e308, 1e308), 1.7e308, 1),
    ((-1.7e308, 1e308), 0, 1.7 / 2.7),
])
def test_wide_archive_bounds(bounds, score, expected):
    archive = MAPElites(bins=1, perf_bounds=bounds)
    empty = archive.state_snapshot()
    assert illumination_report(empty)['qd_score'] == 0
    assert json.loads(report_json(empty))['occupied_cells'] == 0
    assert ET.fromstring(render_svg(empty)) is not None

    archive.add(Program(code='x=0', fitness=0, evaluation={'is_valid': True}))
    state = archive.state_snapshot()
    assert len(state['cells']) == 1
    state['cells'][0]['selection_score'] = score
    report = illumination_report(state)
    assert report['qd_score'] == pytest.approx(expected)
    assert report['cells'][0]['normalized_score'] == pytest.approx(expected)
    assert json.loads(report_json(state)) == report
    rect = ET.fromstring(render_svg(state)).find('{http://www.w3.org/2000/svg}rect')
    assert float(rect.attrib['data-score']) == pytest.approx(expected)


def test_equal_weights_survive_normalization_underflow():
    archive = MAPElites(bins=2, perf_bounds=(0, 1e308), complexity_max_chars=20)
    for code in ("x=0", "x=12345678901234567890"):
        archive.add(Program(code=code, fitness=2e-16, evaluation={"is_valid": True}))
    report = json.loads(report_json(archive.state_snapshot()))
    assert [cell["normalized_score"] for cell in report["cells"]] == [0.0, 0.0]
    assert report["entropy"] == pytest.approx(math.log(2))
    assert report["qd_score"] == math.ulp(0.0)


def test_entropy_uses_clamped_distances_before_rounding():
    state = snapshot([((0, 0, 0), -1), ((0, 1, 0), 3e-16), ((1, 0, 0), 5e-16)])
    state["perf_bounds"] = [1e-16, 1e308]
    report = illumination_report(state)
    assert report["entropy"] == pytest.approx(-sum(p * math.log(p) for p in (1/3, 2/3)))


def test_entropy_term_survives_probability_underflow():
    state = snapshot([((0, 0, 0), 2e-16), ((0, 1, 0), 1e308)])
    state["perf_bounds"] = [0, 1e308]
    # The probability rounds to zero, but -p log(p) is representable.
    assert illumination_report(state)["entropy"] == 1.49e-321


def test_entropy_accumulates_terms_below_float_range():
    state = snapshot([((0, 0, 0), 2e-19), ((0, 1, 0), 2e-19), ((1, 0, 0), 1e308)])
    state["perf_bounds"] = [0, 1e308]
    # Each small term is about 1.5e-324, together they round up.
    assert illumination_report(state)["entropy"] == math.ulp(0.0)


def test_dominant_entropy_term_tips_sum_above_half_ulp():
    state = snapshot([((0, 0, 0), 3.285e-19), ((0, 1, 0), 1e308)])
    state["perf_bounds"] = [0, 1e308]
    # The smaller weight contributes 0.499836 ulp of zero, both give 0.500501.
    assert illumination_report(state)["entropy"] == math.ulp(0.0)
    assert json.loads(report_json(state))["entropy"] == math.ulp(0.0)


def test_entropy_preserves_dominant_weight_contribution():
    state = snapshot([((0, 0, 0), 1e-19), ((0, 1, 0), 10)])
    # The larger probability rounds to one, but contributes about 1e-20.
    expected = 1e-20 * (1 - math.log(1e-20))
    assert illumination_report(state)["entropy"] == pytest.approx(expected, rel=1e-12, abs=0)


def test_deterministic_json_svg_and_empty_vs_zero():
    state = snapshot([((1, 0, 0), 5), ((0, 0, 0), 0), ((0, 1, 1), 10)])
    state["descriptor_axes"] = ['x<&"', "y> &", "z <"]
    reverse = copy.deepcopy(state)
    reverse["cells"].reverse()
    assert report_json(state) == report_json(reverse)
    assert json.loads(report_json(state)) == illumination_report(state)
    svg = render_svg(state, slice_index=0)
    assert svg == render_svg(reverse, slice_index=0)
    root = ET.fromstring(svg)
    rects = root.findall('.//{http://www.w3.org/2000/svg}rect')
    assert len(rects) == 4
    assert rects[0].attrib['data-occupied'] == 'true'
    assert rects[0].attrib['data-score'] == '0'
    assert any(r.attrib['data-occupied'] == 'false' for r in rects)
    assert 'x&lt;&amp;' in svg and 'z &lt;' in svg
    assert render_svg(state, slice_index=1) != svg


def test_svg_rectangle_budget():
    at_limit = MAPElites(bins=100).state_snapshot()
    root = ET.fromstring(render_svg(at_limit))
    assert len(root.findall('{http://www.w3.org/2000/svg}rect')) == 10_000
    for bins in (101, 10_000):
        with pytest.raises(ValueError, match='10,000 rectangle limit'):
            render_svg(MAPElites(bins=bins).state_snapshot())


@pytest.mark.parametrize('index', [0, 1])
def test_svg_long_labels_fit_viewport(index):
    state = snapshot()
    state['descriptor_axes'] = [
        'evaluation_metadata:long_horizontal_axis',
        'evaluation_metadata:long_vertical_axis',
        'evaluation_metadata:accuracy',
    ]
    root = ET.fromstring(render_svg(state, slice_index=index))
    texts = root.findall('{http://www.w3.org/2000/svg}text')
    x_label, y_label, title = texts[-3:]
    assert title.text == f'evaluation_metadata:accuracy = {index}'
    assert int(title.attrib['x']) + int(title.attrib['textLength']) <= int(root.attrib['width'])
    for axis in (x_label, y_label):
        assert int(axis.attrib['textLength']) <= 80
        assert axis.attrib['lengthAdjust'] == 'spacingAndGlyphs'
    assert title.attrib['lengthAdjust'] == 'spacingAndGlyphs'


@pytest.mark.parametrize('field,value', [
    ('bins', 0), ('bins', True), ('bins', 2.0),
    ('perf_bounds', [0, 0]), ('perf_bounds', [0, float('inf')]),
    ('perf_bounds', [1, -1]), ('descriptor_axes', ['x', 'x', 'z']),
    ('descriptor_axes', ['x', 'y']), ('schema', 'unknown'),
])
def test_invalid_header(field, value):
    state = snapshot()
    state[field] = value
    with pytest.raises(ValueError):
        illumination_report(state)


@pytest.mark.parametrize('cells', [
    [((0, 0), 1)], [((0, 0, 2), 1)], [((-1, 0, 0), 1)],
    [((True, 0, 0), 1)], [((0.0, 0, 0), 1)],
    [((0, 0, 0), float('nan'))], [((0, 0, 0), float('inf'))],
    [((0, 0, 0), None)], [((0, 0, 0), True)],
    [((0, 0, 0), 1), ((0, 0, 0), 2)],
])
def test_invalid_cells(cells):
    with pytest.raises(ValueError):
        illumination_report(snapshot(cells))


@pytest.mark.parametrize("generate", [illumination_report, report_json, render_svg])
def test_missing_program_id(generate):
    state = snapshot([((0, 0, 0), 5)])
    del state["cells"][0]["program_id"]
    with pytest.raises(ValueError, match="Program id"):
        generate(state)


@pytest.mark.parametrize("generate", [illumination_report, report_json, render_svg])
@pytest.mark.parametrize("program_id", [None, [], "bad/id", "a" * 129])
def test_invalid_program_id(generate, program_id):
    state = snapshot([((0, 0, 0), 5)])
    state["cells"][0]["program_id"] = program_id
    with pytest.raises(ValueError, match="Program id"):
        generate(state)


@pytest.mark.parametrize("generate", [illumination_report, report_json, render_svg])
def test_duplicate_program_id_across_slices(generate):
    state = snapshot([((0, 0, 0), 5), ((1, 0, 1), 8)])
    first, second = state["cells"]
    second["program_id"] = first["program_id"]
    with pytest.raises(ValueError, match="duplicate program id"):
        generate(state)


@pytest.mark.parametrize('index', [-1, 2, 0.0, True])
def test_invalid_slice(index):
    with pytest.raises(ValueError):
        render_svg(snapshot(), slice_index=index)


def _island_snapshot(islands):
    return {
        "archive_contents": {
            "schema": "libreevolve.island_archive_contents.v1",
            "restore_status": "restored",
            "islands": islands,
        }
    }


def _island(island_id, cells=()):
    return {"island_id": island_id, "archive": snapshot(cells)}


def test_island_html_uses_whole_archive_metrics_and_selected_slice():
    cells = [((0, 0, 0), 0), ((1, 1, 1), 5)]
    first = _island_snapshot([
        _island(0),
        _island(1, cells),
    ])
    second = _island_snapshot(list(reversed(first["archive_contents"]["islands"])))

    html = _island_illumination_html(first, island_id=1, slice_index=0)
    assert html == _island_illumination_html(second, island_id=1, slice_index=0)
    assert "Island 1" in html and "Slice 0" in html
    assert "Whole-grid coverage" in html and "25%" in html
    assert "Whole-grid QD-score" in html and "0.5" in html
    assert "Maximum selection score" in html and ">5<" in html
    assert "Whole-grid entropy" in html and ">0<" in html
    root = ET.fromstring(html[html.index("<svg"):html.index("</svg>") + 6])
    rects = root.findall("{http://www.w3.org/2000/svg}rect")
    assert sum(rect.attrib["data-occupied"] == "true" for rect in rects) == 1

    for slice_index in (0, 1):
        fragment = _island_illumination_html(first, 1, slice_index)
        svg = ET.fromstring(fragment[fragment.index("<svg"):fragment.index("</svg>") + 6])
        assert sum(
            rect.attrib["data-occupied"] == "true"
            for rect in svg.findall("{http://www.w3.org/2000/svg}rect")
        ) == 1


def test_island_html_empty_grid_has_unavailable_maximum():
    fragment = _island_illumination_html(_island_snapshot([_island(4)]), 4, 0)
    assert "Maximum selection score" in fragment
    assert "Unavailable" in fragment
    assert "Whole-grid coverage" in fragment and "0%" in fragment


@pytest.mark.parametrize("islands", [
    [{"island_id": True, "archive": snapshot()}],
    [{"island_id": 0, "archive": snapshot()}, {"island_id": 0, "archive": snapshot()}],
    [{"island_id": 0}],
])
def test_island_html_rejects_malformed_duplicate_or_missing_archive(islands):
    with pytest.raises(ValueError):
        _island_illumination_html(_island_snapshot(islands), 0, 0)


def test_island_html_rejects_missing_island():
    with pytest.raises(ValueError, match="island_id"):
        _island_illumination_html(_island_snapshot([_island(1)]), 0, 0)
