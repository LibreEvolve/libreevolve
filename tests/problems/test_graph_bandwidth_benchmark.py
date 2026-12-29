"""Offline checks for exact graph-layout scores and the CM baseline."""

from collections import UserList
from collections.abc import Callable
from fractions import Fraction
import json
from pathlib import Path
from random import getstate

import pytest

from libreevolve.cli_benchmarks import problem_source, scaffold_problem
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.benchmarks.graph_layout import cuthill_mckee, score_layout
from libreevolve.problems.examples.graph_bandwidth import validate
from libreevolve.problems.loader import load_problem


def grid(size):
    return [(r * size + c, nr * size + nc)
            for r in range(size) for c in range(size)
            for nr, nc in ((r + 1, c), (r, c + 1))
            if nr < size and nc < size]


def test_cuthill_mckee_path():
    edges = [(0, 1), (1, 2), (2, 3)]
    assert cuthill_mckee(4, edges) == [0, 1, 2, 3]


@pytest.mark.parametrize(
    "vertices,expected",
    [
        pytest.param(range(4), (1, 3), id="identity"),
        pytest.param((2, 0, 3, 1), (3, 5), id="permuted"),
        pytest.param(range(0), (0, 0), id="empty"),
    ],
)
@pytest.mark.parametrize("sequence_type", [list, tuple, UserList])
def test_score_ordering_sequences(vertices, expected, sequence_type):
    n = len(vertices)
    edges = [(vertex, vertex + 1) for vertex in range(n - 1)]
    assert score_layout(n, edges, sequence_type(vertices)) == expected


@pytest.mark.parametrize("n,expected", [(4, (1, 3)), (0, (0, 0))])
def test_score_range_order(n, expected):
    edges = [(vertex, vertex + 1) for vertex in range(n - 1)]
    assert score_layout(n, edges, range(n)) == expected


def test_grid_and_shuffled_grid():
    edges = grid(4)
    assert score_layout(16, edges, list(range(16))) == (4, 51)
    labels = [0, 15, 1, 14, 2, 13, 3, 12, 4, 11, 5, 10, 6, 9, 7, 8]
    shuffled = [(labels[u], labels[v]) for u, v in edges]
    order = cuthill_mckee(16, shuffled)
    assert sorted(order) == list(range(16))
    assert score_layout(16, shuffled, order)[0] < score_layout(16, shuffled, list(range(16)))[0]
    assert order == cuthill_mckee(16, list(reversed(shuffled)))


def test_components_isolates_duplicates_and_loops():
    edges = [(2, 3), (3, 2), (3, 3), (4, 5)]
    assert cuthill_mckee(7, edges) == [0, 1, 6, 2, 3, 4, 5]
    assert score_layout(7, edges, [0, 1, 6, 2, 3, 4, 5]) == (1, 2)
    assert cuthill_mckee(0, []) == []


def test_degree_and_identity_ties():
    edges = [(0, 1), (0, 2), (1, 3), (2, 4), (3, 4), (3, 5)]
    assert cuthill_mckee(6, edges) == [5, 3, 1, 4, 0, 2]


@pytest.mark.parametrize("sequence_type", [list, UserList])
@pytest.mark.parametrize(
    "vertices,error",
    [
        ([0, 1], ValueError),
        ([0, 1, 1], ValueError),
        ([0, 1, 3], ValueError),
        ([-1, 0, 1], ValueError),
        ([0, 1, True], TypeError),
        ([0, 1, 2.0], TypeError),
    ],
)
def test_reject_invalid_permutations(vertices, error, sequence_type):
    with pytest.raises(error):
        score_layout(3, [(0, 1)], sequence_type(vertices))


@pytest.mark.parametrize(
    "order",
    [
        "012",
        b"\x00\x01\x02",
        bytearray([0, 1, 2]),
        {0, 1, 2},
        {0: 0, 1: 1, 2: 2},
        iter(range(3)),
        None,
    ],
)
def test_reject_unsupported_ordering_types(order):
    with pytest.raises(TypeError):
        score_layout(3, [(0, 1)], order)


@pytest.mark.parametrize("n,edges", [(-1, []), (True, []), (2.0, []),
                                      (2, [(0, 2)]), (2, [(-1, 0)]),
                                      (2, [(0, True)]), (2, [(0, 1.0)]),
                                      (2, [(0,)]), (2, [(0, 1, 1)]),
                                      (2, ["01"]), (2, None)])
def test_reject_bad_graph(n, edges):
    for function in (lambda: cuthill_mckee(n, edges),
                     lambda: score_layout(n, edges, list(range(2)))):
        with pytest.raises((TypeError, ValueError)):
            function()


EXAMPLE = problem_source("graph_bandwidth")
SEED = (EXAMPLE / "initial_programs" / "seed.py").read_text(encoding="utf-8")
CM = "from libreevolve.problems.benchmarks.graph_layout import cuthill_mckee as order_vertices"
INVALID = {"is_valid": False, "quality": 0.0, "bandwidth": 0, "profile": 0}
Evaluator = Callable[[str], validate.Metrics]


