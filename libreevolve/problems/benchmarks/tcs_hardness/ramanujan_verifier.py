"""Exact verifier for d-regular Ramanujan graphs.

A finite connected ``d``-regular graph is *Ramanujan* when every nontrivial
adjacency eigenvalue ``lambda`` satisfies ``|lambda| <= 2 sqrt(d - 1)``. The
trivial eigenvalues are ``d`` (always, simple when the graph is connected)
and ``-d`` (exactly when the graph is bipartite).

What is checked
    * structure: vertex indices in range, no loops, no repeated edges
      (a simple undirected graph), every vertex of the same degree ``d``,
      and connectivity;
    * spectrum: the characteristic polynomial ``det(x I - A)`` is computed in
      integer arithmetic (Faddeev--LeVerrier with exact division, driven by
      the adjacency lists). The trivial roots are confirmed from the
      polynomial itself, not assumed;
    * the Ramanujan bound and any caller claim ``|lambda| <= c`` (``c``
      rational) are certified by Sturm sequences: with ``q`` the polynomial
      left after removing the trivial roots, ``t(y)`` is defined by
      ``q(x) q(-x) = t(x^2)`` and must have no root above ``4 (d - 1)``
      (respectively ``c^2``). The bound is irrational for most ``d``, so the
      comparison is moved to squares where it is an integer comparison.

Exact eigenvalues
    Every eigenvalue is reported exactly as a real algebraic number: an
    integer polynomial it is a root of (a squarefree factor of the
    characteristic polynomial), its multiplicity, and a rational isolating
    interval ``(lower, upper]`` containing exactly that root of the
    polynomial. Integer eigenvalues are reported as exact integers.
    ``approx`` floats are for display only and never decide a verdict.

Honesty boundary
    This module checks supplied graphs and ships small classical examples
    (complete graphs, complete bipartite graphs, cycles, Petersen, Heawood)
    as valid baselines. It does not reproduce any published construction or
    bound, and imports no search, sampling or LLM code.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from fractions import Fraction
import math
import numbers
from typing import Any, Iterable, Mapping, Sequence

RECORD_SCHEMA = "libreevolve.tcs_hardness.ramanujan_verification"
SCHEMA_VERSION = 1

MAX_VERTICES = 64
DEFAULT_PRECISION_BITS = 32

Poly = list[Fraction]
"""Polynomial coefficients, lowest degree first."""


class GraphInputError(ValueError):
    """The supplied graph could not be parsed or is out of range."""


# --- exact polynomial arithmetic over Q --------------------------------------


def _trim(p: Sequence[Fraction]) -> Poly:
    out = list(p)
    while out and out[-1] == 0:
        out.pop()
    return out


def _degree(p: Sequence[Fraction]) -> int:
    return len(p) - 1


def poly_divmod(a: Sequence[Fraction], b: Sequence[Fraction]) -> tuple[Poly, Poly]:
    """Exact polynomial long division ``a = quotient * b + remainder``."""

    a_t, b_t = _trim(a), _trim(b)
    if not b_t:
        raise ZeroDivisionError("polynomial division by zero")
    rem = [Fraction(c) for c in a_t]
    if len(rem) < len(b_t):
        return [], rem
    quot = [Fraction(0)] * (len(rem) - len(b_t) + 1)
    lead = Fraction(b_t[-1])
    for shift in range(len(quot) - 1, -1, -1):
        coeff = rem[shift + len(b_t) - 1] / lead
        quot[shift] = coeff
        if coeff:
            for i, bc in enumerate(b_t):
                rem[shift + i] -= coeff * bc
    return _trim(quot), _trim(rem[: len(b_t) - 1])


def _monic(p: Sequence[Fraction]) -> Poly:
    p_t = _trim(p)
    lead = p_t[-1]
    return [c / lead for c in p_t]


def poly_gcd(a: Sequence[Fraction], b: Sequence[Fraction]) -> Poly:
    """Monic greatest common divisor over Q (``[1]`` for coprime inputs)."""

    x, y = _trim(a), _trim(b)
    while y:
        x, y = y, poly_divmod(x, y)[1]
    return _monic(x) if x else []


def _derivative(p: Sequence[Fraction]) -> Poly:
    return _trim([i * c for i, c in enumerate(p)][1:])


def _mul(a: Sequence[Fraction], b: Sequence[Fraction]) -> Poly:
    if not a or not b:
        return []
    out = [Fraction(0)] * (len(a) + len(b) - 1)
    for i, ac in enumerate(a):
        if ac:
            for j, bc in enumerate(b):
                out[i + j] += ac * bc
    return _trim(out)


def poly_eval(p: Sequence[Fraction], x: Fraction) -> Fraction:
    """Horner evaluation at an exact rational point."""

    acc = Fraction(0)
    for c in reversed(p):
        acc = acc * x + c
    return acc


def _sub(a: Sequence[Fraction], b: Sequence[Fraction]) -> Poly:
    width = max(len(a), len(b))
    return _trim(
        [(a[i] if i < len(a) else 0) - (b[i] if i < len(b) else 0) for i in range(width)]
    )


def squarefree_factorization(p: Sequence[Fraction]) -> list[tuple[Poly, int]]:
    """Yun's algorithm: monic squarefree, pairwise coprime ``(factor, mult)``."""

    f = _monic(p)
    if _degree(f) < 1:
        return []
    out: list[tuple[Poly, int]] = []
    df = _derivative(f)
    a = poly_gcd(f, df)
    b = poly_divmod(f, a)[0]
    d = _sub(poly_divmod(df, a)[0], _derivative(b))
    mult = 1
    while _degree(b) >= 1:
        a = poly_gcd(b, d)  # gcd(b, 0) is monic(b)
        if _degree(a) >= 1:
            out.append((a, mult))
        b = poly_divmod(b, a)[0]
        d = _sub(poly_divmod(d, a)[0], _derivative(b))
        mult += 1
    return out


