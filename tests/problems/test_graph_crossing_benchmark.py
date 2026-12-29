import json
from fractions import Fraction
from itertools import combinations, permutations, product
from pathlib import Path

import pytest
from click.testing import CliRunner

from libreevolve.cli import cli
from libreevolve.cli_benchmarks import scaffold_problem
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.benchmarks.graph_crossing import (
    count_layered_crossings,
    count_straight_line_crossings,
)
from libreevolve.problems.examples.graph_crossing_number import validate
from libreevolve.problems.examples.graph_crossing_number.initial_programs.seed import solve
from libreevolve.problems.loader import load_problem


def test_roadmap_preserves_standalone_benchmark_descriptions():
    roadmap = (Path(__file__).resolve().parents[2] / 'docs' / 'roadmap.md').read_text(encoding='utf-8')
    benchmarks = roadmap.split('### 7. Math & Systems Benchmarks', 1)[1].split('### 8.', 1)[0]
    text = ' '.join(benchmarks.split())
    assert 'Exact graph crossing utilities count adjacent-layer inversions' in text
    assert 'models do not establish graph crossing-number optima' in text
    inventory = roadmap.split('Bundled example tasks:', 1)[1].split('\n- ', 1)[0]
    assert '`graph_crossing_number`' in inventory
    assert '`graph_crossing_number` task minimizes total straight-line crossings' in text
    assert 'offline three-tier storage simulator scores caller-supplied synthetic traces' in text
    assert 'it is not a registered example or a measurement of real devices' in text
    assert "exact rational 2D star-discrepancy utility supports up to 64 points" in text
    assert "a runnable low-discrepancy example is not yet bundled" in text
    assert 'standalone cache-policy simulator supports set-associative traces' in text
    assert 'reference LRU policy. A runnable cache benchmark is still planned' in text
    assert 'standalone binary codebook verifier checks exact Hamming distances' in text
    assert 'optional constant weight; it is not a runnable benchmark example' in text
    assert 'standalone integer van der Waerden coloring verifier' in text
    assert 'it does not provide a registered benchmark or search' in text


def test_layered_permutations_against_brute_force():
    edges = [(0, 3), (0, 4), (1, 3), (1, 5), (2, 4), (2, 5)]
    for ordering in permutations((3, 4, 5)):
        positions = {vertex: i for i, vertex in enumerate(ordering)}
        expected = sum(
            (a - c) * (positions[b] - positions[d]) < 0
            for (a, b), (c, d) in combinations(edges, 2)
        )
        assert count_layered_crossings([(0, 1, 2), ordering], edges) == expected


def test_layers_shared_endpoints_and_independent_gaps():
    layers = [[0, 1], [2, 3], [4, 5]]
    edges = [(0, 3), (0, 2), (1, 2), (2, 5), (3, 4)]
    assert count_layered_crossings(layers, edges) == 2
    assert count_layered_crossings(layers, [(3, 0), (2, 1)]) == 1


@pytest.mark.parametrize('layers,edges', [
    ([[0], [1]], [(0, 2)]),
    ([[0], [1], [2]], [(0, 2)]),
    ([[0, 0], [1]], [(0, 1)]),
    ([[0, 1]], [(0, 1)]),
    ([[0], [1]], [(0, 1), (1, 0)]),
])
def test_invalid_layered_inputs(layers, edges):
    with pytest.raises(ValueError):
        count_layered_crossings(layers, edges)


@pytest.mark.parametrize('points,edges,expected', [
    ([(5, 0), (9, -8), (9, 7), (-7, -9), (8, -1), (11, -3)], list(product(range(3), range(3, 6))), 1),
    ([(11, -1), (-8, -12), (-7, 3), (-2, 0), (3, -2)], list(combinations(range(5), 2)), 1),
    ([(2, 4), (8, -4), (12, -3), (-7, 10), (5, 9), (-5, -8), (5, 10), (-8, -11)], list(product(range(4), range(4, 8))), 4),
])
def test_explicit_complete_graph_drawings(points, edges, expected):
    assert count_straight_line_crossings(dict(enumerate(points)), edges) == expected


def test_rational_and_shared_endpoints():
    points = {'a': (0, 0), 'b': (1, 1), 'c': (0, Fraction(1, 2)), 'd': (1, Fraction(1, 2)), 'e': (2, 2)}
    assert count_straight_line_crossings(points, [('a', 'b'), ('c', 'd')]) == 1
    assert count_straight_line_crossings({'a': (0, 0), 'b': (1, 1), 'c': (0, 1)}, [('a', 'b'), ('a', 'c')]) == 0


@pytest.mark.parametrize('points,edges', [
    ({0: (0, 0)}, [(0, 1)]),
    ({0: (0, 0), 1: (0, 0)}, []),
    ({0: (0, 0), 1: (2, 0), 2: (1, 0)}, [(0, 1)]),
    ({0: (0, 0), 1: (2, 0), 2: (1, 0), 3: (3, 0)}, [(0, 1), (2, 3)]),
    ({0: (0, 0), 1: (1, 0)}, [(0, 1), (1, 0)]),
    ({0: (0.0, 0), 1: (1, 1)}, [(0, 1)]),
    ({0: (0, 0)}, [(0, 0)]),
])
def test_invalid_straight_line_drawings(points, edges):
    with pytest.raises(ValueError):
        count_straight_line_crossings(points, edges)


def test_collinear_edges_meeting_only_at_shared_endpoint_are_valid():
    points = {0: (-1, 0), 1: (0, 0), 2: (1, 0)}
    assert count_straight_line_crossings(points, [(0, 1), (1, 2)]) == 0


