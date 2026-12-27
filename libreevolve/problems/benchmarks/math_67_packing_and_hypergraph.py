"""Independent exact checks for small supplied packing and hypergraph witnesses.

These checks do not search for constructions or establish optimality. Sphere
coordinates and radii must be integers or Fractions; floats are not accepted.
Hypergraph vertices are integers in range(n). Malformed inputs and work-limit
excesses raise ValueError, while a well-formed counterexample returns valid=False.
"""

from dataclasses import dataclass
from fractions import Fraction
from itertools import combinations
from math import comb

MAX_SPHERES = 256
MAX_VERTICES = 64
MAX_EDGES = 10000
MAX_ENUMERATION_WORK = 1_000_000


@dataclass(frozen=True)
class PackingVerification:
    """The exact sum is present only for a valid packing."""

    valid: bool
    radius_sum: Fraction | None


@dataclass(frozen=True)
class HypergraphVerification:
    """Edge count and the first forbidden vertex set in lexicographic order."""

    valid: bool
    edge_count: int
    forbidden_witness: tuple[int, ...] | None


def _rational(value: object) -> Fraction:
    if type(value) is int:
        return Fraction(value)
    if isinstance(value, Fraction):
        return Fraction(int(value.numerator), int(value.denominator))
    raise ValueError("coordinates and radii must be integers or Fractions")


def verify_sphere_packing(spheres: list | tuple) -> PackingVerification:
    """Check (center, radius) pairs in the closed unit cube, with no slack.

    At most MAX_SPHERES are accepted. A positive-radius sphere may touch a
    face or another sphere. An empty packing has radius sum zero.
    """
    if not isinstance(spheres, (list, tuple)) or len(spheres) > MAX_SPHERES:
        raise ValueError("spheres must be a bounded list or tuple")
    parsed = []
    for sphere in spheres:
        if not isinstance(sphere, (list, tuple)) or len(sphere) != 2:
            raise ValueError("each sphere must be a center and radius pair")
        center, radius = sphere
        if not isinstance(center, (list, tuple)) or len(center) != 3:
            raise ValueError("each center must have three coordinates")
        point = tuple(_rational(coordinate) for coordinate in center)
        radius = _rational(radius)
        if radius <= 0:
            raise ValueError("radii must be positive")
        parsed.append((point, radius))

    for point, radius in parsed:
        if any(x - radius < 0 or x + radius > 1 for x in point):
            return PackingVerification(False, None)
    for (a, ra), (b, rb) in combinations(parsed, 2):
        if sum((x - y) ** 2 for x, y in zip(a, b)) < (ra + rb) ** 2:
            return PackingVerification(False, None)
    return PackingVerification(True, sum((radius for _, radius in parsed), Fraction()))


def verify_hypergraph(
    n: int, r: int, t: int, edges: list | tuple, *,
    max_work: int = MAX_ENUMERATION_WORK,
) -> HypergraphVerification:
    """Check K_t^(r)-freeness by enumerating all t-sets and their r-sets.

    The preflight work bound is C(n,t)*C(t,r) membership checks, even if a
    violation would be found early. It is zero when t exceeds n. The cap may
    be lowered by the caller but cannot exceed MAX_ENUMERATION_WORK. Inputs
    also have fixed vertex and edge limits. Edges are unordered vertex sets.
    """
    if type(n) is not int or not 0 <= n <= MAX_VERTICES:
        raise ValueError("n is outside the supported range")
    if (type(r) is not int or type(t) is not int or
            not 1 <= r <= t <= MAX_VERTICES):
        raise ValueError("require 1 <= r <= t <= MAX_VERTICES")
    if type(max_work) is not int or not 0 <= max_work <= MAX_ENUMERATION_WORK:
        raise ValueError("invalid work limit")
    if not isinstance(edges, (list, tuple)) or len(edges) > MAX_EDGES:
        raise ValueError("edges must be a bounded list or tuple")
    canonical = set()
    for edge in edges:
        if not isinstance(edge, (list, tuple, set, frozenset)) or len(edge) != r:
            raise ValueError("each edge must contain r vertices")
        if any(type(v) is not int or not 0 <= v < n for v in edge):
            raise ValueError("edge vertex is outside range(n)")
        ordered = tuple(sorted(edge))
        if len(set(ordered)) != r or ordered in canonical:
            raise ValueError("repeated vertex or duplicate edge")
        canonical.add(ordered)
    work = comb(n, t) * comb(t, r) if t <= n else 0
    if work > max_work:
        raise ValueError("enumeration work exceeds limit")
    for vertices in combinations(range(n), t):
        if all(edge in canonical for edge in combinations(vertices, r)):
            return HypergraphVerification(False, len(canonical), vertices)
    return HypergraphVerification(True, len(canonical), None)
