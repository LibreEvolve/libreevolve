import math
import struct
from dataclasses import replace

import pytest

from libreevolve.problems.benchmarks.kernel_shape_dtype import compare_output
from libreevolve.problems.benchmarks.kernel_shape_matrix import cases, masked_matmul


def _f32(value):
    return struct.unpack('!f', struct.pack('!f', value))[0]


def test_dtype_comparison_covers_quadrants_and_k_remainders_deterministically():
    sample = cases()
    assert sample == cases()
    coverage = {
        (c.m % c.bm != 0, c.n % c.bn != 0, c.k % c.bk != 0)
        for c in sample
    }
    assert coverage == {
        (m, n, k)
        for m in (False, True)
        for n in (False, True)
        for k in (False, True)
    }
    assert all(compare_output(c, masked_matmul(c), dtype='binary64') for c in sample)
    assert all(compare_output(c, masked_matmul(c), dtype='binary32') for c in sample)


def test_binary32_rounding_is_accepted():
    original = cases()[0]
    a = [list(row) for row in original.a]
    b = [list(row) for row in original.b]
    for i in range(original.m):
        for p in range(original.k):
            a[i][p] = 0.0
    for p in range(original.k):
        for j in range(original.n):
            b[p][j] = 0.0
    a[0][0] = 0.1
    b[0][0] = 0.1
    c = replace(original, a=tuple(tuple(row) for row in a), b=tuple(tuple(row) for row in b))
    result = masked_matmul(c)
    rounded = [[_f32(value) for value in row] for row in result]
    assert rounded[0][0] != result[0][0]
    assert compare_output(c, rounded, dtype='binary32')


def test_input_rounding_changes_cancellation():
    original = cases()[0]
    a = [[0.0] * original.k for _ in range(original.m)]
    b = [[0.0] * original.n for _ in range(original.k)]
    a[0][0], a[0][1] = 16777217, 16777216
    b[0][0], b[1][0] = 1, -1
    c = replace(original, a=a, b=b)
    zero = [[0.0] * c.n for _ in range(c.m)]
    one = [row[:] for row in zero]
    one[0][0] = 1.0
    assert compare_output(c, zero, dtype='binary32')
    assert not compare_output(c, one, dtype='binary32')
    assert compare_output(c, one, dtype='binary64')
    assert not compare_output(c, zero, dtype='binary64')


def test_near_zero_uses_absolute_tolerance():
    original = cases()[0]
    a = [list(row) for row in original.a]
    for p in range(original.k):
        a[0][p] = 0.0
    c = replace(original, a=tuple(tuple(row) for row in a))
    output = masked_matmul(c)
    output[0][0] = 5e-13
    assert compare_output(c, output, dtype='binary64')


def test_in_bounds_perturbation_is_rejected():
    c = cases()[0]
    output = masked_matmul(c)
    output[-1][-1] += 0.25
    assert not compare_output(c, output, dtype='binary64')


def test_poisoned_padding_is_ignored_and_truncated_k_is_rejected():
    for c in cases():
        assert all(math.isnan(value) for value in c.a[-1])
        assert all(math.isnan(row[-1]) for row in c.b)
        assert compare_output(c, masked_matmul(c), dtype='binary64')

        if c.k % c.bk:
            truncated = [
                [sum(c.a[i][p] * c.b[p][j] for p in range(c.k - c.k % c.bk))
                 for j in range(c.n)]
                for i in range(c.m)
            ]
            assert not compare_output(c, truncated, dtype='binary64')


@pytest.mark.parametrize('output', [[], [[1.0]]])
def test_malformed_candidate_shapes_raise(output):
    with pytest.raises(ValueError):
        compare_output(cases()[0], output)


@pytest.mark.parametrize('value', [float('nan'), float('inf'), -float('inf')])
def test_nonfinite_candidates_raise(value):
    c = cases()[0]
    output = masked_matmul(c)
    output[0][0] = value
    with pytest.raises(ValueError, match='candidate output must be finite'):
        compare_output(c, output)


@pytest.mark.parametrize('operand, defect', [
    ('a', 'rows'), ('a', 'columns'), ('b', 'rows'), ('b', 'columns'),
])
def test_missing_operand_dimensions_raise(operand, defect):
    c = cases()[0]
    output = masked_matmul(c)
    rows = [list(row) for row in getattr(c, operand)]
    height, width = (c.m, c.k) if operand == 'a' else (c.k, c.n)
    if defect == 'rows':
        rows = rows[:height - 1]
    else:
        rows[height - 1] = rows[height - 1][:width - 1]
    with pytest.raises(ValueError, match=f'case.{operand}.*malformed'):
        compare_output(replace(c, **{operand: rows}), output)


def test_unknown_dtype_raises():
    c = cases()[0]
    with pytest.raises(ValueError):
        compare_output(c, masked_matmul(c), dtype='float16')


@pytest.mark.parametrize('dimension', ['m', 'n', 'k'])
@pytest.mark.parametrize('value', [-1, True, 1.5])
def test_invalid_case_dimensions_raise(dimension, value):
    c = cases()[0]
    output = [[0.0] * c.n for _ in range(c.m)]
    with pytest.raises(ValueError, match='dimension'):
        compare_output(replace(c, **{dimension: value}), output)


@pytest.mark.parametrize('values, weights', [
    ([1e308, 1e308], [1.0, 1.0]),
    ([1e308, 0.0], [2.0, 1.0]),
    ([1e308, -1e308], [2.0, 2.0]),
])
def test_nonfinite_reference_raises(values, weights):
    c = cases()[0]
    a = [[0.0] * c.k for _ in range(c.m)]
    b = [[0.0] * c.n for _ in range(c.k)]
    a[0][:2] = values
    b[0][0], b[1][0] = weights
    with pytest.raises(ValueError, match='reference'):
        compare_output(replace(c, a=a, b=b), [[0.0] * c.n for _ in range(c.m)])


@pytest.mark.parametrize('operand', ['a', 'b'])
@pytest.mark.parametrize('sign', [1, -1])
def test_binary32_integer_rounding_avoids_double_rounding(operand, sign):
    c = cases()[0]
    a = [[0] * c.k for _ in range(c.m)]
    b = [[0] * c.n for _ in range(c.k)]
    values = [sign * (2**54 + 2**30 + 1), sign * 2**54]
    if operand == 'a':
        a[0][:2] = values
        b[0][0], b[1][0] = 1, -1
    else:
        b[0][0], b[1][0] = values
        a[0][:2] = [1, -1]
    c = replace(c, a=a, b=b)
    zero = [[0.0] * c.n for _ in range(c.m)]
    expected = [row[:] for row in zero]
    expected[0][0] = sign * 2**31
    assert compare_output(c, expected, dtype='binary32')
    assert not compare_output(c, zero, dtype='binary32')


def test_binary32_integer_ties_and_overflow():
    c = cases()[0]
    a = [[0] * c.k for _ in range(c.m)]
    b = [[0] * c.n for _ in range(c.k)]
    a[0][:2] = [2**54 + 2**30, 2**54]
    b[0][0], b[1][0] = 1, -1
    zero = [[0.0] * c.n for _ in range(c.m)]
    assert compare_output(replace(c, a=a, b=b), zero, dtype='binary32')
    a[0][0] = 2**128 - 2**103
    with pytest.raises(ValueError, match='binary32'):
        compare_output(replace(c, a=a, b=b), zero, dtype='binary32')
