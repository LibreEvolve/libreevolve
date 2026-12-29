"""Offline tests for integer arithmetic progression coloring verification."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from libreevolve.cli import EXIT_VERIFICATION_FAILED, cli
from libreevolve.cli_benchmarks import scaffold_problem
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.benchmarks.van_der_waerden import verify_coloring
from libreevolve.problems.examples.van_der_waerden import validate
from libreevolve.problems.examples.van_der_waerden.initial_programs.seed import solve
from libreevolve.problems.loader import load_problem


def test_classic_eight_term_witness_avoids_triples():
    result = verify_coloring([0, 0, 1, 1, 0, 0, 1, 1], 2, 3, 8)
    assert result.valid
    assert result.length == 8
    assert result.progression is None


@pytest.mark.parametrize("colors,k", [(2, 4), (2, 5), (3, 3)])
def test_supported_instances_accept_short_prefix(colors, k):
    result = verify_coloring([0, 1], colors, k, 2)
    assert result.valid and result.length == 2


def test_violation_ending_at_last_index():
    result = verify_coloring([0, 1, 1, 1, 1], 2, 4, 5)
    assert not result.valid
    assert result.length is None
    assert result.progression == (2, 1, 1)


def test_nonunit_difference_and_deterministic_first_violation():
    result = verify_coloring([0, 1, 0, 1, 0, 1, 0], 2, 4, 7)
    assert not result.valid
    assert result.progression == (1, 2, 0)


@pytest.mark.parametrize("coloring", [[0, 2], [0, -1], [0, True], [0, 1.0], [0, '1']])
def test_invalid_alphabet_is_rejected(coloring):
    with pytest.raises(ValueError):
        verify_coloring(coloring, 2, 4, 2)


@pytest.mark.parametrize(
    "coloring, colors, k, length",
    [
        ([0], 4, 3, 1), ([0], 3, 4, 1), ([0], True, 3, 1),
        ([0], 2, 3.0, 1), ([0], 2, 3, True), ([0], 2, 3, 0),
        ([0], 2, 3, 2), ([0, 1], 2, 3, 1), ([], 2, 3, 1),
        ('01', 2, 3, 2), ({1: 0, 2: 1}, 2, 3, 2),
    ],
)
def test_malformed_instance_or_noncontiguous_length_is_rejected(coloring, colors, k, length):
    with pytest.raises(ValueError):
        verify_coloring(coloring, colors, k, length)


def test_validation_precedes_progression_detection():
    with pytest.raises(ValueError):
        verify_coloring([0, 0, 0, 0, 2], 2, 4, 5)


@pytest.mark.parametrize("colors,k,length", [(2, 4, 34), (2, 5, 177), (3, 3, 26)])
def test_target_lengths_detect_obvious_violation(colors, k, length):
    result = verify_coloring([0] * length, colors, k, length)
    assert result.progression == (1, 1, 0)


def test_small_colorings_against_independent_combination_enumeration():
    from itertools import combinations, product

    for colors, k in ((2, 3), (2, 4), (2, 5), (3, 3)):
        for coloring in product(range(colors), repeat=6):
            conflicts = [
                positions
                for positions in combinations(range(6), k)
                if len({b - a for a, b in zip(positions, positions[1:])}) == 1
                and len({coloring[i] for i in positions}) == 1
            ]
            result = verify_coloring(coloring, colors, k, 6)
            assert result.valid == (not conflicts)
            case = {"colors": colors, "k": k, "target": 6}
            assert (validate.check_coloring(case, list(coloring)) is None) == result.valid
            if not result.valid:
                start, step, color = result.progression
                assert tuple(start - 1 + i * step for i in range(k)) in conflicts
                assert coloring[start - 1] == color


def test_periodic_witness_and_nonunit_step_perturbation() -> None:
    case = {"colors": 2, "k": 3, "target": 8}
    witness = solve(case)
    assert witness == [0, 0, 1, 1, 0, 0, 1, 1]
    assert validate.check_coloring(case, witness) is None
    witness[0] = 1  # Positions 1, 4, 7 now form a monochromatic triple.
    assert validate.check_coloring(case, witness) == "monochromatic_progression"


def test_public_targets_seed_and_improvement() -> None:
    cases = validate.reference_cases("")
    assert cases == [
        {"colors": 2, "k": 4, "target": 34},
        {"colors": 2, "k": 5, "target": 177},
        {"colors": 3, "k": 3, "target": 26},
    ]
    outputs = [solve(case) for case in cases]
    assert list(map(len, outputs)) == [18, 32, 12]
    for case, witness in zip(cases, outputs, strict=True):
        assert verify_coloring(witness, case["colors"], case["k"], len(witness)).valid
        for extra, expected in [(0, "monochromatic_progression"), (1, "invalid_prefix")]:
            length = case["target"] + extra
            assert validate.check_coloring(case, [0] * length) == expected
    outputs[2].append(1)
    assert validate.reference_score("", cases, outputs)["score"] == 63
    outputs[2][-1] = 0  # Only the step-six progression 1, 7, 13 is monochromatic.
    result = validate.reference_score("", cases, outputs)
    assert not result["is_valid"] and result["score"] == 0
    assert result["reason"] == "monochromatic_progression"


@pytest.mark.parametrize("bad", [[], None, (0, 1), [True], [0.0], ["0"], [-1], [2]])
def test_bad_witness_invalidates_entire_submission(bad: object) -> None:
    cases = validate.reference_cases("")
    outputs = [solve(case) for case in cases]
    result = validate.reference_score("", cases, [bad, *outputs[1:]])
    assert not result["is_valid"] and result["score"] == 0
    assert result["case"] == 0


def test_cases_are_fixed_and_every_output_is_required() -> None:
    cases = validate.reference_cases("")
    outputs = [solve(case) for case in cases]
    for wrong in ([], outputs[:-1], outputs + [[0]]):
        assert not validate.reference_score("", cases, wrong)["is_valid"]
    for altered in (cases[::-1], [{**cases[0], "k": 4.0}, *cases[1:]]):
        assert not validate.reference_score("", altered, outputs)["is_valid"]
    result = validate.evaluate("def solve(case):\n    case['colors'] = 4\n    return [3]")
    assert not result["is_valid"] and result["outputs"]["reason"] == "invalid_color"


def test_scaffold_and_training_evaluator(tmp_path: Path) -> None:
    task = tmp_path / "task"
    assert scaffold_problem("van_der_waerden", task).seed_count == 1
    seed = (task / "initial_programs" / "seed.py").read_text(encoding="utf-8")
    assert "# EVOLVE-BLOCK-START solve" in seed and "# EVOLVE-BLOCK-END" in seed
    evaluator = CascadeEvaluator(load_problem(task))
    result = evaluator.evaluate(seed, None)
    assert result.is_valid and result.metrics["total_length"] == 62
    invalid = evaluator.evaluate("def solve(case): return [0] * case['k']", None)
    assert not invalid.is_valid and invalid.fitness < 0


def test_cli_verifies_seed_and_rejects_low_quality_or_invalid_prefixes(tmp_path: Path) -> None:
    args = ["benchmark", "verify", "van_der_waerden", "--json"]
    runner = CliRunner()
    result = runner.invoke(cli, args)
    assert result.exit_code == 0, result.output
    verdict = json.loads(result.output)
    assert verdict["accepted"] and verdict["validity"]["case_count"] == 3
    assert verdict["quality"]["observed"] == verdict["quality"]["min_score"] == 62

    candidate = tmp_path / "candidate.py"
    for answer, valid in (("[0]", True), ("[False]", False), ("[0] * case['k']", False)):
        candidate.write_text(f"def solve(case): return {answer}\n", encoding="utf-8")
        result = runner.invoke(cli, [*args, "--candidate", str(candidate)])
        assert result.exit_code == EXIT_VERIFICATION_FAILED, result.output
        verdict = json.loads(result.output)
        assert not verdict["accepted"] and verdict["validity"]["passed"] is valid