def sturm_sequence(p: Sequence[Fraction]) -> list[Poly]:
    """Canonical Sturm sequence ``p, p', -rem(p, p'), ...``."""

    seq = [_trim(p)]
    nxt = _derivative(seq[0])
    while nxt:
        seq.append(nxt)
        nxt = [-c for c in poly_divmod(seq[-2], seq[-1])[1]]
    return seq


def _sign_changes(signs: Iterable[int]) -> int:
    changes = 0
    previous = 0
    for s in signs:
        if s == 0:
            continue
        if previous and s != previous:
            changes += 1
        previous = s
    return changes


def _sign(value: Fraction | int) -> int:
    return (value > 0) - (value < 0)


def _variations(seq: Sequence[Poly], x: Fraction | None) -> int:
    """Sign changes of the sequence at ``x`` (``None`` means ``+infinity``)."""

    if x is None:
        return _sign_changes(_sign(p[-1]) for p in seq)
    return _sign_changes(_sign(poly_eval(p, x)) for p in seq)


def count_real_roots(
    p: Sequence[Fraction], lower: Fraction, upper: Fraction | None = None
) -> int:
    """Number of distinct real roots of ``p`` in ``(lower, upper]``.

    ``upper=None`` counts roots in ``(lower, +infinity)``. Exact: Sturm's
    theorem evaluated at rational points.
    """

    p_t = _trim(p)
    if not p_t:
        raise ValueError("the zero polynomial has infinitely many roots")
    if _degree(p_t) < 1:
        return 0
    seq = sturm_sequence(p_t)
    return _variations(seq, lower) - _variations(seq, upper)


def _cauchy_bound(p: Sequence[Fraction]) -> int:
    """An integer ``R`` with every root strictly inside ``(-R, R)``."""

    lead = abs(p[-1])
    return 1 + max((math.ceil(abs(c) / lead) for c in p[:-1]), default=0)


def isolate_real_roots(
    squarefree: Sequence[Fraction], precision_bits: int = DEFAULT_PRECISION_BITS
) -> list[tuple[Fraction, Fraction]]:
    """Disjoint ``(lower, upper]`` intervals, one per distinct real root.

    Each interval has width at most ``2**-precision_bits`` (or is a single
    exact root, ``lower == upper``). Intervals are sorted increasingly.
    """

    p = _trim(squarefree)
    if _degree(p) < 1:
        return []
    seq = sturm_sequence(p)
    width = Fraction(1, 2**precision_bits)
    bound = Fraction(_cauchy_bound(p))
    out: list[tuple[Fraction, Fraction]] = []
    stack = [(-bound, bound, _variations(seq, -bound), _variations(seq, bound))]
    while stack:
        lo, hi, v_lo, v_hi = stack.pop()
        count = v_lo - v_hi
        if count == 0:
            continue
        if count == 1 and poly_eval(p, hi) == 0:
            out.append((hi, hi))
            continue
        if count == 1 and hi - lo <= width:
            out.append((lo, hi))
            continue
        mid = (lo + hi) / 2
        v_mid = _variations(seq, mid)
        stack.append((mid, hi, v_mid, v_hi))
        stack.append((lo, mid, v_lo, v_mid))
    return sorted(out)


