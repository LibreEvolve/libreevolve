"""Offline checks for deterministic, inert geometry SVG artifacts."""
import hashlib
import math
import xml.etree.ElementTree as ET
from fractions import Fraction

import pytest
import numpy as np

from libreevolve.tools.render_geometry_svg import (
    render_circle_packing_svg,
    render_hexagon_packing_svg,
    render_point_set_svg,
    render_step_function_svg,
)

NS = {'s': 'http://www.w3.org/2000/svg'}
TITLE = '</title><script>alert("x")</script><image href="https://example.org/x"/>&'


# Fixed sample construction: 26 equal disks in the unit square.
UNIT_SQUARE_CIRCLES = [
    (column / 5 + 0.1, row * 0.16 + 0.1, 0.04)
    for row in range(6) for column in range(5)
][:26]

# The unit right triangle has vertices (0, 0), (1, 0), and (0, 1).
# These distinct points lie on a shallow parabola strictly inside it.
UNIT_TRIANGLE = ((0, 0), (1, 0), (0, 1))
UNIT_TRIANGLE_POINTS = [
    (x, x * (1 - x) / 4) for x in (i / 12 for i in range(1, 12))
]


def fixtures():
    circles = UNIT_SQUARE_CIRCLES
    points = UNIT_TRIANGLE_POINTS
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


def test_sample_circles_are_contained_and_pairwise_separated():
    for x, y, radius in UNIT_SQUARE_CIRCLES:
        assert radius > 0
        assert radius <= x <= 1 - radius
        assert radius <= y <= 1 - radius
    for index, (x1, y1, r1) in enumerate(UNIT_SQUARE_CIRCLES):
        for x2, y2, r2 in UNIT_SQUARE_CIRCLES[index + 1:]:
            assert math.hypot(x1 - x2, y1 - y2) >= r1 + r2


def test_sample_circle_svg_preserves_all_circle_geometry():
    root = ET.fromstring(render_circle_packing_svg(UNIT_SQUARE_CIRCLES).svg)
    circles = root.findall('s:circle', NS)
    assert [(float(circle.get('cx')), float(circle.get('cy')),
             float(circle.get('r'))) for circle in circles] == UNIT_SQUARE_CIRCLES


def test_sample_points_are_inside_triangle_and_every_triple_is_non_collinear():
    (ax, ay), (bx, by), (cx, cy) = UNIT_TRIANGLE
    assert (ax, ay, bx, by, cx, cy) == (0, 0, 1, 0, 0, 1)
    for x, y in UNIT_TRIANGLE_POINTS:
        assert x >= 0 and y >= 0 and x + y <= 1
    for i, (x1, y1) in enumerate(UNIT_TRIANGLE_POINTS):
        for j in range(i + 1, len(UNIT_TRIANGLE_POINTS)):
            x2, y2 = UNIT_TRIANGLE_POINTS[j]
            for x3, y3 in UNIT_TRIANGLE_POINTS[j + 1:]:
                determinant = ((x2 - x1) * (y3 - y1)
                               - (y2 - y1) * (x3 - x1))
                assert determinant != 0


def test_sample_point_svg_preserves_all_point_centers():
    root = ET.fromstring(render_point_set_svg(UNIT_TRIANGLE_POINTS).svg)
    markers = root.findall('s:circle', NS)
    assert [(float(marker.get('cx')), float(marker.get('cy')))
            for marker in markers] == UNIT_TRIANGLE_POINTS


def test_geometry_coordinates_and_viewbox_preserve_scale():
    artifact = render_circle_packing_svg([(2, 3, 1), (7, 5, 2)])
    root = ET.fromstring(artifact.svg)
    circles = root.findall('s:circle', NS)
    assert [(float(c.get('cx')), float(c.get('cy')), float(c.get('r'))) for c in circles] == [
        (2, 3, 1), (7, 5, 2)]
    x, y, w, h = map(float, root.get('viewBox').split())
    assert x <= 1 and y <= 2 and x + w >= 9 and y + h >= 7


@pytest.mark.parametrize('x,y,radius', [(1e20, 1e20, 10), (-1e20, 1e20, 10)])
def test_circle_viewbox_encloses_extents_at_large_offsets(x, y, radius):
    root = ET.fromstring(render_circle_packing_svg([(x, y, radius)]).svg)
    left, top, width, height = map(Fraction, root.get('viewBox').split())
    x, y, radius = map(Fraction, (x, y, radius))
    assert left <= x - radius and left + width >= x + radius
    assert top <= y - radius and top + height >= y + radius


@pytest.mark.parametrize('circle', [(0, 0, 8.5e307), (-1.69e308, 0, 1e307)])
def test_circle_viewbox_falls_back_when_padding_overflows(circle):
    root = ET.fromstring(render_circle_packing_svg([circle]).svg)
    left, top, width, height = map(Fraction, root.attrib['viewBox'].split())
    assert all(math.isfinite(value) for value in (left, top, width, height))
    assert width > 0 and height > 0
    shape = root.find('s:circle', NS)
    assert shape is not None
    x, y, radius = (Fraction(shape.attrib[key]) for key in ('cx', 'cy', 'r'))
    assert tuple(map(float, (x, y, radius))) == circle
    assert left <= x - radius and x + radius <= left + width
    assert top <= y - radius and y + radius <= top + height


