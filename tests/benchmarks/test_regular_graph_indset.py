"""Offline checks for regular graph independent-set verification."""

from fractions import Fraction
from itertools import combinations
import json

from click.testing import CliRunner
import pytest

from libreevolve import cli_benchmarks as bench
from libreevolve.cli import cli
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.problems.benchmarks.regular_graph_indset import (
    EXACT_SIZE_CUTOFF,
    verify_regular_graph,
)
from libreevolve.problems.examples.regular_graph_indset import validate
from libreevolve.problems.examples.regular_graph_indset.initial_programs.seed import solve


def prism(m):
    return [[(i // m) * m + (i + 1) % m,
             (i // m) * m + (i - 1) % m, (i + m) % (2 * m)]
            for i in range(2 * m)]


def test_petersen_against_brute_force():
    graph = [[1, 4, 5], [0, 2, 6], [1, 3, 7], [2, 4, 8], [0, 3, 9],
             [0, 7, 8], [1, 8, 9], [2, 5, 9], [3, 5, 6], [4, 6, 7]]
    alpha = max(len(s) for k in range(11) for s in combinations(range(10), k)
                if all(v not in graph[u] for u, v in combinations(s, 2)))
    result = verify_regular_graph(graph, 3, min_girth=5)
    assert result.fraction == Fraction(alpha, 10) == Fraction(2, 5)
    assert result.kind == "exact"
    assert result.girth == 5


def test_four_regular_and_girth():
    graph = [[j for j in range(6) if j != i and j != (i + 3) % 6] for i in range(6)]
    result = verify_regular_graph(graph, 4, min_girth=3)
    assert result.fraction == Fraction(1, 3)
    assert result.girth == 3
    with pytest.raises(ValueError, match="girth"):
        verify_regular_graph(graph, 4, min_girth=4)


@pytest.mark.parametrize("change, message", [
    (lambda g: g[0].pop(), "degree"),
    (lambda g: g[0].__setitem__(0, g[0][1]), "repeated"),
    (lambda g: g[0].__setitem__(0, 0), "loop"),
    (lambda g: g[0].__setitem__(0, len(g)), "range"),
    (lambda g: g[0].__setitem__(0, 2), "symmetry"),
])
def test_invalid_graphs(change, message):
    graph = prism(4)
    change(graph)
    with pytest.raises(ValueError, match=message):
        verify_regular_graph(graph, 3)


def test_triangle_and_invalid_witness():
    with pytest.raises(ValueError, match="girth"):
        verify_regular_graph(prism(3), 3, min_girth=4)
    with pytest.raises(ValueError, match="adjacent"):
        verify_regular_graph(prism(4), 3, witness=[0, 1])
    for witness in ([0, 0], [-1], [True], [8]):
        with pytest.raises(ValueError, match="witness"):
            verify_regular_graph(prism(4), 3, witness=witness)


def test_cutoff_and_maximum_size():
    assert EXACT_SIZE_CUTOFF % 2 == 0
    assert verify_regular_graph(prism(EXACT_SIZE_CUTOFF // 2), 3).kind == "exact"
    graph = prism(EXACT_SIZE_CUTOFF // 2 + 1)
    with pytest.raises(ValueError, match="witness"):
        verify_regular_graph(graph, 3)
    result = verify_regular_graph(graph, 3, witness=[0, 2])
    assert result.kind == "lower_bound" and result.fraction == Fraction(2, len(graph))
    assert verify_regular_graph(prism(32), 3, witness=[]).fraction == 0
    with pytest.raises(ValueError, match="64"):
        verify_regular_graph(prism(33), 3, witness=[])


class _LengthReportingList(list):
    def __init__(self, items, reported_length):
        super().__init__(items)
        self.reported_length = reported_length

    def __len__(self):
        return self.reported_length


class _SinglePassRow(list):
    iterated = False

    def __iter__(self):
        assert not self.iterated, "neighbor validation and graph construction must share a row"
        self.iterated = True
        return super().__iter__()


_K4 = ((1, 2, 3), (0, 2, 3), (0, 1, 3), (0, 1, 2))


@pytest.mark.parametrize(
    "graph, error",
    [
        pytest.param([list(row) for row in _K4], None, id="plain-lists"),
        pytest.param(_K4, None, id="plain-tuples"),
        pytest.param(_LengthReportingList(_K4, 5), None, id="outer-length"),
        pytest.param(
            _LengthReportingList(_K4, EXACT_SIZE_CUTOFF + 1),
            None,
            id="outer-length-above-exact-cutoff",
        ),
        pytest.param(
            [_LengthReportingList(_K4[0], 2), *_K4[1:]], None, id="row-length"
        ),
        pytest.param([_SinglePassRow(_K4[0]), *_K4[1:]], None, id="one-pass-row"),
        pytest.param(
            _LengthReportingList(_K4[:-1], 4),
            "neighbor out of range at vertex 0",
            id="missing-row",
        ),
        pytest.param(
            [_LengthReportingList(_K4[0][:-1], 3), *_K4[1:]],
            "degree mismatch at vertex 0",
            id="missing-neighbor",
        ),
        pytest.param(
            _LengthReportingList(prism(33), 1),
            "graph must contain 1 to 64 vertices",
            id="too-many-rows",
        ),
    ],
)
def test_graph_size_and_degree_use_verified_rows(graph, error):
    if error is not None:
        with pytest.raises(ValueError, match=f"^{error}$"):
            verify_regular_graph(graph, 3)
        return

    result = verify_regular_graph(graph, 3)
    assert result.kind == "exact"
    assert result.fraction == Fraction(1, 4)
    assert result.girth == 3


@pytest.mark.parametrize("graph, degree, girth", [
    ([], 3, 3), (prism(4), True, 3), (prism(4), 5, 3),
    (prism(4), 3, True), (prism(4), 3, 2), ("bad", 3, 3),
])
def test_malformed_arguments(graph, degree, girth):
    with pytest.raises(ValueError):
        verify_regular_graph(graph, degree, min_girth=girth)


def test_seed_scaffolds_and_passes_pinned_cli_verification(tmp_path):
    spec = bench.get_benchmark("regular_graph_indset")
    report = bench.scaffold_problem(spec.problem, tmp_path / "graphs")
    assert report.seed_count == report.evaluator_contracts == 1
    result = CliRunner().invoke(cli, ["benchmark", "verify", spec.name, "--json"])
    assert result.exit_code == 0, result.output
    verdict = json.loads(result.output)
    assert verdict["accepted"] and verdict["validity"]["case_count"] == 2
    metrics = verdict["reference_verification"]["metrics"]
    assert metrics["score"] == 0.3 and metrics["exact_score"] == "3/10"
    small, large = metrics["cases"]
    assert small == {
        "girth": 5, "kind": "exact", "fraction": "2/5", "least_eigenvalue": -2,
        "hoffman_bound": "2/5", "margin": "0", "score": "2/5",
    }
    assert large == {
        "girth": 4, "kind": "lower_bound", "fraction": "1/4", "least_eigenvalue": -4,
        "hoffman_bound": "1/2", "margin": "1/4", "score": "1/5",
    }


def test_extended_witness_improves_verified_score_without_changing_kind():
    cases = validate.reference_cases("")
    outputs = [solve(case) for case in cases]
    outputs[1]["witness"] = list(range(12))
    result = validate.reference_score("", cases, outputs)
    assert result["is_valid"] and result["exact_score"] == "11/30"
    large = result["cases"][1]
    assert large["kind"] == "lower_bound"
    assert (large["fraction"], large["margin"], large["score"]) == ("3/8", "1/8", "1/3")


@pytest.mark.parametrize("change, reason", [
    (lambda out: out[0]["adjacency"][0].pop(), "degree mismatch"),
    (lambda out: out[0]["adjacency"][0].__setitem__(0, 0), "loop"),
    (lambda out: out[0]["adjacency"][0].__setitem__(0, 1), "repeated edge"),
    (lambda out: out[0]["adjacency"][0].__setitem__(0, 2), "symmetry"),
    (lambda out: out[0]["adjacency"][0].__setitem__(0, True), "out of range"),
    (lambda out: out[0].update(adjacency=prism(5)), "girth"),
    (lambda out: out[0].update(adjacency=prism(4)), "wrong_graph_shape"),
    (lambda out: out[0].update(witness=[0, 1]), "adjacent"),
    (lambda out: out[0].update(least_eigenvalue=-3), "inexact_eigenvalue"),
    (lambda out: out[0].update(least_eigenvalue=-1), "positive semidefinite"),
    (lambda out: out[0].update(least_eigenvalue=-2.0), "invalid_eigenvalue"),
    (lambda out: out[1].pop("witness"), "witness required"),
    (lambda out: out[1].update(witness=[]), "invalid_witness"),
    (lambda out: out[1].update(witness=[0, 0]), "repeated vertex"),
    (lambda out: out[1].update(witness=[0, 16]), "adjacent"),
    (lambda out: out[1].update(score=1.0), "malformed_output"),
    (lambda out: out.pop(), "unexpected_cases_or_outputs"),
])
def test_invalid_certificate_loses_all_credit(change, reason):
    cases = validate.reference_cases("")
    outputs = [solve(case) for case in cases]
    change(outputs)
    result = validate.reference_score("", cases, outputs)
    assert result["is_valid"] is False and result["score"] == 0.0
    assert reason in result["reason"]


def test_reference_cases_cannot_be_relaxed_or_retyped():
    for girth in (4, 5.0, True):
        cases = validate.reference_cases("")
        outputs = [solve(case) for case in cases]
        cases[0]["min_girth"] = girth
        assert not validate.reference_score("", cases, outputs)["is_valid"]


def test_false_spectral_claim_rejected_in_cascade_and_pinned_bundle():
    spec = bench.get_benchmark("regular_graph_indset")
    outputs = {case["vertices"]: solve(case) for case in validate.reference_cases("")}
    outputs[32]["least_eigenvalue"] = -3
    code = f"def solve(case):\n    return {outputs!r}[case['vertices']]\n"
    training = validate.evaluate(code)
    assert not training["is_valid"] and training["certificate_score"] == 0
    result = bench.verify_benchmark(spec, CandidateWorkspace.from_code(code))
    assert not bench.BenchmarkVerdict(spec, result).accepted
    assert result.is_valid is False and result.score == 0.0
    assert "positive semidefinite" in result.metrics["reason"]
