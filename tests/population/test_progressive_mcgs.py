import math

import pytest

from libreevolve.population.mcgs import MCGSGraph, entropy_exploration


def diamond():
    graph = MCGSGraph()
    for node in ("root", "left", "right", "shared"):
        graph.add_node(node)
    for source, target in (("root", "left"), ("root", "right"),
                           ("left", "shared"), ("right", "shared")):
        graph.add_expansion(source, target)
    graph.add_reference("left", "right", origin="sampled inspiration")
    return graph


def test_diamond_provenance_and_selected_path_updates():
    graph = diamond()
    assert {(edge.source, edge.kind, edge.origin) for edge in graph.incoming("right")} == {
        ("root", "expansion", None), ("left", "reference", "sampled inspiration")
    }
    assert {edge.source for edge in graph.incoming("shared")} == {"left", "right"}
    graph.backpropagate(["root", "left", "shared"], 0.8)
    graph.backpropagate(["root", "right", "shared"], 0.2)
    assert graph.stats("root").visits == 2
    assert graph.stats("root").mean_reward == pytest.approx(0.5)
    assert graph.stats("shared").visits == 2
    assert graph.stats("left").mean_reward == pytest.approx(0.8)
    assert graph.stats("right").mean_reward == pytest.approx(0.2)


def test_bare_string_path_is_rejected_without_crediting_substrings():
    graph = MCGSGraph()
    for node in ("a", "b", "ab"):
        graph.add_node(node)
    graph.add_expansion("a", "b")
    before = {node: graph.stats(node) for node in ("a", "b", "ab")}

    with pytest.raises(ValueError):
        graph.backpropagate("ab", 0.7)

    assert {node: graph.stats(node) for node in before} == before
    graph.backpropagate(["ab"], 0.7)
    assert graph.stats("ab").visits == 1
    assert graph.stats("ab").total_reward == pytest.approx(0.7)
    assert graph.stats("a") == before["a"]
    assert graph.stats("b") == before["b"]


def test_backpropagate_uses_one_path_snapshot():
    class ChangingPath:
        traversals = 0

        def __len__(self):
            return 3

        def __iter__(self):
            self.traversals += 1
            path = ("root", "left", "shared") if self.traversals == 1 else ("root", "right", "shared")
            return iter(path)

    graph = diamond()
    path = ChangingPath()

    graph.backpropagate(path, 0.6)

    assert path.traversals == 1
    assert graph.stats("root").visits == 1
    assert graph.stats("left").visits == 1
    assert graph.stats("right").visits == 0
    assert graph.stats("shared").visits == 1


def test_reference_only_middle_hop_rejection_preserves_graph_state():
    graph = diamond()
    before_edges = graph.edges
    before_incoming = {node: graph.incoming(node) for node in ("root", "left", "right", "shared")}
    before_stats = {node: graph.stats(node) for node in before_incoming}
    before_selection = graph.select_child("root", 0, 10)

    with pytest.raises(ValueError):
        graph.backpropagate(["root", "left", "right", "shared"], 0.9)

    assert graph.edges == before_edges
    assert {node: graph.incoming(node) for node in before_incoming} == before_incoming
    assert {node: graph.stats(node) for node in before_stats} == before_stats
    assert graph.select_child("root", 0, 10) == before_selection


@pytest.mark.parametrize("source,target,kind", [
    ("shared", "root", "reference"), ("shared", "root", "expansion"),
    ("left", "left", "reference"), ("missing", "left", "reference"),
    ("left", "missing", "expansion"), ("root", "left", "expansion"),
])
def test_rejected_edges_leave_graph_unchanged(source, target, kind):
    graph = diamond()
    before = graph.edges
    with pytest.raises(ValueError):
        if kind == "reference":
            graph.add_reference(source, target, origin="test")
        else:
            graph.add_expansion(source, target)
    assert graph.edges == before


def test_selection_unvisited_ties_and_budget():
    graph = MCGSGraph()
    for node in ("root", "b", "a"):
        graph.add_node(node)
    graph.add_expansion("root", "b")
    graph.add_expansion("root", "a")
    assert graph.select_child("root", 0, 10) == "a"
    graph.backpropagate(["root", "a"], 1.0)
    assert graph.select_child("root", 10, 10) == "b"
    graph.backpropagate(["root", "b"], 0.8)
    for _ in range(20):
        graph.backpropagate(["root", "a"], 1.0)
    assert graph.select_child("root", 0, 10) == "b"
    assert graph.select_child("root", 10, 10) == "a"
    assert entropy_exploration(0, 10) == pytest.approx(1)
    assert entropy_exploration(5, 10) == pytest.approx(-(0.25 * math.log2(0.25) + 0.75 * math.log2(0.75)))
    assert entropy_exploration(10, 10) == 0


@pytest.mark.parametrize("path,reward", [
    (["root", "left", "root"], 0.5), (["root", "shared"], 0.5),
    (["root", "missing"], 0.5), ([], 0.5), (["root"], float("nan")),
    (["root"], float("inf")), (["root"], -0.1), (["root"], 1.1),
])
def test_bad_updates_are_atomic(path, reward):
    graph = diamond()
    before = {node: graph.stats(node) for node in ("root", "left", "right", "shared")}
    with pytest.raises(ValueError):
        graph.backpropagate(path, reward)
    assert {node: graph.stats(node) for node in before} == before


def test_invalid_schedule_and_leaf():
    graph = MCGSGraph()
    graph.add_node("root")
    assert graph.select_child("root", 0, 1) is None
    for spent, budget in ((-1, 10), (11, 10), (0, 0), (float("nan"), 1)):
        with pytest.raises(ValueError):
            entropy_exploration(spent, budget)
