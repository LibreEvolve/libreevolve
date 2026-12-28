"""Exact witness verification for eleven or twelve unit regular hexagons.

The container is centered at the origin, with vertices at side length L times
(1, 0), (1/2, sqrt(3)/2), ..., in counterclockwise order. Each witness
specifies a center and an exact cosine/sine rotation pair. Scalars are integers,
Fractions, rational strings, or Quadratic values a + b*sqrt(3), with rational
coefficients. String rationals use integers, fractions, or decimals with at
most 64 digits per component; exponent notation is not supported. Floating-point
inputs are rejected, including rotation estimates.
The rotation pair must satisfy cos² + sin² = 1 exactly. Boundary contact is
permitted. A valid result establishes only the supplied packing, not optimality
or reproduction of a published result.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from functools import total_ordering
from itertools import combinations
import re


_RATIONAL_RE = re.compile(r"[+-]?[0-9]{1,64}(?:/[0-9]{1,64}|\.[0-9]{1,64})?")


def _rational(value: object) -> Fraction:
    if isinstance(value, bool) or not isinstance(value, (int, Fraction, str)):
        raise ValueError("expected an exact rational (floats are unsupported)")
    if isinstance(value, str) and (len(value) > 130 or not _RATIONAL_RE.fullmatch(value)):
        raise ValueError("invalid exact rational string")
    try:
        if isinstance(value, Fraction):
            return Fraction(int(value.numerator), int(value.denominator))
        if isinstance(value, int):
            return Fraction(int(value))
        return Fraction(value)
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError("invalid exact rational") from exc


@total_ordering
@dataclass(frozen=True, init=False)
class Quadratic:
    """An exact element a + b*sqrt(3), with rational coefficients."""

    a: Fraction
    b: Fraction

    def __init__(self, a: object = 0, b: object = 0) -> None:
        object.__setattr__(self, "a", _rational(a))
        object.__setattr__(self, "b", _rational(b))

    def __add__(self, other: object) -> Quadratic:
        other = _quadratic(other)
        return Quadratic(self.a + other.a, self.b + other.b)

    __radd__ = __add__

    def __neg__(self) -> Quadratic:
        return Quadratic(-self.a, -self.b)

    def __sub__(self, other: object) -> Quadratic:
        return self + (-_quadratic(other))

    def __rsub__(self, other: object) -> Quadratic:
        return _quadratic(other) - self

    def __mul__(self, other: object) -> Quadratic:
        other = _quadratic(other)
        return Quadratic(self.a * other.a + 3 * self.b * other.b,
                         self.a * other.b + self.b * other.a)

    __rmul__ = __mul__

    def __truediv__(self, other: object) -> Quadratic:
        other = _quadratic(other)
        denominator = other.a * other.a - 3 * other.b * other.b
        if not denominator:
            raise ZeroDivisionError("division by zero")
        return self * Quadratic(other.a / denominator, -other.b / denominator)

    def __eq__(self, other: object) -> bool:
        try:
            other = _quadratic(other)
        except ValueError:
            return False
        return self.a == other.a and self.b == other.b

    def __lt__(self, other: object) -> bool:
        difference = self - other
        a, b = difference.a, difference.b
        if not b:
            return a < 0
        if not a:
            return b < 0
        if a < 0 and b < 0:
            return True
        if a > 0 and b > 0:
            return False
        return a * a > 3 * b * b if a < 0 else a * a < 3 * b * b


def _quadratic(value: object) -> Quadratic:
    return value if isinstance(value, Quadratic) else Quadratic(value)


@dataclass(frozen=True)
class Hexagon:
    """A unit hexagon with center (x, y) and exact cosine/sine rotation."""

    center: tuple[object, object]
    cosine: object = 1
    sine: object = 0


@dataclass(frozen=True)
class PackingVerification:
    valid: bool
    issues: tuple[str, ...]


Point = tuple[Quadratic, Quadratic]
_ROOT3 = Quadratic(0, 1)
_HALF = Quadratic(Fraction(1, 2))
_UNIT: tuple[Point, ...] = (
    (Quadratic(1), Quadratic(0)), (_HALF, _ROOT3 / 2),
    (-_HALF, _ROOT3 / 2), (Quadratic(-1), Quadratic(0)),
    (-_HALF, -_ROOT3 / 2), (_HALF, -_ROOT3 / 2),
)


def _vertices(center: Point, cosine: Quadratic, sine: Quadratic) -> tuple[Point, ...]:
    return tuple((center[0] + x * cosine - y * sine,
                  center[1] + x * sine + y * cosine) for x, y in _UNIT)


def _cross(a: Point, b: Point, p: Point) -> Quadratic:
    return (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])


def _separated(first: tuple[Point, ...], second: tuple[Point, ...]) -> bool:
    # Edge normals from both polygons are necessary when rotations differ.
    for polygon in (first, second):
        for i, (x, y) in enumerate(polygon):
            next_x, next_y = polygon[(i + 1) % 6]
            nx, ny = y - next_y, next_x - x
            a = [px * nx + py * ny for px, py in first]
            b = [px * nx + py * ny for px, py in second]
            if max(a) <= min(b) or max(b) <= min(a):
                return True
    return False


def verify_hexagon_packing(hexagons: object, side_length: object) -> PackingVerification:
    """Check all containment half-planes and all pairwise separating axes.

    Malformed or unsupported inputs return an invalid result with an issue.
    The supplied side length is the claimed outer side length, not an estimate.
    """
    try:
        side = _quadratic(side_length)
        if side <= 0:
            raise ValueError("side length must be positive")
        if not isinstance(hexagons, (list, tuple)) or len(hexagons) not in (11, 12):
            raise ValueError("expected eleven or twelve hexagons")
        polygons = []
        for index, item in enumerate(hexagons):
            if not isinstance(item, Hexagon):
                raise ValueError(f"hexagon {index} must be a Hexagon")
            if not isinstance(item.center, (tuple, list)) or len(item.center) != 2:
                raise ValueError(f"hexagon {index} center must have two coordinates")
            center = (_quadratic(item.center[0]), _quadratic(item.center[1]))
            try:
                cosine, sine = _quadratic(item.cosine), _quadratic(item.sine)
                if cosine * cosine + sine * sine != Quadratic(1):
                    raise ValueError("cosine squared plus sine squared must equal one")
            except ValueError as exc:
                raise ValueError(f"hexagon {index} rotation: {exc}") from exc
            polygons.append(_vertices(center, cosine, sine))
    except (ValueError, TypeError) as exc:
        return PackingVerification(False, (str(exc),))

    outer = tuple((x * side, y * side) for x, y in _UNIT)
    issues = []
    for index, polygon in enumerate(polygons):
        for vertex in polygon:
            if any(_cross(outer[i], outer[(i + 1) % 6], vertex) < 0 for i in range(6)):
                issues.append(f"hexagon {index} has a vertex outside the container")
                break
    for (i, first), (j, second) in combinations(enumerate(polygons), 2):
        if not _separated(first, second):
            issues.append(f"hexagons {i} and {j} overlap")
    return PackingVerification(not issues, tuple(issues))
