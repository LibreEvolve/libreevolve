"""Independent small-graph oracles for graceful-labeling symmetries."""

from collections import Counter
from itertools import permutations, product

import pytest

from libreevolve.problems.examples.graceful_labeling import validate


PATH = {"vertices": 4, "edges": [[0, 1], [1, 2], [2, 3]]}
STAR = {"vertices": 4, "edges": [[0, 1], [0, 2], [0, 3]]}


def weight_histogram(graph, labels):
    """Count differences directly, without the evaluator's distinct-weight set."""
    return Counter(abs(labels[u] - labels[v]) for u, v in graph["edges"])


def relabel(graph, labels, permutation):
    """Map each old vertex to its new index, carrying its label with it."""
    new_labels = [0] * len(labels)
    for old, new in enumerate(permutation):
        new_labels[new] = labels[old]
    return {
        "vertices": graph["vertices"],
        "edges": [[permutation[u], permutation[v]] for u, v in graph["edges"]],
    }, new_labels


@pytest.mark.parametrize(
    ("graph", "labels", "histogram", "reason", "distinct", "valid", "exact"),
    [
        (PATH, [0, 3, 1, 2], {1: 1, 2: 1, 3: 1}, None, 3, True, 1),
        (PATH, [0, 1, 3, 2], {1: 2, 2: 1}, "duplicate_edge_difference", 2, True, 0),
        (PATH, [0, 1, 2, 3], {1: 3}, "duplicate_edge_difference", 1, True, 0),
        (STAR, [2, 0, 1, 3], {1: 2, 2: 1}, "duplicate_edge_difference", 2, True, 0),
        (STAR, [0, 3, 1, 2], {1: 1, 2: 1, 3: 1}, None, 3, True, 1),
        (PATH, [0, 1, 1, 3], {0: 1, 1: 1, 2: 1}, "duplicate_vertex_label", 0, False, 0),
    ],
    ids=["path-exact", "path-partial", "path-repeated", "star-partial", "star-exact", "invalid"],
)
def test_symmetries_preserve_independent_verdict(
    graph, labels, histogram, reason, distinct, valid, exact
):
    assert weight_histogram(graph, labels) == histogram
    for permutation in permutations(range(graph["vertices"])):
        permuted_graph, permuted_labels = relabel(graph, labels, permutation)
        for reverse_edges, reorder_edges, complement in product((False, True), repeat=3):
            edges = [edge[::-1] if reverse_edges else edge[:] for edge in permuted_graph["edges"]]
            if reorder_edges:
                edges.reverse()
            transformed_graph = {"vertices": graph["vertices"], "edges": edges}
            transformed_labels = (
                [len(edges) - label for label in permuted_labels]
                if complement
                else permuted_labels[:]
            )
            assert weight_histogram(transformed_graph, transformed_labels) == histogram
            assert validate.check_labeling(transformed_graph, transformed_labels) == (reason, distinct)
            score = validate.score_labelings([transformed_graph], [transformed_labels])
            assert score["is_valid"] is valid
            assert score["exact_graceful"] == exact
            assert score["distinct_weight_fraction"] == pytest.approx(distinct / len(edges))
            assert score["outputs"]["reason"] == reason
            assert score["outputs"]["failures"] == (
                [] if reason is None else [{"case": 0, "reason": reason}]
            )


def test_case_order_moves_outputs_and_failure_identity_together():
    cases = [PATH, STAR, {"vertices": 3, "edges": [[0, 1], [1, 2]]}]
    outputs = [[0, 1, 3, 2], [0, 1, 1, 3], [0, 2, 1]]
    expected_failures = {0: "duplicate_edge_difference", 1: "duplicate_vertex_label"}
    expected_fraction = (2 / 3 + 0 / 3 + 2 / 2) / 3
    for order in permutations(range(len(cases))):
        score = validate.score_labelings([cases[i] for i in order], [outputs[i] for i in order])
        failures_by_identity = {
            order[failure["case"]]: failure["reason"] for failure in score["outputs"]["failures"]
        }
        assert failures_by_identity == expected_failures
        first_failure = next(i for i in order if i in expected_failures)
        assert score["outputs"]["reason"] == expected_failures[first_failure]
        assert score["is_valid"] is False
        assert score["exact_graceful"] == 0
        assert score["distinct_weight_fraction"] == pytest.approx(expected_fraction)


def test_misaligned_vertex_permutation_changes_verdict():
    labels = [0, 3, 1, 2]
    graph, aligned = relabel(PATH, labels, (1, 0, 2, 3))
    assert weight_histogram(graph, aligned) == {1: 1, 2: 1, 3: 1}
    assert weight_histogram(graph, labels) == {1: 2, 3: 1}
    assert validate.check_labeling(graph, aligned) == (None, 3)
    assert validate.check_labeling(graph, labels) == ("duplicate_edge_difference", 2)
    aligned_score = validate.score_labelings([graph], [aligned])
    misaligned_score = validate.score_labelings([graph], [labels])
    assert aligned_score["is_valid"] is misaligned_score["is_valid"] is True
    assert aligned_score["exact_graceful"] == 1
    assert misaligned_score["exact_graceful"] == 0
    assert aligned_score["distinct_weight_fraction"] == 1.0
    assert misaligned_score["distinct_weight_fraction"] == pytest.approx(2 / 3)
