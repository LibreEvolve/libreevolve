"""Independent, exact verifiers for geometric packing benchmarks.

Two problem families from the AlphaEvolve mathematical appendix
(arXiv:2506.13131, Appendix B) are covered:

Circle packing in a rectangle
    ``n`` circles with centres ``(x_i, y_i)`` and radii ``r_i > 0`` must lie
    inside an axis-aligned ``width x height`` container with lower-left corner
    at the origin and must not overlap pairwise. The score is the sum of radii,
    which a solver tries to maximise. The registered benchmarks are ``n = 26``
    and ``n = 32`` in the unit square.

Kissing configurations
    A finite set ``C`` of nonzero points in ``R^d`` describes the unit spheres
    centred at ``2 x / |x|`` for ``x`` in ``C``; each of them touches the
    central unit sphere. They are pairwise non-overlapping exactly when every
    pair of directions is at least 60 degrees apart, that is when
    ``2 <x, y> <= |x| |y|`` for all ``x != y``. The registered benchmark is
    ``d = 11``. This criterion is implied by the sufficient condition
    ``min |x - y| >= max |x|`` used by AlphaEvolve, so every configuration that
    passes that condition also passes here.

Exactness and tolerances: every number is converted to a
:class:`fractions.Fraction` before any arithmetic. Python floats convert
exactly (a float is a dyadic rational), so the checks involve no rounding and
no square roots, and a verdict is identical on every platform. Circle packing
inputs may be floats; the explicit ``tolerance`` (default ``0``) is the only
slack allowed and is applied the same way to containment and to overlap:

* containment: ``r - tol <= x`` and ``x + r <= width + tol`` (same for ``y``);
* separation: ``|c_i - c_j| >= r_i + r_j - tol``, checked as
  ``|c_i - c_j|^2 >= (r_i + r_j - tol)^2`` whenever the right side is positive.

Kissing coordinates must be integers, :class:`~fractions.Fraction` values or
``"p/q"`` strings: floats are refused so a configuration can never pass by
rounding, and the angular test has no tolerance at all.

Scope and honesty boundary: this module only *checks* supplied geometry. It
imports no search, sampling or LLM code. The reference values attached to each
benchmark are the published AlphaEvolve and prior-literature numbers, recorded
as targets to compare against; nothing here reproduces them, and the seed
baselines are deliberately simple constructions that score far below them.
Malformed, oversized or non-finite input fails closed with ``valid=False``
and a list of issues instead of raising.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import math
import re
from typing import Any, Mapping, Sequence

CIRCLE_PACKING_SCHEMA = "libreevolve.circle_packing"
KISSING_SCHEMA = "libreevolve.kissing_configuration"
GEOMETRY_VERSION = 1
MAX_CIRCLES = 1024
MAX_KISSING_POINTS = 4096
MAX_KISSING_DIMENSION = 32
REFERENCE_SOURCE = "arXiv:2506.13131 Appendix B (reference target, not reproduced here)"

_RATIONAL_RE = re.compile(r"[+-]?\d{1,64}(?:/\d{1,64})?")


class _GeometryError(ValueError):
    """Internal: an input could not be parsed."""


@dataclass(frozen=True)
class CirclePackingBenchmark:
    """A registered circle packing target: ``count`` circles in a rectangle."""

    name: str
    count: int
    width: Fraction
    height: Fraction
    prior_best_sum_of_radii: float
    alphaevolve_sum_of_radii: float
    reference: str = REFERENCE_SOURCE


@dataclass(frozen=True)
class KissingBenchmark:
    """A registered kissing configuration target in dimension ``dimension``."""

    name: str
    dimension: int
    prior_best_count: int
    alphaevolve_count: int
    reference: str = REFERENCE_SOURCE


CIRCLE_PACKING_BENCHMARKS: Mapping[str, CirclePackingBenchmark] = {
    "circle_packing_square_n26": CirclePackingBenchmark(
        name="circle_packing_square_n26",
        count=26,
        width=Fraction(1),
        height=Fraction(1),
        prior_best_sum_of_radii=2.634,
        alphaevolve_sum_of_radii=2.635,
    ),
    "circle_packing_square_n32": CirclePackingBenchmark(
        name="circle_packing_square_n32",
        count=32,
        width=Fraction(1),
        height=Fraction(1),
        prior_best_sum_of_radii=2.936,
        alphaevolve_sum_of_radii=2.937,
    ),
}

KISSING_BENCHMARKS: Mapping[str, KissingBenchmark] = {
    "kissing_number_d11": KissingBenchmark(
        name="kissing_number_d11",
        dimension=11,
        prior_best_count=592,
        alphaevolve_count=593,
    ),
}


@dataclass(frozen=True)
class Circle:
    """A circle given by its centre and radius; values are kept as supplied."""

    x: Any
    y: Any
    r: Any


@dataclass(frozen=True)
class CirclePackingVerification:
    """Outcome of verifying one circle packing."""

    valid: bool
    count: int | None
    sum_of_radii: Fraction | None
    tolerance: Fraction | None
    containment_violations: tuple[int, ...]
    overlapping_pairs: tuple[tuple[int, int], ...]
    issues: tuple[str, ...]

    @property
    def score(self) -> float | None:
        """Return the sum of radii as a finite float for display.

        Return ``None`` if the packing is invalid, the total is unavailable,
        or the conversion to float overflows.
        """

        if not self.valid or self.sum_of_radii is None:
            return None
        try:
            return float(self.sum_of_radii)
        except OverflowError:
            return None

    def to_record(self) -> dict[str, Any]:
        """Return a JSON-safe summary with exact values as rational strings.

        The exact total is included when available, even if the display
        score is ``None`` because the conversion to float overflows.
        """

        return {
            "schema": CIRCLE_PACKING_SCHEMA + ".verification",
            "version": GEOMETRY_VERSION,
            "valid": self.valid,
            "count": self.count,
            "sum_of_radii": _fraction_text(self.sum_of_radii),
            "score": self.score,
            "tolerance": _fraction_text(self.tolerance),
            "containment_violations": list(self.containment_violations),
            "overlapping_pairs": [list(pair) for pair in self.overlapping_pairs],
            "issues": list(self.issues),
        }


@dataclass(frozen=True)
class KissingVerification:
    """Outcome of verifying one kissing configuration."""

    valid: bool
    dimension: int | None
    count: int | None
    conflicting_pairs: int
    first_conflict: tuple[int, int] | None
    issues: tuple[str, ...]

    @property
    def score(self) -> int | None:
        """Number of spheres for a valid configuration, else ``None``."""

        return self.count if self.valid else None

    def to_record(self) -> dict[str, Any]:
        """Return a JSON-safe summary of the verification."""

        return {
            "schema": KISSING_SCHEMA + ".verification",
            "version": GEOMETRY_VERSION,
            "valid": self.valid,
            "dimension": self.dimension,
            "count": self.count,
            "score": self.score,
            "conflicting_pairs": self.conflicting_pairs,
            "first_conflict": (
                list(self.first_conflict) if self.first_conflict is not None else None
            ),
            "issues": list(self.issues),
        }


def _fraction_text(value: Fraction | None) -> str | None:
    if value is None:
        return None
    return str(value.numerator) if value.denominator == 1 else f"{value.numerator}/{value.denominator}"


def _parse_exact(value: object, label: str) -> Fraction:
    """Parse an int, Fraction or ``"p/q"`` string; refuse floats and bools."""

    if isinstance(value, bool):
        raise _GeometryError(f"{label} must be a number, not a boolean")
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, Fraction):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not _RATIONAL_RE.fullmatch(text):
            raise _GeometryError(f"{label} is not an exact rational string: {value!r}")
        try:
            return Fraction(text)
        except ZeroDivisionError as exc:
            raise _GeometryError(f"{label} has a zero denominator") from exc
    raise _GeometryError(
        f"{label} must be an int, Fraction or 'p/q' string, got {type(value).__name__}"
    )


def _parse_real(value: object, label: str) -> Fraction:
    """Parse an exact value or a finite float (converted exactly)."""

    if isinstance(value, float):
        if not math.isfinite(value):
            raise _GeometryError(f"{label} must be finite")
        return Fraction(value)
    return _parse_exact(value, label)


def _is_sequence(value: object) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes))


def _parse_circles(circles: object) -> list[tuple[Fraction, Fraction, Fraction]]:
    if not _is_sequence(circles):
        raise _GeometryError("circles must be a list")
    assert isinstance(circles, Sequence)
    if not 1 <= len(circles) <= MAX_CIRCLES:
        raise _GeometryError(f"circle count must be in [1, {MAX_CIRCLES}]")
    parsed: list[tuple[Fraction, Fraction, Fraction]] = []
    for index, circle in enumerate(circles):
        if isinstance(circle, Circle):
            raw = (circle.x, circle.y, circle.r)
        elif isinstance(circle, Mapping):
            if set(circle) != {"x", "y", "r"}:
                raise _GeometryError(f"circles[{index}] must have exactly keys x, y, r")
            raw = (circle["x"], circle["y"], circle["r"])
        elif _is_sequence(circle) and len(circle) == 3:  # type: ignore[arg-type]
            raw = tuple(circle)  # type: ignore[arg-type]
        else:
            raise _GeometryError(f"circles[{index}] must be (x, y, r)")
        x = _parse_real(raw[0], f"circles[{index}].x")
        y = _parse_real(raw[1], f"circles[{index}].y")
        r = _parse_real(raw[2], f"circles[{index}].r")
        if r <= 0:
            raise _GeometryError(f"circles[{index}].r must be positive")
        parsed.append((x, y, r))
    return parsed


def verify_circle_packing(
    circles: Sequence[Circle | Sequence[Any] | Mapping[str, Any]],
    width: object = 1,
    height: object = 1,
    tolerance: object = 0,
    expected_count: int | None = None,
) -> CirclePackingVerification:
    """Verify that ``circles`` pack the ``width x height`` box; never raises.

    ``tolerance`` is the absolute slack granted to every containment and
    separation inequality (see the module docstring); it must be in
    ``[0, 1e-6]`` so that a loose tolerance cannot hide a real overlap.
    """

    count: int | None = len(circles) if _is_sequence(circles) else None
    tol: Fraction | None = None
    try:
        tol = _parse_real(tolerance, "tolerance")
        if not 0 <= tol <= Fraction(1, 10**6):
            raise _GeometryError("tolerance must be in [0, 1e-6]")
        w = _parse_real(width, "width")
        h = _parse_real(height, "height")
        if w <= 0 or h <= 0:
            raise _GeometryError("width and height must be positive")
        if expected_count is not None and count != expected_count:
            raise _GeometryError(f"expected {expected_count} circles, got {count}")
        parsed = _parse_circles(circles)
    except _GeometryError as exc:
        return CirclePackingVerification(
            valid=False,
            count=count,
            sum_of_radii=None,
            tolerance=tol,
            containment_violations=(),
            overlapping_pairs=(),
            issues=(str(exc),),
        )

    # Multiplying every length by one common positive integer preserves each
    # inequality, so the comparisons below run on exact integers.
    scale = 1
    for value in (w, h, tol, *(v for circle in parsed for v in circle)):
        scale = scale * value.denominator // math.gcd(scale, value.denominator)
    iw, ih, itol = int(w * scale), int(h * scale), int(tol * scale)
    ints = [(int(x * scale), int(y * scale), int(r * scale)) for x, y, r in parsed]
    outside = tuple(
        index
        for index, (x, y, r) in enumerate(ints)
        if x - r < -itol or x + r > iw + itol or y - r < -itol or y + r > ih + itol
    )
    overlaps: list[tuple[int, int]] = []
    for i, (xi, yi, ri) in enumerate(ints):
        for j in range(i + 1, len(ints)):
            xj, yj, rj = ints[j]
            reach = ri + rj - itol
            if reach > 0:
                dx, dy = xi - xj, yi - yj
                if dx * dx + dy * dy < reach * reach:
                    overlaps.append((i, j))
    issues: list[str] = []
    if outside:
        issues.append(
            f"{len(outside)} circles leave the {_fraction_text(w)} x {_fraction_text(h)} "
            f"container; first is circle {outside[0]}"
        )
    if overlaps:
        issues.append(
            f"{len(overlaps)} circle pairs overlap; first is {overlaps[0][0]} and {overlaps[0][1]}"
        )
    return CirclePackingVerification(
        valid=not issues,
        count=len(parsed),
        sum_of_radii=sum((r for _, _, r in parsed), Fraction(0)),
        tolerance=tol,
        containment_violations=outside,
        overlapping_pairs=tuple(overlaps),
        issues=tuple(issues),
    )


def verify_circle_packing_benchmark(
    name: str,
    circles: Sequence[Circle | Sequence[Any] | Mapping[str, Any]],
    tolerance: object = 0,
) -> CirclePackingVerification:
    """Verify ``circles`` against a registered benchmark's count and container."""

    benchmark = CIRCLE_PACKING_BENCHMARKS.get(name)
    if benchmark is None:
        return CirclePackingVerification(
            valid=False,
            count=None,
            sum_of_radii=None,
            tolerance=None,
            containment_violations=(),
            overlapping_pairs=(),
            issues=(f"unknown circle packing benchmark {name!r}",),
        )
    return verify_circle_packing(
        circles,
        width=benchmark.width,
        height=benchmark.height,
        tolerance=tolerance,
        expected_count=benchmark.count,
    )


