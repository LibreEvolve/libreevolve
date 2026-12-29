"""Offline checks for exact graph-layout scores and the CM baseline."""

from collections import UserList

import pytest

from libreevolve.problems.benchmarks.graph_layout import cuthill_mckee, score_layout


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
