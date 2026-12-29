import weakref

import numpy as np
import pytest

from libreevolve.runners.accelerator_kernel import _random_edge_shapes, measure_kernel


class Clock:
    def __init__(self):
        self.now = 0

    def __call__(self):
        return self.now


def test_random_edge_shapes_are_ordered_reproducible_and_independent():
    shapes = _random_edge_shapes(7)
    assert len(shapes) == 8
    assert len(set(shapes)) == 8
    widths = [shapes[index][1] for index in range(0, 8, 4)]
    assert len(set(widths)) == 2
    assert all(width in (4, 8, 12, 16) for width in widths)
    assert shapes == tuple(
        shape
        for width in widths
        for shape in ((1, width), (width, 1), (width - 1, width + 1), (width + 1, width - 1))
    )
    assert _random_edge_shapes(7) == shapes
    assert len({_random_edge_shapes(seed) for seed in range(12)}) > 1

    np.random.seed(1234)
    before = np.random.get_state()
    first = _random_edge_shapes(91)
    after = np.random.get_state()
    second = _random_edge_shapes(91)
    assert first == second
    assert all(np.array_equal(left, right) for left, right in zip(before[1:], after[1:]))
    assert before[0] == after[0]
    assert before[2:] == after[2:]


def test_random_edge_shapes_measure_with_synthetic_reference():
    shapes = _random_edge_shapes(7)
    clock = Clock()

    def complete(result):
        clock.now += 1_000
        return result

    timings = measure_kernel(
        lambda x: x * 2,
        lambda x: x * 2,
        shapes=shapes,
        warmups=1,
        repeats=3,
        complete=complete,
        clock_ns=clock,
    )
    assert tuple(timing.shape for timing in timings) == shapes
    assert all(timing.samples_us == (1, 1, 1) for timing in timings)
    assert all(timing.median_us == 1 and timing.p90_us == 1 for timing in timings)


def test_deferred_numpy_kernel_checks_both_tolerances_on_uneven_tail():
    shapes = _random_edge_shapes(7)
    uneven = shapes[-1]
    clock = Clock()

    def kernel(x):
        # Model deferred work without importing a device runtime.
        def materialize():
            result = np.rint(x)
            if x.shape == uneven:
                # Integer outputs and binary fractions make the boundary exact.
                result[-1, :] += 1 / 64 + np.abs(result[-1, :]) / 32
            return result

        return materialize

    def check(rtol, atol):
        return measure_kernel(
            kernel, np.rint, shapes=shapes, seed=7, warmups=1, repeats=1,
            rtol=rtol, atol=atol, complete=lambda pending: pending(), clock_ns=clock,
        )

    assert tuple(case.shape for case in check(1 / 32, 1 / 64)) == shapes
    for rtol, atol in ((0, 1 / 64), (1 / 32, 0)):
        with pytest.raises(ValueError) as error:
            check(rtol, atol)
        assert f"result mismatch for {uneven}" in str(error.value)


def test_random_edge_shape_mismatch_names_case():
    shapes = _random_edge_shapes(7)
    wide_uneven = next(shape for shape in shapes if shape[1] == shape[0] + 2)

    def drops_last_column(x):
        if x.shape == wide_uneven:
            return x[:, :-1]
        return x

    with pytest.raises(ValueError) as error:
        measure_kernel(drops_last_column, lambda x: x, shapes=shapes,
                       warmups=1, repeats=3)
    assert f"result shape mismatch for {wide_uneven}" in str(error.value)


def test_completion_is_timed_and_warmups_excluded():
    clock = Clock()
    calls = []
    durations = iter([100_000, 200_000, 1_000, 4_000, 2_000, 3_000])

    def kernel(x):
        calls.append(x.copy())
        return x * 2

    def complete(result):
        clock.now += next(durations)
        return result

    result = measure_kernel(kernel, lambda x: x * 2, shapes=[(2, 3)], warmups=2,
                            repeats=4, complete=complete, clock_ns=clock)
    assert len(calls) == 6
    assert result[0].samples_us == (1, 4, 2, 3)
    assert result[0].median_us == 2.5
    assert result[0].p90_us == 4  # nearest rank