# --- characteristic polynomial ------------------------------------------------


def characteristic_polynomial(adjacency: Sequence[Sequence[int]]) -> list[int]:
    """Integer coefficients of ``det(x I - A)``, lowest degree first.

    ``adjacency[i]`` lists the neighbours of vertex ``i`` (repeats count as
    parallel edges). Faddeev--LeVerrier with ``M_k = A M_{k-1} + c I`` and
    ``c_{n-k} = -tr(A M_k) / k``; every division is checked to be exact.
    """

    n = len(adjacency)
    coeffs = [0] * (n + 1)
    coeffs[n] = 1
    matrix = [[0] * n for _ in range(n)]  # M_0 = 0
    for k in range(1, n + 1):
        prev = coeffs[n - k + 1]
        # M_k = A M_{k-1} + c_{n-k+1} I, using the sparse rows of A.
        new = []
        for i in range(n):
            row = [0] * n
            for u in adjacency[i]:
                mu = matrix[u]
                for j in range(n):
                    row[j] += mu[j]
            row[i] += prev
            new.append(row)
        matrix = new
        trace = sum(matrix[u][i] for i in range(n) for u in adjacency[i])
        if trace % k:
            raise ArithmeticError("Faddeev-LeVerrier division was not exact")
        coeffs[n - k] = -trace // k
    return coeffs


# --- results -------------------------------------------------------------------


@dataclass(frozen=True)
class AlgebraicEigenvalue:
    """One distinct eigenvalue, exactly.

    The eigenvalue is the unique root of ``polynomial`` (integer
    coefficients, lowest degree first) in ``(lower, upper]``; when
    ``exact`` is set, ``lower == upper == exact``.
    """

    polynomial: tuple[int, ...]
    lower: Fraction
    upper: Fraction
    multiplicity: int
    exact: Fraction | None

    @property
    def approx(self) -> float:
        """Display-only float midpoint of the isolating interval."""

        return float((self.lower + self.upper) / 2)

    def to_record(self) -> dict[str, Any]:
        return {
            "polynomial": list(self.polynomial),
            "lower": _fraction_to_json(self.lower),
            "upper": _fraction_to_json(self.upper),
            "multiplicity": self.multiplicity,
            "exact": _fraction_to_json(self.exact),
            "approx": self.approx,
        }


@dataclass(frozen=True)
class RamanujanVerification:
    """Outcome of verifying one graph.

    ``valid`` requires a well-formed simple, connected, regular graph, the
    Ramanujan property when ``require_ramanujan`` was set, and any
    ``claimed_lambda_bound``. ``nontrivial_lambda_upper`` is a rational upper
    bound (within the isolation precision) on the largest nontrivial
    ``|lambda|``; ``second_eigenvalue`` is the largest eigenvalue after one
    copy of ``d`` is removed.
    """

    valid: bool
    n: int | None
    degree: int | None
    edge_count: int | None
    simple: bool
    regular: bool
    connected: bool
    bipartite: bool | None
    characteristic_polynomial: tuple[int, ...]
    eigenvalues: tuple[AlgebraicEigenvalue, ...]
    second_eigenvalue: AlgebraicEigenvalue | None
    nontrivial_lambda_upper: Fraction | None
    ramanujan_bound_squared: int | None
    ramanujan: bool | None
    claimed_lambda_bound: Fraction | None
    issues: tuple[str, ...]

    def to_record(self) -> dict[str, Any]:
        """JSON-safe summary; fractions become ``"p/q"`` strings."""

        return {
            "schema": RECORD_SCHEMA,
            "version": SCHEMA_VERSION,
            "valid": self.valid,
            "n": self.n,
            "degree": self.degree,
            "edge_count": self.edge_count,
            "simple": self.simple,
            "regular": self.regular,
            "connected": self.connected,
            "bipartite": self.bipartite,
            "characteristic_polynomial": list(self.characteristic_polynomial),
            "eigenvalues": [e.to_record() for e in self.eigenvalues],
            "second_eigenvalue": (
                None if self.second_eigenvalue is None else self.second_eigenvalue.to_record()
            ),
            "nontrivial_lambda_upper": _fraction_to_json(self.nontrivial_lambda_upper),
            "ramanujan_bound_squared": self.ramanujan_bound_squared,
            "ramanujan": self.ramanujan,
            "claimed_lambda_bound": _fraction_to_json(self.claimed_lambda_bound),
            "issues": list(self.issues),
        }


