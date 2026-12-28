"""Exact packing checks use artificial configurations, not published results."""
from fractions import Fraction as F

import pytest
import numpy as np

from libreevolve.problems.benchmarks.hexagon_packing import (
    Hexagon, Quadratic, verify_hexagon_packing,
)

S = Quadratic(0, 1)


def grid(n=12):
    return [Hexagon((4 * (i % 4) - 6, 4 * (i // 4) - 4)) for i in range(n)]


@pytest.mark.parametrize("n", [11, 12])
def test_spacious_grid(n):
    result = verify_hexagon_packing(grid(n), 20)
    assert result.valid, result.issues


def test_rotated_contact_and_tiny_penetration():
    items = grid()
    items[0] = Hexagon((0, 0))
    items[1] = Hexagon((1 + S / 2, 0), S / 2, F(1, 2))
    for i in range(2, 12):
        items[i] = Hexagon((20 + 4 * i, 20))
    assert verify_hexagon_packing(items, 100).valid
    items[1] = Hexagon((1 + S / 2 - F(1, 10**30), 0), S / 2, F(1, 2))
    result = verify_hexagon_packing(items, 100)
    assert not result.valid
    assert any("overlap" in issue for issue in result.issues)


def test_outer_boundary_and_escaping_vertex():
    items = grid(11)
    items[0] = Hexagon((19, 0))
    assert verify_hexagon_packing(items, 20).valid
    items[0] = Hexagon((19 + F(1, 10**30), 0))
    result = verify_hexagon_packing(items, 20)
    assert not result.valid
    assert any("outside" in issue for issue in result.issues)


@pytest.mark.parametrize("value", [F(2**60), F(np.int64(2**60))])
def test_large_integer_fraction_cannot_escape_container(value):
    items = grid()
    items[0] = Hexagon((value, 0))
    result = verify_hexagon_packing(items, 128)
    assert not result.valid
    assert "hexagon 0 has a vertex outside the container" in result.issues


def test_fraction_components_use_python_integers():
    value = F(np.int64(3), np.int64(7))
    coefficient = Quadratic(value, value)
    for part in (coefficient.a, coefficient.b):
        assert type(part.numerator) is int
        assert type(part.denominator) is int
        assert part == F(3, 7)


@pytest.mark.parametrize("cosine,sine", [(1, 1), (0.8660254, 0.5), (True, 0)])
def test_invalid_rotation_is_rejected(cosine, sine):
    items = grid()
    items[0] = Hexagon((0, 0), cosine, sine)
    result = verify_hexagon_packing(items, 20)
    assert not result.valid
    assert any("rotation" in issue for issue in result.issues)


@pytest.mark.parametrize("items,side", [(grid(10), 20), (grid(12), 0), (grid(12), 20.0), (None, 20)])
def test_invalid_inputs_fail_closed(items, side):
    assert not verify_hexagon_packing(items, side).valid


def test_coincident_hexagons_overlap():
    items = grid()
    items[1] = items[0]
    assert any("overlap" in issue for issue in verify_hexagon_packing(items, 20).issues)


def test_separation_requires_axes_from_rotated_polygon():
    items = grid()
    items[0] = Hexagon((0, 0))
    # No edge normal of the unrotated hexagon separates this pair.
    items[1] = Hexagon((F(7, 10), F(18, 10)), S / 2, F(1, 2))
    for i in range(2, 12):
        items[i] = Hexagon((20 + 4 * i, 20))
    assert verify_hexagon_packing(items, 100).valid
    items[0], items[1] = items[1], items[0]
    assert verify_hexagon_packing(items, 100).valid


@pytest.mark.parametrize("direction", [
    (1, 0), (F(1, 2), S / 2), (-F(1, 2), S / 2),
    (-1, 0), (-F(1, 2), -S / 2), (F(1, 2), -S / 2),
])
def test_all_container_sides(direction):
    # Rotate the inner hexagon to align with the direction of the outer vertex.
    x, y = direction
    items = grid(11)
    items[0] = Hexagon((19 * x, 19 * y), x, y)
    assert verify_hexagon_packing(items, 20).valid
    items[0] = Hexagon(((19 + F(1, 10**25)) * x, (19 + F(1, 10**25)) * y), x, y)
    assert any("outside" in issue for issue in verify_hexagon_packing(items, 20).issues)


@pytest.mark.parametrize("value", ["1e1000000000", "1e-1000000000", "9" * 65, "1/" + "9" * 65])
def test_oversized_rational_strings_are_rejected(value):
    assert not verify_hexagon_packing(grid(), value).valid
    items = grid()
    items[0] = Hexagon((value, 0))
    assert not verify_hexagon_packing(items, 20).valid
    items[0] = Hexagon((0, 0), value, 0)
    assert not verify_hexagon_packing(items, 20).valid
    with pytest.raises(ValueError):
        Quadratic(0, value)


def test_bounded_rational_strings_are_supported():
    assert Quadratic("-" + "9" * 64 + "/" + "9" * 64) == -1
    assert Quadratic("1.25") == F(5, 4)
    assert verify_hexagon_packing(grid(), "20").valid
