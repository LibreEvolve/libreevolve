"""Explicitly snap approximate matrix schemes before exact certification.

The returned certificate applies only to ``exact_decomposition``. This module
does not change the strict exact parser or the matrix example evaluator.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from fractions import Fraction
import math
from typing import Any

from libreevolve.problems.benchmarks.matrix_certification import (
    MatrixCertificate,
    MatrixDecomposition,
    certify_decomposition,
)
from libreevolve.problems.benchmarks.matrix_results import (
    MatrixNearIntegrality,
    MatrixScalarField,
    near_integrality_from_record,
)
from libreevolve.problems.benchmarks._evidence import quantize


@dataclass(frozen=True)
class ApproximateCertification:
    """Diagnostics and exact result for the snapped witness."""

    exact_decomposition: MatrixDecomposition
    near_integrality: MatrixNearIntegrality
    certificate: MatrixCertificate


def _as_finite_decimal(value: object) -> Decimal:
    if type(value) in (int, float):
        if type(value) is float and not math.isfinite(value):
            raise ValueError("approximate coefficients must be finite")
        raw = repr(value) if type(value) is float else str(value)
    else:
        raise ValueError("approximate coefficients must be ints, floats or complex values")
    try:
        result = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError("approximate coefficient is not numeric") from exc
    if not result.is_finite():
        raise ValueError("approximate coefficients must be finite")
    return result


def _snap_component(value: object, tolerance: Decimal) -> tuple[Fraction, Decimal]:
    number = _as_finite_decimal(value)
    # Integer multiples of 1/2; ties occur at quarter integers and are refused.
    scaled = number * 2
    floor = int(scaled.to_integral_value(rounding=ROUND_FLOOR))
    candidates = (floor, floor + 1)
    distances = tuple(abs(scaled - candidate) / 2 for candidate in candidates)
    if distances[0] == distances[1]:
        raise ValueError("ambiguous rounding: component is midway between half-integers")
    index, distance = (
        (candidates[0], distances[0])
        if distances[0] < distances[1]
        else (candidates[1], distances[1])
    )
    if distance > tolerance:
        raise ValueError("component is outside the declared snapping tolerance")
    return Fraction(index, 2), distance


def _factor(value: object, tolerance: Decimal) -> tuple[Any, Decimal, bool]:
    if type(value) is complex or type(value) in (list, tuple):
        if type(value) is complex:
            parts = (value.real, value.imag)
        else:
            if len(value) != 2:
                raise ValueError("Gaussian components must be a pair")
            parts = value
        real, real_distance = _snap_component(parts[0], tolerance)
        imag, imag_distance = _snap_component(parts[1], tolerance)
        return [real, imag], max(real_distance, imag_distance), True
    snapped, distance = _snap_component(value, tolerance)
    return snapped, distance, False


def certify_approximate_decomposition(
    decomposition: MatrixDecomposition,
    *,
    tolerance: float,
    precision: int = 6,
    expected_shape: tuple[int, int, int] | None = None,
    max_rank: int | None = None,
) -> ApproximateCertification:
    """Snap each component to a half-integer, then run exact certification.

    Tolerance is finite and in ``[0, 0.25]``. A tie between neighboring
    half-integers is always rejected. The near-integrality record reports the
    maximum component distance, quantized to ``precision`` decimal places.
    """
    if type(tolerance) not in (int, float) or not math.isfinite(tolerance):
        raise ValueError("tolerance must be a finite number")
    if not 0 <= tolerance <= 0.25:
        raise ValueError("tolerance must be in [0, 0.25]")
    tolerance_decimal = Decimal(repr(tolerance))
    if not isinstance(decomposition, MatrixDecomposition):
        raise ValueError("expected a MatrixDecomposition")

    max_distance = Decimal(0)
    near_count = 0
    component_count = 0
    has_complex = False

    def rows(values: object) -> list[list[Any]]:
        nonlocal max_distance, near_count, component_count, has_complex
        if type(values) not in (list, tuple):
            raise ValueError("factor matrices must contain rows")
        result = []
        for row in values:
            if type(row) not in (list, tuple):
                raise ValueError("factor rows must be sequences")
            out = []
            for value in row:
                snapped, distance, gaussian = _factor(value, tolerance_decimal)
                has_complex |= gaussian
                component_count += 1
                if type(value) is complex:
                    raw_components = (value.real, value.imag)
                elif type(value) in (list, tuple):
                    raw_components = value
                else:
                    raw_components = (value,)
                integer_component_distances = []
                for component in raw_components:
                    number = _as_finite_decimal(component)
                    lower = number.to_integral_value(rounding=ROUND_FLOOR)
                    integer_component_distances.append(
                        min(abs(number - lower), abs(number - lower - 1))
                    )
                integer_distance = max(integer_component_distances)
                max_distance = max(max_distance, integer_distance)
                near_count += int(integer_distance <= tolerance_decimal)
                out.append(snapped)
            result.append(out)
        return result

    u, v, w = rows(decomposition.u), rows(decomposition.v), rows(decomposition.w)
    exact = MatrixDecomposition(
        decomposition.n, decomposition.m, decomposition.p, decomposition.field,
        decomposition.claimed_rank, u, v, w,
    )
    # matrix_results records distance to the nearest integer (component-wise
    # for Gaussian coefficients), independently of half-grid snapping.
    record = {
        "schema": "libreevolve.matrix_near_integrality.v1",
        "shape": [decomposition.n, decomposition.m, decomposition.p],
        "rank": decomposition.claimed_rank,
        "field": MatrixScalarField("Q(i)" if has_complex else "Z", None).to_record(),
        "precision": precision,
        "tolerance": quantize(tolerance, precision),
        "max_distance": quantize(str(max_distance), precision),
        "coefficient_count": component_count,
        "near_count": near_count,
    }
    diagnostic = near_integrality_from_record(record)
    certificate = certify_decomposition(exact, expected_shape=expected_shape, max_rank=max_rank)
    return ApproximateCertification(exact, diagnostic, certificate)
