"""Check universal linear integer predicates over finite, inclusive domains.

An obligation means ``constant + sum(coefficients[name] * name) op bound``
for every assignment in the domain. Operators are <=, <, >=, >, == and !=.
Unknown operators are inconclusive; malformed data raises ValueError. A domain
with an inverted interval is empty, and a domain with no variables contains one
empty assignment. No expressions or user code are evaluated.

``max_assignments`` limits enumeration separately for each obligation; interval
proofs and empty domains consume no assignments. Results are JSON-compatible and
counterexamples contain a complete assignment. The stdlib checker is standalone
and remains the default; a private helper can optionally cross-check with Z3.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import operator
import sys


@dataclass(frozen=True)
class ProofObligation:
    name: str
    coefficients: Mapping[str, int]
    op: str
    bound: int = 0
    constant: int = 0


_JSON_DIGITS = 4300
_JSON_LIMIT = 10**_JSON_DIGITS
_Z3_RESOURCE_LIMIT = 100_000

_OPERATORS = {
    "<=": operator.le, "<": operator.lt, ">=": operator.ge,
    ">": operator.gt, "==": operator.eq, "!=": operator.ne,
}


def _integer(value: object) -> bool:
    return type(value) is int


def _assignments(domain: dict[str, tuple[int, int]]):
    """Generate lexicographically ordered assignments without pooling ranges."""
    names = sorted(domain)
    values = [domain[name][0] for name in names]
    while True:
        yield dict(zip(names, values))
        for index in range(len(names) - 1, -1, -1):
            if values[index] < domain[names[index]][1]:
                values[index] += 1
                break
            values[index] = domain[names[index]][0]
        else:
            return


def _snapshot_inputs(
    domain: Mapping[str, tuple[int, int]],
    obligations: Sequence[ProofObligation],
    *,
    max_assignments: int,
) -> tuple[dict[str, tuple[int, int]], tuple[ProofObligation, ...], int]:
    """Validate inputs once and copy the parts both checkers must share."""
    if not _integer(max_assignments) or max_assignments < 0:
        raise ValueError("max_assignments must be a nonnegative integer")
    if not isinstance(domain, Mapping):
        raise ValueError("domain must be a mapping")
    digits = sys.get_int_max_str_digits()
    if not digits or digits >= _JSON_DIGITS:
        digits, endpoint_limit = _JSON_DIGITS, _JSON_LIMIT
    else:
        endpoint_limit = 10**digits
    bounds = {}
    for name, interval in domain.items():
        if (not isinstance(name, str) or not name or
                not isinstance(interval, (tuple, list)) or len(interval) != 2 or
                not all(_integer(value) for value in interval)):
            raise ValueError("domain requires names and integer bound pairs")
        if any(not -endpoint_limit < value < endpoint_limit for value in interval):
            raise ValueError(f"domain endpoints must have at most {digits} decimal digits")
        bounds[name] = (interval[0], interval[1])
    if not isinstance(obligations, Sequence) or isinstance(
        obligations, (str, bytes, bytearray, memoryview)
    ):
        raise ValueError("obligations must be a non-text, non-binary sequence")
    items = tuple(obligations)
    for item in items:
        if (not isinstance(item, ProofObligation) or
                not isinstance(item.name, str) or not item.name or
                not isinstance(item.op, str) or
                not _integer(item.bound) or not _integer(item.constant) or
                not isinstance(item.coefficients, Mapping)):
            raise ValueError("invalid obligation")
        if any(not isinstance(name, str) or name not in bounds or not _integer(coef)
               for name, coef in item.coefficients.items()):
            raise ValueError("invalid coefficient or unknown variable")
    if len({item.name for item in items}) != len(items):
        raise ValueError("obligation names must be unique")
    return bounds, items, max_assignments


def _verify_snapshot_stdlib(
    bounds: dict[str, tuple[int, int]],
    obligations: tuple[ProofObligation, ...],
    max_assignments: int,
) -> dict:
    """Run the established interval and bounded enumeration checker."""
    empty = any(lo > hi for lo, hi in bounds.values())
    results = []
    for item in obligations:
        result = {"name": item.name, "status": "inconclusive", "method": None,
                  "assignments_checked": 0, "counterexample": None, "reason": None}
        results.append(result)
        if item.op not in _OPERATORS:
            result["reason"] = "unsupported_predicate"
            continue
        if empty:
            result.update(status="proved", method="empty_domain")
            continue
        low = high = item.constant
        for name, coef in item.coefficients.items():
            lo, hi = bounds[name]
            low += min(coef * lo, coef * hi)
            high += max(coef * lo, coef * hi)
        proven = {
            "<=": high <= item.bound,
            "<": high < item.bound,
            ">=": low >= item.bound,
            ">": low > item.bound,
            "==": low == high == item.bound,
            "!=": item.bound < low or item.bound > high,
        }[item.op]
        if proven:
            result.update(status="proved", method="interval")
            continue
        for assignment in _assignments(bounds):
            if result["assignments_checked"] == max_assignments:
                result.update(method="enumeration", reason="work_limit")
                break
            result["assignments_checked"] += 1
            value = item.constant + sum(coef * assignment[name]
                                        for name, coef in item.coefficients.items())
            if not _OPERATORS[item.op](value, item.bound):
                result.update(status="disproved", method="enumeration",
                              counterexample=assignment)
                break
        else:
            result.update(status="proved", method="enumeration")
    return {"schema": "libreevolve.proof_obligation_report.v1", "backend": "stdlib",
            "obligations": results}


def verify_obligations(
    domain: Mapping[str, tuple[int, int]],
    obligations: Sequence[ProofObligation],
    *,
    max_assignments: int = 10000,
) -> dict:
    """Return a versioned report with proved, disproved or inconclusive results.

    Obligations are copied once from a non-text, non-binary sequence. Domain
    endpoints may have up to 4,300 decimal digits or Python's active integer
    conversion limit if lower, so witnesses encode as JSON.

    All inputs are validated before checking. A counterexample is independently
    checkable against the original domain and predicate. The work limit counts
    individual assignments, including a failing assignment, per obligation.
    """
    bounds, items, limit = _snapshot_inputs(
        domain, obligations, max_assignments=max_assignments
    )
    return _verify_snapshot_stdlib(bounds, items, limit)


def _verify_obligations_z3(
    domain: Mapping[str, tuple[int, int]],
    obligations: Sequence[ProofObligation],
    *,
    max_assignments: int = 10000,
) -> dict:
    """Optionally cross-check obligations with bounded integer Z3 queries.

    This private helper imports Z3 only when called. If unavailable, it returns
    the exact stdlib report. Inputs exceeding Python's integer-to-string limit
    also use the stdlib checker. Queries receive a finite Z3 resource limit.
    """
    bounds, items, limit = _snapshot_inputs(
        domain, obligations, max_assignments=max_assignments
    )
    try:
        import z3
    except ImportError:
        return _verify_snapshot_stdlib(bounds, items, limit)

    digits = sys.get_int_max_str_digits()
    if digits:
        numeral_limit = 10**digits
        if any(abs(value) >= numeral_limit
               for item in items
               for value in (item.constant, item.bound, *item.coefficients.values())):
            return _verify_snapshot_stdlib(bounds, items, limit)

    empty = any(lo > hi for lo, hi in bounds.values())
    results = []
    for index, item in enumerate(items):
        result = {"name": item.name, "status": "inconclusive", "method": None,
                  "assignments_checked": 0, "counterexample": None, "reason": None}
        results.append(result)
        if item.op not in _OPERATORS:
            result["reason"] = "unsupported_predicate"
            continue
        if empty:
            result.update(status="proved", method="empty_domain")
            continue
        symbols = {
            name: z3.Int(f"proof_obligation_{index}_{symbol_index}")
            for symbol_index, name in enumerate(sorted(bounds))
        }
        solver = z3.Solver()
        solver.set(rlimit=_Z3_RESOURCE_LIMIT)
        for name, symbol in symbols.items():
            lo, hi = bounds[name]
            solver.add(symbol >= lo, symbol <= hi)
        expression = item.constant + sum(
            coef * symbols[name] for name, coef in item.coefficients.items()
        )
        solver.add(z3.Not(_OPERATORS[item.op](expression, item.bound)))
        outcome = solver.check()
        if outcome == z3.unsat:
            result.update(status="proved", method="z3")
            continue
        if outcome != z3.sat:
            result.update(method="z3", reason="solver_unknown")
            continue
        model = solver.model()
        witness = {name: model.eval(symbol, model_completion=True).as_long()
                   for name, symbol in symbols.items()}
        value = item.constant + sum(
            coef * witness[name] for name, coef in item.coefficients.items()
        )
        if (all(bounds[name][0] <= witness[name] <= bounds[name][1] for name in bounds)
                and not _OPERATORS[item.op](value, item.bound)):
            result.update(status="disproved", method="z3", counterexample=witness)
        else:
            result.update(method="z3", reason="invalid_witness")
    return {"schema": "libreevolve.proof_obligation_report.v1", "backend": "z3",
            "obligations": results}
