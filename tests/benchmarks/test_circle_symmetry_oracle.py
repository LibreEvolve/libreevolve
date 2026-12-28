"""Differential and symmetry checks for the bundled circle packing evaluator."""

from fractions import Fraction
import json
from pathlib import Path

import pytest

from libreevolve.problems.benchmarks.geometry_validators import verify_circle_packing
from libreevolve.problems.examples.circle_packing import validate
from libreevolve.problems.examples.circle_packing.initial_programs.seed import solve


# A 6-column grid leaves room for 26 circles; all numbers are exactly dyadic.
def packing(variant):
    return [
        (Fraction(2 * (i % 6) + 1, 16), Fraction(2 * (i // 6) + 1, 16),
         Fraction(1, 16 if variant == 0 or i < 2 else 32 if (i + variant) % 2 else 16))
        for i in range(26)
    ]


def transform(circles, swap, reflect_x, reflect_y, reverse):
    result = []
    for x, y, r in circles:
        if swap:
            x, y = y, x
        if reflect_x:
            x = 1 - x
        if reflect_y:
            y = 1 - y
        result.append((float(x), float(y), float(r)))
    return result[::-1] if reverse else result


def assert_paths(circles, valid, reason, expected):
    verdict = validate.verify(circles)
    assert (verdict['is_valid'], verdict['reason'], verdict['sum_radii']) == (
        valid, reason, expected
    )
    payload = json.loads(json.dumps([circles], allow_nan=False))
    assert validate.reference_score('', validate.reference_cases(''), payload) == {
        'is_valid': valid, 'score': expected, 'reason': reason
    }
    code = f'def solve(n=26):\n    assert n == 26\n    return {circles!r}\n'
    metrics = validate.evaluate(code)
    assert (metrics['is_valid'], metrics['sum_radii']) == (valid, expected)
    assert metrics['outputs'] == verdict


def symmetries(circles):
    for swap in (False, True):
        for rx in (False, True):
            for ry in (False, True):
                for reverse in (False, True):
                    yield transform(circles, swap, rx, ry, reverse)


@pytest.mark.parametrize('variant', range(3))
def test_dyadic_packings_are_invariant(variant):
    circles = packing(variant)
    total = sum((r for _, _, r in circles), Fraction())
    for witness in symmetries(circles):
        strict = verify_circle_packing(witness, tolerance=0, expected_count=26)
        assert strict.valid and strict.sum_of_radii == total
        assert_paths(witness, True, None, float(total))


def test_strict_and_bundled_boundaries_under_symmetry():
    tangent = packing(0)
    step = Fraction(1, 2**40) + Fraction(1, 2**41)
    overlap = tangent.copy()
    x, y, r = overlap[1]
    overlap[1] = (x - step, y, r)
    wall = tangent.copy()
    x, y, r = wall[0]
    wall[0] = (x - step, y, r)
    # The bundled verifier has 2**-40 slack; test its exact accepted edge too.
    tolerance_edge = tangent.copy()
    x, y, r = tolerance_edge[1]
    tolerance_edge[1] = (x - Fraction(1, 2**40), y, r)
    wall_edge = tangent.copy()
    x, y, r = wall_edge[0]
    wall_edge[0] = (x - Fraction(1, 2**40), y, r)
    total = float(sum((r for _, _, r in tangent), Fraction()))
    for circles, strict_valid, reason in (
        (tangent, True, None),
        (tolerance_edge, False, None),
        (wall_edge, False, None),
        (overlap, False, 'overlap'),
        (wall, False, 'out_of_bounds'),
    ):
        for witness in symmetries(circles):
            strict = verify_circle_packing(witness, tolerance=0, expected_count=26)
            assert strict.valid is strict_valid
            assert_paths(witness, reason is None, reason, total if reason is None else 0.0)


def test_shipped_seed_positive_control():
    circles = solve(26)
    total = sum((Fraction(r) for _, _, r in circles), Fraction())
    assert verify_circle_packing(circles, tolerance=0, expected_count=26).valid
    assert_paths(circles, True, None, float(total))
    seed = Path(validate.__file__).parent / 'initial_programs' / 'seed.py'
    metrics = validate.evaluate(seed.read_text(encoding='utf-8'))
    assert metrics['is_valid'] is True
    assert metrics['sum_radii'] == float(total)
