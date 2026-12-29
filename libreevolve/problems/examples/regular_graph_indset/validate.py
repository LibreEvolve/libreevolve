"""Standalone graph and Hoffman certificate checks shared with the Python APIs.

The CLI stages this file alone as a pinned verifier. Keep it stdlib-only.
"""

from collections import deque
from collections.abc import Iterable
from fractions import Fraction
from itertools import islice
from typing import Any, NamedTuple, TypedDict

EXACT_SIZE_CUTOFF = 24
MAX_VERTICES = 64


class CheckedGraph(NamedTuple):
    """Use one immutable adjacency snapshot for both graph and spectral checks."""

    rows: tuple[tuple[int, ...], ...]
    girth: int
    fraction: Fraction
    kind: str


def _girth(rows: list[tuple[int, ...]]) -> int:
    best = len(rows) + 1
    for root in range(len(rows)):
        distance = [-1] * len(rows)
        parent = [-1] * len(rows)
        distance[root] = 0
        queue = deque([root])
        while queue:
            vertex = queue.popleft()
            for neighbor in rows[vertex]:
                if distance[neighbor] == -1:
                    distance[neighbor] = distance[vertex] + 1
                    parent[neighbor] = vertex
                    queue.append(neighbor)
                elif parent[vertex] != neighbor:
                    best = min(best, distance[vertex] + distance[neighbor] + 1)
    return best


def _independence_number(masks: list[int]) -> int:
    best = 0

    def search(remaining: int, size: int) -> None:
        nonlocal best
        if size + remaining.bit_count() <= best:
            return
        if not remaining:
            best = size
            return
        # Branch on the highest remaining degree; ties choose the lowest index.
        vertices = (i for i in range(len(masks)) if remaining & (1 << i))
        vertex = max(vertices, key=lambda i: (masks[i] & remaining).bit_count())
        rest = remaining & ~(1 << vertex)
        search(rest & ~masks[vertex], size + 1)
        search(rest, size)

    search((1 << len(masks)) - 1, 0)
    return best


def check_graph(
    adjacency: list[list[int]] | tuple[tuple[int, ...], ...],
    degree: int,
    *,
    min_girth: int = 3,
    witness: list[int] | tuple[int, ...] | None = None,
) -> CheckedGraph:
    """Validate a simple d-regular graph and return its independence fraction.

    ``degree`` must be 3 or 4 and ``min_girth`` an integer of at least 3.
    A supplied witness is checked even when exact search is used. Diagnostics
    follow vertex and row order, and independent-set fractions are exact.
    """
    if type(degree) is not int or degree not in (3, 4):
        raise ValueError("degree must be 3 or 4")
    if type(min_girth) is not int or min_girth < 3:
        raise ValueError("min_girth must be an integer of at least 3")
    if not isinstance(adjacency, (list, tuple)):
        raise ValueError("graph must contain 1 to 64 vertices")
    # Read one extra item to detect oversized inputs with a bounded snapshot.
    row_inventory = list(islice(adjacency, MAX_VERTICES + 1))
    n = len(row_inventory)
    if not 1 <= n <= MAX_VERTICES:
        raise ValueError("graph must contain 1 to 64 vertices")
    rows = []
    for vertex, row in enumerate(row_inventory):
        if not isinstance(row, (list, tuple)):
            raise ValueError(f"degree mismatch at vertex {vertex}")
        neighbors = tuple(islice(row, degree + 1))
        if len(neighbors) != degree:
            raise ValueError(f"degree mismatch at vertex {vertex}")
        seen = set()
        for neighbor in neighbors:
            if type(neighbor) is not int or not 0 <= neighbor < n:
                raise ValueError(f"neighbor out of range at vertex {vertex}")
            if neighbor == vertex:
                raise ValueError(f"loop at vertex {vertex}")
            if neighbor in seen:
                raise ValueError(f"repeated edge at vertex {vertex}")
            seen.add(neighbor)
        rows.append(tuple(sorted(neighbors)))
    for vertex, row in enumerate(rows):
        for neighbor in row:
            if vertex not in rows[neighbor]:
                raise ValueError(f"symmetry violation at edge {vertex}-{neighbor}")
    girth = _girth(rows)
    if girth < min_girth:
        raise ValueError(f"girth {girth} is below required {min_girth}")
    seen_witness: set[int] = set()
    if witness is not None:
        if not isinstance(witness, (list, tuple)):
            raise ValueError("witness must be a list or tuple")
        for vertex in witness:
            if type(vertex) is not int or not 0 <= vertex < n or vertex in seen_witness:
                raise ValueError("witness contains an invalid or repeated vertex")
            seen_witness.add(vertex)
        for vertex in sorted(seen_witness):
            if any(neighbor in seen_witness for neighbor in rows[vertex]):
                raise ValueError(f"witness contains adjacent vertices at {vertex}")
    if n <= EXACT_SIZE_CUTOFF:
        masks = [sum(1 << neighbor for neighbor in row) for row in rows]
        return CheckedGraph(tuple(rows), girth, Fraction(_independence_number(masks), n), "exact")
    if witness is None:
        raise ValueError("witness required above exact size cutoff")
    return CheckedGraph(tuple(rows), girth, Fraction(len(seen_witness), n), "lower_bound")