def verify_kissing_configuration(
    points: Sequence[Sequence[Any]],
    dimension: int | None = None,
) -> KissingVerification:
    """Verify that ``points`` give a kissing configuration; never raises.

    Every point must be nonzero and every pair ``x != y`` must satisfy
    ``2 <x, y> <= |x| |y|`` exactly (checked without square roots as
    ``<x, y> <= 0`` or ``4 <x, y>^2 <= |x|^2 |y|^2``). Duplicate or parallel
    points always fail.
    """

    count: int | None = len(points) if _is_sequence(points) else None
    dim: int | None = dimension if type(dimension) is int else None
    try:
        if dimension is not None and (
            type(dimension) is not int or not 1 <= dimension <= MAX_KISSING_DIMENSION
        ):
            raise _GeometryError(f"dimension must be an integer in [1, {MAX_KISSING_DIMENSION}]")
        if count is None:
            raise _GeometryError("points must be a list of coordinate lists")
        if not 1 <= count <= MAX_KISSING_POINTS:
            raise _GeometryError(f"point count must be in [1, {MAX_KISSING_POINTS}]")
        vectors: list[tuple[Fraction, ...]] = []
        for index, point in enumerate(points):
            if not _is_sequence(point):
                raise _GeometryError(f"points[{index}] must be a coordinate list")
            if dim is None:
                if not 1 <= len(point) <= MAX_KISSING_DIMENSION:
                    raise _GeometryError(
                        f"dimension must be an integer in [1, {MAX_KISSING_DIMENSION}]"
                    )
                dim = len(point)
            if len(point) != dim:
                raise _GeometryError(f"points[{index}] has {len(point)} coordinates, expected {dim}")
            vector = tuple(
                _parse_exact(value, f"points[{index}][{axis}]") for axis, value in enumerate(point)
            )
            if not any(vector):
                raise _GeometryError(f"points[{index}] is the zero vector")
            vectors.append(vector)
    except _GeometryError as exc:
        return KissingVerification(
            valid=False,
            dimension=dim,
            count=count,
            conflicting_pairs=0,
            first_conflict=None,
            issues=(str(exc),),
        )

    # Scaling a vector by a positive factor leaves every angle unchanged, so
    # clear each vector's denominators and compare with exact integers.
    scaled = [_integer_direction(v) for v in vectors]
    norms = [sum(c * c for c in v) for v in scaled]
    conflicts = 0
    first: tuple[int, int] | None = None
    for i, vi in enumerate(scaled):
        for j in range(i + 1, len(scaled)):
            dot = sum(a * b for a, b in zip(vi, scaled[j]))
            if dot > 0 and 4 * dot * dot > norms[i] * norms[j]:
                conflicts += 1
                if first is None:
                    first = (i, j)
    issues: tuple[str, ...] = ()
    if first is not None:
        issues = (
            f"{conflicts} point pairs are closer than 60 degrees; first is "
            f"{first[0]} and {first[1]}",
        )
    return KissingVerification(
        valid=first is None,
        dimension=dim,
        count=len(vectors),
        conflicting_pairs=conflicts,
        first_conflict=first,
        issues=issues,
    )


