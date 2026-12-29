"""Offline checks for exact Schur partitions and the bundled benchmark."""

import itertools
import json
from pathlib import Path

from click.testing import CliRunner
import pytest

from libreevolve.cli import EXIT_VERIFICATION_FAILED, cli
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.benchmarks.schur_triples import MAX_N, verify_partition
from libreevolve.problems.examples.schur_triples import validate
from libreevolve.problems.examples.schur_triples.initial_programs.seed import solve
from libreevolve.problems.loader import load_problem


WITNESS = [[1, 4, 10, 13], [2, 3, 11, 12], [5, 6, 7, 8, 9]]


def test_thirteen_and_reordering() -> None:
    for parts in itertools.permutations(WITNESS):
        result = verify_partition([list(reversed(p)) for p in parts], k=3, n=13)
        assert result.valid and result.length == 13
        assert result.reason is None and result.values == ()


@pytest.mark.parametrize("k", [3, 4, 5])
def test_shorter_constructions_are_useful(k: int) -> None:
    result = verify_partition([[1], [2], [3]] + [[] for _ in range(k - 3)], k=k, n=3)
    assert result.valid and result.length == 3


def test_doubling_and_stable_triple() -> None:
    parts = [[1, 2], [3], []]
    for reordered in itertools.permutations(parts):
        result = verify_partition(reordered, k=3, n=3)
        assert not result.valid and result.reason == "sum"
        assert result.values == (1, 1, 2) and result.length is None


def test_distinct_summands_are_checked() -> None:
    result = verify_partition([[1, 3, 4], [2], []], k=3, n=4)
    assert result.reason == "sum" and result.values == (1, 3, 4)


def test_gap_and_duplicates() -> None:
    gap = verify_partition([[1], [3], []], k=3, n=3)
    assert gap.reason == "missing" and gap.values == (2,)
    for parts in ([[1, 1], [2], [3]], [[1], [2, 1], [3]]):
        result = verify_partition(parts, k=3, n=3)
        assert result.reason == "duplicate" and result.values == (1,)


def test_stable_failure_under_reordering() -> None:
    for parts in itertools.permutations([[1, 2, 3], [4, 5, 6], []]):
        result = verify_partition(parts, k=3, n=6)
        assert result.reason == "sum" and result.values == (1, 1, 2)


@pytest.mark.parametrize("parts,k,n,reason", [
    ([[1], [2], [3]], True, 3, "invalid_k"),
    ([[1], [2], [3]], 2, 3, "invalid_k"),
    ([[1], [2], [3]], 3, True, "invalid_n"),
    ([[1], [2], [3]], 3, 0, "invalid_n"),
    ([[1], [2], [3]], 3, MAX_N + 1, "invalid_n"),
    ([[1], [2]], 3, 3, "invalid_parts"),
    ([[1] * (MAX_N + 1), [], []], 3, 3, "invalid_parts"),
    ("123", 3, 3, "invalid_parts"),
    ([[1], [2], iter([3])], 3, 3, "invalid_parts"),
    ([[True], [2], [3]], 3, 3, "invalid_value"),
    ([[1.0], [2], [3]], 3, 3, "invalid_value"),
    ([[0], [2], [3]], 3, 3, "out_of_range"),
    ([[1], [2], [4]], 3, 3, "out_of_range"),
])
def test_invalid_inputs(parts: object, k: object, n: object, reason: str) -> None:
    result = verify_partition(parts, k=k, n=n)
    assert not result.valid and result.reason == reason and result.length is None


def test_input_is_not_mutated() -> None:
    parts = [[2, 1], [3], []]
    verify_partition(parts, k=3, n=3)
    assert parts == [[2, 1], [3], []]


@pytest.mark.parametrize("container", [list, tuple])
@pytest.mark.parametrize("outer", [False, True])
def test_rejects_changing_iterators(container: type, outer: bool) -> None:
    class Changing(container):
        passes = 0

        def __iter__(self):
            self.passes += 1
            # Hide the double from the sum check after coverage passes.
            if self.passes > (3 if outer else 2):
                return iter(())
            return super().__iter__()

    changing = Changing([[1, 2], [], []] if outer else [1, 2])
    parts = changing if outer else [changing, [], []]
    result = verify_partition(parts, k=3, n=2)
    assert not result.valid and result.reason == "invalid_parts"
    assert changing.passes == 0


@pytest.mark.parametrize("k,expected_n", [(3, 7), (4, 15), (5, 31)])
def test_greedy_seed_is_valid_and_below_the_target(k: int, expected_n: int) -> None:
    n, parts = solve(k)
    assert n == expected_n < validate.TARGET_LENGTHS[k]
    assert verify_partition(parts, k=k, n=n).valid


@pytest.mark.parametrize("cases", [[], [4, 3, 5], [3.0, 4, 5], [3, 4, 5, 5]])
def test_reference_scoring_requires_canonical_cases(cases: list[object]) -> None:
    result = validate.reference_score("", cases, [solve(k) for k in (3, 4, 5)])
    assert result["is_valid"] is False
    assert result["score"] == 0
    assert result["reason"] == "unexpected_reference_cases"


def test_reference_accepts_thirteen_and_scores_only_verified_lengths() -> None:
    result = validate.reference_score("", [3, 4, 5], [(13, WITNESS), solve(4), solve(5)])
    assert result["is_valid"] is True
    assert result["score"] == 13 + 15 + 31


