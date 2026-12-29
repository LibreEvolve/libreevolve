"""Offline checks using synthetic priority samples, not candidate programs."""
from __future__ import annotations

import math
import sys
from xml.etree import ElementTree as ET

import pytest

from libreevolve.tools.scheduling_surface_plot import render_scheduling_surface


SVG = "{http://www.w3.org/2000/svg}"


def _cells(root: ET.Element) -> list[ET.Element]:
    return root.findall(f"{SVG}rect[{SVG}title]")


def test_balanced_residuals_and_linear_sum_have_different_surfaces() -> None:
    axis = [i / 4 for i in range(1, 5)]
    balanced = [[abs(cpu - mem) + 0.5 * (cpu + mem) for cpu in axis] for mem in axis]
    linear = [[cpu + mem for cpu in axis] for mem in axis]
    for grid, expected in [
        (balanced, ["@ @ * +", "+ = = *", "- : = @", ". - + @"]),
        (linear, ["= + * @", "- = + *", ": - = +", ". : - ="]),
    ]:
        surface = render_scheduling_surface(grid)
        assert surface == render_scheduling_surface(grid)
        assert surface.ascii.isascii()
        assert surface.ascii.splitlines()[1:-1] == expected
        root = ET.fromstring(surface.svg)
        cells = _cells(root)
        assert len(cells) == 16
        # Off-diagonal and diagonal samples with identical residual sums.
        assert (cells[4].get("fill") == cells[9].get("fill")) == (grid == linear)


def test_axes_scale_and_escaped_title() -> None:
    title = '<script>"A" & \'B\'</script>'
    surface = render_scheduling_surface([(0, 1), (2, 3)], title=title)
    root = ET.fromstring(surface.svg)
    assert root.tag == SVG + "svg" and root.get("role") == "img"
    assert root.findtext(SVG + "title") == title
    assert root.findtext(SVG + "desc")
    assert {node.tag for node in root.iter()} == {SVG + name for name in ("svg", "title", "desc", "rect", "text")}
    assert {"CPU residual", "Memory residual", "0.5", "1", "Min 0.0", "Max 3.0"} <= {
        node.text for node in root.findall(SVG + "text")
    }
    top_left, top_right, bottom_left, bottom_right = _cells(root)
    assert float(top_left.attrib["y"]) < float(bottom_left.attrib["y"])
    assert float(bottom_left.attrib["x"]) < float(bottom_right.attrib["x"])
    assert top_left.findtext(SVG + "title") == "CPU residual 0.5, memory residual 1.0, priority 2.0"
    legend = [node.get("fill") for node in root.findall(SVG + "rect") if node.find(SVG + "title") is None]
    assert legend[1] == bottom_left.get("fill") != top_right.get("fill") == legend[-1]
    assert surface.ascii.splitlines()[1:] == ["+ @", ". -", "Priority: min 0.0 [.:-=+*@] max 3.0"]


@pytest.mark.parametrize("grid", [[[0]], ((-2, -2), (-2, -2))])
def test_constant_surface_has_one_color_and_no_artificial_range(grid) -> None:
    surface = render_scheduling_surface(grid)
    root = ET.fromstring(surface.svg)
    assert len({node.get("fill") for node in root.findall(SVG + "rect")[1:]}) == 1
    assert f"Constant priority: {float(grid[0][0])}" in surface.svg
    assert surface.ascii.endswith(f"Constant priority: {float(grid[0][0])} [=]")


@pytest.mark.parametrize("low, high", [
    (-sys.float_info.max, sys.float_info.max),
    (0.0, math.ulp(0.0)),
    (1.0, math.nextafter(1.0, 2.0)),
])
def test_extreme_finite_scales_preserve_endpoints(low: float, high: float) -> None:
    surface = render_scheduling_surface([[low, high], [low, high]])
    assert surface.ascii.splitlines()[1:3] == [". @", ". @"]
    assert f"Min {low}" in surface.svg and f"Max {high}" in surface.svg
    assert "inf" not in surface.svg.lower()


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, True, "1", None, 10**400, 2**53 + 1])
def test_reject_invalid_scores(bad) -> None:
    with pytest.raises(ValueError, match="finite"):
        render_scheduling_surface([[bad]])


@pytest.mark.parametrize("grid", [[], [[]], [[1, 2]], [[1, 2], [3]], [[1] * 257] * 257, "seed.py"])
def test_require_bounded_square_grid(grid) -> None:
    with pytest.raises(ValueError, match="square"):
        render_scheduling_surface(grid)


@pytest.mark.parametrize("title", ["", "bad\x00", "bad\ud800", "bad\ufffe"])
def test_reject_invalid_xml_titles(title: str) -> None:
    with pytest.raises(ValueError, match="XML"):
        render_scheduling_surface([[1]], title=title)


def test_no_candidate_calls_iteration_or_numeric_conversion() -> None:
    class Trap:
        def __call__(self, *args, **kwargs):
            pytest.fail("unexpected candidate invocation")

        __iter__ = __float__ = __call__

    trap = Trap()
    for supplied in (trap, [trap], [[trap]], [["choose_machine()"]]):
        with pytest.raises(ValueError):
            render_scheduling_surface(supplied)
