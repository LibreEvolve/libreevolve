"""Explicitly snap approximate matrix schemes before exact certification.

The returned certificate applies only to ``exact_decomposition``. This module
does not change the strict exact parser or the matrix example evaluator.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation, localcontext
from fractions import Fraction
import math
from typing import Any

from libreevolve.problems.benchmarks.matrix_certification import (
    MatrixCertificate,
    MatrixDecomposition,
    certify_decomposition,
    parse_field,
)
from libreevolve.problems.benchmarks.matrix_results import (
    MatrixNearIntegrality,
    MatrixScalarField,
    near_integrality_from_record,
)
from libreevolve.problems.benchmarks._evidence import valid_precision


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
        # The shortest round-trip decimal can denote a different integer.
        if type(value) is float and value.is_integer():
            return Decimal(int(value))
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


def _snap_component(value: object, tolerance: Fraction) -> tuple[Fraction, Fraction]:
    number = Fraction(_as_finite_decimal(value))
    # Integer multiples of 1/2; ties occur at quarter integers and are refused.
    scaled = number * 2
    floor = scaled.numerator // scaled.denominator
    distances = (abs(number - Fraction(floor, 2)),
                 abs(number - Fraction(floor + 1, 2)))
    if distances[0] == distances[1]:
        raise ValueError("ambiguous rounding: component is midway between half-integers")
    index = 0 if distances[0] < distances[1] else 1
    if distances[index] > tolerance:
        raise ValueError("component is outside the declared snapping tolerance")
    return Fraction(floor + index, 2), distances[index]


def _factor(value: object, tolerance: Fraction) -> Any:
    if type(value) is complex or type(value) in (list, tuple):
        parts = (value.real, value.imag) if type(value) is complex else value
        if len(parts) != 2:
            raise ValueError("Gaussian components must be a pair")
        return [_snap_component(part, tolerance)[0] for part in parts]
    return _snap_component(value, tolerance)[0]


def _rounded(value: Fraction, precision: int) -> str:
    """Quantize a nonnegative distance exactly using half-even rounding."""
    units = round(value * 10**precision)
    if precision == 0:
        return str(units)
    return f"{units // 10**precision}.{units % 10**precision:0{precision}d}"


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
    maximum distance to an integer, quantized to ``precision`` decimal places.
    The near count compares each quantized distance with the quantized tolerance.
    The record schema does not support the field ``Q``, which is rejected.
    """
    if type(tolerance) not in (int, float) or not math.isfinite(tolerance):
        raise ValueError("tolerance must be a finite number")
    if not 0 <= tolerance <= 0.25:
        raise ValueError("tolerance must be in [0, 0.25]")
    tolerance_fraction = Fraction(Decimal(repr(tolerance)))
    if not valid_precision(precision):
        raise ValueError("invalid precision")
    if not isinstance(decomposition, MatrixDecomposition):
        raise ValueError("expected a MatrixDecomposition")

    field = parse_field(decomposition.field)
    if field.kind == "Q":
        raise ValueError("near-integrality record does not support field Q")
    diagnostic_field = MatrixScalarField(
        {"Z": "Z", "C": "Q(i)", "F": "F_p"}[field.kind],
        field.prime if field.kind == "F" else None,
    )
    rounded_tolerance = _rounded(tolerance_fraction, precision)
    max_distance = Fraction(0)
    near_count = 0
    component_count = 0

    def rows(values: object) -> list[list[Any]]:
        nonlocal max_distance, near_count, component_count
        if type(values) not in (list, tuple):
            raise ValueError("factor matrices must contain rows")
        result = []
        for row in values:
            if type(row) not in (list, tuple):
                raise ValueError("factor rows must be sequences")
            out = []
            for value in row:
                snapped = _factor(value, tolerance_fraction)
                component_count += 1
                if type(value) is complex:
                    raw_components = (value.real, value.imag)
                elif type(value) in (list, tuple):
                    raw_components = value
                else:
                    raw_components = (value,)
                integer_component_distances = []
                for component in raw_components:
                    number = Fraction(_as_finite_decimal(component))
                    lower = number.numerator // number.denominator
                    integer_component_distances.append(
                        min(abs(number - lower), abs(number - lower - 1))
                    )
                integer_distance = max(integer_component_distances)
                max_distance = max(max_distance, integer_distance)
                near_count += int(Decimal(_rounded(integer_distance, precision))
                                  <= Decimal(rounded_tolerance))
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
        "field": diagnostic_field.to_record(),
        "precision": precision,
        "tolerance": rounded_tolerance,
        "max_distance": _rounded(max_distance, precision),
        "coefficient_count": component_count,
        "near_count": near_count,
    }
    # The shared record parser uses Decimal quantization; isolate it from a
    # caller's context, including low precision and non-default rounding.
    with localcontext(Context(prec=32)):
        diagnostic = near_integrality_from_record(record)
    certificate = certify_decomposition(exact, expected_shape=expected_shape, max_rank=max_rank)
    return ApproximateCertification(exact, diagnostic, certificate)