def test_crossings_count_edge_pairs_at_a_common_interior_point():
    points = {0: (-1, 0), 1: (1, 0), 2: (0, -1), 3: (0, 1), 4: (-1, -1), 5: (1, 1)}
    assert count_straight_line_crossings(points, [(0, 1), (2, 3), (4, 5)]) == 3


def test_same_edges_have_different_layered_and_straight_line_counts():
    edges = [(0, 3), (1, 2)]
    assert count_layered_crossings([[0, 1], [2, 3]], edges) == 1
    assert count_straight_line_crossings({0: (0, 0), 1: (0, 1), 2: (1, 1), 3: (1, 0)}, edges) == 0


def test_rational_crossing_below_float_resolution():
    delta = Fraction(1, 10**100)
    points = {0: (0, 1), 1: (2, 1), 2: (1, 1 - delta), 3: (1, 1 + delta)}
    assert count_straight_line_crossings(points, [(0, 1), (2, 3)]) == 1


def test_public_graphs_and_seed_drawings():
    cases = validate.reference_cases("")
    assert cases == ["K5,5", "K6,6", "Q3", "Q4"]
    for name, n in (("K5,5", 5), ("K6,6", 6)):
        assert validate.graph_edges(name) == list(product(range(n), range(n, 2 * n)))
    for name, dimension in (("Q3", 3), ("Q4", 4)):
        edges = validate.graph_edges(name)
        assert len(edges) == dimension * 2 ** (dimension - 1)
        assert set(edges) == {
            (v, v + (1 << bit))
            for v in range(2**dimension)
            for bit in range(dimension)
            if not v & (1 << bit)
        }
    drawings = [solve(name) for name in cases]
    verdict = validate.reference_score("", cases, drawings)
    assert verdict["is_valid"], verdict
    assert verdict["crossings"] == {"K5,5": 16, "K6,6": 36, "Q3": 0, "Q4": 16}
    assert verdict["total_crossings"] == 68
    assert verdict["score"] == 1 / 69
    assert verdict["bipartite_targets_met"] == 2

    # Convex position with consecutive parts crosses once per choice of two
    # vertices from each part. A worse valid drawing must still be scoreable.
    drawings[0] = [(i, i * i) for i in range(10)]
    worse = validate.reference_score("", cases, drawings)
    assert worse["is_valid"]
    assert worse["crossings"]["K5,5"] == 100
    assert worse["bipartite_targets_met"] == 1
    assert 0 < worse["score"] < verdict["score"]


@pytest.mark.parametrize("drawing,reason", [
    ([], "wrong_vertex_count"),
    ([(0, 0)] * 16, "vertices must have distinct coordinates"),
    ([(i, 0) for i in range(16)], "vertex lies in an unrelated edge interior"),
    ([(1,)] * 16, "malformed_point"),
    ([(True, 0)] * 16, "invalid_coordinate"),
    ([(0.5, 1)] * 16, "invalid_coordinate"),
    ([(1_000_001, 0)] * 16, "invalid_coordinate"),
    ([(-1_000_001, 0)] * 16, "invalid_coordinate"),
])
def test_one_bad_drawing_rejects_whole_submission(drawing, reason):
    cases = validate.reference_cases("")
    drawings = [solve(name) for name in cases[:-1]] + [drawing]
    verdict = validate.reference_score("", cases, drawings)
    assert not verdict["is_valid"]
    assert verdict["case"] == "Q4" and verdict["reason"] == reason
    assert verdict["score"] == verdict["bipartite_targets_met"] == 0


def test_reference_requires_all_four_public_drawings_in_order():
    cases = validate.reference_cases("")
    drawings = [solve(name) for name in cases]
    for names, outputs in (([], []), (cases[::-1], drawings[::-1]), (cases, drawings[:-1])):
        assert not validate.reference_score("", names, outputs)["is_valid"]


@pytest.mark.parametrize("source,reason", [
    ("def solve(:", "candidate_load_failed"),
    ("crossing_score = 1", "missing_solve"),
    ("def solve(name): raise ValueError", "candidate_raised"),
])
def test_bad_candidate_has_no_score(source, reason):
    result = validate.evaluate(source)
    assert not result["is_valid"] and result["crossing_score"] == 0
    assert result["outputs"]["reason"] == reason


def test_scaffold_and_reference_cli_agree_on_seed(tmp_path):
    scaffold = tmp_path / "drawing"
    assert scaffold_problem("graph_crossing_number", scaffold).seed_count == 1
    seed = scaffold / "initial_programs" / "seed.py"
    result = CascadeEvaluator(load_problem(scaffold)).evaluate(seed.read_text(encoding="utf-8"), None)
    assert result.is_valid, result.error
    assert result.metrics["bipartite_targets_met"] == 2
    runner = CliRunner()
    command = ["benchmark", "verify", "graph_crossing_number", "--candidate", str(seed), "--json"]
    checked = runner.invoke(cli, command)
    assert checked.exit_code == 0, checked.output
    receipt = json.loads(checked.output)
    assert receipt["accepted"] and receipt["validity"]["case_count"] == 4
    assert receipt["quality"]["observed"] == result.metrics["crossing_score"] == 1 / 69

    seed.write_text("def solve(name): return [(0, 0)] * 10\n", encoding="utf-8")
    rejected = runner.invoke(cli, command)
    assert rejected.exit_code != 0
    assert json.loads(rejected.output)["accepted"] is False
