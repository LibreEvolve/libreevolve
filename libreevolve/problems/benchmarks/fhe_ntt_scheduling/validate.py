"""Offline tiled modular-transform benchmark with validator-owned accounting."""

from math import ceil
from random import Random
from collections.abc import Sequence
from typing import TypedDict

Q = 97
GENERATOR = 5
REGISTER_CAPACITY = 32


class EvaluationResult(TypedDict):
    quality: float
    simulated_cycles: int
    spill_cycles: int
    is_valid: bool


def _roots(n: int) -> tuple[int, int]:
    if n not in (8, 16):
        raise ValueError('supported lengths are 8 and 16')
    psi = pow(GENERATOR, (Q - 1) // (2 * n), Q)
    return psi, psi * psi % Q


def scheduled_transform(values: Sequence[int], vector_tile: int, register_tile: int, *,
                        inverse: bool = False, negacyclic: bool = False) -> list[int]:
    """Execute a tiled direct transform; tiles group output rows and input columns."""
    n = len(values)
    psi, omega = _roots(n)
    if inverse:
        omega = pow(omega, -1, Q)
    data = [x % Q for x in values]
    if negacyclic and not inverse:
        data = [x * pow(psi, i, Q) % Q for i, x in enumerate(data)]
    result = [0] * n
    for row in range(0, n, register_tile):
        for col in range(0, n, vector_tile):
            for k in range(row, min(row + register_tile, n)):
                for j in range(col, min(col + vector_tile, n)):
                    result[k] = (result[k] + data[j] * pow(omega, j * k, Q)) % Q
    if inverse:
        scale = pow(n, -1, Q)
        inv_psi = pow(psi, -1, Q)
        result = [x * scale * (pow(inv_psi, i, Q) if negacyclic else 1) % Q
                  for i, x in enumerate(result)]
    return result


def reference_transform(values: Sequence[int], *, inverse: bool = False,
                        negacyclic: bool = False) -> list[int]:
    """Direct definition, separate from the tiled execution loops."""
    n = len(values)
    psi, omega = _roots(n)
    if inverse:
        omega = pow(omega, -1, Q)
    out = []
    for k in range(n):
        total = sum(value * pow(omega, j * k, Q) *
                    (pow(psi, j, Q) if negacyclic and not inverse else 1)
                    for j, value in enumerate(values)) % Q
        if inverse:
            total = total * pow(n, -1, Q) % Q
            if negacyclic:
                total = total * pow(psi, -k, Q) % Q
        out.append(total)
    return out


def scheduled_product(a: Sequence[int], b: Sequence[int], vector_tile: int,
                      register_tile: int, *, negacyclic: bool = False) -> list[int]:
    left = scheduled_transform(a, vector_tile, register_tile, negacyclic=negacyclic)
    right = scheduled_transform(b, vector_tile, register_tile, negacyclic=negacyclic)
    return scheduled_transform([x * y % Q for x, y in zip(left, right)], vector_tile,
                               register_tile, inverse=True, negacyclic=negacyclic)


def reference_product(a: Sequence[int], b: Sequence[int], *,
                      negacyclic: bool = False) -> list[int]:
    n = len(a)
    result = [0] * n
    for i, x in enumerate(a):
        for j, y in enumerate(b):
            sign = -1 if negacyclic and i + j >= n else 1
            result[(i + j) % n] += sign * x * y
    return [x % Q for x in result]


def transform_cost(n: int, vector_tile: int, register_tile: int, *,
                   inverse: bool = False, negacyclic: bool = False) -> tuple[int, int]:
    """Return (cycles, spill cycles) for one tiled transform in the model."""
    cycles = spills = 0
    for row in range(0, n, register_tile):
        rows = min(register_tile, n - row)
        for col in range(0, n, vector_tile):
            cols = min(vector_tile, n - col)
            # One 4x4 matrix operation costs four cycles; one vector
            # accumulation costs one cycle per four output lanes.
            cycles += 4 * ceil(rows / 4) * ceil(cols / 4) + ceil(rows / 4)
            # Two cycles per excess live scalar model a spill and reload.
            spills += 2 * max(0, rows * cols - REGISTER_CAPACITY)
    # Twists and inverse scaling each cost one vector cycle per four values.
    if negacyclic:
        cycles += ceil(n / 4)
    if inverse:
        cycles += ceil(n / 4)
    return cycles + spills, spills


def _invalid() -> EvaluationResult:
    return {'quality': 0.0, 'simulated_cycles': 0, 'spill_cycles': 0, 'is_valid': False}


def evaluate(code: str) -> EvaluationResult:
    """Validate candidate tile choices and score a fixed deterministic corpus."""
    try:
        namespace = {}
        exec(compile(code, '<candidate>', 'exec'), namespace)  # noqa: S102
        tiles = namespace['choose_tiles']()
        if (type(tiles) is not tuple or len(tiles) != 2 or
                any(type(v) is not int for v in tiles)):
            return _invalid()
        vector_tile, register_tile = tiles
        if not (1 <= vector_tile <= 32 and 1 <= register_tile <= 16):
            return _invalid()
        rng = Random(375)
        cycles = spills = 0
        for n in (8, 16):
            cases = [([0] * (n - 1) + [1], [0, 1] + [0] * (n - 2))]
            cases += [([rng.randrange(Q) for _ in range(n)],
                       [rng.randrange(Q) for _ in range(n)]) for _ in range(4)]
            for a, b in cases:
                for negacyclic in (False, True):
                    forward = scheduled_transform(a, *tiles, negacyclic=negacyclic)
                    if forward != reference_transform(a, negacyclic=negacyclic):
                        return _invalid()
                    inverse = scheduled_transform(forward, *tiles, inverse=True,
                                                  negacyclic=negacyclic)
                    if (inverse != a or inverse != reference_transform(
                            forward, inverse=True, negacyclic=negacyclic)):
                        return _invalid()
                    if scheduled_product(a, b, *tiles, negacyclic=negacyclic) != reference_product(
                            a, b, negacyclic=negacyclic):
                        return _invalid()
                    # Forward + inverse validation and a three-transform product.
                    for inverse_flag in (False, True, False, False, True):
                        cost, spill = transform_cost(n, *tiles, inverse=inverse_flag,
                                                     negacyclic=negacyclic)
                        cycles += cost
                        spills += spill
                    cycles += ceil(n / 4)  # pointwise product
        return {'quality': 1.0 / cycles, 'simulated_cycles': cycles,
                'spill_cycles': spills, 'is_valid': True}
    except Exception:
        return _invalid()
