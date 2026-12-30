"""Offline dtype-aware comparison for the partial-block matrix fixtures.

The binary32 policy converts each valid input value to IEEE-754 binary32
(round-to-nearest, ties-to-even), including integers without intermediate
binary64 rounding, before evaluating the reference. The
binary64 policy converts values to Python binary64 floats. The reference is
an independent untiled dot product using ``math.fsum`` over converted-input
products, so its accumulation is high precision; it models rounded inputs,
not a device's multiply/accumulate order. Candidates may accumulate in their
selected dtype. Fixed comparison tolerances are (rtol=1e-5, atol=1e-6) for
binary32 and (rtol=1e-12, atol=1e-12) for binary64. These policies do not
claim equivalence to hardware or accelerator precision behavior.

Malformed shapes, unsupported dtypes, non-finite values, and reference
overflow are rejected with ``ValueError``. A finite, correctly shaped result
that differs beyond the selected tolerance returns ``False``.
"""

import math
import struct
from typing import Sequence

from .kernel_shape_matrix import Case

_POLICIES = {
    'binary32': (1e-5, 1e-6),
    'binary64': (1e-12, 1e-12),
}


def _number(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'{label} must be a real number')
    try:
        converted = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f'{label} must be finite') from exc
    if not math.isfinite(converted):
        raise ValueError(f'{label} must be finite')
    return converted


def _binary32(value: object, label: str) -> float:
    if isinstance(value, int) and not isinstance(value, bool):
        # Round the integer before conversion to binary64 to avoid double rounding.
        magnitude = abs(value)
        shift = max(0, magnitude.bit_length() - 24)
        if shift:
            significand, remainder = divmod(magnitude, 1 << shift)
            halfway = 1 << (shift - 1)
            if remainder > halfway or (remainder == halfway and significand % 2):
                significand += 1
            magnitude = significand << shift
        value = -magnitude if value < 0 else magnitude
        if magnitude >= 2**128:
            raise ValueError('input is outside finite binary32 range')
    value = _number(value, label)
    try:
        return struct.unpack('!f', struct.pack('!f', value))[0]
    except OverflowError as exc:
        raise ValueError('input is outside finite binary32 range') from exc


def _check_operand_shape(operand: object, height: int, width: int, label: str) -> None:
    if not isinstance(operand, (list, tuple)) or len(operand) < height:
        raise ValueError(f'{label} has malformed row count')
    for row in operand[:height]:
        if not isinstance(row, (list, tuple)) or len(row) < width:
            raise ValueError(f'{label} has malformed column count')


def compare_output(case: Case, candidate_output: Sequence[Sequence[object]],
                   dtype: str = 'binary64') -> bool:
    """Compare candidate values with an untiled, dtype-input-aware reference.

    ``dtype`` is exactly ``'binary32'`` or ``'binary64'``. Only the in-bounds
    ``case.a[:m, :k]`` and ``case.b[:k, :n]`` values are read; poisoned padding
    is intentionally outside the reference. Dimensions must be nonnegative
    integers, excluding booleans. Every output cell is checked.
    """
    try:
        rtol, atol = _POLICIES[dtype]
    except (KeyError, TypeError) as exc:
        raise ValueError('dtype must be binary32 or binary64') from exc
    for dimension in (case.m, case.n, case.k):
        if isinstance(dimension, bool) or not isinstance(dimension, int) or dimension < 0:
            raise ValueError('case dimensions must be nonnegative integers')
    if not isinstance(candidate_output, (list, tuple)) or len(candidate_output) != case.m:
        raise ValueError('candidate output has malformed row count')
    rows = []
    for row in candidate_output:
        if not isinstance(row, (list, tuple)) or len(row) != case.n:
            raise ValueError('candidate output has malformed column count')
        rows.append([_number(value, 'candidate output') for value in row])
    _check_operand_shape(case.a, case.m, case.k, 'case.a')
    _check_operand_shape(case.b, case.k, case.n, 'case.b')
    convert = _binary32 if dtype == 'binary32' else _number
    a = [[convert(case.a[i][p], 'case.a') for p in range(case.k)] for i in range(case.m)]
    b = [[convert(case.b[p][j], 'case.b') for j in range(case.n)] for p in range(case.k)]
    matches = True
    for i in range(case.m):
        for j in range(case.n):
            products = [a[i][p] * b[p][j] for p in range(case.k)]
            if not all(math.isfinite(product) for product in products):
                raise ValueError('reference contains non-finite products')
            try:
                expected = math.fsum(products)
            except OverflowError as exc:
                raise ValueError('reference accumulation overflow') from exc
            if not math.isfinite(expected):
                raise ValueError('reference must be finite')
            if not math.isclose(rows[i][j], expected, rel_tol=rtol, abs_tol=atol):
                matches = False
    return matches
