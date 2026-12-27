"""Offline checks for deterministic, inert geometry SVG artifacts."""
import hashlib
import math
import xml.etree.ElementTree as ET

import pytest

from libreevolve.tools.render_geometry_svg import (
    render_circle_packing_svg,
    render_hexagon_packing_svg,
    render_point_set_svg,
    render_step_function_svg,
)

NS = {'s': 'http://www.w3.org/2000/svg'}
TITLE = '</title><script>alert("x")</script><image href="https://example.org/x"/>&'


def fixtures():
    circles = [(i % 6 / 6, i // 6 / 5, 0.04) for i in range(26)]
    points = [(i / 10, (i % 4) / 4) for i in range(11)]
    bins = [(i, i + 1, (i % 7) / 7) for i in range(600)]
    hexagons = [[(i * 3 + math.cos(math.pi * j / 3),
                  math.sin(math.pi * j / 3)) for j in range(6)] for i in range(11)]
    return [
        (render_circle_packing_svg, circles, 'circle', 26),
        (render_point_set_svg, points, 'circle', 11),
        (render_step_function_svg, bins, 'path', 600),
        (render_hexagon_packing_svg, hexagons, 'polygon', 11),
    ]


@pytest.mark.parametrize('render,data,tag,count', fixtures())
def test_fixtures_are_deterministic_safe_svg(render, data, tag, count):
    artifact = render(data, title=TITLE)
    assert artifact == render(data, title=TITLE)
    assert artifact.sha256 == hashlib.sha256(artifact.svg.encode('utf-8')).hexdigest()
    root = ET.fromstring(artifact.svg)
    assert root.tag == '{http://www.w3.org/2000/svg}svg'
    assert root.find('s:title', NS).text == TITLE
    assert len(root.findall(f's:{tag}', NS)) == count
    assert all(el.tag.rsplit('}', 1)[-1] in {'svg', 'title', tag} for el in root.iter())
    assert all(not any(key.lower().startswith('on') or 'href' in key.lower()
                       for key in el.attrib) for el in root.iter())
    x, y, width, height = map(float, root.attrib['viewBox'].split())
    assert all(math.isfinite(v) for v in (x, y, width, height))
    assert width > 0 and height > 0
    assert root.attrib['preserveAspectRatio'] == 'xMidYMid meet'


def test_geometry_coordinates_and_viewbox_preserve_scale():
    artifact = render_circle_packing_svg([(2, 3, 1), (7, 5, 2)])
    root = ET.fromstring(artifact.svg)
    circles = root.findall('s:circle', NS)
    assert [(float(c.get('cx')), float(c.get('cy')), float(c.get('r'))) for c in circles] == [
        (2, 3, 1), (7, 5, 2)]
    x, y, w, h = map(float, root.get('viewBox').split())
    assert x <= 1 and y <= 2 and x + w >= 9 and y + h >= 7


def test_steps_and_hexagons_retain_explicit_coordinates():
    root = ET.fromstring(render_step_function_svg([(1, 2, 3), (2, 4, -1)]).svg)
    paths = root.findall('s:path', NS)
    assert paths[0].get('d') == 'M 1 3 H 2 V -1'
    assert paths[1].get('d') == 'M 2 -1 H 4'
    vertices = [(0, 0), (1, 0), (2, 1), (1, 2), (0, 2), (-1, 1)]
    root = ET.fromstring(render_hexagon_packing_svg([vertices]).svg)
    assert root.find('s:polygon', NS).get('points') == '0,0 1,0 2,1 1,2 0,2 -1,1'


@pytest.mark.parametrize('render,data', [
    (render_circle_packing_svg, [(0, 0, -1)]),
    (render_circle_packing_svg, [(float('nan'), 0, 1)]),
    (render_point_set_svg, [(0, float('inf'))]),
    (render_step_function_svg, [(1, 0, 2)]),
    (render_step_function_svg, [(0, 1, 1), (2, 3, 2)]),
    (render_hexagon_packing_svg, [[(0, 0)] * 5]),
    (render_hexagon_packing_svg, [[(float('inf'), 0)] * 6]),
    (render_point_set_svg, [(True, 0)]),
    (render_point_set_svg, [(1e308, 1e308), (-1e308, -1e308)]),
])
def test_rejects_invalid_geometry(render, data):
    with pytest.raises(ValueError):
        render(data)


@pytest.mark.parametrize('render,_,__,___', fixtures())
def test_empty_and_invalid_xml_title_are_rejected(render, _, __, ___):
    with pytest.raises(ValueError):
        render([])
    with pytest.raises(ValueError):
        render(_, title='bad\x00title')