def _fraction_to_json(value: Fraction | None) -> int | str | None:
    if value is None:
        return None
    return value.numerator if value.denominator == 1 else str(value)


# --- parsing -------------------------------------------------------------------


def _as_int(value: object, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, numbers.Integral):
        raise GraphInputError(f"{where} must be an integer")
    return int(value)


def _as_list(value: object, where: str) -> list[Any]:
    tolist = getattr(value, "tolist", None)
    if callable(tolist):
        value = tolist()
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        raise GraphInputError(f"{where} must be a sequence")
    return list(value)


def parse_rational(value: object, where: str) -> Fraction:
    """Parse an int, Fraction, finite float or ``"p/q"`` string exactly."""

    if isinstance(value, bool):
        raise GraphInputError(f"{where}: booleans are not numbers")
    if isinstance(value, numbers.Integral):
        return Fraction(int(value))
    if isinstance(value, Fraction):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise GraphInputError(f"{where}: {value!r} is not finite")
        return Fraction(value)
    if isinstance(value, str):
        try:
            return Fraction(value.strip())
        except (ValueError, ZeroDivisionError) as exc:
            raise GraphInputError(f"{where}: {value!r} is not an exact rational") from exc
    raise GraphInputError(f"{where}: unsupported type {type(value).__name__}")


def _parse_edges(n: object, edges: object) -> tuple[int, list[tuple[int, int]], list[str]]:
    """Return ``(n, edges, issues)``; structural defects become issues."""

    count = _as_int(n, "n")
    if count < 2:
        raise GraphInputError("n must be at least 2")
    if count > MAX_VERTICES:
        raise GraphInputError(f"n must be at most {MAX_VERTICES}")
    issues: list[str] = []
    parsed: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for idx, raw in enumerate(_as_list(edges, "edges")):
        pair = _as_list(raw, f"edges[{idx}]")
        if len(pair) != 2:
            raise GraphInputError(f"edges[{idx}] must have exactly 2 endpoints")
        u, v = (_as_int(x, f"edges[{idx}]") for x in pair)
        if not (0 <= u < count and 0 <= v < count):
            raise GraphInputError(f"edges[{idx}] has a vertex outside 0..{count - 1}")
        if u == v:
            issues.append(f"edges[{idx}] is a loop at vertex {u}; the graph must be simple")
            continue
        key = (min(u, v), max(u, v))
        if key in seen:
            issues.append(f"edges[{idx}] repeats edge {key}; the graph must be simple")
            continue
        seen.add(key)
        parsed.append(key)
    return count, parsed, issues


def _components(adjacency: Sequence[Sequence[int]]) -> int:
    seen = [False] * len(adjacency)
    components = 0
    for start in range(len(adjacency)):
        if seen[start]:
            continue
        components += 1
        seen[start] = True
        queue = deque([start])
        while queue:
            u = queue.popleft()
            for v in adjacency[u]:
                if not seen[v]:
                    seen[v] = True
                    queue.append(v)
    return components


def _is_bipartite(adjacency: Sequence[Sequence[int]]) -> bool:
    colour: list[int | None] = [None] * len(adjacency)
    for start in range(len(adjacency)):
        if colour[start] is not None:
            continue
        colour[start] = 0
        queue = deque([start])
        while queue:
            u = queue.popleft()
            for v in adjacency[u]:
                if colour[v] is None:
                    colour[v] = 1 - colour[u]  # type: ignore[operator]
                    queue.append(v)
                elif colour[v] == colour[u]:
                    return False
    return True


# --- spectrum ------------------------------------------------------------------


