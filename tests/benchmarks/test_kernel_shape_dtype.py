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


@pytest.mark.parametrize('output', [[], [[1.0]], [[float('nan')]], [[float('inf')]]])
def test_malformed_shapes_and_nonfinite_candidates_raise(output):
    with pytest.raises(ValueError):
        compare_output(cases()[0], output)


def test_unknown_dtype_raises():
    c = cases()[0]
    with pytest.raises(ValueError):
        compare_output(c, masked_matmul(c), dtype='float16')