def test_standalone_validator_exact_path_and_grid() -> None:
    path = (4, ((0, 1), (1, 2), (2, 3)))
    assert validate._score(path, [0, 1, 2, 3]) == (1, 3)
    assert validate._score(path, [2, 0, 3, 1]) == (3, 5)
    assert validate._score((16, tuple(grid(4))), list(range(16))) == (4, 51)


@pytest.mark.parametrize(
    "evaluate,shapes,identity",
    [
        (validate.evaluate,
         [(16, 24), (15, 14), (16, 32), (24, 48)],
         [(12, 80), (13, 59), (13, 91), (23, 189)]),
        (validate.evaluate_holdout,
         [(25, 40), (31, 30), (32, 80), (30, 60)],
         [(22, 193), (27, 251), (30, 380), (25, 301)]),
    ],
)
def test_exact_fixtures_and_relative_quality(
    evaluate: Evaluator, shapes: list[tuple[int, int]], identity: list[tuple[int, int]]
) -> None:
    state = getstate()
    if evaluate is validate.evaluate:
        graphs = validate._graphs(4, 769)
        reference = validate._TRAINING_REFERENCE
    else:
        spec = json.loads((EXAMPLE / "held_out" / "cases.json").read_text(encoding="utf-8"))
        graphs = validate._graphs(spec["size"], spec["seed"])
        reference = spec["reference"]
    assert list(graphs) == ["grid", "tree", "hypercube", "sparse_random"]
    assert [(n, len(edges)) for n, edges in graphs.values()] == shapes
    ratios = []
    for (family, graph), expected in zip(graphs.items(), identity, strict=True):
        n, edges = graph
        assert len(set(edges)) == len(edges) and all(u < v for u, v in edges)
        assert validate._score(graph, list(range(n))) == score_layout(n, edges, range(n)) == expected
        order = cuthill_mckee(n, edges)
        baseline = score_layout(n, edges, order)
        assert validate._score(graph, order) == tuple(reference[family]) == baseline
        ratios.extend(Fraction(b, b + c) for b, c in zip(baseline, expected, strict=True))

    seed = evaluate(SEED)
    assert seed == {
        "is_valid": True, "quality": float(sum(ratios) / 8),
        "bandwidth": sum(b for b, _ in identity), "profile": sum(p for _, p in identity),
    }
    assert seed["quality"] < 0.5
    assert evaluate(CM) == {
        "is_valid": True, "quality": 0.5,
        "bandwidth": sum(b for b, _ in reference.values()),
        "profile": sum(p for _, p in reference.values()),
    }
    assert evaluate("def order_vertices(n, edges):\n    edges.clear()\n    return list(range(n))") == seed
    assert getstate() == state


@pytest.mark.parametrize("evaluate", [validate.evaluate, validate.evaluate_holdout])
@pytest.mark.parametrize("result", [
    "tuple(range(n))", "range(n)", "iter(range(n))", "set(range(n))", "None",
    "[False, *range(1, n)]", "[0.0, *range(1, n)]", "[0] * n", "list(range(n - 1))",
    "[-1, *range(1, n)]", "list(range(1, n + 1))", "list(range(n + 1))",
    "type('Order', (list,), {})(range(n))",
])
def test_strict_candidate_contract_discards_late_invalid_order(
    evaluate: Evaluator, result: str
) -> None:
    code = f"""
calls = 0
def order_vertices(n, edges):
    global calls
    calls += 1
    return list(range(n)) if calls < 4 else {result}
"""
    assert evaluate(code) == INVALID


@pytest.mark.parametrize("code", ["pass", "order_vertices = 1", "def broken(:", "raise SystemExit",
                                  "def order_vertices(n, edges): raise RuntimeError"])
def test_candidate_errors_do_not_score(code: str) -> None:
    assert validate.evaluate(code) == INVALID


def test_bundle_and_training_only_scaffold(tmp_path: Path) -> None:
    bundled = load_problem(EXAMPLE)
    assert bundled.held_out is not None
    assert bundled.primary_metric == "quality"
    assert bundled.initial_programs == [SEED]
    dest = tmp_path / "layout"
    report = scaffold_problem("graph_bandwidth", dest)
    assert report.seed_count == 1
    assert not (dest / "held_out").exists()
    training = load_problem(dest)
    assert training.held_out is None
    for problem in (bundled, training):
        evaluator = CascadeEvaluator(problem)
        result = evaluator.evaluate(SEED, None)
        assert result.is_valid, (result.error, result.stderr)
        assert result.metrics == validate.evaluate(SEED)
        invalid = evaluator.evaluate("def order_vertices(n, edges): return tuple(range(n))", None)
        assert not invalid.is_valid and invalid.error == "domain_invalid"
        assert invalid.metrics == INVALID
