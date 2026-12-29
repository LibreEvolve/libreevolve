"""Offline checks for the bounded prime-field Nikodym verifier."""

from itertools import product

import pytest

from libreevolve.problems.benchmarks import nikodym_verifier
from libreevolve.problems.benchmarks.nikodym_verifier import verify_nikodym


def _oracle(points: set[tuple[int, ...]], prime: int, dimension: int) -> bool:
    """Simple direct definition, without direction normalization or shortcuts."""
    ambient = list(product(range(prime), repeat=dimension))
    directions = [d for d in product(range(prime), repeat=dimension) if any(d)]
    for x in ambient:
        found = False
        for direction in directions:
            if all(
                tuple((x[k] + t * direction[k]) % prime for k in range(dimension)) in points
                for t in range(1, prime)
            ):
                found = True
                break
        if not found:
            return False
    return True


def test_complete_field_is_nikodym() -> None:
    points = list(product(range(3), repeat=2))
    result = verify_nikodym(points, 3, 2)
    assert result.valid
    assert result.issue == ""
    assert result.missing_point is None


def test_coordinates_are_normalized_modulo_prime() -> None:
    points = [(x + (3 if x == 2 else 0), y - 3) for x, y in product(range(3), repeat=2)]
    assert verify_nikodym(points, 3, 2).valid


def test_empty_set_returns_first_missing_point() -> None:
    result = verify_nikodym([], 3, 2)
    assert not result.valid
    assert result.missing_point == (0, 0)


def test_punctured_plane_is_nikodym() -> None:
    # At the origin any direction works; at every other point choose a
    # direction not parallel to that point, so its nonzero ray avoids origin.
    points = [point for point in product(range(3), repeat=2) if point != (0, 0)]
    assert verify_nikodym(points, 3, 2).valid


@pytest.mark.parametrize(
    "points, prime, dimension",
    [
        ([(0,)], 3, 2),
        ([(0, True)], 3, 2),
        ([(0.0, 1)], 3, 2),
        ([0, 1], 3, 2),
        ([(0, 0), (3, 0)], 3, 2),
        ([], 4, 2),
        ([], 1, 2),
        ([], 3, 0),
        ([], 3, True),
        ([], True, 2),
    ],
)
def test_rejects_malformed_duplicate_and_composite_inputs(points, prime, dimension) -> None:
    assert not verify_nikodym(points, prime, dimension).valid


def test_coordinate_bit_length_is_bounded() -> None:
    result = verify_nikodym([(1 << 1024, 0)], 3, 2)
    assert not result.valid
    assert result.issue == "coordinate bit length limit exceeded"


def test_missing_point_witness_is_deterministic_and_lexicographic() -> None:
    points = [(0, 0), (1, 0), (2, 0)]
    first = verify_nikodym(points, 3, 2)
    second = verify_nikodym(list(reversed(points)), 3, 2)
    assert not first.valid and not second.valid
    assert first.missing_point == second.missing_point == (0, 1)


def test_enumeration_limit_is_checked_before_direction_enumeration(monkeypatch) -> None:
    def forbidden_enumeration(*args, **kwargs):
        raise AssertionError("direction enumeration began before work limit")

    monkeypatch.setattr(nikodym_verifier, "product", forbidden_enumeration)
    result = verify_nikodym([], 31, 4)
    assert not result.valid
    assert result.issue == "enumeration limit exceeded"


def test_all_subsets_of_binary_plane_against_independent_oracle() -> None:
    ambient = list(product(range(2), repeat=2))
    for mask in range(1 << len(ambient)):
        points = {point for i, point in enumerate(ambient) if mask & (1 << i)}
        expected = _oracle(points, 2, 2)
        assert verify_nikodym(sorted(points), 2, 2).valid == expected
