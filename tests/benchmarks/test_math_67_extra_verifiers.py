"""Offline checks for exact finite construction verifiers."""

import sys
from itertools import product

import pytest

from libreevolve.problems.benchmarks.math_67_extra_verifiers import (
    MAX_DIMENSION,
    MAX_PRIME,
    MAX_SIDON_BITS,
    MAX_SIDON_ELEMENTS,
    verify_kakeya,
    verify_sidon,
)


def test_sidon_valid_and_diagonal_collision() -> None:
    assert verify_sidon([0, 1, 4, 6]).valid
    result = verify_sidon([0, 1, 2])
    assert not result.valid
    assert result.collision == ((0, 2), (1, 1), 2)


def test_sidon_duplicates_and_invalid_values() -> None:
    result = verify_sidon([5, 5])
    assert not result.valid
    assert result.duplicate == (0, 1)
    for values in ([1, True], [1, 2.0], list(range(MAX_SIDON_ELEMENTS + 1))):
        assert not verify_sidon(values).valid


@pytest.mark.parametrize("sign", [1, -1])
def test_sidon_integer_bit_length_limit(sign: int) -> None:
    assert verify_sidon([0, sign * ((1 << MAX_SIDON_BITS) - 1)]).valid
    result = verify_sidon([0, sign * (1 << MAX_SIDON_BITS)])
    assert not result.valid
    assert result.issue == "element bit length limit exceeded"


def test_sidon_rejects_large_distinct_values_before_sum_enumeration() -> None:
    values = [(1 << 65536) + (1 << i) for i in range(MAX_SIDON_ELEMENTS)]
    assert verify_sidon(values).issue == "element bit length limit exceeded"


def test_sidon_scaled_powers_with_identical_integer_hashes() -> None:
    # Distinct binary sums stay distinct after scaling, but all hash to zero.
    scale = sys.hash_info.modulus
    assert verify_sidon([scale << i for i in range(960)]).valid
    result = verify_sidon([-3 * scale, -2 * scale, -scale])
    assert result.collision == ((0, 2), (1, 1), -4 * scale)


@pytest.mark.parametrize("sign", [1, -1])
def test_kakeya_coordinate_bit_length_limit(sign: int) -> None:
    limit = 1 << 1024
    assert verify_kakeya([(0,), (sign * (limit - 1),)], 2, 1).valid
    result = verify_kakeya([(0, sign * limit)], 2, 2)
    assert not result.valid
    assert result.issue == "coordinate bit length limit exceeded"


def test_kakeya_full_plane_and_missing_direction() -> None:
    plane = list(product(range(3), repeat=2))
    assert verify_kakeya(plane, 3, 2).valid
    result = verify_kakeya([(0, 0), (1, 0), (2, 0)], 3, 2)
    assert not result.valid
    assert result.missing_direction == (0, 1)


def test_kakeya_normalizes_coordinates_and_directions() -> None:
    assert verify_kakeya([(0, 0), (1, 0), (0, 1)], 2, 2).valid
    assert verify_kakeya([(0, 0), (3, 0), (0, -3)], 2, 2).valid


@pytest.mark.parametrize("points, prime, dimension", [
    ([], 4, 2), ([], 1, 2), ([], MAX_PRIME + 1, 2),
    ([], 2, 0), ([], 2, MAX_DIMENSION + 1),
    ([(0,)], 2, 2), ([(0, True)], 2, 2),
    ([(0, 0), (2, 0)], 2, 2),
    ([], 2, True), ([], True, 2),
    ([], 31, 4),
])
def test_kakeya_rejects_unsupported_or_malformed_inputs(points, prime, dimension) -> None:
    assert not verify_kakeya(points, prime, dimension).valid


def test_all_subsets_of_binary_plane_against_line_oracle() -> None:
    plane = list(product(range(2), repeat=2))
    directions = [(0, 1), (1, 0), (1, 1)]
    for mask in range(1 << len(plane)):
        points = {point for i, point in enumerate(plane) if mask & (1 << i)}
        expected = all(
            any(tuple(a ^ b for a, b in zip(point, direction)) in points for point in points)
            for direction in directions
        )
        assert verify_kakeya(sorted(points), 2, 2).valid == expected
