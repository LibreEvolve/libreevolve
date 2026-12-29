"""Offline checks of the bundled Hadamard task and its exact verifier."""

from pathlib import Path

import pytest
import yaml

from libreevolve.cli_benchmarks import scaffold_problem
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.benchmarks.hadamard import verify_hadamard
from libreevolve.problems.examples.hadamard_matrix.initial_programs.seed import solve
from libreevolve.problems.examples.hadamard_matrix.validate import evaluate
from libreevolve.problems.loader import load_problem


def _paley_12() -> list[list[int]]:
    residues = {k * k % 11 for k in range(11)}
    return [[1] * 12] + [
        [-1] + [1 if (j - i) % 11 in residues else -1 for j in range(11)]
        for i in range(11)
    ]


@pytest.mark.parametrize("n", [4, 8])
def test_sylvester_seed(n: int) -> None:
    result = verify_hadamard(solve(n), n)
    assert result.hadamard and not result.skew_hadamard
    assert result.penalty == 0


def test_stage_one_distinguishes_skew_and_scores_both_triangles() -> None:
    matrices = {8: solve(8), 12: _paley_12()}
    stage = {"name": "stage_1"}
    result = evaluate(f"def solve(n): return {matrices}[n]", stage=stage)
    assert result["is_valid"] and result["quality"] == 1.0
    assert result["hadamard_fraction"] == 1.0
    assert result["skew_hadamard_fraction"] == 0.5
    assert result["outputs"]["cases"] == [
        {"order": 8, "penalty": 0, "hadamard": True, "skew_hadamard": False},
        {"order": 12, "penalty": 0, "hadamard": True, "skew_hadamard": True},
    ]
    matrices[12][0][0] *= -1
    result = evaluate(f"def solve(n): return {matrices}[n]", stage=stage)
    # One flip changes 11 pairwise products by 2 in each triangle.
    case = result["outputs"]["cases"][1]
    assert type(case["penalty"]) is int and case["penalty"] == 44
    assert result["is_valid"] and result["quality"] == pytest.approx(1 - 44 / (2 * 12**2 * 11))
    assert result["hadamard_fraction"] == 0.5
    assert result["skew_hadamard_fraction"] == 0.0


@pytest.mark.parametrize("entry", [0, 2, 1.0, True])
def test_invalid_late_case_loses_all_credit(entry: object) -> None:
    result = evaluate(f"def solve(n): return [[{entry!r} if n == 28 else 1] * n] * n")
    assert not result["is_valid"]
    assert result["quality"] == 0.0
    assert result["outputs"] == {"reason": "invalid_matrix", "order": 28}


@pytest.mark.parametrize(("code", "reason"), [
    ("raise ValueError()", "candidate_load_failed"),
    ("solve = None", "missing_solve"),
    ("def solve(n): raise ValueError()", "candidate_raised"),
])
def test_unusable_solver_is_invalid(code: str, reason: str) -> None:
    result = evaluate(code)
    assert not result["is_valid"] and result["outputs"]["reason"] == reason


def test_default_evaluation_covers_all_orders_and_worst_penalty() -> None:
    result = evaluate("def solve(n): return [[1] * n] * n")
    assert result["is_valid"] and result["quality"] == 0.0
    assert [(c["order"], c["penalty"]) for c in result["outputs"]["cases"]] == [
        (n, n**2 * (n - 1)) for n in (8, 12, 20, 28)
    ]


def test_scaffold_runs_configured_stages_and_stops_on_invalid_shape(tmp_path: Path) -> None:
    root = tmp_path / "hadamard_matrix"
    report = scaffold_problem("hadamard_matrix", root)
    assert report.seed_count == 1
    problem = load_problem(root)
    stages = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))["eval_stages"]
    evaluator = CascadeEvaluator(problem, stages=stages)
    seed = problem.initial_programs[0]
    result = evaluator.evaluate(seed, None)
    assert result.is_valid, (result.error, result.stderr)
    records = result.metadata["configured_stage_results"]
    assert [r["name"] for r in records] == ["stage_1", "stage_2"]
    assert [r["metrics"]["hadamard_fraction"] for r in records] == [0.5, 0.0]
    assert 0 < result.fitness < 1
    assert result.fitness == records[1]["metrics"]["quality"]
    assert [c["order"] for c in evaluate(seed, stage=stages[1])["outputs"]["cases"]] == [20, 28]

    invalid = evaluator.evaluate("def solve(n): return [[1] * n] * (n - 1)", None)
    assert not invalid.is_valid and invalid.fitness < 0
    assert [r["name"] for r in invalid.metadata["configured_stage_results"]] == ["stage_1"]
