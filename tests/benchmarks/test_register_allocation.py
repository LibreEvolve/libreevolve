"""Offline checks for the explicit synthetic interference graph kernel."""

import pytest

from libreevolve.problems.benchmarks.register_allocation import (
    Graph, LiveRange, Move, greedy_assignment, score_assignment,
)


def graph():
    return Graph(
        ranges=(LiveRange("a", (1, 10)), LiveRange("b", (2,)),
                LiveRange("c", (3,)), LiveRange("d", (7,))),
        interference=(("a", "b"), ("b", "c")),
        moves=(Move("a", "c", 5), Move("a", "b", 11), Move("c", "d", 2)),
    )


@pytest.mark.parametrize("registers", [4, 8, 12])
def test_exact_costs_and_legal_move_savings(registers):
    result = score_assignment(graph(), registers, {"a": 0, "b": 1, "c": 0, "d": None})
    assert result.spill_cost == 7
    assert result.move_savings == 5
    assert result.total_cost == 2


def test_edge_order_does_not_change_results_or_baseline():
    g = graph()
    reordered = Graph(tuple(reversed(g.ranges)), tuple((b, a) for a, b in reversed(g.interference)),
                      tuple(Move(m.target, m.source, m.weight) for m in reversed(g.moves)))
    assert greedy_assignment(g, 4) == greedy_assignment(reordered, 4)
    assignment = {"a": 0, "b": 1, "c": 0, "d": None}
    assert score_assignment(g, 4, assignment) == score_assignment(reordered, 4, assignment)


@pytest.mark.parametrize("registers", [4, 8, 12])
def test_forced_spill_clique_and_deterministic_baseline(registers):
    ranges = tuple(LiveRange(str(i), (i + 1,)) for i in range(registers + 1))
    edges = tuple((ranges[i].name, ranges[j].name) for i in range(len(ranges)) for j in range(i))
    g = Graph(ranges, edges, ())
    allocation = greedy_assignment(g, registers)
    assert allocation == greedy_assignment(g, registers)
    assert list(allocation.values()).count(None) == 1
    assert score_assignment(g, registers, allocation).spill_cost == 1


@pytest.mark.parametrize("assignment", [
    {"a": 0, "b": 0, "c": 1, "d": None},
    {"a": 0, "b": 1, "c": 2},
    {"a": 0, "b": 1, "c": 2, "d": None, "unknown": 1},
    {"a": 0, "b": 1, "c": 2, "d": 4},
    {"a": 0, "b": 1, "c": 2, "d": -1},
    {"a": 0, "b": 1, "c": 2, "d": True},
])
def test_invalid_assignments_are_rejected(assignment):
    with pytest.raises(ValueError):
        score_assignment(graph(), 4, assignment)


@pytest.mark.parametrize("bad_graph", [
    Graph((LiveRange("a", (1,)), LiveRange("a", (2,))), (), ()),
    Graph((LiveRange("a", (-1,)),), (), ()),
    Graph((LiveRange("a", (True,)),), (), ()),
    Graph((LiveRange("a", (1,)),), (("a", "missing"),), ()),
    Graph((LiveRange("a", (1,)),), (("a", "a"),), ()),
    Graph((LiveRange("a", (1,)), LiveRange("b", (1,))), (("a", "b"), ("b", "a")), ()),
    Graph((LiveRange("a", (1,)),), (), (Move("a", "missing", 1),)),
    Graph((LiveRange("a", (1,)),), (), (Move("a", "a", 1),)),
    Graph((LiveRange("a", (1,)), LiveRange("b", (1,))), (), (Move("a", "b", -1),)),
    Graph((LiveRange("a", (1,)), LiveRange("b", (1,))), (), (Move("a", "b", 1), Move("b", "a", 2))),
])
def test_inconsistent_graphs_rejected_by_both_entry_points(bad_graph):
    with pytest.raises(ValueError):
        score_assignment(bad_graph, 4, {})
    with pytest.raises(ValueError):
        greedy_assignment(bad_graph, 4)


@pytest.mark.parametrize("k", [0, 3, 5, 13, True])
def test_unsupported_register_counts_rejected(k):
    with pytest.raises(ValueError):
        greedy_assignment(graph(), k)
    with pytest.raises(ValueError):
        score_assignment(graph(), k, {})


def test_rejection_does_not_change_inputs():
    g = graph()
    assignment = {"a": 0, "b": 0, "c": 1, "d": None}
    original = assignment.copy()
    with pytest.raises(ValueError):
        score_assignment(g, 4, assignment)
    assert assignment == original
    assert g == graph()


def test_graph_size_bounds():
    from libreevolve.problems.benchmarks.register_allocation import MAX_ACCESSES, MAX_RANGES

    at_limit = Graph(tuple(LiveRange(str(i), ()) for i in range(MAX_RANGES)), (), ())
    assert len(greedy_assignment(at_limit, 4)) == MAX_RANGES
    too_many = Graph(at_limit.ranges + (LiveRange("extra", ()),), (), ())
    with pytest.raises(ValueError):
        greedy_assignment(too_many, 4)
    assert score_assignment(Graph((LiveRange("a", (1,) * MAX_ACCESSES),), (), ()), 4,
                            {"a": None}).spill_cost == MAX_ACCESSES
    with pytest.raises(ValueError):
        greedy_assignment(Graph((LiveRange("a", (1,) * (MAX_ACCESSES + 1)),), (), ()), 4)
