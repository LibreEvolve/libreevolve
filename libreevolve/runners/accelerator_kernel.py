"""Offline measurement of trusted array callables against a NumPy reference.

This is an internal helper, not an isolation boundary or a hardware benchmark.
Each case uses one seeded float64 input. The kernel and reference receive
independent copies, and each kernel invocation receives a fresh copy.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from fractions import Fraction
import math
import statistics
import time
from typing import Any

import numpy as np
from numpy.typing import NDArray


@dataclass(frozen=True)
class KernelTiming:
    """Measurements for one input shape, in microseconds."""

    shape: tuple[int, ...]
    samples_us: tuple[float, ...]
    median_us: float
    p90_us: float


def _random_edge_shapes(seed: int) -> tuple[tuple[int, int], ...]:
    """Return two reproducible sets of small two-dimensional edge shapes."""
    rng = np.random.default_rng(seed)
    widths = (int(width) for width in rng.choice((4, 8, 12, 16), size=2, replace=False))
    return tuple(
        shape
        for width in widths
        for shape in ((1, width), (width, 1), (width - 1, width + 1), (width + 1, width - 1))
    )


def _results_match(
    actual: NDArray[Any], expected: NDArray[Any], rtol: float, atol: float
) -> bool:
    # Mixed dtypes need exact components even at zero tolerance. Object
    # equality can still promote integers to extended complex scalars.
    if not (rtol or atol) and actual.dtype == expected.dtype:
        return np.array_equal(actual, expected)

    def exact(value: Any) -> Fraction:
        # Integer subtraction and floating-point magnitudes must not overflow or
        # round before applying the tolerance. NumPy scalars expose their exact
        # binary value through as_integer_ratio (including extended precision).
        value = value.item()
        if isinstance(value, int):
            return Fraction(value)
        return Fraction(*value.as_integer_ratio())

    absolute = Fraction(atol)
    relative = Fraction(rtol)
    for observed, reference in zip(actual.flat, expected.flat):
        real = exact(observed.real) - exact(reference.real)
        imag = exact(observed.imag) - exact(reference.imag)
        error_squared = real * real + imag * imag
        ref_real = exact(reference.real)
        ref_imag = exact(reference.imag)
        reference_squared = ref_real * ref_real + ref_imag * ref_imag
        # Compare |error| <= atol + rtol * |reference| without taking a
        # square root: isolate the only radical and square nonnegative sides.
        remainder = error_squared - absolute**2 - relative**2 * reference_squared
        if remainder > 0 and remainder**2 > 4 * absolute**2 * relative**2 * reference_squared:
            return False
    return True


def _result_array(value: Any, label: str) -> NDArray[Any]:
    """Validate leaves before combining them into a common NumPy dtype."""
    if isinstance(value, (list, tuple)) and len(value):
        parts = [_result_array(item, label) for item in value]
        array = np.stack(parts)
        for part, row in zip(parts, array):
            if part.dtype != array.dtype and not _results_match(part, np.asarray(row), 0, 0):
                raise ValueError(f"lossy conversion of {label}")
        return array

    if np.ma.is_masked(value):
        raise ValueError(f"masked entries in {label}")
    if not isinstance(value, (np.ndarray, np.generic, list, tuple)) and type(value) not in (
        bool, int, float, complex
    ):
        raise ValueError(f"unsupported type for {label}")
    array = np.asarray(value)
    if array.dtype.kind not in "buifc":
        raise ValueError(f"unsupported dtype for {label}")
    if not np.all(np.isfinite(array)):
        raise ValueError(f"non-finite {label}")
    return array


def measure_kernel(
    kernel: Callable[[NDArray[Any]], Any],
    reference: Callable[[NDArray[Any]], Any],
    *,
    shapes: Sequence[tuple[int, ...]] = ((1,), (2, 3), (5, 7)),
    seed: int = 0,
    warmups: int = 2,
    repeats: int = 10,
    rtol: float = 1e-5,
    atol: float = 1e-8,
    complete: Callable[[Any], Any] = lambda result: result,
    clock_ns: Callable[[], int] = time.perf_counter_ns,
) -> tuple[KernelTiming, ...]:
    """Check every result and measure each shape after untimed warm-ups.

    ``complete`` must wait for asynchronous work and return its materialized
    result; it runs inside every timed interval. Copies and correctness checks
    are outside the interval. Median is the middle sample or the mean of the
    two middle samples. P90 is the nearest-rank sample (ceil(0.9 * n), one
    based) after sorting. No timing is returned if any case fails validation.
    Reference and completed results must be finite numeric or boolean NumPy
    arrays or scalars, Python bool/int/float/complex values representable by
    NumPy, or rectangular lists and tuples of these. Masked entries and
    sequence conversions that change values are rejected.
    The callables are trusted and may raise their own exceptions.
    """
    for name, value, minimum in (("warmups", warmups, 0), ("repeats", repeats, 1)):
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise ValueError(f"{name} must be an integer >= {minimum}")
    for name, value in (("rtol", rtol), ("atol", atol)):
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < 0):
            raise ValueError(f"{name} must be a finite nonnegative number")
    cases = tuple(tuple(shape) for shape in shapes)
    if not cases or any(
        not shape or any(isinstance(n, bool) or not isinstance(n, int) or n <= 0 for n in shape)
        for shape in cases
    ):
        raise ValueError("shapes must contain positive integer dimensions")

    rng = np.random.default_rng(seed)
    timings = []
    for shape in cases:
        source = rng.standard_normal(shape)
        expected = _result_array(reference(source.copy()), f"reference result for {shape}").copy()
        samples = []
        for iteration in range(warmups + repeats):
            inputs = source.copy()
            if iteration >= warmups:
                start = clock_ns()
            actual = complete(kernel(inputs))
            if iteration >= warmups:
                elapsed = clock_ns() - start
                if elapsed < 0:
                    raise ValueError("clock moved backwards")
                samples.append(elapsed / 1000.0)
            actual = _result_array(actual, f"kernel result for {shape}")
            if actual.shape != expected.shape:
                raise ValueError(f"result shape mismatch for {shape}")
            if not _results_match(actual, expected, rtol, atol):
                raise ValueError(f"result mismatch for {shape}")
            del actual  # Release this result before the next timed assignment.
        ordered = sorted(samples)
        timings.append(KernelTiming(shape, tuple(samples), statistics.median(samples),
                                    ordered[math.ceil(0.9 * len(ordered)) - 1]))
    return tuple(timings)