def _positive_semidefinite(matrix: list[list[Fraction]]) -> bool:
    """Certify PSD by symmetric Schur complements; return singularity.

    A zero diagonal in a PSD matrix forces its entire row to be zero. A
    negative diagonal or nonzero entry in a zero row proves non-PSD.
    """
    n = len(matrix)
    singular = False
    for k in range(n):
        pivot = matrix[k][k]
        if pivot < 0:
            raise ValueError("shifted adjacency matrix is not positive semidefinite")
        if pivot == 0:
            if any(matrix[k][j] != 0 for j in range(k + 1, n)):
                raise ValueError("shifted adjacency matrix is not positive semidefinite")
            singular = True
            continue
        for i in range(k + 1, n):
            for j in range(i, n):
                matrix[i][j] -= matrix[k][i] * matrix[k][j] / pivot
                matrix[j][i] = matrix[i][j]
    return singular


def certify_hoffman(graph: CheckedGraph, lower: Fraction) -> tuple[Fraction, bool]:
    """Use the same verified rows to prove a bound and check its tightness."""
    adjacency = graph.rows
    degree = len(adjacency[0])
    n = len(adjacency)
    matrix = [[Fraction(int(j in adjacency[i])) - (lower if i == j else 0)
               for j in range(n)] for i in range(n)]
    singular = _positive_semidefinite(matrix)
    bound = -lower / (degree - lower)
    return bound, singular


class Case(TypedDict):
    vertices: int
    degree: int
    min_girth: int


def reference_cases(root: str) -> list[Case]:
    """Return fresh public inputs; never take graph constraints from the solver."""
    return [
        {"vertices": 10, "degree": 3, "min_girth": 5},
        {"vertices": 32, "degree": 4, "min_girth": 4},
    ]


def _score_case(case: Case, output: object) -> tuple[Fraction, dict[str, str | int]]:
    if type(output) is not dict or output.keys() - {"adjacency", "least_eigenvalue", "witness"}:
        raise ValueError("malformed_output")
    rows = output.get("adjacency")
    if type(rows) is not list or len(rows) != case["vertices"] or any(type(r) is not list for r in rows):
        raise ValueError("wrong_graph_shape")
    witness = output.get("witness")
    if "witness" in output and (type(witness) is not list or not witness):
        raise ValueError("invalid_witness")
    graph = check_graph(rows, case["degree"], min_girth=case["min_girth"], witness=witness)
    eigenvalue = output.get("least_eigenvalue")
    if type(eigenvalue) is not int or not -case["degree"] <= eigenvalue < 0:
        raise ValueError("invalid_eigenvalue")
    bound, singular = certify_hoffman(graph, Fraction(eigenvalue))
    if not singular:
        raise ValueError("inexact_eigenvalue")
    margin = bound - graph.fraction
    score = graph.fraction / (1 + margin)
    return score, {
        "girth": graph.girth,
        "kind": graph.kind,
        "fraction": str(graph.fraction),
        "least_eigenvalue": eigenvalue,
        "hoffman_bound": str(bound),
        "margin": str(margin),
        "score": str(score),
    }


def _invalid(reason: str) -> dict[str, Any]:
    return {"is_valid": False, "certificate_score": 0.0, "outputs": {"reason": reason}}


def _score(outputs: Iterable[object]) -> dict[str, Any]:
    total = Fraction(0)
    evidence = []
    for case, output in zip(reference_cases(""), outputs, strict=True):
        try:
            score, record = _score_case(case, output)
        except ValueError as error:
            return _invalid(str(error))
        total += score
        evidence.append(record)
    mean = total / len(evidence)
    return {
        "is_valid": True,
        "certificate_score": float(mean),
        "outputs": {"reason": None, "cases": evidence, "exact_score": str(mean)},
    }


def evaluate(code: str) -> dict[str, Any]:
    """Check each output before calling the solver again on a fresh input."""
    namespace: dict[str, Any] = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
        solve = namespace.get("solve")
        if not callable(solve):
            return _invalid("missing_solve")
        return _score(solve(case) for case in reference_cases(""))
    except BaseException as error:
        return _invalid(f"candidate_raised:{type(error).__name__}")


def _matches_case(case: object, expected: Case) -> bool:
    return (
        type(case) is dict
        and all(type(k) is str and type(v) is int for k, v in case.items())
        and case == expected
    )


def reference_score(root: str, cases: list[Case], outputs: list[object]) -> dict[str, Any]:
    """Require the fixed JSON inputs in order, including their integer types."""
    expected = reference_cases(root)
    if (
        type(cases) is not list
        or len(cases) != len(expected)
        or not all(_matches_case(c, e) for c, e in zip(cases, expected, strict=True))
        or type(outputs) is not list
        or len(outputs) != len(expected)
    ):
        return {"is_valid": False, "score": 0.0, "reason": "unexpected_cases_or_outputs"}
    result = _score(outputs)
    return {"is_valid": result["is_valid"], "score": result["certificate_score"], **result["outputs"]}