def _integer_direction(vector: tuple[Fraction, ...]) -> tuple[int, ...]:
    """Return ``vector`` times the LCM of its denominators, as integers."""

    scale = 1
    for value in vector:
        scale = scale * value.denominator // math.gcd(scale, value.denominator)
    return tuple(int(value * scale) for value in vector)


def verify_kissing_benchmark(name: str, points: Sequence[Sequence[Any]]) -> KissingVerification:
    """Verify ``points`` in the dimension of a registered kissing benchmark."""

    benchmark = KISSING_BENCHMARKS.get(name)
    if benchmark is None:
        return KissingVerification(
            valid=False,
            dimension=None,
            count=None,
            conflicting_pairs=0,
            first_conflict=None,
            issues=(f"unknown kissing benchmark {name!r}",),
        )
    return verify_kissing_configuration(points, dimension=benchmark.dimension)


def grid_circle_packing(count: int, width: int = 1, height: int = 1) -> list[Circle]:
    """Seed baseline: equal circles on the smallest square-cell grid that fits.

    The cell side is the largest ``s`` with ``floor(width/s) * floor(height/s)
    >= count`` among ``s = min(width, height) / k``; coordinates are exact
    fractions, so the result passes :func:`verify_circle_packing` with zero
    tolerance.
    """

    if type(count) is not int or not 1 <= count <= MAX_CIRCLES:
        raise ValueError(f"count must be an integer in [1, {MAX_CIRCLES}]")
    if type(width) is not int or type(height) is not int or width < 1 or height < 1:
        raise ValueError("width and height must be positive integers")
    short = min(width, height)
    k = 1
    while (width * k // short) * (height * k // short) < count:
        k += 1
    side = Fraction(short, k)
    columns = width * k // short
    radius = side / 2
    return [
        Circle(x=side * (i % columns) + radius, y=side * (i // columns) + radius, r=radius)
        for i in range(count)
    ]


def cross_polytope_kissing(dimension: int) -> list[list[int]]:
    """Seed baseline: the ``2 d`` points ``+-e_i`` (kissing count ``2 d``)."""

    if type(dimension) is not int or not 1 <= dimension <= MAX_KISSING_DIMENSION:
        raise ValueError(f"dimension must be an integer in [1, {MAX_KISSING_DIMENSION}]")
    points: list[list[int]] = []
    for axis in range(dimension):
        for sign in (1, -1):
            point = [0] * dimension
            point[axis] = sign
            points.append(point)
    return points


def root_system_kissing(dimension: int) -> list[list[int]]:
    """Seed baseline: the ``D_d`` roots ``+-e_i +- e_j`` (``2 d (d - 1)`` points).

    For ``d = 11`` this gives 220 spheres, well below the published targets.
    """

    if type(dimension) is not int or not 2 <= dimension <= MAX_KISSING_DIMENSION:
        raise ValueError(f"dimension must be an integer in [2, {MAX_KISSING_DIMENSION}]")
    points: list[list[int]] = []
    for i in range(dimension):
        for j in range(i + 1, dimension):
            for si in (1, -1):
                for sj in (1, -1):
                    point = [0] * dimension
                    point[i] = si
                    point[j] = sj
                    points.append(point)
    return points


def _check_record_header(record: object, schema: str, allowed: set[str], required: set[str]) -> str | None:
    if not isinstance(record, Mapping):
        return "record must be a mapping"
    if record.get("schema") != schema:
        return f"record schema must be {schema!r}"
    if record.get("version") != GEOMETRY_VERSION:
        return f"record version must be {GEOMETRY_VERSION}"
    unknown = sorted(str(key) for key in record if key not in allowed)
    if unknown:
        return f"record has unknown keys: {', '.join(unknown)}"
    missing = sorted(key for key in required if key not in record)
    if missing:
        return f"record is missing keys: {', '.join(missing)}"
    return None


def verify_circle_packing_record(
    record: Mapping[str, Any] | object, tolerance: object = 0
) -> CirclePackingVerification:
    """Verify a JSON-style circle packing record, failing closed on any defect.

    A record names either a registered ``benchmark`` or an explicit ``width``
    and ``height``; it carries ``circles`` as ``[x, y, r]`` lists or
    ``{"x", "y", "r"}`` objects.
    """

    problem = _check_record_header(
        record,
        CIRCLE_PACKING_SCHEMA,
        {"schema", "version", "benchmark", "width", "height", "circles"},
        {"circles"},
    )
    if problem is None:
        assert isinstance(record, Mapping)
        has_box = "width" in record or "height" in record
        if "benchmark" in record and has_box:
            problem = "record must give a benchmark or width/height, not both"
        elif "benchmark" in record:
            name = record["benchmark"]
            if not isinstance(name, str):
                problem = "benchmark must be a string"
            else:
                return verify_circle_packing_benchmark(name, record["circles"], tolerance)
        elif not ("width" in record and "height" in record):
            problem = "record must give a benchmark or both width and height"
        else:
            return verify_circle_packing(
                record["circles"], record["width"], record["height"], tolerance
            )
    return CirclePackingVerification(
        valid=False,
        count=None,
        sum_of_radii=None,
        tolerance=None,
        containment_violations=(),
        overlapping_pairs=(),
        issues=(problem,),
    )


def verify_kissing_record(record: Mapping[str, Any] | object) -> KissingVerification:
    """Verify a JSON-style kissing record, failing closed on any defect."""

    problem = _check_record_header(
        record,
        KISSING_SCHEMA,
        {"schema", "version", "benchmark", "dimension", "points"},
        {"points"},
    )
    if problem is None:
        assert isinstance(record, Mapping)
        if "benchmark" in record and "dimension" in record:
            problem = "record must give a benchmark or a dimension, not both"
        elif "benchmark" in record:
            name = record["benchmark"]
            if not isinstance(name, str):
                problem = "benchmark must be a string"
            else:
                return verify_kissing_benchmark(name, record["points"])
        elif "dimension" not in record:
            problem = "record must give a benchmark or a dimension"
        else:
            return verify_kissing_configuration(record["points"], record["dimension"])
    return KissingVerification(
        valid=False,
        dimension=None,
        count=None,
        conflicting_pairs=0,
        first_conflict=None,
        issues=(problem,),
    )


__all__ = [
    "CIRCLE_PACKING_BENCHMARKS",
    "CIRCLE_PACKING_SCHEMA",
    "GEOMETRY_VERSION",
    "KISSING_BENCHMARKS",
    "KISSING_SCHEMA",
    "MAX_CIRCLES",
    "MAX_KISSING_DIMENSION",
    "MAX_KISSING_POINTS",
    "Circle",
    "CirclePackingBenchmark",
    "CirclePackingVerification",
    "KissingBenchmark",
    "KissingVerification",
    "cross_polytope_kissing",
    "grid_circle_packing",
    "root_system_kissing",
    "verify_circle_packing",
    "verify_circle_packing_benchmark",
    "verify_circle_packing_record",
    "verify_kissing_benchmark",
    "verify_kissing_configuration",
    "verify_kissing_record",
]
