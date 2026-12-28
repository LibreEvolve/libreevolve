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
