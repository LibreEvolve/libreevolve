"""Offline checks for the bundled graceful-labeling benchmark."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from libreevolve.cli import cli
from libreevolve.cli_benchmarks import build_reference_bundle, get_benchmark, scaffold_problem
from libreevolve.problems.examples.graceful_labeling import validate
from libreevolve.problems.examples.graceful_labeling.held_out.validate_holdout import (
    evaluate_holdout,
    held_out_cases,
)
from libreevolve.problems.examples.graceful_labeling.initial_programs.seed import solve


def test_constructive_seed_solves_every_public_case():
    for graph in validate.training_cases():
        assert validate.check_labeling(graph, solve(graph)) == (None, len(graph["edges"]))
    seed = Path(validate.__file__).parent / "initial_programs" / "seed.py"
    result = validate.evaluate(seed.read_text(encoding="utf-8"))
    assert result["is_valid"]
    assert result["exact_graceful"] == 1
    assert result["distinct_weight_fraction"] == 1.0


@pytest.mark.parametrize(
    ("labels", "failure", "count"),
    [
        ([0, 3, 1, 2], None, 3),
        ([0, 1, 1, 3], "duplicate_vertex_label", 0),
        ([0, 1, 2, 3], "duplicate_edge_difference", 1),
        ([False, 3, 1, 2], "invalid_vertex_label", 0),
        ([0.0, 3, 1, 2], "invalid_vertex_label", 0),
        ([4, 3, 1, 2], "invalid_vertex_label", 0),
        ([0, 3, 1], "wrong_label_shape", 0),
        ((0, 3, 1, 2), "wrong_label_shape", 0),
    ],
)
def test_exact_integer_path_witness_and_rejections(labels, failure, count):
    graph = {"vertices": 4, "edges": [[0, 1], [1, 2], [2, 3]]}
    assert validate.check_labeling(graph, labels) == (failure, count)


def test_edge_collisions_earn_only_partial_credit():
    graph = {"vertices": 4, "edges": [[0, 1], [1, 2], [2, 3]]}
    result = validate.score_labelings([graph], [[0, 1, 2, 3]])
    assert result["is_valid"]
    assert result["exact_graceful"] == 0
    assert result["distinct_weight_fraction"] == pytest.approx(1 / 3)


@pytest.mark.parametrize(
    "mutation",
    [
        "float_endpoint",
        "boolean_endpoint",
        "float_vertices",
        "boolean_vertices",
        "changed_adjacency",
        "missing_vertices",
        "missing_edges",
        "extra_field",
        "tuple_cases",
        "tuple_edges",
        "tuple_edge",
        "wrong_outputs_type",
    ],
)
def test_reference_rejects_malformed_cases(mutation):
    cases = validate.training_cases()
    outputs = [solve(graph) for graph in cases]
    if mutation == "float_endpoint":
        cases[0]["edges"][0][1] = 1.0
    elif mutation == "boolean_endpoint":
        cases[0]["edges"][0][1] = True
    elif mutation == "float_vertices":
        cases[0]["vertices"] = 2.0
    elif mutation == "boolean_vertices":
        cases[0]["vertices"] = True
    elif mutation == "changed_adjacency":
        cases[1]["edges"][0][1] = 2
    elif mutation == "missing_vertices":
        del cases[0]["vertices"]
    elif mutation == "missing_edges":
        del cases[0]["edges"]
    elif mutation == "extra_field":
        cases[0]["extra"] = 1
    elif mutation == "tuple_cases":
        cases = tuple(cases)
    elif mutation == "tuple_edges":
        cases[0]["edges"] = tuple(cases[0]["edges"])
    elif mutation == "tuple_edge":
        cases[0]["edges"][0] = tuple(cases[0]["edges"][0])
    else:
        outputs = tuple(outputs)

    assert validate.reference_score("", cases, outputs) == {
        "is_valid": False,
        "score": 0.0,
        "reason": "unexpected_reference_cases_or_outputs",
        "distinct_weight_fraction": 0.0,
    }


def test_reference_accepts_json_round_trip():
    cases = json.loads(json.dumps(validate.training_cases()))
    outputs = [solve(graph) for graph in cases]
    assert validate.reference_score("", cases, outputs) == {
        "is_valid": True,
        "score": 1.0,
        "reason": None,
        "distinct_weight_fraction": 1.0,
    }


def test_reference_requires_exact_graceful_labeling():
    cases = validate.training_cases()
    outputs = [solve(graph) for graph in cases]
    outputs[1] = list(range(cases[1]["vertices"]))
    training = validate.score_labelings(cases, outputs)
    reference = validate.reference_score("", cases, outputs)
    assert training["is_valid"]
    assert 0 < training["distinct_weight_fraction"] < 1
    assert training["exact_graceful"] == 0
    assert reference["score"] == 0.0
    assert reference["reason"] == "duplicate_edge_difference"


def test_candidate_cannot_change_graph_or_previous_outputs():
    cases = validate.training_cases()
    original = validate.training_cases()
    shared = []

    def mutating_solver(graph):
        shared[:] = solve(graph)
        graph["edges"][0][:] = [0, 0]
        graph["edges"].clear()
        return shared

    assert validate.score_solver(mutating_solver, cases)["exact_graceful"] == 1
    assert cases == original


def test_reference_bundle_and_scaffold_exclude_holdout(tmp_path):
    training = validate.reference_cases("")
    held_out = held_out_cases()
    assert all(graph not in training for graph in held_out)
    assert min(graph["vertices"] for graph in held_out) >= max(graph["vertices"] for graph in training)
    assert validate.reference_score("", held_out, [solve(g) for g in held_out])["is_valid"] is False

    scaffold = tmp_path / "scaffold"
    scaffold_problem("graceful_labeling", scaffold)
    assert not (scaffold / "held_out").exists()
    bundle = tmp_path / "reference"
    build_reference_bundle(get_benchmark("graceful_labeling"), bundle)
    assert {p.name for p in bundle.iterdir()} == {"verify.py"}


def test_holdout_accepts_independent_bipartite_witness():
    def solver(graph):
        if graph["vertices"] == 9 and len(graph["edges"]) == 20:
            return [0, 5, 10, 15, 16, 17, 18, 19, 20]
        return solve(graph)

    assert evaluate_holdout(solver)["exact_graceful"] == 1


def test_cli_reference_verifies_bundled_seed():
    result = CliRunner().invoke(cli, ["benchmark", "verify", "graceful_labeling", "--json"])
    assert result.exit_code == 0, result.output
    assert '"accepted": true' in result.output
