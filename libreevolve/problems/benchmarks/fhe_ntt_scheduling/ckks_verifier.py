"""Independent exact arithmetic checks for CKKS-style RNS polynomial kernels.

This module verifies supplied results; it does not implement encryption or an
NTT. Inputs use limb-major coefficient arrays and canonical residues.
"""

from __future__ import annotations

from collections.abc import Sequence
from math import ceil, gcd
from typing import TypedDict

REGISTER_CAPACITY = 32


class CostBreakdown(TypedDict):
    degree: int
    limb_count: int
    register_pressure: int
    spill_cycles: int
    matrix_cycles: int
    vector_cycles: int
    simulated_cycles: int


def _limbs(values: Sequence[Sequence[int]], moduli: Sequence[int], name: str
           ) -> tuple[tuple[tuple[int, ...], ...], int]:
    """Validate limb-major values before arithmetic or cost is credited."""
    if (not isinstance(values, Sequence) or isinstance(values, (str, bytes)) or
            not isinstance(moduli, Sequence) or isinstance(moduli, (str, bytes))):
        raise ValueError(f'{name} and moduli must be sequences')
    if not moduli or len(values) != len(moduli):
        raise ValueError('each nonempty residue limb needs one modulus')
    if any(type(q) is not int or q <= 1 for q in moduli):
        raise ValueError('moduli must be integers greater than one')
    if any(gcd(q, other) != 1 for i, q in enumerate(moduli) for other in moduli[i + 1:]):
        raise ValueError('RNS moduli must be pairwise coprime')
    normalized: list[tuple[int, ...]] = []
    degree = 0
    for limb in values:
        if not isinstance(limb, Sequence) or isinstance(limb, (str, bytes)):
            raise ValueError(f'{name} limbs must be coefficient sequences')
        if not degree:
            degree = len(limb)
            if degree < 1:
                raise ValueError('polynomial degree must be positive')
        elif len(limb) != degree:
            raise ValueError('all residue limbs must have the same degree')
        q = moduli[len(normalized)]
        if any(type(value) is not int or not 0 <= value < q for value in limb):
            raise ValueError('residues must be canonical integers for their modulus')
        normalized.append(tuple(limb))
    return tuple(normalized), degree


def verify_product(a: Sequence[Sequence[int]], b: Sequence[Sequence[int]],
                   supplied: Sequence[Sequence[int]], moduli: Sequence[int]) -> bool:
    """Check negacyclic products independently modulo every RNS limb.

    Invalid dimensions, moduli, or residue encodings raise ``ValueError``.
    A well-formed but incorrect supplied product returns ``False``.
    """
    left, degree = _limbs(a, moduli, 'a')
    right, right_degree = _limbs(b, moduli, 'b')
    result, result_degree = _limbs(supplied, moduli, 'supplied')
    if degree != right_degree or degree != result_degree:
        raise ValueError('all polynomial inputs must have the same degree')
    for x, y, actual, q in zip(left, right, result, moduli):
        expected = [0] * degree
        for i, x_i in enumerate(x):
            for j, y_j in enumerate(y):
                index = i + j
                expected[index % degree] += (-1 if index >= degree else 1) * x_i * y_j
        if tuple(value % q for value in expected) != actual:
            return False
    return True


def verify_automorphism(coefficients: Sequence[Sequence[int]],
                        supplied: Sequence[Sequence[int]], permutation: int,
                        degree: int, moduli: Sequence[int]) -> bool:
    """Check ``x -> x**permutation`` in each limb of ``Z[X]/(X**degree + 1)``."""
    if type(degree) is not int or degree < 1:
        raise ValueError('degree must be a positive integer')
    if (type(permutation) is not int or not 1 <= permutation < 2 * degree or
            gcd(permutation, 2 * degree) != 1):
        raise ValueError('permutation must be canonical and coprime to twice the degree')
    values, actual_degree = _limbs(coefficients, moduli, 'coefficients')
    outputs, output_degree = _limbs(supplied, moduli, 'supplied')
    if actual_degree != degree or output_degree != degree:
        raise ValueError('limbs must match the declared degree')
    for limb, output, q in zip(values, outputs, moduli):
        mapped = [0] * degree
        for index, value in enumerate(limb):
            exponent = index * permutation % (2 * degree)
            if exponent >= degree:
                mapped[exponent - degree] = -value
            else:
                mapped[exponent] = value
        if tuple(value % q for value in mapped) != output:
            return False
    return True


def cost_breakdown(degree: int, limb_count: int, vector_tile: int,
                   register_tile: int) -> CostBreakdown:
    """Estimate one modeled transform; this standalone estimate grants no credit."""
    params = (degree, limb_count, vector_tile, register_tile)
    if any(type(value) is not int for value in params):
        raise ValueError('cost parameters must be integers')
    if degree < 1 or limb_count < 1:
        raise ValueError('degree and limb count must be positive')
    if not 1 <= vector_tile <= 32 or not 1 <= register_tile <= 16:
        raise ValueError('schedule tiles must be in the ranges 1..32 and 1..16')
    matrix = vector = spills = pressure = 0
    for row in range(0, degree, register_tile):
        rows = min(register_tile, degree - row)
        for col in range(0, degree, vector_tile):
            cols = min(vector_tile, degree - col)
            pressure = max(pressure, rows * cols)
            matrix += 4 * ceil(rows / 4) * ceil(cols / 4)
            vector += ceil(rows / 4)
            spills += 2 * max(0, rows * cols - REGISTER_CAPACITY)
    matrix *= limb_count
    vector *= limb_count
    spills *= limb_count
    return {
        'degree': degree,
        'limb_count': limb_count,
        'register_pressure': pressure,
        'spill_cycles': spills,
        'matrix_cycles': matrix,
        'vector_cycles': vector,
        'simulated_cycles': matrix + vector + spills,
    }


class VerificationScore(TypedDict):
    is_valid: bool
    quality: float
    simulated_cycles: int
    cost: CostBreakdown | None


def verify_and_score(a: Sequence[Sequence[int]], b: Sequence[Sequence[int]],
                     product: Sequence[Sequence[int]],
                     coefficients: Sequence[Sequence[int]],
                     automorphism: Sequence[Sequence[int]],
                     moduli: Sequence[int], permutation: int,
                     vector_tile: int, register_tile: int) -> VerificationScore:
    """Validate both arithmetic results before assigning modeled cost credit."""
    if (type(vector_tile) is not int or type(register_tile) is not int or
            not 1 <= vector_tile <= 32 or not 1 <= register_tile <= 16):
        raise ValueError('schedule tiles must be in the ranges 1..32 and 1..16')
    valid_product = verify_product(a, b, product, moduli)
    degree = len(a[0]) if a and isinstance(a[0], Sequence) else 0
    valid_automorphism = verify_automorphism(
        coefficients, automorphism, permutation, degree, moduli)
    if not valid_product or not valid_automorphism:
        return {'is_valid': False, 'quality': 0.0, 'simulated_cycles': 0, 'cost': None}
    cost = cost_breakdown(degree, len(moduli), vector_tile, register_tile)
    return {'is_valid': True, 'quality': 1.0 / cost['simulated_cycles'],
            'simulated_cycles': cost['simulated_cycles'], 'cost': cost}