def test_seeded_shapes_and_mutation_isolation():
    seen = []

    def mutating(x):
        seen.append(x.copy())
        x *= 2
        return x

    a = measure_kernel(mutating, lambda x: x * 2, warmups=0, repeats=1, seed=7)
    first = [x.copy() for x in seen]
    seen.clear()
    b = measure_kernel(mutating, lambda x: x * 2, warmups=0, repeats=1, seed=7)
    assert [r.shape for r in a] == [r.shape for r in b]
    assert any(np.prod(x.shape) == 1 for x in first)
    assert any(x.ndim == 2 and x.shape[0] != x.shape[1] for x in first)
    assert all(np.array_equal(x, y) for x, y in zip(first, seen))


@pytest.mark.parametrize('kernel', [
    lambda x: np.zeros((1, x.shape[1])),
    lambda x: np.full_like(x, np.nan),
    lambda x: np.pad(x[:-1], ((0, 1), (0, 0))),
])
def test_bad_output_rejected(kernel):
    with pytest.raises(ValueError):
        measure_kernel(kernel, lambda x: x, shapes=[(3, 5)], warmups=0, repeats=1)


def test_reference_mutation_cannot_change_kernel_input():
    def reference(x):
        x *= 2
        return x
    measure_kernel(lambda x: x * 2, reference, shapes=[(3, 5)], warmups=0, repeats=1)


@pytest.mark.parametrize('kwargs', [
    {'atol': -1}, {'rtol': float('nan')}, {'rtol': float('inf')},
    {'atol': True}, {'repeats': 0}, {'warmups': -1}, {'shapes': []},
    {'shapes': [(0, 2)]},
])
def test_invalid_options_rejected_before_call(kwargs):
    calls = []
    with pytest.raises(ValueError):
        measure_kernel(lambda x: calls.append(x), lambda x: x, **kwargs)
    assert not calls


def test_tolerances_and_reference_finiteness():
    measure_kernel(lambda x: x + 0.01, lambda x: x, shapes=[(1,)],
                   atol=0.02, rtol=0, warmups=0, repeats=1)
    with pytest.raises(ValueError):
        measure_kernel(lambda x: x + 0.01, lambda x: x, shapes=[(1,)],
                       atol=0, rtol=0, warmups=0, repeats=1)
    with pytest.raises(ValueError):
        measure_kernel(lambda x: x, lambda x: x * np.nan, shapes=[(1,)],
                       warmups=0, repeats=1)


def test_incorrect_later_iteration_and_completion_failure_propagate():
    count = 0
    def kernel(x):
        nonlocal count
        count += 1
        return x if count == 1 else x + 1
    with pytest.raises(ValueError):
        measure_kernel(kernel, lambda x: x, shapes=[(1,)], warmups=1, repeats=1)
    def fail(_):
        raise RuntimeError('completion failed')
    with pytest.raises(RuntimeError, match='completion failed'):
        measure_kernel(lambda x: x, lambda x: x, shapes=[(1,)], complete=fail)


@pytest.mark.parametrize("actual_dtype, expected_dtype", [
    (np.int64, np.int64),
    (np.uint64, np.uint64),
    (np.int64, np.uint64),
    (np.int64, np.float64),
])
def test_zero_tolerance_distinguishes_adjacent_large_integers(actual_dtype, expected_dtype):
    expected = np.array([2**53], dtype=expected_dtype)
    actual = np.array([2**53], dtype=actual_dtype)

    def measure():
        return measure_kernel(lambda x: actual, lambda x: expected, shapes=[(1,)],
                              warmups=0, repeats=1, rtol=0, atol=0)

    assert len(measure()) == 1
    actual[0] = actual_dtype(2**53 + 1)
    assert int(actual[0]) == 2**53 + 1
    with pytest.raises(ValueError, match="result mismatch"):
        measure()