def test_point_markers_retain_centers_and_have_positive_radii():
    points = fixtures()[1][1]
    root = ET.fromstring(render_point_set_svg(points).svg)
    markers = root.findall('s:circle', NS)
    assert [(float(c.get('cx')), float(c.get('cy'))) for c in markers] == points
    assert all(float(c.get('r')) > 0 for c in markers)


@pytest.mark.parametrize('points', [
    [(1e16, 0), (1e16, 1)],
    [(-1e16, 0), (-1e16, 1)],
    [(0, 1e16), (1, 1e16)],
    [(0, -1e16), (1, -1e16)],
])
def test_point_viewbox_encloses_emitted_marker_extents(points):
    root = ET.fromstring(render_point_set_svg(points).svg)
    left, top, width, height = map(Fraction, root.get('viewBox').split())
    for marker in root.findall('s:circle', NS):
        x, y, radius = map(Fraction, (marker.get('cx'), marker.get('cy'), marker.get('r')))
        assert left <= x - radius and left + width >= x + radius
        assert top <= y - radius and top + height >= y + radius


@pytest.mark.parametrize('start,end', [(1e20, 1e20 + 16384), (-1e20 - 16384, -1e20)])
def test_step_viewbox_encloses_emitted_path(start, end):
    root = ET.fromstring(render_step_function_svg([(start, end, 0)]).svg)
    left, top, width, height = map(Fraction, root.get('viewBox').split())
    _, x, y, _, endpoint = root.find('s:path', NS).get('d').split()
    x, y, endpoint = map(Fraction, (x, y, endpoint))
    assert left <= x <= left + width
    assert left <= endpoint <= left + width
    assert top <= y <= top + height


def test_point_markers_reject_underflowed_radius():
    with pytest.raises(ValueError, match='point radius'):
        render_point_set_svg([(0, 0), (1e-322, 0)])


@pytest.mark.parametrize('render,data', [
    (render_point_set_svg, [(2**53, 0), (2**53 + 1, 0)]),
    (render_point_set_svg, [(2**53, 0), (Fraction(2**53 + 1, 1), 0)]),
    (render_circle_packing_svg, [(0, 0, Fraction(2**53 + 1, 1))]),
    (render_step_function_svg, [(2**53 - 2, 2**53, 1), (2**53 + 1, 2**53 + 4, 2)]),
])
def test_rejects_integer_coordinates_rounded_by_float_conversion(render, data):
    with pytest.raises(ValueError, match='integer coordinate'):
        render(data)


NEAR_ONE = 1 + Fraction(1, 10**20)


@pytest.mark.parametrize('render,data', [
    (render_point_set_svg, [(1, 0), (NEAR_ONE, 0)]),
    (render_point_set_svg, [(0, NEAR_ONE), (2, 3), (0, 1)]),
    (render_circle_packing_svg, [(1, 0, 1), (NEAR_ONE, 0, 1)]),
    (render_circle_packing_svg, [(0, 0, 1), (0, 0, NEAR_ONE)]),
    (render_hexagon_packing_svg, [[(0, 0), (1, 0), (NEAR_ONE, 0), (2, 1), (1, 2), (0, 1)]]),
    (render_step_function_svg, [(0, 1, 1), (1, 2, NEAR_ONE)]),
])
def test_rejects_distinct_values_that_round_to_the_same_coordinate(render, data):
    with pytest.raises(ValueError, match='distinct'):
        render(data)


def test_equal_points_and_independent_axes_can_share_float_values():
    points = [(1, NEAR_ONE), (Fraction(1), NEAR_ONE)]
    root = ET.fromstring(render_point_set_svg(map(iter, points)).svg)
    assert len(root.findall('s:circle', NS)) == 2


def test_accepts_exactly_representable_large_integers():
    n = 2**53
    assert render_point_set_svg([(n, 0), (n + 2, 0)]).svg


@pytest.mark.parametrize('offset', [Fraction(1, 10**20), -Fraction(1, 10**20)])
def test_steps_reject_original_endpoints_that_round_to_same_float(offset):
    with pytest.raises(ValueError, match='contiguous'):
        render_step_function_svg([(0, 1, 1), (1 + offset, 2, 2)])


@pytest.mark.parametrize('start', [1.0004, 0.9998])
def test_steps_reject_mixed_precision_gaps_and_overlaps(start):
    with pytest.raises(ValueError, match='contiguous'):
        render_step_function_svg([(0.999, np.float16(1), 0), (start, 1.001, 0.001)])


def test_steps_accept_mixed_precision_narrow_contiguous_bins():
    root = ET.fromstring(render_step_function_svg([
        (0.999, 1.0, 0), (np.float16(1), 1.0004, 0.001),
    ]).svg)
    paths = root.findall('s:path', NS)
    assert Fraction(paths[0].get('d').split()[4]) == Fraction(paths[1].get('d').split()[1])
    assert Fraction(paths[1].get('d').split()[4]) > Fraction(paths[1].get('d').split()[1])


def test_mixed_precision_collision_is_detected_in_shared_coordinates():
    with pytest.raises(ValueError, match='distinct'):
        render_point_set_svg([(np.float16(1), 0), (NEAR_ONE, 0)])


@pytest.mark.parametrize('radius', [Fraction(1, 10**400), Fraction(-1, 10**400)])
def test_circle_rejects_nonzero_radius_that_underflows(radius):
    with pytest.raises(ValueError, match='too small'):
        render_circle_packing_svg([(0, 0, radius)])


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
    (render_circle_packing_svg, [(0, 0, 9.1e307)]),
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
