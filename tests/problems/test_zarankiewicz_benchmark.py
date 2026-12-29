"""Offline checks for the Zarankiewicz example and its exact verifier."""
from itertools import combinations, product
from pathlib import Path

import pytest
from click.testing import CliRunner

from libreevolve.cli import cli
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.benchmarks.zarankiewicz import verify_bipartite_construction
from libreevolve.problems.examples.zarankiewicz import validate
from libreevolve.problems.loader import load_problem


SQUARE_FREE = [
    [1, 1, 1, 0],
    [1, 0, 0, 1],
    [0, 1, 0, 1],
    [0, 0, 1, 1],
]


def test_nine_edges_and_rectangle() -> None:
    result = verify_bipartite_construction(SQUARE_FREE, 4, 4, 2, 2, 9)
    assert result.valid and result.edge_count == 9 and result.status == "valid"
    matrix = [row[:] for row in SQUARE_FREE]
    matrix[1][1] = 1
    result = verify_bipartite_construction(matrix, 4, 4, 2, 2, 10)
    assert not result.valid and result.status == "forbidden_biclique"
    assert result.edge_count == 10


def test_asymmetric_orientation_and_vacuous_cases() -> None:
    matrix = [[1, 1, 1], [1, 1, 1]]
    assert not verify_bipartite_construction(matrix, 2, 3, 2, 3, 6).valid
    assert verify_bipartite_construction(matrix, 2, 3, 3, 2, 6).valid
    transpose = [[1, 1], [1, 1], [1, 1]]
    assert not verify_bipartite_construction(transpose, 3, 2, 3, 2, 6).valid
    assert verify_bipartite_construction(matrix, 2, 3, 1, 4, 6).valid
    assert verify_bipartite_construction([], 0, 3, 1, 1, 0).valid
    assert verify_bipartite_construction([[], []], 2, 0, 1, 1, 0).valid


@pytest.mark.parametrize("matrix,m,n,s,t,count", [
    ([[1], [1, 0]], 2, 2, 2, 2, 2),
    ([[1, 0]], 2, 2, 2, 2, 1),
    ([[1, 0, 0]], 1, 2, 2, 2, 1),
    ([[1, 2]], 1, 2, 1, 1, 1),
    ([[True]], 1, 1, 1, 1, 1),
    ([[1.0]], 1, 1, 1, 1, 1),
    (["10"], 1, 2, 1, 1, 1),
    (None, 1, 1, 1, 1, 0),
    ([[1]], 1, 1, 1, 1, 0),
    ([[1]], 1, 1, 1, 1, True),
    ([[1]], 1, 1, 0, 1, 1),
    ([[1]], 1, 1, 1, -1, 1),
    ([[1]], True, 1, 1, 1, 1),
    ([[1]], 1, -1, 1, 1, 1),
    ([[1]], 1, 1, 1.0, 1, 1),
])
def test_invalid_input(matrix, m, n, s, t, count) -> None:
    result = verify_bipartite_construction(matrix, m, n, s, t, count)
    assert not result.valid and result.status == "invalid_input"
    assert result.diagnostic and len(result.diagnostic) <= 160


def test_exhaustive_tiny_matrices_against_independent_oracle() -> None:
    for m, n in ((1, 3), (2, 3), (3, 2), (3, 3)):
        for entries in product((0, 1), repeat=m * n):
            matrix = [list(entries[i*n:(i+1)*n]) for i in range(m)]
            for s in range(1, m + 2):
                for t in range(1, n + 2):
                    forbidden = any(
                        all(matrix[i][j] for i in left for j in right)
                        for left in combinations(range(m), s)
                        for right in combinations(range(n), t)
                    )
                    result = verify_bipartite_construction(matrix, m, n, s, t, sum(entries))
                    assert result.valid is not forbidden
                    assert result.status == ("forbidden_biclique" if forbidden else "valid")


def test_example_scores_known_constructions() -> None:
    # Translating {0,1,3} modulo 7 gives the seven Fano plane lines.
    fano = [[int((column - row) % 7 in {0, 1, 3}) for column in range(7)] for row in range(7)]
    assert verify_bipartite_construction(fano, 7, 7, 2, 2, 21).valid
    matrices = {4: SQUARE_FREE, 7: fano}
    source = f"def solve(m, n, s, t):\n    return {matrices!r}[m]\n"
    assert validate.evaluate(source) == {
        "is_valid": True,
        "edge_count": 30,
        "outputs": {"reason": None, "case": None},
    }
    empty = validate.evaluate("def solve(m, n, s, t): return [[0] * n for _ in range(m)]")
    assert empty["is_valid"] and empty["edge_count"] == 0


@pytest.mark.parametrize(
    "expression,reason",
    [
        ("{'matrix': [[0] * n for _ in range(m)], 'edge_count': 999}", "invalid_matrix_shape"),
        ("999", "invalid_matrix_shape"),
        ("[[0] * n] * (m - 1)", "invalid_matrix_shape"),
        ("[[0] * (n - 1)] * m", "invalid_matrix_shape"),
        ("[[2] * n] * m", "invalid_matrix_entry"),
        ("[[True] * n] * m", "invalid_matrix_entry"),
        ("[[1.0] * n] * m", "invalid_matrix_entry"),
        ("[[1] * n] * m", "forbidden_biclique"),
    ],
)
def test_example_rejects_invalid_output_on_second_case(expression: str, reason: str) -> None:
    source = f"def solve(m, n, s, t):\n    return {SQUARE_FREE!r} if m == 4 else {expression}\n"
    assert validate.evaluate(source) == {
        "is_valid": False,
        "edge_count": 0,
        "outputs": {"reason": reason, "case": 1},
    }


def test_example_scaffolds_and_evaluates_seed_offline(tmp_path: Path) -> None:
    destination = tmp_path / "zarankiewicz"
    init = CliRunner().invoke(cli, ["init", "--problem", "zarankiewicz", str(destination)])
    assert init.exit_code == 0, init.output
    assert "Offline preflight: passed (1 seed(s), 1 evaluator contract(s); no provider call)." in init.output
    problem = load_problem(destination)
    assert problem.primary_metric == "edge_count"
    seed = (destination / "initial_programs" / "seed.py").read_text(encoding="utf-8")
    expected = validate.evaluate(seed)
    assert expected["is_valid"] and 0 < expected["edge_count"] < 30
    result = CascadeEvaluator(problem).evaluate(seed, None)
    assert result.is_valid, (result.error, result.metadata, result.stderr)
    assert result.metrics == {"edge_count": expected["edge_count"], "is_valid": True}
