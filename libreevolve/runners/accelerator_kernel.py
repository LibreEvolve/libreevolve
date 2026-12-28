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


def _results_match(
    actual: NDArray[Any], expected: NDArray[Any], rtol: float, atol: float
) -> bool:
    if not (rtol or atol):
        # NumPy can round large integers when promoting mixed dtypes.
        if actual.dtype != expected.dtype:
            return np.array_equal(actual.astype(object), expected.astype(object))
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
        expected = np.array(reference(source.copy()), copy=True)
        if not np.all(np.isfinite(expected)):
            raise ValueError(f"non-finite reference result for {shape}")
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
            actual = np.asarray(actual)
            if actual.shape != expected.shape:
                raise ValueError(f"result shape mismatch for {shape}")
            if not np.all(np.isfinite(actual)) or not _results_match(
                actual, expected, rtol, atol
            ):
                raise ValueError(f"result mismatch or non-finite result for {shape}")
        ordered = sorted(samples)
        timings.append(KernelTiming(shape, tuple(samples), statistics.median(samples),
                                    ordered[math.ceil(0.9 * len(ordered)) - 1]))
    return tuple(timings)