def exact_eigenvalues(
    charpoly: Sequence[int], precision_bits: int = DEFAULT_PRECISION_BITS
) -> list[AlgebraicEigenvalue]:
    """All distinct real eigenvalues of a symmetric integer matrix, exactly.

    Integer roots are found by exact trial division over the candidates in
    ``[-R, R]`` (``R`` the Cauchy bound); every remaining root is isolated by
    Sturm bisection on a squarefree factor.
    """

    poly = [Fraction(c) for c in charpoly]
    out: list[AlgebraicEigenvalue] = []
    for factor, mult in squarefree_factorization(poly):
        scale = math.lcm(*(c.denominator for c in factor))
        int_factor = tuple(int(c * scale) for c in factor)
        for lower, upper in isolate_real_roots(factor, precision_bits):
            exact: Fraction | None = None
            if lower == upper:
                exact = lower
            else:
                # A rational root of a monic integer polynomial is an integer.
                candidate = math.floor(upper)
                if lower < candidate <= upper and poly_eval(factor, Fraction(candidate)) == 0:
                    exact = Fraction(candidate)
            if exact is not None:
                out.append(
                    AlgebraicEigenvalue((-exact.numerator, exact.denominator), exact, exact, mult, exact)
                )
            else:
                out.append(AlgebraicEigenvalue(int_factor, lower, upper, mult, None))
    out.sort(key=lambda e: (e.lower, e.upper))
    return out


def _even_square_polynomial(q: Sequence[Fraction]) -> Poly:
    """``t`` with ``q(x) q(-x) = t(x^2)``; ``t``'s roots are the ``lambda^2``."""

    q_neg = [c if i % 2 == 0 else -c for i, c in enumerate(q)]
    s = _mul(q, q_neg)
    if any(c for c in s[1::2]):
        raise ArithmeticError("q(x) q(-x) must be even")
    return _trim(s[0::2])


def certify_abs_bound(q: Sequence[Fraction], bound_squared: Fraction) -> bool:
    """Exactly decide whether every real root of ``q`` has ``lambda^2 <= B``.

    For a polynomial with only real roots (a characteristic polynomial of a
    symmetric matrix, or a factor of one) this is ``|lambda| <= sqrt(B)``
    for every root.
    """

    q_t = _trim(q)
    if _degree(q_t) < 1:
        return True
    t = _even_square_polynomial(q_t)
    return count_real_roots(t, bound_squared, None) == 0


# --- verification --------------------------------------------------------------


