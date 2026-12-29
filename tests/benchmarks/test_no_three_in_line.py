"""Offline checks for the integer grid verifier and bundled benchmark."""
from itertools import combinations
import random

import pytest

from libreevolve import cli_benchmarks as bench
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.problems.benchmarks.no_three_in_line import verify_no_three_in_line
from libreevolve.problems.examples.no_three_in_line import validate
from libreevolve.problems.examples.no_three_in_line.initial_programs.seed import solve


@pytest.mark.parametrize("n", [8, 12, 16])
def test_valid_small_constructions_and_boundaries(n):
    result = verify_no_three_in_line([(0, 0), (n - 1, 0), (0, n - 1)], n)
    assert result.valid and result.count == 3
    assert result.first_conflict is None and not result.issues
    assert verify_no_three_in_line([], n).count == 0


@pytest.mark.parametrize("points", [
    [(0, 2), (2, 2), (7, 2)],
    [(3, 0), (3, 3), (3, 7)],
    [(0, 0), (2, 2), (7, 7)],
    [(0, 0), (2, 1), (6, 3)],
    [(2, 1), (0, 0), (6, 3)],  # opposite rays at the first anchor
    [(6, 3), (2, 1), (0, 0)],
])
def test_line_directions_have_stable_offending_indices(points):
    result = verify_no_three_in_line(points, 8)
    assert not result.valid and result.count is None
    assert result.first_conflict == (0, 1, 2)
    assert result == verify_no_three_in_line(points, 8)


@pytest.mark.parametrize("points, fragment", [
    ([(1, 1), (1, 1)], "duplicate"),
    ([(-1, 0)], "bounds"), ([(0, -1)], "bounds"),
    ([(8, 0)], "bounds"), ([(0, 8)], "bounds"),
    ([(0.0, 1)], "integer"), ([(True, 1)], "integer"),
    ([(1,)], "coordinate"), ([None], "coordinate"),
    ("bad", "points"),
    ([(0, 0), (1, 1), (2, 2), (8, 0)], "bounds"),
    ([(0, 0), (1, 1), (2, 2), (0, 0)], "duplicate"),
])
def test_invalid_input_is_rejected_before_scanning(points, fragment):
    result = verify_no_three_in_line(points, 8)
    assert not result.valid and result.count is None and result.first_conflict is None
    assert fragment in result.issues[0]


def test_binary_buffers_are_invalid_point_sequences():
    multidimensional = memoryview(b"\x00\x01\x02\x03").cast("B", shape=(2, 2))
    invalid_points = (
        (b"", "points must be a sequence"),
        (bytearray(), "points must be a sequence"),
        (memoryview(b""), "points must be a sequence"),
        (multidimensional, "points must be a sequence"),
        ([b"\x00\x01"], "point 0 must be a coordinate pair"),
        ([bytearray(b"\x00\x01")], "point 0 must be a coordinate pair"),
        ([memoryview(b"\x00\x01")], "point 0 must be a coordinate pair"),
        ([multidimensional], "point 0 must be a coordinate pair"),
    )
    for points, fragment in invalid_points:
        result = verify_no_three_in_line(points, 8)
        assert not result.valid, (points, result)
        assert result.count is None and result.first_conflict is None
        assert result.issues and fragment in result.issues[0]

    result = verify_no_three_in_line(([0, 0], (2, 0), range(2)), 8)
    assert result.valid and result.count == 3
    assert result.first_conflict is None and not result.issues


@pytest.mark.parametrize("n", [0, 7, 9, 8.0, True, None])
def test_unsupported_grid_sizes(n):
    result = verify_no_three_in_line([], n)
    assert not result.valid and "size" in result.issues[0]


def test_against_determinant_oracle():
    rng = random.Random(176)
    for n in (8, 12, 16):
        grid = [(x, y) for x in range(n) for y in range(n)]
        for _ in range(300):
            points = rng.sample(grid, rng.randrange(0, 13))
            triples = [t for t in combinations(range(len(points)), 3)
                       if ((points[t[1]][0] - points[t[0]][0]) *
                           (points[t[2]][1] - points[t[0]][1]) ==
                           (points[t[1]][1] - points[t[0]][1]) *
                           (points[t[2]][0] - points[t[0]][0]))]
            result = verify_no_three_in_line(points, n)
            assert result.valid == (not triples)
            if triples:
                assert result.first_conflict in triples
                assert result.count is None
            else:
                assert result.count == len(points)