@pytest.mark.parametrize("output,reason,values", [
    ((3, [[1, 2], [3], [], []]), "sum", (1, 1, 2)),
    ((3, [[1], [3], [], []]), "missing", (2,)),
    ((3, [[1], [1, 2], [], []]), "duplicate", (1,)),
    ((True, [[1], [], [], []]), "invalid_n", ()),
    (100, "invalid_construction", ()),
])
def test_reference_rejects_invalid_witness_without_partial_score(
    output: object, reason: str, values: tuple[int, ...],
) -> None:
    result = validate.reference_score("", [3, 4, 5], [solve(3), output, solve(5)])
    assert result["is_valid"] is False
    assert result["score"] == 0
    assert result["reason"] == reason
    assert result["k"] == 4
    assert result["values"] == list(values)


def test_reference_rejects_missing_outputs() -> None:
    result = validate.reference_score("", [3, 4, 5], [solve(3)])
    assert result["is_valid"] is False
    assert result["score"] == 0
    assert result["reason"] == "wrong_case_count"


def test_cli_scaffolds_and_evaluates_seed(tmp_path: Path) -> None:
    scaffold = tmp_path / "schur-task"
    result = CliRunner().invoke(cli, ["init", "--problem", "schur_triples", str(scaffold)])
    assert result.exit_code == 0, result.output
    problem = load_problem(scaffold)
    (seed,) = problem.initial_programs
    assert "EVOLVE-BLOCK-START" in seed and "EVOLVE-BLOCK-END" in seed
    evaluation = CascadeEvaluator(problem).evaluate(seed, None)
    assert evaluation.is_valid, evaluation.error
    assert evaluation.metrics["total_length"] == 53


def test_cli_lists_and_independently_verifies_seed() -> None:
    runner = CliRunner()
    listed = runner.invoke(cli, ["benchmark", "list", "--json"])
    assert listed.exit_code == 0, listed.output
    assert any(item["name"] == "schur_triples" for item in json.loads(listed.output))

    result = runner.invoke(cli, ["benchmark", "verify", "schur_triples", "--json"])
    assert result.exit_code == 0, result.output
    verdict = json.loads(result.output)
    assert verdict["accepted"] is True
    assert verdict["validity"]["case_count"] == 3
    assert verdict["quality"]["observed"] == 53
    assert len(verdict["receipt_digest"]) == 64


@pytest.mark.parametrize("source", [
    pytest.param(
        "parts = []\n"
        "def solve(k):\n"
        "    parts[:] = [[1]] + [[] for _ in range(k - 1)]\n"
        "    return 1, parts\n",
        id="reused-list",
    ),
    pytest.param(
        "class Count(int):\n"
        "    pass\n"
        "def solve(k):\n"
        "    return Count(1), ((Count(1),),) + ((),) * (k - 1)\n",
        id="json-normalized-integer-subclass",
    ),
])
def test_search_and_cli_accept_same_serialized_witnesses(tmp_path: Path, source: str) -> None:
    problem = load_problem(Path(validate.__file__).parent)
    evaluation = CascadeEvaluator(problem).evaluate(source, None)

    candidate = tmp_path / "candidate.py"
    candidate.write_text(source, encoding="utf-8")
    result = CliRunner().invoke(
        cli, ["benchmark", "verify", "schur_triples", "--candidate", str(candidate), "--json"],
    )
    verdict = json.loads(result.output)
    assert (evaluation.is_valid, verdict["accepted"]) == (True, True), (evaluation, verdict)
    assert result.exit_code == 0, result.output
    assert evaluation.metrics["total_length"] == verdict["quality"]["observed"] == 3


def test_standalone_checker_rejects_integer_subclasses() -> None:
    class Count(int):
        pass

    assert verify_partition([[1], [], []], k=3, n=Count(1)).reason == "invalid_n"
    assert verify_partition([[Count(1)], [], []], k=3, n=1).reason == "invalid_value"


@pytest.mark.parametrize(("witness", "reason"), [
    pytest.param("2, [[1, 2]]", "sum", id="monochromatic-double"),
    pytest.param("True, [[1]]", "invalid_n", id="boolean-length"),
    pytest.param("1, [[1.0]]", "invalid_value", id="float-member"),
])
def test_search_and_cli_reject_invalid_witnesses(
    tmp_path: Path, witness: str, reason: str,
) -> None:
    source = f"def solve(k):\n    return {witness} + [[] for _ in range(k - 1)]\n"
    problem = load_problem(Path(validate.__file__).parent)
    evaluation = CascadeEvaluator(problem).evaluate(source, None)
    assert not evaluation.is_valid

    candidate = tmp_path / "bad.py"
    candidate.write_text(source, encoding="utf-8")
    result = CliRunner().invoke(
        cli, ["benchmark", "verify", "schur_triples", "--candidate", str(candidate), "--json"],
    )
    assert result.exit_code == EXIT_VERIFICATION_FAILED, result.output
    verdict = json.loads(result.output)
    assert verdict["accepted"] is False
    assert verdict["validity"]["is_valid"] is False
    assert verdict["reference_verification"]["metrics"]["reason"] == reason
    assert evaluation.metrics["total_length"] == verdict["quality"]["observed"] == 0
