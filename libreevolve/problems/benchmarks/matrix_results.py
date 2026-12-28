"""Strict, offline matrix sweep and near-integrality record contracts.

These records declare a search space or report approximate coefficient distances;
none is an exact certificate. Recheck any claimed scheme with
:mod:`matrix_certification`. Distances are canonical decimal strings rounded to
an explicitly declared precision, measured to the nearest integer, in [0, 0.5].
The diagnostic scope includes every entry of the three factor matrices, whose
row count is the declared rank. For Gaussian values the declared distance is
the maximum of the component distances to the nearest integers. Distances are
provided by the caller, not independently measured here. No coefficient
snapping is performed here.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, DecimalException
from typing import Any

from ._evidence import parse_quantized, record_digest, valid_precision
from .matrix_certification import MAX_DIMENSION, MAX_RANK, parse_field

MATRIX_SCALAR_FIELD_SCHEMA = "libreevolve.matrix_scalar_field.v1"
MATRIX_SWEEP_SPACE_SCHEMA = "libreevolve.matrix_sweep_space.v1"
MATRIX_NEAR_INTEGRALITY_SCHEMA = "libreevolve.matrix_near_integrality.v1"


def _record(value: object, schema: str, keys: set[str]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or set(value) != keys | {"schema"}:
        raise ValueError(f"{schema}: expected exactly the declared keys")
    if value["schema"] != schema:
        raise ValueError(f"expected schema {schema}")
    return value


def _integer(value: object, low: int, high: int, name: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be an integer in [{low}, {high}]")
    return value


def _shape(value: object) -> tuple[int, int, int]:
    if type(value) is not list or len(value) != 3:
        raise ValueError("shape must be a list of three dimensions")
    n, m, p = (_integer(x, 1, MAX_DIMENSION, "dimension") for x in value)
    return n, m, p


@dataclass(frozen=True)
class MatrixScalarField:
    label: str
    modulus: int | None

    @property
    def certification_field(self) -> str:
        return {"Z": "Z", "Q(i)": "C", "F_p": f"F{self.modulus}"}[self.label]

    def to_record(self) -> dict[str, Any]:
        return {"schema": MATRIX_SCALAR_FIELD_SCHEMA, "label": self.label, "modulus": self.modulus}

    def digest(self) -> str:
        return record_digest(self.to_record())


def scalar_field_from_record(value: object) -> MatrixScalarField:
    record = _record(value, MATRIX_SCALAR_FIELD_SCHEMA, {"label", "modulus"})
    label, modulus = record["label"], record["modulus"]
    if label not in ("Z", "Q(i)", "F_p") or type(label) is not str:
        raise ValueError("unknown scalar field label")
    if label == "F_p":
        if type(modulus) is not int:
            raise ValueError("prime field requires an integer modulus")
    elif modulus is not None:
        raise ValueError("modulus is only allowed for a prime field")
    result = MatrixScalarField(label, modulus)
    parse_field(result.certification_field)
    return result


@dataclass(frozen=True)
class MatrixSweepSpace:
    n: tuple[int, ...]
    m: tuple[int, ...]
    p: tuple[int, ...]
    rank_min: int
    rank_max: int
    fields: tuple[MatrixScalarField, ...]

    def to_record(self) -> dict[str, Any]:
        return {"schema": MATRIX_SWEEP_SPACE_SCHEMA,
                "axes": {"n": list(self.n), "m": list(self.m), "p": list(self.p)},
                "rank_min": self.rank_min, "rank_max": self.rank_max,
                "fields": [field.to_record() for field in self.fields]}

    def digest(self) -> str:
        return record_digest(self.to_record())


def sweep_space_from_record(value: object) -> MatrixSweepSpace:
    record = _record(value, MATRIX_SWEEP_SPACE_SCHEMA, {"axes", "rank_min", "rank_max", "fields"})
    axes = record["axes"]
    if not isinstance(axes, Mapping) or set(axes) != {"n", "m", "p"}:
        raise ValueError("axes must contain exactly n, m and p")
    parsed_axes = []
    for name in ("n", "m", "p"):
        axis = axes[name]
        if type(axis) is not list or not axis:
            raise ValueError("each axis must be a nonempty list")
        items = tuple(_integer(item, 1, MAX_DIMENSION, name) for item in axis)
        if tuple(sorted(set(items))) != items:
            raise ValueError("axis values must be unique and increasing")
        parsed_axes.append(items)
    low = _integer(record["rank_min"], 1, MAX_RANK, "rank_min")
    high = _integer(record["rank_max"], low, MAX_RANK, "rank_max")
    raw_fields = record["fields"]
    if type(raw_fields) is not list or not raw_fields:
        raise ValueError("fields must be a nonempty list")
    fields = tuple(scalar_field_from_record(item) for item in raw_fields)
    if len(set(fields)) != len(fields):
        raise ValueError("repeated field")
    return MatrixSweepSpace(*parsed_axes, low, high, fields)


@dataclass(frozen=True)
class MatrixNearIntegrality:
    shape: tuple[int, int, int]
    rank: int
    field: MatrixScalarField
    precision: int
    tolerance: str
    max_distance: str
    coefficient_count: int
    near_count: int

    def to_record(self) -> dict[str, Any]:
        return {"schema": MATRIX_NEAR_INTEGRALITY_SCHEMA, "shape": list(self.shape),
                "rank": self.rank, "field": self.field.to_record(), "precision": self.precision,
                "tolerance": self.tolerance, "max_distance": self.max_distance,
                "coefficient_count": self.coefficient_count, "near_count": self.near_count}

    def digest(self) -> str:
        return record_digest(self.to_record())


def near_integrality_from_record(value: object) -> MatrixNearIntegrality:
    record = _record(value, MATRIX_NEAR_INTEGRALITY_SCHEMA,
                     {"shape", "rank", "field", "precision", "tolerance", "max_distance",
                      "coefficient_count", "near_count"})
    n, m, p = _shape(record["shape"])
    rank = _integer(record["rank"], 1, MAX_RANK, "rank")
    field = scalar_field_from_record(record["field"])
    precision = record["precision"]
    if not valid_precision(precision):
        raise ValueError("invalid precision")
    try:
        tolerance = parse_quantized(record["tolerance"], precision)
        maximum = parse_quantized(record["max_distance"], precision)
    except DecimalException as exc:
        raise ValueError("invalid decimal quantity") from exc
    if (tolerance is None or maximum is None or not 0 <= tolerance <= Decimal("0.5")
            or not 0 <= maximum <= Decimal("0.5")):
        raise ValueError("distances must be canonical decimals in [0, 0.5]")
    count = rank * (n * m + m * p + n * p)
    if type(record["coefficient_count"]) is not int or record["coefficient_count"] != count:
        raise ValueError("coefficient count does not match shape and rank")
    near = _integer(record["near_count"], 0, count, "near_count")
    if (maximum <= tolerance) != (near == count):
        raise ValueError("near count is inconsistent with maximum and tolerance")
    return MatrixNearIntegrality((n, m, p), rank, field, precision, record["tolerance"],
                                 record["max_distance"], count, near)
