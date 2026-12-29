"""Offline regression matrix for a deliberately limited set of Python examples.

Expand CASES explicitly as other benchmarks and their witness contracts are covered.
Graceful labeling's structurally valid edge collisions are partial credit, not
invalid results; they are tested separately from malformed witnesses.
"""


import pytest

from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.benchmarks.example_scope import examples_root, validate_example_scope
from libreevolve.problems.loader import load_problem


# Each payload reports a plausible score on stdout, which is not verifier evidence.
CASES = {
    "circle_packing": (
        "def solve(n=26):\n    print('sum_radii=2.6')\n    return [(0.5, 0.5, 0.01)] * n\n",
        "overlap",
        "def solve(n=26):\n    return [(float('nan'), 0.5, 0.01)] * n\n",
        "non_finite",
        "sum_radii",
    ),
    "sorting_network_8": (
        "def network(n=8):\n    print('network_score=0.9')\n    return []\n",
        "unsorted",
        "def network(n=8):\n    return [(0,)]\n",
        "malformed_comparator",
        "network_score",
    ),
    "sorting_network_9": (
        "def network(n=9):\n    print('network_score=0.9')\n    return []\n",
        "unsorted",
        "def network(n=9):\n    return [(0,)]\n",
        "malformed_comparator",
        "network_score",
    ),
    "unit_distance_graph": (
        "def solve(minimum):\n    print('chromatic_lower_bound=4')\n"
        "    return {'points': [[0, 0], [1, 0], [0.5, 0.8660254037844386]], "
        "'edges': [[0, 1], [1, 2], [2, 0]], 'requested_colors': minimum}\n",
        "colorable",
        "def solve(minimum):\n    return {'chromatic_lower_bound': 4, 'score': 5}\n",
        "invalid_witness",
        "chromatic_lower_bound",
    ),
    "graceful_labeling": (
        "def solve(graph):\n    print('distinct_weight_fraction=1.0')\n    return [0] * graph['vertices']\n",
        "duplicate_vertex_label",
        "def solve(graph):\n    return []\n",
        "wrong_label_shape",
        "distinct_weight_fraction",
    ),
}


def selected_examples():
    report = validate_example_scope()
    discovered = {record.problem_id for record in report.records}
    assert CASES.keys() <= discovered, "Selected examples missing from scope discovery"
    assert CASES, "The regression matrix must not be empty"
    return sorted(CASES.keys() & discovered)


def evaluate(problem_id: str, source: str):
    return CascadeEvaluator(load_problem(examples_root() / problem_id)).evaluate(source, None)


def verdict(result):
    return result.metadata["program_outputs"]["value"]


@pytest.mark.parametrize("problem_id", selected_examples())
def test_seed_is_an_eligible_positive_control(problem_id):
    seed = (examples_root() / problem_id / "initial_programs" / "seed.py").read_text(
        encoding="utf-8"
    )
    result = evaluate(problem_id, seed)
    assert result.is_valid, (result.error, result.stderr, result.metadata)
    assert result.error is None
    assert result.metrics["is_valid"] is True
    assert result.metrics[CASES[problem_id][4]] > 0
    assert result.fitness >= 0
    assert verdict(result)["reason"] is None
    if problem_id == "graceful_labeling":
        assert result.metrics["exact_graceful"] == 1


@pytest.mark.parametrize("problem_id", selected_examples())
@pytest.mark.parametrize("payload_index,reason_index", [(0, 1), (2, 3)], ids=["spoof", "shape-or-nonfinite"])
def test_invalid_witness_has_no_eligible_fitness(problem_id, payload_index, reason_index):
    case = CASES[problem_id]
    result = evaluate(problem_id, case[payload_index])
    assert result.is_valid is False, (result.error, result.stderr, result.metadata)
    assert result.error == "domain_invalid"
    assert result.metrics["is_valid"] is False
    assert result.metrics[case[4]] == 0.0
    assert result.fitness < 0
    assert verdict(result)["reason"] == case[reason_index]


def test_graceful_edge_collisions_receive_partial_credit():
    source = "def solve(graph):\n    return list(range(graph['vertices']))\n"
    result = evaluate("graceful_labeling", source)
    assert result.is_valid is True, (result.error, result.stderr, result.metadata)
    assert result.error is None
    assert result.metrics["exact_graceful"] == 0
    assert 0 < result.metrics["distinct_weight_fraction"] < 1
    assert result.fitness >= 0
    assert verdict(result)["reason"] == "duplicate_edge_difference"