@pytest.mark.parametrize("actual, expected", [
    (np.array([2**53 + 1], dtype=np.int64), np.array([2**53], dtype=np.int64)),
    (np.array([2**53 + 1], dtype=np.uint64), np.array([2**53], dtype=np.uint64)),
    (np.array([2**53 + 1], dtype=np.int64), np.array([2**53], dtype=np.uint64)),
    (np.array([2**53 + 1], dtype=np.int64), np.array([2**53], dtype=np.float64)),
    (np.array([2**64 - 1], dtype=np.uint64), np.array([-1], dtype=np.int64)),
])
def test_integer_tolerance_preserves_exact_difference(actual, expected):
    def measure(atol):
        return measure_kernel(lambda x: actual, lambda x: expected, shapes=[(1,)],
                              warmups=0, repeats=1, rtol=0, atol=atol)

    with pytest.raises(ValueError, match="result mismatch"):
        measure(0.5)
    difference = abs(int(actual[0]) - int(expected[0]))
    assert len(measure(difference)) == 1


def test_large_complex_tolerance_does_not_overflow():
    expected = np.array([complex(1.4e308, 1.4e308)])
    actual = np.array([0j])

    def measure(rtol, atol=0):
        return measure_kernel(lambda x: actual, lambda x: expected, shapes=[(1,)],
                              warmups=0, repeats=1, rtol=rtol, atol=atol)

    with pytest.raises(ValueError, match="result mismatch"):
        measure(1e-5)
    assert len(measure(1)) == 1
    with pytest.raises(ValueError, match="result mismatch"):
        measure(0, 1.7e308)


def test_complex_tolerance_combines_absolute_and_relative_terms():
    expected = np.array([3 + 4j])
    actual = np.array([6 + 8j])
    options = dict(shapes=[(1,)], warmups=0, repeats=1)
    assert len(measure_kernel(lambda x: actual, lambda x: expected,
                              rtol=0.5, atol=2.5, **options)) == 1
    with pytest.raises(ValueError, match="result mismatch"):
        measure_kernel(lambda x: actual, lambda x: expected,
                       rtol=0.5, atol=2.49, **options)


def test_zero_tolerance_preserves_extended_complex_components():
    actual = np.array([2**64 - 1], dtype=np.uint64)
    expected = np.array([2**64], dtype=np.clongdouble)
    with pytest.raises(ValueError, match="result mismatch"):
        measure_kernel(lambda x: actual, lambda x: expected, shapes=[(1,)],
                       warmups=0, repeats=1, rtol=0, atol=0)


@pytest.mark.parametrize("warmups", [0, 1])
def test_previous_result_cleanup_is_untimed(warmups):
    clock = Clock()

    def cleanup():
        clock.now += 50_000

    def kernel(x):
        clock.now += 1_000
        result = x.copy()
        weakref.finalize(result, cleanup)
        return result

    timings = measure_kernel(kernel, lambda x: x, shapes=[(1,), (2,)],
                             warmups=warmups, repeats=3, clock_ns=clock)
    assert [case.samples_us for case in timings] == [(1, 1, 1)] * 2


@pytest.mark.parametrize("as_reference", [False, True])
@pytest.mark.parametrize("invalid, ordinary", [
    ([2**53 + 1, 0.0], [2**53, 0.0]),
    (([2**53 + 1], [0j]), [[2**53], [0j]]),
    (np.ma.array([0], mask=True), np.array([0])),
    ([np.ma.array([0], mask=True)], [[0]]),
])
def test_result_conversion_cannot_hide_values(invalid, ordinary, as_reference):
    actual, expected = (ordinary, invalid) if as_reference else (invalid, ordinary)
    with pytest.raises(ValueError):
        measure_kernel(lambda x: actual, lambda x: expected, shapes=[(1,)],
                       warmups=0, repeats=1, rtol=0, atol=0)


def test_lossless_mixed_sequence_and_unmasked_array_are_supported():
    measure_kernel(lambda x: [2**53, 0.5], lambda x: np.ma.array([2**53, 0.5]),
                   shapes=[(1,)], warmups=0, repeats=1, rtol=0, atol=0)
