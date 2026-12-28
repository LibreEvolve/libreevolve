"""Bounded equivalence checks for structured, trusted arithmetic fixtures.

Polynomials are sequences of (integer coefficient, exponent tuple) terms in
variable order. Bit-vector expressions are tuples: ("var", name),
("const", integer), ("not", expression), or (operation, left, right), where
operation is add, sub, mul, and, or, or xor. All bit-vector values share the
explicit width and wrap modulo 2**width. No strings are evaluated as code.

The work cap limits assignments in exhaustive bit-vector searches and
polynomial witness searches. SymPy expansion has no timeout and runs before
the witness search. Only Z3 queries have a timeout (one second per solver
check). A timeout yields an inconclusive result.

Results apply only to the supplied expressions. They do not establish
benchmark admission or candidate correctness.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import product
from math import prod

MAX_WORK = 1_000_000
MAX_VARIABLES = 8
MAX_TERMS = 256
MAX_DEGREE = 16
MAX_NODES = 128
MAX_WIDTH = 32


@dataclass(frozen=True)
class VerificationResult:
    status: str  # equivalent, different, unavailable, inconclusive
    method: str
    counterexample: dict[str, int] | None = None


def _options(variables, work_cap, backend):
    if not isinstance(variables, (tuple, list)) or len(variables) > MAX_VARIABLES:
        raise ValueError("variables must be a bounded sequence")
    if any(not isinstance(v, str) or not v or len(v) > 64 for v in variables):
        raise ValueError("invalid variable name")
    if len(set(variables)) != len(variables):
        raise ValueError("duplicate variables")
    if type(work_cap) is not int or not 1 <= work_cap <= MAX_WORK:
        raise ValueError("invalid work cap")
    if backend not in ("auto", "exact", "symbolic"):
        raise ValueError("invalid backend")
    return tuple(variables)


def _polynomial(terms, count):
    if not isinstance(terms, (tuple, list)) or len(terms) > MAX_TERMS:
        raise ValueError("invalid polynomial terms")
    result = {}
    for term in terms:
        if not isinstance(term, (tuple, list)) or len(term) != 2:
            raise ValueError("invalid term")
        coefficient, powers = term
        if type(coefficient) is not int or abs(coefficient) > 2**63:
            raise ValueError("invalid coefficient")
        if not isinstance(powers, (tuple, list)) or len(powers) != count:
            raise ValueError("invalid powers")
        if any(type(p) is not int or not 0 <= p <= MAX_DEGREE for p in powers):
            raise ValueError("invalid exponent")
        powers = tuple(powers)
        result[powers] = result.get(powers, 0) + coefficient
    return {p: c for p, c in result.items() if c}


def polynomial_equivalent(
    left: Sequence[tuple[int, Sequence[int]]],
    right: Sequence[tuple[int, Sequence[int]]],
    variables: Sequence[str],
    *,
    work_cap: int = MAX_WORK,
    backend: str = "auto",
) -> VerificationResult:
    """Compare integer polynomial coefficients and find a bounded witness.

    With backend="symbolic", SymPy expands the difference without a timeout.
    work_cap limits only the subsequent search for a counterexample.
    """
    variables = _options(variables, work_cap, backend)
    a, b = _polynomial(left, len(variables)), _polynomial(right, len(variables))
    method = "coefficients"
    if backend == "symbolic":
        try:
            import sympy
        except ImportError:
            return VerificationResult("unavailable", "sympy")
        symbols = tuple(sympy.Symbol(f"v{i}") for i in range(len(variables)))

        def expression(terms):
            return sum(
                c * prod(s**p for s, p in zip(symbols, powers))
                for powers, c in terms.items()
            )

        equal = sympy.expand(expression(a) - expression(b)) == 0
        method = "sympy"
    else:
        equal = a == b
    if equal:
        return VerificationResult("equivalent", method)
    difference = {p: a.get(p, 0) - b.get(p, 0) for p in a.keys() | b.keys()}
    difference = {p: c for p, c in difference.items() if c}
    degrees = [max(p[i] for p in difference) for i in range(len(variables))]
    # A nonzero polynomial cannot vanish on this complete grid.
    if prod(d + 1 for d in degrees) > work_cap:
        return VerificationResult("inconclusive", method)
    for values in product(*(range(d + 1) for d in degrees)):
        if sum(
            c * prod(v**p for v, p in zip(values, powers))
            for powers, c in difference.items()
        ):
            return VerificationResult("different", method, dict(zip(variables, values)))
    return VerificationResult("inconclusive", method)


def _validate_expr(expr, variables, budget, depth=0):
    budget[0] += 1
    if budget[0] > MAX_NODES or depth > 32 or not isinstance(expr, tuple) or not expr:
        raise ValueError("invalid or oversized expression")
    op = expr[0]
    if (
        op == "var"
        and len(expr) == 2
        and isinstance(expr[1], str)
        and expr[1] in variables
    ):
        return
    if (
        op == "const"
        and len(expr) == 2
        and type(expr[1]) is int
        and abs(expr[1]) <= 2**63
    ):
        return
    if op == "not" and len(expr) == 2:
        _validate_expr(expr[1], variables, budget, depth + 1)
        return
    if op in ("add", "sub", "mul", "and", "or", "xor") and len(expr) == 3:
        _validate_expr(expr[1], variables, budget, depth + 1)
        _validate_expr(expr[2], variables, budget, depth + 1)
        return
    raise ValueError("invalid expression")


def _evaluate(expr, values, mask):
    op = expr[0]
    if op == "var":
        return values[expr[1]]
    if op == "const":
        return expr[1] & mask
    a = _evaluate(expr[1], values, mask)
    if op == "not":
        return ~a & mask
    b = _evaluate(expr[2], values, mask)
    return {
        "add": lambda: a + b,
        "sub": lambda: a - b,
        "mul": lambda: a * b,
        "and": lambda: a & b,
        "or": lambda: a | b,
        "xor": lambda: a ^ b,
    }[op]() & mask


def _z3_expr(expr, values, width, z3):
    op = expr[0]
    if op == "var":
        return values[expr[1]]
    if op == "const":
        return z3.BitVecVal(expr[1], width)
    a = _z3_expr(expr[1], values, width, z3)
    if op == "not":
        return ~a
    b = _z3_expr(expr[2], values, width, z3)
    return {
        "add": lambda: a + b,
        "sub": lambda: a - b,
        "mul": lambda: a * b,
        "and": lambda: a & b,
        "or": lambda: a | b,
        "xor": lambda: a ^ b,
    }[op]()


def bitvector_equivalent(
    left: tuple,
    right: tuple,
    variables: Sequence[str],
    width: int,
    *,
    work_cap: int = MAX_WORK,
    backend: str = "auto",
) -> VerificationResult:
    """Exhaustively compare small fixed-width expressions or query optional Z3."""
    variables = _options(variables, work_cap, backend)
    if type(width) is not int or not 1 <= width <= MAX_WIDTH:
        raise ValueError("invalid bit-vector width")
    budget = [0]
    _validate_expr(left, variables, budget)
    _validate_expr(right, variables, budget)
    if backend != "symbolic" and (1 << (width * len(variables))) <= work_cap:
        mask = (1 << width) - 1
        for values in product(*(range(1 << width) for _ in variables)):
            assignment = dict(zip(variables, values))
            if _evaluate(left, assignment, mask) != _evaluate(right, assignment, mask):
                return VerificationResult("different", "exhaustive", assignment)
        return VerificationResult("equivalent", "exhaustive")
    if backend == "exact":
        return VerificationResult("inconclusive", "exhaustive")
    try:
        import z3
    except ImportError:
        return VerificationResult("unavailable", "z3")
    symbols = {name: z3.BitVec(f"v{i}", width) for i, name in enumerate(variables)}
    solver = z3.Solver()
    solver.set(timeout=1000)
    solver.add(
        _z3_expr(left, symbols, width, z3) != _z3_expr(right, symbols, width, z3)
    )
    result = solver.check()
    if result == z3.unsat:
        return VerificationResult("equivalent", "z3")
    if result != z3.sat:
        return VerificationResult("inconclusive", "z3")
    # Minimize each variable in order, so witnesses do not depend on model choice.
    assignment = {}
    for name, symbol in symbols.items():
        low, high = 0, (1 << width) - 1
        while low < high:
            mid = (low + high) // 2
            solver.push()
            solver.add(z3.ULE(symbol, mid))
            result = solver.check()
            solver.pop()
            if result == z3.unknown:
                return VerificationResult("inconclusive", "z3")
            if result == z3.sat:
                high = mid
            else:
                low = mid + 1
        assignment[name] = low
        solver.add(symbol == low)
    return VerificationResult("different", "z3", assignment)
