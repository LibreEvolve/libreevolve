"""Exact verifiers for Heilbronn, spherical-code, polygon-separation and distance-ratio points.

Point-configuration benchmarks share one exact checking core:

Heilbronn minimum triangle area (``problem="heilbronn"``)
    ``n`` points lie in a planar domain and the objective is the smallest
    area of a triangle formed by any three of them, divided by the area of
    the domain. Domains:

    ``"square"``
        The unit square ``[0, 1]^2`` (area 1).
    ``"triangle"``
        The triangle with vertices ``(0, 0)``, ``(1, 0)``, ``(0, 1)``. The
        normalized ratio is invariant under affine maps, so it equals the
        minimum triangle area for points in any unit-area triangle.
    ``"convex_hull"``
        The convex hull of the points themselves, i.e. the minimum triangle
        area for the points placed in a convex region of unit area after
        scaling the hull to area 1.

Spherical code (``problem="spherical_code"``)
    ``n`` points on the unit sphere ``S^{d-1}`` in ``R^d``; the objective is
    the minimum angular separation between two distinct points (the Tammes
    problem in ``d = 3``). Each point must have norm within an explicit
    tolerance of 1; separations are measured between the radial projections
    of the supplied vectors, so they are exact for the given coordinates.

Polygon separation (``problem="polygon_separation"``)
    ``n`` points in a closed convex polygon with rational vertices; the
    objective is the minimum pairwise Euclidean distance.

Distance ratio (``problem="distance_ratio"``)
    Points in dimension 2 or 3; the objective is the maximum squared
    pairwise distance divided by the minimum squared pairwise distance.
    A claimed bound is an upper bound on this ratio.

Exactness
    Coordinates are converted to :class:`fractions.Fraction` without
    rounding: ``int``, ``Fraction``, decimal or ``"p/q"`` strings, and finite
    binary floats (converted to the exact rational value of the float).
    Every comparison is then done on integers after clearing denominators:
    triangle areas via cross products, containment via signed cross
    products, and angles via signed squared cosines
    ``sign(<x, y>) * <x, y>^2 / (|x|^2 |y|^2)``, which order pairs exactly
    like the cosine does. No floating tolerance enters a verdict except the
    explicit, caller-visible tolerances below (containment slack defaults to
    zero). Floats in a verification are display approximations only.

Rejection
    A configuration is ``valid=False`` (with a list of issues, never an
    exception) when it is malformed, has the wrong size, lies outside its
    domain, or is degenerate: a repeated point, three collinear points for
    Heilbronn (minimum area zero), or a hull of zero area. A supplied
    ``claimed_bound`` that the exact value does not meet also fails.

Honesty boundary
    This module only *checks* supplied points and builds simple valid
    baselines. It imports no search, sampling or LLM code. A valid
    verification proves the objective of the supplied configuration, not
    global optimality. The
    literature values in :data:`REFERENCE_VALUES` are quoted for context and
    are not reproduced by anything in this repository.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from itertools import combinations, islice
import math
import numbers
import re
from typing import Any, Iterable, Literal, Mapping, Sequence

Problem = Literal["heilbronn", "spherical_code", "polygon_separation", "distance_ratio"]
HeilbronnDomain = Literal["square", "triangle", "convex_hull"]

PROBLEMS: tuple[Problem, ...] = ("heilbronn", "spherical_code", "polygon_separation", "distance_ratio")
HEILBRONN_DOMAINS: tuple[HeilbronnDomain, ...] = ("square", "triangle", "convex_hull")

CONSTRUCTION_SCHEMA = "libreevolve.combinatorial_geometry.construction"
VERIFICATION_SCHEMA = "libreevolve.combinatorial_geometry.verification"
SCHEMA_VERSION = 1

MAX_HEILBRONN_POINTS = 64
MAX_SPHERICAL_POINTS = 256
MAX_SPHERICAL_DIMENSION = 24
MAX_POLYGON_POINTS = 256
MAX_POLYGON_VERTICES = 64

#: Default allowed deviation of ``|x|^2`` from 1 for spherical-code points.
#: Applied to the squared norm, so ``|x|`` itself is within about half of it.
DEFAULT_SPHERE_NORM_TOLERANCE = Fraction(1, 10**9)
#: Default containment slack (distance outside the domain). Zero is exact.
DEFAULT_CONTAINMENT_TOLERANCE = Fraction(0)

UNIT_SQUARE: tuple[tuple[Fraction, Fraction], ...] = (
    (Fraction(0), Fraction(0)),
    (Fraction(1), Fraction(0)),
    (Fraction(1), Fraction(1)),
    (Fraction(0), Fraction(1)),
)
UNIT_TRIANGLE: tuple[tuple[Fraction, Fraction], ...] = (
    (Fraction(0), Fraction(0)),
    (Fraction(1), Fraction(0)),
    (Fraction(0), Fraction(1)),
)

_RATIONAL_RE = re.compile(r"[+-]?\d{1,64}(?:/\d{1,64}|\.\d{1,64})?")

Point = tuple[Fraction, ...]


@dataclass(frozen=True)
class HeilbronnInstance:
    """One named Heilbronn instance; ``n`` points in ``domain``."""

    n: int
    domain: HeilbronnDomain

    @property
    def name(self) -> str:
        return f"heilbronn_{self.domain}_n{self.n}"


#: The Heilbronn sizes targeted by this benchmark (n = 11..14) per domain.
HEILBRONN_INSTANCES: tuple[HeilbronnInstance, ...] = tuple(
    HeilbronnInstance(n=n, domain=domain)
    for domain in HEILBRONN_DOMAINS
    for n in range(11, 15)
)


@dataclass(frozen=True)
class ReferenceValue:
    """A literature value quoted for context; never reproduced here."""

    problem: Problem
    domain: str
    n: int
    value: str
    source: str
    reproduced: bool = False


#: Rounded values as stated in the cited source. They are context only: no
#: construction achieving them ships with or is verified by this repository.
REFERENCE_VALUES: tuple[ReferenceValue, ...] = (
    ReferenceValue("heilbronn", "triangle", 11, "0.036 (prior bound)", "arXiv:2506.13131 B.9"),
    ReferenceValue("heilbronn", "triangle", 11, "> 0.0365 (reported)", "arXiv:2506.13131 B.9"),
    ReferenceValue("heilbronn", "convex_hull", 13, "0.0306 (prior bound)", "arXiv:2506.13131 B.10"),
    ReferenceValue("heilbronn", "convex_hull", 13, "0.0309 (reported)", "arXiv:2506.13131 B.10"),
    ReferenceValue("heilbronn", "convex_hull", 14, "0.0277 (prior bound)", "arXiv:2506.13131 B.10"),
    ReferenceValue("heilbronn", "convex_hull", 14, "0.0278 (reported)", "arXiv:2506.13131 B.10"),
)


class _GeometryError(ValueError):
    """Internal: input could not be parsed or is out of range."""


@dataclass(frozen=True)
class GeometryVerification:
    """Outcome of verifying one point configuration.

    ``exact_value`` is the exact objective when it could be computed:

    * ``heilbronn``: minimum triangle area divided by domain area;
    * ``spherical_code``: the largest signed squared cosine
      ``sign(c) * c^2`` over pairs (smaller is better);
    * ``polygon_separation``: the minimum squared pairwise distance;
    * ``distance_ratio``: maximum squared distance divided by minimum squared distance.

    For distance ratios, ``witness`` is the minimum pair and ``max_witness``
    is the maximum pair. Ties use the lexicographically first pair.

    ``approx_value`` is a float for display: the normalized minimum area,
    the minimum angle in degrees, the minimum distance, or the squared
    distance ratio respectively.
    ``witness`` lists the indices of a critical triple or pair.
    """

    valid: bool
    problem: str
    n: int | None
    dimension: int | None
    domain: str | None
    value_name: str
    exact_value: Fraction | None
    approx_value: float | None
    witness: tuple[int, ...]
    claimed_bound: Fraction | None
    issues: tuple[str, ...]
    max_witness: tuple[int, ...] = ()

    def to_record(self) -> dict[str, Any]:
        """Return a JSON-safe summary; fractions become ``"p/q"`` strings."""

        record = {
            "schema": VERIFICATION_SCHEMA,
            "version": SCHEMA_VERSION,
            "valid": self.valid,
            "problem": self.problem,
            "n": self.n,
            "dimension": self.dimension,
            "domain": self.domain,
            "value_name": self.value_name,
            "exact_value": _fraction_to_json(self.exact_value),
            "approx_value": self.approx_value,
            "witness": list(self.witness),
            "claimed_bound": _fraction_to_json(self.claimed_bound),
            "issues": list(self.issues),
        }
        if self.problem == "distance_ratio":
            record["max_witness"] = list(self.max_witness)
        return record


def _fraction_to_json(value: Fraction | None) -> int | str | None:
    if value is None:
        return None
    return value.numerator if value.denominator == 1 else str(value)


def _sqrt_fraction_approx(value: Fraction) -> float | None:
    """Return a finite float approximation of ``sqrt(value)`` when possible."""
    if value < 0:
        return None
    if value == 0:
        return 0.0

    try:
        ordinary = math.sqrt(float(value))
    except OverflowError:
        ordinary = 0.0
    if ordinary > 0.0 and math.isfinite(ordinary):
        return ordinary

    numerator, denominator = value.numerator, value.denominator
    exponent = numerator.bit_length() - denominator.bit_length()
    if exponent >= 0:
        if numerator < denominator << exponent:
            exponent -= 1
    elif numerator << -exponent < denominator:
        exponent -= 1

    even_exponent = exponent - exponent % 2
    if even_exponent >= 0:
        mantissa = numerator / (denominator << even_exponent)
    else:
        mantissa = (numerator << -even_exponent) / denominator

    try:
        approximation = math.ldexp(math.sqrt(mantissa), even_exponent // 2)
    except OverflowError:
        return None
    if not math.isfinite(approximation) or approximation == 0.0:
        return None
    return approximation


# --- exact parsing ----------------------------------------------------------


def _parse_number(value: object, where: str) -> Fraction:
    if isinstance(value, bool):
        raise _GeometryError(f"{where}: booleans are not coordinates")
    if isinstance(value, numbers.Integral):
        return Fraction(int(value))
    if isinstance(value, Fraction):
        # Fraction can retain fixed-width NumPy integers that overflow during scaling.
        return Fraction(int(value.numerator), int(value.denominator))
    if isinstance(value, numbers.Real):
        as_float = float(value)
        if not math.isfinite(as_float):
            raise _GeometryError(f"{where}: {value!r} is not finite")
        return Fraction(as_float)
    if isinstance(value, str):
        text = value.strip()
        if not _RATIONAL_RE.fullmatch(text):
            raise _GeometryError(f"{where}: {value!r} is not an exact rational")
        try:
            return Fraction(text)
        except (ValueError, ZeroDivisionError) as exc:
            raise _GeometryError(f"{where}: {value!r} is not an exact rational") from exc
    raise _GeometryError(f"{where}: unsupported coordinate type {type(value).__name__}")


def _as_list(
    value: object, where: str, limit: int, row_width: int | None = None
) -> list[Any]:
    # Only use eager array conversion when every axis is bounded. A 1-D
    # object array can itself contain rows, checked separately below.
    tolist = getattr(value, "tolist", None)
    shape = getattr(value, "shape", None)
    if callable(tolist) and shape is not None:
        if not (
            (len(shape) == 1 or (len(shape) == 2 and row_width is not None and shape[1] == row_width))
            and 0 <= shape[0] <= limit
        ):
            raise _GeometryError(f"{where}: invalid array shape")
        value = tolist()
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        raise _GeometryError(f"{where} must be a sequence")
    return list(islice(value, limit + 1))


def _parse_points(
    points: object, dimension: int, max_points: int, label: str = "points"
) -> list[Point]:
    rows = _as_list(points, label, max_points, dimension)
    if len(rows) > max_points:
        raise _GeometryError(f"{label}: at most {max_points} points are supported")
    parsed: list[Point] = []
    for i, row in enumerate(rows):
        coords = _as_list(row, f"{label}[{i}]", dimension)
        if len(coords) != dimension:
            raise _GeometryError(
                f"{label}[{i}] has {len(coords)} coordinates, expected {dimension}"
            )
        parsed.append(
            tuple(_parse_number(c, f"{label}[{i}][{j}]") for j, c in enumerate(coords))
        )
    return parsed


def _parse_tolerance(value: object, label: str) -> Fraction:
    tol = _parse_number(value, label)
    if tol < 0:
        raise _GeometryError(f"{label} must be non-negative")
    return tol


def _parse_claim(value: object) -> Fraction | None:
    return None if value is None else _parse_number(value, "claimed_bound")


def _common_denominator(values: Iterable[Fraction]) -> int:
    denominator = 1
    for value in values:
        denominator = math.lcm(denominator, value.denominator)
    return denominator


def _scale(points: Sequence[Point], denominator: int) -> list[tuple[int, ...]]:
    return [
        tuple(c.numerator * (denominator // c.denominator) for c in point)
        for point in points
    ]


def _first_duplicate(points: Sequence[Point]) -> tuple[int, int] | None:
    seen: dict[Point, int] = {}
    for i, point in enumerate(points):
        if point in seen:
            return seen[point], i
        seen[point] = i
    return None


# --- planar helpers ---------------------------------------------------------


def _cross(o: Sequence[Any], a: Sequence[Any], b: Sequence[Any]) -> Any:
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def convex_hull(points: Sequence[Point]) -> list[Point]:
    """Return the strict convex hull, counter-clockwise (monotone chain)."""

    unique = sorted(set(points))
    if len(unique) <= 2:
        return unique
    lower: list[Point] = []
    for p in unique:
        while len(lower) >= 2 and _cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper: list[Point] = []
    for p in reversed(unique):
        while len(upper) >= 2 and _cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def polygon_area(vertices: Sequence[Point]) -> Fraction:
    """Exact signed shoelace area (positive for counter-clockwise order)."""

    total = Fraction(0)
    for i, (x0, y0) in enumerate(vertices):
        x1, y1 = vertices[(i + 1) % len(vertices)]
        total += x0 * y1 - x1 * y0
    return total / 2


def _parse_polygon(vertices: object) -> list[Point]:
    poly = _parse_points(vertices, 2, MAX_POLYGON_VERTICES, label="polygon")
    if len(poly) < 3:
        raise _GeometryError("polygon needs at least 3 vertices")
    if _first_duplicate(poly) is not None:
        raise _GeometryError("polygon has a repeated vertex")
    if polygon_area(poly) < 0:
        poly = poly[::-1]
    count = len(poly)
    for i in range(count):
        if _cross(poly[i], poly[(i + 1) % count], poly[(i + 2) % count]) <= 0:
            raise _GeometryError(
                "polygon must be strictly convex with no collinear consecutive vertices"
            )
    # A locally convex vertex sequence can still wind twice (a pentagram);
    # a simple convex polygon lists its hull vertices in hull order.
    hull = convex_hull(poly)
    start = poly.index(hull[0])
    if len(hull) != count or poly[start:] + poly[:start] != hull:
        raise _GeometryError("polygon is not simple and convex")
    return poly


def _outside_reason(
    point: Point, polygon: Sequence[Point], tolerance: Fraction
) -> str | None:
    """Return why ``point`` is farther than ``tolerance`` outside, else None."""

    count = len(polygon)
    for i in range(count):
        a, b = polygon[i], polygon[(i + 1) % count]
        cross = _cross(a, b, point)
        if cross >= 0:
            continue
        # Distance outside the edge line is -cross / |b - a|; compare squared.
        edge_sq = (b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2
        if cross * cross > tolerance * tolerance * edge_sq:
            return f"outside edge {i} of the domain"
    return None


def _check_contained(
    points: Sequence[Point], polygon: Sequence[Point], tolerance: Fraction
) -> list[str]:
    issues = []
    for i, point in enumerate(points):
        reason = _outside_reason(point, polygon, tolerance)
        if reason is not None:
            issues.append(f"points[{i}] is {reason}")
    return issues


# --- Heilbronn --------------------------------------------------------------


def verify_heilbronn(
    points: object,
    domain: HeilbronnDomain,
    *,
    n: int | None = None,
    claimed_bound: object = None,
    containment_tolerance: object = DEFAULT_CONTAINMENT_TOLERANCE,
) -> GeometryVerification:
    """Exactly verify a Heilbronn configuration.

    ``claimed_bound`` (optional) is a normalized minimum area that the
    configuration must meet or exceed. ``containment_tolerance`` is the
    largest allowed distance outside the domain; it is ignored for
    ``"convex_hull"``, whose domain contains its points by definition.
    """

    value_name = "min_triangle_area_over_domain_area"
    state: dict[str, Any] = {"n": None, "claim": None}

    def result(
        issues: Sequence[str],
        exact: Fraction | None = None,
        witness: tuple[int, ...] = (),
    ) -> GeometryVerification:
        return GeometryVerification(
            valid=not issues,
            problem="heilbronn",
            n=state["n"],
            dimension=2,
            domain=domain if isinstance(domain, str) else None,
            value_name=value_name,
            exact_value=exact,
            approx_value=float(exact) if exact is not None else None,
            witness=witness,
            claimed_bound=state["claim"],
            issues=tuple(issues),
        )

    try:
        if domain not in HEILBRONN_DOMAINS:
            raise _GeometryError(f"domain must be one of {HEILBRONN_DOMAINS}")
        claim = _parse_claim(claimed_bound)
        state["claim"] = claim
        tolerance = _parse_tolerance(containment_tolerance, "containment_tolerance")
        limit = MAX_HEILBRONN_POINTS
        if type(n) is int and 0 <= n < limit:
            limit = n
        parsed = _parse_points(points, 2, limit)
    except _GeometryError as exc:
        return result([str(exc)])

    state["n"] = len(parsed)
    issues: list[str] = []
    if n is not None and len(parsed) != n:
        issues.append(f"expected {n} points, got {len(parsed)}")
    if len(parsed) < 3:
        issues.append("at least 3 points are needed to form a triangle")
        return result(issues)

    if domain == "convex_hull":
        hull = convex_hull(parsed)
        domain_area = polygon_area(hull) if len(hull) >= 3 else Fraction(0)
        if domain_area == 0:
            issues.append("degenerate: the convex hull has zero area")
    else:
        polygon = UNIT_SQUARE if domain == "square" else UNIT_TRIANGLE
        domain_area = polygon_area(polygon)
        issues.extend(_check_contained(parsed, polygon, tolerance))

    duplicate = _first_duplicate(parsed)
    if duplicate is not None:
        issues.append(f"degenerate: points[{duplicate[0]}] and points[{duplicate[1]}] coincide")
        return result(issues, Fraction(0), duplicate)

    denominator = _common_denominator(c for p in parsed for c in p)
    scaled = _scale(parsed, denominator)
    best: int | None = None
    witness: tuple[int, int, int] = (0, 1, 2)
    for i, j, k in combinations(range(len(scaled)), 3):
        twice_area = abs(_cross(scaled[i], scaled[j], scaled[k]))
        if best is None or twice_area < best:
            best, witness = twice_area, (i, j, k)
            if best == 0:
                break
    assert best is not None
    if best == 0:
        issues.append(
            "degenerate: points[{}], points[{}] and points[{}] are collinear".format(*witness)
        )
        return result(issues, Fraction(0), witness)
    if domain_area == 0:
        return result(issues, None, witness)

    min_area = Fraction(best, 2 * denominator * denominator)
    normalized = min_area / domain_area
    if claim is not None and normalized < claim:
        issues.append(f"exact value {normalized} is below claimed_bound {claim}")
    return result(issues, normalized, witness)


# --- spherical codes --------------------------------------------------------


def verify_spherical_code(
    points: object,
    dimension: int,
    *,
    n: int | None = None,
    claimed_bound: object = None,
    norm_tolerance: object = DEFAULT_SPHERE_NORM_TOLERANCE,
) -> GeometryVerification:
    """Exactly verify a spherical code in ``R^dimension``.

    Every point must satisfy ``| |x|^2 - 1 | <= norm_tolerance``.
    ``claimed_bound`` (optional) is a rational upper bound ``c`` on the
    cosine of every pairwise angle, i.e. a claim that the minimum angular
    separation is at least ``arccos(c)``.
    """

    value_name = "max_signed_squared_cosine"
    state: dict[str, Any] = {"n": None, "claim": None}
    dim_ok = type(dimension) is int and 2 <= dimension <= MAX_SPHERICAL_DIMENSION

    def result(
        issues: Sequence[str],
        exact: Fraction | None = None,
        witness: tuple[int, ...] = (),
    ) -> GeometryVerification:
        approx = None
        if exact is not None:
            cosine = math.copysign(math.sqrt(abs(float(exact))), float(exact))
            approx = math.degrees(math.acos(max(-1.0, min(1.0, cosine))))
        return GeometryVerification(
            valid=not issues,
            problem="spherical_code",
            n=state["n"],
            dimension=dimension if dim_ok else None,
            domain=f"S^{dimension - 1}" if dim_ok else None,
            value_name=value_name,
            exact_value=exact,
            approx_value=approx,
            witness=witness,
            claimed_bound=state["claim"],
            issues=tuple(issues),
        )

    try:
        if not dim_ok:
            raise _GeometryError(
                f"dimension must be an integer in [2, {MAX_SPHERICAL_DIMENSION}]"
            )
        claim = _parse_claim(claimed_bound)
        state["claim"] = claim
        if claim is not None and not -1 <= claim <= 1:
            raise _GeometryError("claimed_bound must be a cosine in [-1, 1]")
        tolerance = _parse_tolerance(norm_tolerance, "norm_tolerance")
        parsed = _parse_points(points, dimension, MAX_SPHERICAL_POINTS)
    except _GeometryError as exc:
        return result([str(exc)])

    state["n"] = len(parsed)
    issues: list[str] = []
    if n is not None and len(parsed) != n:
        issues.append(f"expected {n} points, got {len(parsed)}")
    if len(parsed) < 2:
        issues.append("at least 2 points are needed for a separation")
        return result(issues)

    for i, point in enumerate(parsed):
        norm_sq = sum((c * c for c in point), Fraction(0))
        if norm_sq == 0:
            issues.append(f"points[{i}] is the zero vector")
        elif abs(norm_sq - 1) > tolerance:
            issues.append(f"points[{i}] is off the unit sphere (|x|^2 = {float(norm_sq)!r})")
    if issues:
        return result(issues)

    # The cosine is invariant under positive scaling, so clear each vector's
    # denominators independently and work in integers.
    vectors = [_scale([p], _common_denominator(p))[0] for p in parsed]
    norms = [sum(c * c for c in v) for v in vectors]
    best: Fraction | None = None
    witness: tuple[int, int] = (0, 1)
    for i, j in combinations(range(len(vectors)), 2):
        dot = sum(a * b for a, b in zip(vectors[i], vectors[j]))
        signed_sq = Fraction(dot * abs(dot), norms[i] * norms[j])
        if best is None or signed_sq > best:
            best, witness = signed_sq, (i, j)
    assert best is not None
    if best == 1:
        issues.append(
            "degenerate: points[{}] and points[{}] have the same direction".format(*witness)
        )
        return result(issues, best, witness)
    if claim is not None and best > claim * abs(claim):
        issues.append(f"a pair cosine exceeds claimed_bound {claim}")
    return result(issues, best, witness)


# --- polygon separation -----------------------------------------------------


def verify_polygon_separation(
    points: object,
    polygon: object = UNIT_SQUARE,
    *,
    n: int | None = None,
    claimed_bound: object = None,
    containment_tolerance: object = DEFAULT_CONTAINMENT_TOLERANCE,
) -> GeometryVerification:
    """Exactly verify points in a closed convex polygon.

    ``claimed_bound`` (optional) is a lower bound on the minimum *squared*
    pairwise distance, so that it stays rational.
    """

    value_name = "min_squared_distance"
    state: dict[str, Any] = {"n": None, "claim": None}

    def result(
        issues: Sequence[str],
        exact: Fraction | None = None,
        witness: tuple[int, ...] = (),
    ) -> GeometryVerification:
        return GeometryVerification(
            valid=not issues,
            problem="polygon_separation",
            n=state["n"],
            dimension=2,
            domain="convex_polygon",
            value_name=value_name,
            exact_value=exact,
            approx_value=_sqrt_fraction_approx(exact) if exact is not None else None,
            witness=witness,
            claimed_bound=state["claim"],
            issues=tuple(issues),
        )

    try:
        claim = _parse_claim(claimed_bound)
        state["claim"] = claim
        tolerance = _parse_tolerance(containment_tolerance, "containment_tolerance")
        poly = _parse_polygon(polygon)
        parsed = _parse_points(points, 2, MAX_POLYGON_POINTS)
    except _GeometryError as exc:
        return result([str(exc)])

    state["n"] = len(parsed)
    issues: list[str] = []
    if n is not None and len(parsed) != n:
        issues.append(f"expected {n} points, got {len(parsed)}")
    if len(parsed) < 2:
        issues.append("at least 2 points are needed for a separation")
        return result(issues)
    issues.extend(_check_contained(parsed, poly, tolerance))

    denominator = _common_denominator(c for p in parsed for c in p)
    scaled = _scale(parsed, denominator)
    best: int | None = None
    witness: tuple[int, int] = (0, 1)
    for i, j in combinations(range(len(scaled)), 2):
        dist_sq = (scaled[i][0] - scaled[j][0]) ** 2 + (scaled[i][1] - scaled[j][1]) ** 2
        if best is None or dist_sq < best:
            best, witness = dist_sq, (i, j)
    assert best is not None
    if best == 0:
        issues.append("degenerate: points[{}] and points[{}] coincide".format(*witness))
        return result(issues, Fraction(0), witness)
    exact = Fraction(best, denominator * denominator)
    if claim is not None and exact < claim:
        issues.append(f"exact value {exact} is below claimed_bound {claim}")
    return result(issues, exact, witness)


# --- distance ratios --------------------------------------------------------


def verify_distance_ratio(
    points: object,
    dimension: int,
    *,
    n: int | None = None,
    claimed_bound: object = None,
) -> GeometryVerification:
    """Check the exact squared max/min distance ratio in dimension 2 or 3.

    ``n`` optionally enforces an instance size (B.8 uses 16 in 2D and 14
    in 3D). ``claimed_bound`` is an upper bound on the squared ratio.
    Tied extrema select the lexicographically first pair of indices.
    """
    count: int | None = None
    claim: Fraction | None = None

    def result(
        issues: Sequence[str], exact: Fraction | None = None,
        minimum: tuple[int, ...] = (), maximum: tuple[int, ...] = (),
    ) -> GeometryVerification:
        try:
            approx = float(exact) if exact is not None else None
        except OverflowError:
            approx = None
        return GeometryVerification(
            valid=not issues, problem="distance_ratio", n=count,
            dimension=dimension if type(dimension) is int else None, domain=None,
            value_name="squared_distance_ratio", exact_value=exact,
            approx_value=approx, witness=minimum, max_witness=maximum,
            claimed_bound=claim, issues=tuple(issues),
        )

    try:
        if type(dimension) is not int or dimension not in (2, 3):
            raise _GeometryError("dimension must be 2 or 3")
        if n is not None and (type(n) is not int or n < 2):
            raise _GeometryError("n must be an integer of at least 2")
        claim = _parse_claim(claimed_bound)
        limit = MAX_POLYGON_POINTS if n is None else min(n, MAX_POLYGON_POINTS)
        parsed = _parse_points(points, dimension, limit)
    except _GeometryError as exc:
        return result([str(exc)])

    count = len(parsed)
    issues: list[str] = []
    if n is not None and count != n:
        issues.append(f"expected {n} points, got {count}")
    if count < 2:
        issues.append("at least 2 points are needed for a distance ratio")
        return result(issues)

    scaled = _scale(parsed, _common_denominator(c for p in parsed for c in p))
    least: int | None = None
    greatest = -1
    min_pair: tuple[int, ...] = ()
    max_pair: tuple[int, ...] = ()
    for i, j in combinations(range(count), 2):
        distance = sum((a - b) ** 2 for a, b in zip(scaled[i], scaled[j]))
        if least is None or distance < least:
            least, min_pair = distance, (i, j)
        if distance > greatest:
            greatest, max_pair = distance, (i, j)
    assert least is not None
    if least == 0:
        issues.append("degenerate: points[{}] and points[{}] coincide".format(*min_pair))
        return result(issues, minimum=min_pair, maximum=max_pair)
    exact = Fraction(greatest, least)
    if claim is not None and exact > claim:
        issues.append(f"exact value {exact} exceeds claimed_bound {claim}")
    return result(issues, exact, min_pair, max_pair)


# --- JSON records -----------------------------------------------------------


def verify_construction_record(record: Mapping[str, Any]) -> GeometryVerification:
    """Verify a JSON construction record; malformed records fail closed.

    Fields: ``schema``, ``version``, ``problem``, ``points``, optional ``n``
    and ``claimed_bound``, plus ``domain`` (Heilbronn), ``dimension`` and
    optional ``norm_tolerance`` (spherical code), ``dimension`` (distance
    ratio), or ``polygon`` and optional
    ``containment_tolerance`` (polygon separation and Heilbronn).
    """

    problem = record.get("problem") if isinstance(record, Mapping) else None

    def fail(message: str) -> GeometryVerification:
        return GeometryVerification(
            valid=False,
            problem=problem if isinstance(problem, str) else "",
            n=None,
            dimension=None,
            domain=None,
            value_name="",
            exact_value=None,
            approx_value=None,
            witness=(),
            claimed_bound=None,
            issues=(message,),
        )

    if not isinstance(record, Mapping):
        return fail("record must be a mapping")
    if record.get("schema") != CONSTRUCTION_SCHEMA:
        return fail(f"schema must be {CONSTRUCTION_SCHEMA!r}")
    version = record.get("version")
    if type(version) is not int or version != SCHEMA_VERSION:
        return fail(f"unsupported version {version!r}")
    n = record.get("n")
    if n is not None and (type(n) is not int or n < 0):
        return fail("n must be a non-negative integer")
    claim = record.get("claimed_bound")
    tolerance = record.get("containment_tolerance", DEFAULT_CONTAINMENT_TOLERANCE)
    if problem == "heilbronn":
        return verify_heilbronn(
            record.get("points"),
            record.get("domain"),  # type: ignore[arg-type]
            n=n,
            claimed_bound=claim,
            containment_tolerance=tolerance,
        )
    if problem == "spherical_code":
        return verify_spherical_code(
            record.get("points"),
            record.get("dimension"),  # type: ignore[arg-type]
            n=n,
            claimed_bound=claim,
            norm_tolerance=record.get("norm_tolerance", DEFAULT_SPHERE_NORM_TOLERANCE),
        )
    if problem == "distance_ratio":
        return verify_distance_ratio(
            record.get("points"), record.get("dimension"),  # type: ignore[arg-type]
            n=n, claimed_bound=claim,
        )
    if problem == "polygon_separation":
        return verify_polygon_separation(
            record.get("points"),
            record.get("polygon", UNIT_SQUARE),
            n=n,
            claimed_bound=claim,
            containment_tolerance=tolerance,
        )
    return fail(f"problem must be one of {PROBLEMS}")


def construction_record(
    problem: Problem, points: Sequence[Sequence[Any]], **fields: Any
) -> dict[str, Any]:
    """Build a JSON-safe construction record; fractions become strings."""

    record: dict[str, Any] = {
        "schema": CONSTRUCTION_SCHEMA,
        "version": SCHEMA_VERSION,
        "problem": problem,
        "n": len(points),
        "points": [[_coord_to_json(c) for c in p] for p in points],
    }
    for key, value in fields.items():
        if key == "polygon":
            value = [[_coord_to_json(c) for c in p] for p in value]
        elif isinstance(value, Fraction):
            value = _fraction_to_json(value)
        record[key] = value
    return record


def _coord_to_json(value: Any) -> Any:
    return _fraction_to_json(value) if isinstance(value, Fraction) else value


# --- simple valid baselines -------------------------------------------------


def _smallest_prime_at_least(n: int) -> int:
    candidate = max(n, 2)
    while any(candidate % d == 0 for d in range(2, math.isqrt(candidate) + 1)):
        candidate += 1
    return candidate


def baseline_heilbronn(n: int, domain: HeilbronnDomain) -> list[Point]:
    """A simple, valid, non-optimized Heilbronn configuration.

    ``"square"`` uses the modular parabola ``(i, i^2 mod p) / p`` for the
    smallest prime ``p >= n``: no three of its points are collinear modulo
    ``p``, hence none are collinear in the plane. ``"triangle"`` and
    ``"convex_hull"`` use points on the strictly convex curve
    ``y = (1 - x)^2 / 2`` with ``x = i / (n - 1)``, which lies inside the
    unit triangle and has no three collinear points.
    """

    if type(n) is not int or not 3 <= n <= MAX_HEILBRONN_POINTS:
        raise ValueError(f"n must be an integer in [3, {MAX_HEILBRONN_POINTS}]")
    if domain == "square":
        p = _smallest_prime_at_least(n)
        return [(Fraction(i, p), Fraction(i * i % p, p)) for i in range(n)]
    if domain in ("triangle", "convex_hull"):
        xs = [Fraction(i, n - 1) for i in range(n)]
        return [(x, (1 - x) ** 2 / 2) for x in xs]
    raise ValueError(f"domain must be one of {HEILBRONN_DOMAINS}")


def baseline_spherical_code(n: int, dimension: int) -> list[Point]:
    """A simple, valid spherical code: rational points on one great circle.

    Points are exact unit vectors ``((1 - t^2), 2t, 0, ...) / (1 + t^2)``
    with ``t`` a rational approximation of ``tan(theta / 2)`` for ``n``
    nearly equally spaced angles. It is a separated baseline, not a good
    code for ``dimension >= 3``.
    """

    if type(dimension) is not int or not 2 <= dimension <= MAX_SPHERICAL_DIMENSION:
        raise ValueError(f"dimension must be an integer in [2, {MAX_SPHERICAL_DIMENSION}]")
    if type(n) is not int or not 2 <= n <= MAX_SPHERICAL_POINTS:
        raise ValueError(f"n must be an integer in [2, {MAX_SPHERICAL_POINTS}]")
    points: list[Point] = []
    for i in range(n):
        theta = -math.pi + 2 * math.pi * (i + 0.5) / n
        t = Fraction(round(math.tan(theta / 2) * 10**6), 10**6)
        scale = 1 + t * t
        head = ((1 - t * t) / scale, 2 * t / scale)
        points.append(head + (Fraction(0),) * (dimension - 2))
    return points


def baseline_polygon_points(
    n: int, polygon: object = UNIT_SQUARE
) -> list[Point]:
    """A simple, valid configuration: a bounding-box grid clipped to ``polygon``.

    The grid is refined until at least ``n`` grid points lie in the polygon;
    the first ``n`` in row-major order are returned.
    """

    if type(n) is not int or not 2 <= n <= MAX_POLYGON_POINTS:
        raise ValueError(f"n must be an integer in [2, {MAX_POLYGON_POINTS}]")
    try:
        poly = _parse_polygon(polygon)
    except _GeometryError as exc:
        raise ValueError(str(exc)) from exc
    xs = [v[0] for v in poly]
    ys = [v[1] for v in poly]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    side = max(2, math.isqrt(n - 1) + 1)
    while side <= 64 * n:
        chosen: list[Point] = []
        for row in range(side):
            for col in range(side):
                p = (
                    x0 + (x1 - x0) * Fraction(col, side - 1),
                    y0 + (y1 - y0) * Fraction(row, side - 1),
                )
                if _outside_reason(p, poly, Fraction(0)) is None:
                    chosen.append(p)
                    if len(chosen) == n:
                        return chosen
        side *= 2
    raise ValueError("polygon is too thin for a grid baseline")


__all__ = [
    "CONSTRUCTION_SCHEMA",
    "DEFAULT_CONTAINMENT_TOLERANCE",
    "DEFAULT_SPHERE_NORM_TOLERANCE",
    "GeometryVerification",
    "HEILBRONN_DOMAINS",
    "HEILBRONN_INSTANCES",
    "HeilbronnInstance",
    "MAX_HEILBRONN_POINTS",
    "MAX_POLYGON_POINTS",
    "MAX_POLYGON_VERTICES",
    "MAX_SPHERICAL_DIMENSION",
    "MAX_SPHERICAL_POINTS",
    "PROBLEMS",
    "REFERENCE_VALUES",
    "ReferenceValue",
    "SCHEMA_VERSION",
    "UNIT_SQUARE",
    "UNIT_TRIANGLE",
    "VERIFICATION_SCHEMA",
    "baseline_heilbronn",
    "baseline_polygon_points",
    "baseline_spherical_code",
    "construction_record",
    "convex_hull",
    "polygon_area",
    "verify_construction_record",
    "verify_distance_ratio",
    "verify_heilbronn",
    "verify_polygon_separation",
    "verify_spherical_code",
]
