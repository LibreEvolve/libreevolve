import hashlib
import xml.etree.ElementTree as ET

from libreevolve.tools.ablation_stats import analyze_report
from libreevolve.tools.figure8_render import render_figure8_svg


SVG = '{http://www.w3.org/2000/svg}'


def _synthetic_report(*, hostile=False, constant=False, missing=False):
    labels = ['<script>alert("x")</script>', 'arm & baseline'] if hostile else ['wide', 'narrow']
    arms = {}
    runs = []
    for arm_index, (name, label) in enumerate(zip(('wide', 'narrow'), labels)):
        if constant:
            means = [4.0, 4.0, 4.0]
        else:
            means = [1.0 + arm_index, 2.0 + arm_index, 3.0 + arm_index]
        if missing and arm_index == 1:
            means[1] = None
        arms[name] = {
            'plan': {'name': label},
            'executed': True,
            'sample_efficiency_curve': [
                {'evaluation': x, 'mean': value, 'ci95_low': None, 'ci95_high': None}
                for x, value in zip((2, 5, 9), means)
            ],
        }
        for seed in (11, 12, 13):
            score = float(seed - 10 + arm_index)
            runs.append({'arm': name, 'seed': seed, 'status': 'completed',
                         'best_public_score': score})
    return {'kind': 'ablation_runner_report_v1', 'arms': arms, 'runs': runs}


def test_two_panels_keep_explicit_arm_order_and_budget_endpoints():
    report = _synthetic_report()
    svg, digest = render_figure8_svg(report, analyze_report(report, n_resamples=100))
    root = ET.fromstring(svg)
    assert digest == hashlib.sha256(svg.encode('utf-8')).hexdigest()
    labels = [node.text for node in root.iter(SVG + 'text') if node.text in {'wide', 'narrow'}]
    assert labels == ['wide', 'wide', 'narrow', 'narrow']
    assert {node.get('data-x-min') for node in root.iter() if node.get('data-x-min')} == {'2'}
    assert {node.get('data-x-max') for node in root.iter() if node.get('data-x-max')} == {'9'}
    assert any(node.text == '2' for node in root.iter(SVG + 'text'))
    assert any(node.text == '9' for node in root.iter(SVG + 'text'))


def test_constant_curves_and_missing_observations_are_rendered_safely():
    constant_report = _synthetic_report(constant=True)
    constant_svg, _ = render_figure8_svg(constant_report, analyze_report(constant_report, n_resamples=100))
    assert '4' in constant_svg
    report = _synthetic_report(missing=True)
    # A true zero is an observation; None is a gap. Keep both in one curve.
    report['arms']['narrow']['sample_efficiency_curve'][0]['mean'] = 0.0
    svg, _ = render_figure8_svg(report, analyze_report(report, n_resamples=100))
    root = ET.fromstring(svg)
    lines = [node for node in root.iter(SVG + 'polyline') if node.get('stroke') == '#d1495b']
    assert len(lines) == 2
    assert all(len(node.get('points', '').split()) == 1 for node in lines)
    assert any(node.tag == SVG + 'circle' and node.get('fill') == '#d1495b' for node in root.iter())
    assert root.tag == SVG + 'svg'


def test_single_budget_uses_expanded_axis_labels_at_plot_endpoints():
    report = _synthetic_report()
    for arm in report['arms'].values():
        arm['sample_efficiency_curve'] = [
            {'evaluation': 1, 'mean': 2, 'ci95_low': None, 'ci95_high': None}
        ]
    svg, _ = render_figure8_svg(report, analyze_report(report, n_resamples=100))
    root = ET.fromstring(svg)
    ticks = {node.get('x'): node.text for node in root.iter(SVG + 'text')
             if node.get('y') == '405'}
    assert ticks == {'72': '0.5', '466': '1.5'}
    markers = [node for node in root.iter(SVG + 'circle') if node.get('cx') == '269']
    assert len(markers) == 2
    assert root.get('data-x-min') == root.get('data-x-max') == '1'


def test_hostile_labels_are_escaped_and_uncertainty_method_is_named():
    report = _synthetic_report(hostile=True)
    svg, _ = render_figure8_svg(report, analyze_report(report, n_resamples=100))
    root = ET.fromstring(svg)
    texts = [node.text or '' for node in root.iter(SVG + 'text')]
    assert '<script>alert("x")</script>' in texts
    assert 'Bootstrap 95% percentile interval for IQM' in texts
    assert '<script>' not in svg


def test_duplicate_display_labels_keep_statistics_attached_to_arm_keys():
    report = _synthetic_report()
    report['arms']['narrow']['plan']['name'] = 'same label'
    report['arms']['wide']['plan']['name'] = 'same label'
    stats = {'kind': 'ablation_replicate_stats_v1', 'arms': {
        'wide': {'iqm': 1.0, 'iqm_ci95': [0.5, 1.5]},
        'narrow': {'iqm': 8.0, 'iqm_ci95': [7.5, 8.5]},
    }}
    svg, _ = render_figure8_svg(report, stats)
    root = ET.fromstring(svg)
    y_min, y_max = float(root.get('data-y-min')), float(root.get('data-y-max'))
    iqm_markers = [node for node in root.iter(SVG + 'circle')
                   if node.get('fill') in {'#1769aa', '#d1495b'} and float(node.get('cx')) > 500]
    assert len(iqm_markers) == 2
    # Wider and narrower arm values occupy their own ordered right-panel markers.
    assert float(iqm_markers[0].get('cy')) > float(iqm_markers[1].get('cy'))
    assert 'same label' in [node.text for node in root.iter(SVG + 'text')]


def test_emitted_bytes_are_repeatable():
    report = _synthetic_report()
    stats = analyze_report(report, seed=19, n_resamples=100)
    first = render_figure8_svg(report, stats)
    second = render_figure8_svg(report, stats)
    assert first == second
