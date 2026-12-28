"""Compare angular verifiers against an exact, independent unit-vector oracle."""

from fractions import Fraction as F
from itertools import combinations, permutations, product

import pytest

from libreevolve.problems.benchmarks.combinatorial_geometry import verify_spherical_code
from libreevolve.problems.benchmarks.geometry_validators import verify_kissing_configuration


BOUND = F(1, 2)
E1 = (F(1), F(0), F(0), F(0))
MINUS_E1 = tuple(-x for x in E1)
EQUAL = (F(1, 2),) * 4
# Rational rotations of EQUAL in the first two coordinates by t = +/- 1/100.
BELOW = (F(9799, 20002), F(10199, 20002), F(1, 2), F(1, 2))
ABOVE = (F(10199, 20002), F(9799, 20002), F(1, 2), F(1, 2))


@pytest.mark.parametrize(
    "points, expected_max",
    [
        pytest.param((E1, EQUAL), BOUND, id="equality"),
        pytest.param((E1, BELOW), BELOW[0], id="below"),
        pytest.param((E1, ABOVE), ABOVE[0], id="above"),
        pytest.param((E1, MINUS_E1), F(-1), id="antipodal"),
        pytest.param((E1, EQUAL, E1), F(1), id="duplicate"),
    ],
)
def test_angular_agreement_under_symmetries(points, expected_max) -> None:
    assert all(sum(x * x for x in p) == 1 for p in points)
    maximum = max(sum(a * b for a, b in zip(p, q)) for p, q in combinations(points, 2))
    assert maximum == expected_max
    expected = maximum <= BOUND

    # Test each kind of symmetry individually and in combination.
    coordinate_orders = ((0, 1, 2, 3), (3, 1, 0, 2), (1, 2, 3, 0))
    for point_order, axes, signs in product(
        permutations(range(len(points))), coordinate_orders, product((-1, 1), repeat=4)
    ):
        transformed = tuple(
            tuple(signs[j] * points[i][axes[j]] for j in range(4)) for i in point_order
        )
        transformed_max = max(
            sum(a * b for a, b in zip(p, q)) for p, q in combinations(transformed, 2)
        )
        assert transformed_max == maximum
        kissing = verify_kissing_configuration(transformed, dimension=4)
        spherical = verify_spherical_code(
            transformed, 4, n=len(transformed), claimed_bound=BOUND, norm_tolerance=0
        )
        assert kissing.valid == expected, kissing.issues
        assert spherical.valid == expected, spherical.issues

        # Only the kissing checker accepts non-unit rays.
        scaled = tuple(tuple((i + 2) * x for x in p) for i, p in enumerate(transformed))
        scaled_result = verify_kissing_configuration(scaled, dimension=4)
        assert scaled_result.valid == expected, scaled_result.issues


def test_inverted_inequality_is_caught() -> None:
    points = (E1, ABOVE)
    maximum = max(sum(a * b for a, b in zip(p, q)) for p, q in combinations(points, 2))
    assert maximum > BOUND
    # This intentionally wrong oracle must disagree with each real verifier.
    inverted_decision = maximum >= BOUND
    with pytest.raises(AssertionError):
        assert verify_kissing_configuration(points, dimension=4).valid == inverted_decision
    with pytest.raises(AssertionError):
        assert verify_spherical_code(points, 4, claimed_bound=BOUND, norm_tolerance=0).valid == (
            inverted_decision
        )