def test_sixteen_point_eight_by_eight_witness():
    points = [(0, 0), (2, 0), (3, 1), (5, 1), (0, 2), (3, 2),
              (6, 3), (7, 3), (5, 4), (7, 4), (1, 5), (2, 5),
              (4, 6), (6, 6), (1, 7), (4, 7)]
    result = verify_no_three_in_line(points, 8)
    assert result.valid and result.count == 16 and result.first_conflict is None
    verdict = validate.reference_score("", [8, 12, 16], [points, [(11, 11)], [(15, 15)]])
    assert verdict == {"is_valid": True, "score": 18, "reason": None}


@pytest.mark.parametrize("bad", [
    [(0, 0), (3, 3), (7, 7)],
    [(4, 2), (0, 0), (6, 3)],
    [(1, 1), (1, 1)],
    [(0, 12)],
    [(-1, 0)],
    [(0.0, 1)],
    [(False, 1)],
    [(1,)],
    None,
])
def test_bad_middle_grid_loses_all_credit_in_both_paths(bad):
    code = f"def solve(n): return {bad!r} if n == 12 else [(0, 0)]"
    search = validate.evaluate(code)
    reference = validate.reference_score("", [8, 12, 16], [[(0, 0)], bad, [(0, 0)]])
    assert not search["is_valid"] and not reference["is_valid"]
    assert search["point_count"] == reference["score"] == 0
    assert search["outputs"]["grid_size"] == 12
    assert search["outputs"]["reason"] == reference["reason"]


@pytest.mark.parametrize("cases, count", [
    ([8.0, 12, 16], 3), ([12, 8, 16], 3), ([8, 12], 2),
    ([8, 12, 16], 2), ([8, 12, 16], 4),
])
def test_reference_requires_exact_public_cases_and_output_count(cases, count):
    verdict = validate.reference_score("", cases, [[(0, 0)]] * count)
    assert not verdict["is_valid"] and verdict["score"] == 0


@pytest.mark.parametrize("n", [8, 12, 16])
def test_greedy_seed_is_deterministic_and_cannot_add_another_point(n):
    points = solve(n)
    assert points == solve(n)
    assert 0 < len(points) <= 2 * n
    assert verify_no_three_in_line(points, n).valid
    for x in range(n):
        for y in range(n):
            if (x, y) not in points:
                assert verify_no_three_in_line(points + [(x, y)], n).first_conflict is not None


def test_seed_scaffolds_and_scores_identically_in_pinned_bundle(tmp_path):
    spec = bench.get_benchmark("no_three_in_line")
    task = tmp_path / "grid"
    bench.scaffold_problem(spec.problem, task)
    seed = (task / "initial_programs" / "seed.py").read_text(encoding="utf-8")
    start = seed.index("# EVOLVE-BLOCK-START solve")
    assert start < seed.index("def solve(") < seed.index("# EVOLVE-BLOCK-END")
    assert validate.reference_cases("") == [8, 12, 16]
    counts = [len(solve(n)) for n in (8, 12, 16)]
    search = validate.evaluate(seed)
    assert search["is_valid"] and search["outputs"]["counts"] == counts
    result = bench.verify_benchmark(spec, bench.seed_workspace(spec))
    assert bench.BenchmarkVerdict(spec, result).accepted, result
    assert result.case_count == 3
    assert search["point_count"] == result.score == sum(counts) < 72


def test_empty_constructions_do_not_pass_cli_quality_gate():
    spec = bench.get_benchmark("no_three_in_line")
    workspace = CandidateWorkspace.from_code("def solve(n): return []")
    result = bench.verify_benchmark(spec, workspace)
    assert result.passed and result.score == 0
    assert not bench.BenchmarkVerdict(spec, result).accepted
