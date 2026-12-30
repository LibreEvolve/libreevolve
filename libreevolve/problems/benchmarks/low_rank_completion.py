"""Synthetic low-rank completion cases and missing-entry scoring.

These are offline building blocks, not an evaluator or a solver. The train and
lower-density test cases use independent random streams and different matrices;
"disjoint" refers to cases, not necessarily to their mask coordinates.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Set

import numpy as np
from numpy.typing import ArrayLike, NDArray


def _checked_values(value: object, name: str, depth: int = 2) -> object:
    # Preserve subclasses until their masks have been checked. NumPy selects
    # the appropriate array protocol without relying on positional indexing.
    if not isinstance(value, np.ndarray) and any(
        hasattr(value, attr) for attr in ("__array__", "__array_interface__", "__array_struct__")
    ):
        value = np.asanyarray(value)
    if isinstance(value, np.ma.MaskedArray):
        mask = np.ma.getmask(value)
        if mask.dtype.names is not None:
            mask = np.ma.flatten_mask(mask)
        if mask.any():
            raise ValueError(f"{name} must not contain masked entries")
        return value
    if not depth or isinstance(value, (np.ndarray, Mapping, Set, str, bytes, bytearray, memoryview)):
        return value
    # Materialize once so iteration and conversion see the same rows, including
    # containers whose indexing uses labels and positional iteration fallback.
    if hasattr(value, "__len__") and (hasattr(value, "__iter__") or hasattr(value, "__getitem__")):
        return [_checked_values(item, name, depth - 1) for item in value]
    return value


def _completion_array(value: ArrayLike, name: str) -> np.ndarray:
    return np.asarray(_checked_values(value, name))


def _real_matrix(value: ArrayLike, name: str) -> NDArray[np.float64]:
    try:
        array = _completion_array(value, name)
        if array.ndim != 2 or array.dtype.kind not in "iuf":
            raise ValueError(f"{name} must be a real numeric matrix")
        array = np.array(array, dtype=np.float64, copy=True)
    except (TypeError, OverflowError) as exc:
        raise ValueError(f"{name} must be a real numeric matrix") from exc
    if not np.isfinite(array).all():
        raise ValueError(f"{name} must contain finite values")
    return array


class CompletionCase:
    """Own a reference matrix and mask; provide copies for a candidate.

    Truth, the sampling mask and recovered matrices must have explicit values
    at every cell.
    Observed values must match with absolute and relative tolerance 1e-8.
    A zero missing-entry reference norm scores 0 for an exact reconstruction;
    otherwise the relative error is undefined and raises ValueError.
    Errors too large for float64 return positive infinity.
    """

    def __init__(self, truth: ArrayLike, mask: ArrayLike):
        self._truth = _real_matrix(truth, "truth")
        mask_array = _completion_array(mask, "mask")
        if (mask_array.dtype.kind != "b" or mask_array.shape != self._truth.shape
                or not mask_array.any() or mask_array.all()):
            raise ValueError("mask must match truth and contain observed and missing entries")
        self._mask = mask_array.copy()

    def inputs(self) -> tuple[NDArray[np.float64], NDArray[np.bool_]]:
        """Return independent zero-filled observed data and a Boolean mask."""
        return np.where(self._mask, self._truth, 0.0), self._mask.copy()

    def relative_error(self, recovered: ArrayLike) -> float:
        """Validate a recovery and return its relative error on missing entries."""
        result = _real_matrix(recovered, "recovered")
        if result.shape != self._truth.shape:
            raise ValueError("recovered shape does not match truth")
        if not np.allclose(result[self._mask], self._truth[self._mask], rtol=1e-8, atol=1e-8):
            raise ValueError("recovered values differ at observed entries")
        truth = self._truth[~self._mask]
        prediction = result[~self._mask]
        if not truth.any():
            if not prediction.any():
                return 0.0
            raise ValueError("relative error is undefined for zero reference norm")

        # Subtract first to retain small errors. If a subtraction overflows,
        # store half of that residual and account for the factor in its exponent.
        with np.errstate(over="ignore", under="ignore"):
            residual = prediction - truth
            overflow = np.isinf(residual)
            residual[overflow] = prediction[overflow] / 2 - truth[overflow] / 2

        def norm_parts(values, exponent_adjustment=0):
            mantissas, exponents = np.frexp(values)
            exponents = exponents + exponent_adjustment
            nonzero = mantissas != 0
            if not nonzero.any():
                return 0.0, 0
            exponent = int(np.max(exponents[nonzero]))
            with np.errstate(under="ignore"):
                scaled = np.ldexp(mantissas, exponents - exponent)
            return math.hypot(*scaled), exponent

        numerator, numerator_exponent = norm_parts(residual, overflow.astype(int))
        denominator, denominator_exponent = norm_parts(truth)
        if numerator == 0:
            return 0.0
        try:
            return math.ldexp(numerator / denominator, numerator_exponent - denominator_exponent)
        except OverflowError:
            return math.inf


def make_cases(
    seed: int,
    shape: tuple[int, int] = (12, 10),
    rank: int = 2,
    train_density: float = 0.6,
    test_density: float = 0.3,
) -> tuple[CompletionCase, CompletionCase]:
    """Make independent training and lower-sampling-density test cases.

    Sampling is uniform without replacement with floor(density * size)
    observations. Densities must yield distinct, nonempty, nonfull counts.
    """
    if (not isinstance(shape, tuple) or len(shape) != 2
            or any(type(n) is not int or n < 1 for n in shape)
            or type(rank) is not int or rank < 1 or rank > min(shape)):
        raise ValueError("shape and rank must describe a nonempty low-rank matrix")
    try:
        if not (math.isfinite(train_density) and math.isfinite(test_density)
                and 0 < test_density < train_density < 1):
            raise ValueError("densities must satisfy 0 < test < train < 1")
    except TypeError as exc:
        raise ValueError("densities must be finite numbers") from exc
    size = shape[0] * shape[1]
    train_count, test_count = int(train_density * size), int(test_density * size)
    if not 0 < test_count < train_count < size:
        raise ValueError("densities must produce distinct nonempty sample counts")

    streams = np.random.SeedSequence(seed).spawn(2)

    def create(stream: np.random.SeedSequence, count: int) -> CompletionCase:
        rng = np.random.default_rng(stream)
        truth = rng.standard_normal((shape[0], rank)) @ rng.standard_normal((rank, shape[1]))
        mask = np.zeros(size, dtype=bool)
        mask[rng.choice(size, size=count, replace=False)] = True
        return CompletionCase(truth, mask.reshape(shape))

    return create(streams[0], train_count), create(streams[1], test_count)