def verify_ramanujan_graph(
    n: object,
    edges: object,
    *,
    require_ramanujan: bool = True,
    claimed_lambda_bound: object = None,
    precision_bits: int = DEFAULT_PRECISION_BITS,
) -> RamanujanVerification:
    """Exactly verify that ``edges`` on vertices ``0..n-1`` is Ramanujan.

    Malformed input yields ``valid=False`` with issues, never an exception.
    ``claimed_lambda_bound`` (optional rational ``c >= 0``) must bound every
    nontrivial ``|lambda|``; it is certified like the Ramanujan bound.
    """

    state: dict[str, Any] = {
        "n": None,
        "degree": None,
        "edge_count": None,
        "simple": False,
        "regular": False,
        "connected": False,
        "bipartite": None,
        "charpoly": (),
        "eigenvalues": (),
        "second": None,
        "upper": None,
        "bound_sq": None,
        "ramanujan": None,
        "claim": None,
    }

    def result(issues: Sequence[str]) -> RamanujanVerification:
        return RamanujanVerification(
            valid=not issues,
            n=state["n"],
            degree=state["degree"],
            edge_count=state["edge_count"],
            simple=state["simple"],
            regular=state["regular"],
            connected=state["connected"],
            bipartite=state["bipartite"],
            characteristic_polynomial=tuple(state["charpoly"]),
            eigenvalues=tuple(state["eigenvalues"]),
            second_eigenvalue=state["second"],
            nontrivial_lambda_upper=state["upper"],
            ramanujan_bound_squared=state["bound_sq"],
            ramanujan=state["ramanujan"],
            claimed_lambda_bound=state["claim"],
            issues=tuple(issues),
        )

    try:
        if type(precision_bits) is not int or not 1 <= precision_bits <= 256:
            raise GraphInputError("precision_bits must be an integer in 1..256")
        if claimed_lambda_bound is not None:
            claim = parse_rational(claimed_lambda_bound, "claimed_lambda_bound")
            if claim < 0:
                raise GraphInputError("claimed_lambda_bound must be non-negative")
            state["claim"] = claim
        count, edge_list, issues = _parse_edges(n, edges)
    except GraphInputError as exc:
        return result([str(exc)])

    state["n"] = count
    state["edge_count"] = len(edge_list)
    state["simple"] = not issues
    if issues:
        return result(issues)

    adjacency: list[list[int]] = [[] for _ in range(count)]
    for u, v in edge_list:
        adjacency[u].append(v)
        adjacency[v].append(u)
    degrees = sorted({len(row) for row in adjacency})
    if len(degrees) != 1:
        issues.append(f"graph is not regular: vertex degrees {degrees}")
    else:
        state["regular"] = True
        state["degree"] = degrees[0]
        if degrees[0] < 1:
            issues.append("degree must be at least 1")
    components = _components(adjacency)
    state["connected"] = components == 1
    if components != 1:
        issues.append(f"graph is disconnected: {components} components")
    if issues:
        return result(issues)

    d = state["degree"]
    bipartite = _is_bipartite(adjacency)
    state["bipartite"] = bipartite
    charpoly = characteristic_polynomial(adjacency)
    state["charpoly"] = charpoly
    eigenvalues = exact_eigenvalues(charpoly, precision_bits)
    state["eigenvalues"] = eigenvalues

    # Remove the trivial roots, checking them against the polynomial itself.
    q: Poly = [Fraction(c) for c in charpoly]
    trivial = [Fraction(d)] + ([Fraction(-d)] if bipartite else [])
    for root in trivial:
        q, rem = poly_divmod(q, [-root, Fraction(1)])
        if rem:
            return result([f"internal: trivial eigenvalue {root} is not a root"])
    if poly_eval(q, Fraction(d)) == 0:
        return result(["internal: eigenvalue d is not simple for a connected graph"])
    if not bipartite and poly_eval(q, Fraction(-d)) == 0:
        return result(["internal: -d is an eigenvalue of a non-bipartite graph"])

    nontrivial: list[AlgebraicEigenvalue] = []
    for e in eigenvalues:
        mult = e.multiplicity - sum(1 for r in trivial if e.exact == r)
        if mult > 0:
            nontrivial.append(
                AlgebraicEigenvalue(e.polynomial, e.lower, e.upper, mult, e.exact)
            )
    state["second"] = nontrivial[-1] if nontrivial else None
    if nontrivial:
        state["upper"] = max(max(abs(e.lower), abs(e.upper)) for e in nontrivial)
    else:
        state["upper"] = Fraction(0)

    bound_sq = 4 * (d - 1)
    state["bound_sq"] = bound_sq
    is_ramanujan = certify_abs_bound(q, Fraction(bound_sq))
    state["ramanujan"] = is_ramanujan
    if require_ramanujan and not is_ramanujan:
        issues.append(
            f"not Ramanujan: some nontrivial |lambda| exceeds 2*sqrt({d - 1})"
        )
    claim = state["claim"]
    if claim is not None and not certify_abs_bound(q, claim * claim):
        issues.append(f"claimed_lambda_bound {claim} is exceeded by a nontrivial eigenvalue")
    return result(issues)


# --- simple valid baselines -----------------------------------------------------


def complete_graph(n: int) -> list[tuple[int, int]]:
    """Edges of ``K_n``; Ramanujan for ``n >= 3`` (nontrivial eigenvalue -1)."""

    return [(u, v) for u in range(n) for v in range(u + 1, n)]


def complete_bipartite_graph(d: int) -> list[tuple[int, int]]:
    """Edges of ``K_{d,d}`` on ``0..2d-1``; nontrivial eigenvalues are 0."""

    return [(u, d + v) for u in range(d) for v in range(d)]


def cycle_graph(n: int) -> list[tuple[int, int]]:
    """Edges of the cycle ``C_n``; 2-regular and Ramanujan."""

    return [(i, (i + 1) % n) for i in range(n)]


def petersen_graph() -> list[tuple[int, int]]:
    """The Petersen graph: 10 vertices, 3-regular, spectrum ``3, 1^5, (-2)^4``."""

    outer = [(i, (i + 1) % 5) for i in range(5)]
    spokes = [(i, i + 5) for i in range(5)]
    inner = [(5 + i, 5 + (i + 2) % 5) for i in range(5)]
    return outer + spokes + inner


def heawood_graph() -> list[tuple[int, int]]:
    """The Heawood graph (incidence graph of the Fano plane): 14 vertices.

    3-regular and bipartite with spectrum ``3, -3, (sqrt 2)^6, (-sqrt 2)^6``.
    """

    lines = [(i % 7, (i + 1) % 7, (i + 3) % 7) for i in range(7)]
    return [(point, 7 + j) for j, line in enumerate(lines) for point in line]
