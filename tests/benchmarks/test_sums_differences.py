"""Offline finite U-set validator and loader contract tests."""

import math
from pathlib import Path
from typing import get_args, get_type_hints

import pytest

from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.loader import load_problem
from libreevolve.problems.benchmarks.sums_differences import validate


PROBLEM = Path(__file__).resolve().parents[2] / "libreevolve/problems/benchmarks/sums_differences"


def test_public_contracts_distinguish_witnesses_from_candidate_source() -> None:
    verify = get_type_hints(validate.verify)
    evaluate = get_type_hints(validate.evaluate)
    assert verify["raw"] is object
    assert evaluate["code"] is str
    result = get_type_hints(evaluate["return"])
    assert result["theta"] is float
    assert result["is_valid"] is bool
    direct = {get_type_hints(t)["maximum"] for t in get_args(verify["return"])}
    outputs = {get_type_hints(t)["maximum"] for t in get_args(result["outputs"])}
    assert direct == {int, type(None)}
    assert outputs == direct | {validate.EncodedMaximum}


def test_tuple_witness_matches_candidate_output() -> None:
    verdict = validate.verify((7, 0, 3, 1))
    assert verdict["is_valid"]
    assert verdict == validate.evaluate("def solve(): return (7, 0, 3, 1)")["outputs"]


def test_roadmap_lists_finite_c6_in_available_benchmarks() -> None:
    roadmap = (PROBLEM.parents[3] / "docs/roadmap.md").read_text(encoding="utf-8")
    overview = roadmap.split("## Available today", 1)[1].split("\n## ", 1)[0]
    assert "sums_differences" in overview
    benchmarks = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("- Planned:", 1)[0]
    entry = next(
        item for item in benchmarks.split("- Available today:")[1:]
        if "problems/benchmarks/sums_differences" in item
    )
    assert "finite" in entry and "C6" in entry and "theta" in entry


def test_asymmetric_hand_counted_witness():
    verdict = validate.verify([0, 1, 3, 7])
    assert verdict["is_valid"]
    assert (verdict["sum_count"], verdict["difference_count"], verdict["maximum"]) == (10, 13, 7)
    assert verdict["theta"] == pytest.approx(1 + math.log(13 / 10) / math.log(15))


def test_symmetric_progression_and_large_integers():
    verdict = validate.verify([0, 2, 4, 6])
    assert (verdict["sum_count"], verdict["difference_count"], verdict["theta"]) == (7, 7, 1.0)
    huge = 10**1000
    verdict = validate.verify([0, 1, 3, huge])
    assert verdict["is_valid"]
    assert (verdict["sum_count"], verdict["difference_count"], verdict["maximum"]) == (10, 13, huge)
    assert math.isfinite(verdict["theta"])


def test_c6_witness_with_more_sums_than_differences():
    witness = [0, 2, 3, 4, 7, 11, 12, 14]
    elements = set(witness)
    maximum = max(witness)

    # Count representable values by scanning their full ranges independently.
    sum_count = sum(
        any(total - element in elements for element in witness)
        for total in range(2 * maximum + 1)
    )
    difference_count = sum(
        any(offset + element in elements for element in witness)
        for offset in range(-maximum, maximum + 1)
    )

    assert (sum_count, difference_count) == (26, 25)
    expected_theta = 1 + math.log(25 / 26) / math.log(2 * maximum + 1)
    verdict = validate.verify(witness)
    assert verdict["is_valid"]
    assert (verdict["sum_count"], verdict["difference_count"], verdict["maximum"]) == (
        sum_count,
        difference_count,
        maximum,
    )
    assert 0 < verdict["theta"] < 1
    assert verdict["theta"] == pytest.approx(expected_theta, rel=0, abs=1e-15)

    for transformed in (witness[::-1], [maximum - value for value in witness]):
        transformed_verdict = validate.verify(transformed)
        assert transformed_verdict["is_valid"]
        assert (
            transformed_verdict["sum_count"],
            transformed_verdict["difference_count"],
            transformed_verdict["maximum"],
        ) == (sum_count, difference_count, maximum)
        assert transformed_verdict["theta"] == pytest.approx(
            verdict["theta"], rel=0, abs=1e-15
        )

    scale = 10**1000
    scaled = [scale * value for value in witness]
    scaled_verdict = validate.verify(scaled)
    scaled_maximum = scale * maximum
    scaled_theta = 1 + math.log(25 / 26) / math.log(2 * scaled_maximum + 1)
    assert scaled_verdict["is_valid"]
    assert (
        scaled_verdict["sum_count"],
        scaled_verdict["difference_count"],
        scaled_verdict["maximum"],
    ) == (sum_count, difference_count, scaled_maximum)
    assert verdict["theta"] < scaled_verdict["theta"] < 1
    assert scaled_verdict["theta"] == pytest.approx(scaled_theta, rel=0, abs=1e-15)

    source = f"def solve():\n    return {witness!r}\n"
    direct = validate.evaluate(source)
    assert direct["is_valid"]
    assert direct["theta"] == pytest.approx(verdict["theta"], rel=0, abs=1e-15)
    assert direct["outputs"] == verdict

    result = CascadeEvaluator(load_problem(PROBLEM)).evaluate(source, None)
    assert result.is_valid, (result.error, result.metadata, result.stderr)
    assert result.metrics["theta"] == pytest.approx(verdict["theta"], rel=0, abs=1e-15)
    outputs = result.metadata["program_outputs"]["value"]
    assert (outputs["sum_count"], outputs["difference_count"], outputs["maximum"]) == (
        sum_count,
        difference_count,
        maximum,
    )
    assert outputs["theta"] == pytest.approx(verdict["theta"], rel=0, abs=1e-15)


@pytest.mark.parametrize("raw", [None, [], [0], [1, 2], [-1, 0, 2], [0, 1, 1], [0, True], [0, 1.0], [0, float('nan')], '01', {0, 1}, range(2), [0, 1] * 1000])
def test_rejects_malformed_witnesses(raw):
    verdict = validate.verify(raw)
    assert not verdict["is_valid"]
    assert verdict["reason"]
    assert verdict["sum_count"] is None


def test_size_bound_before_enumeration():
    verdict = validate.verify(list(range(validate.MAX_WITNESS_SIZE + 1)))
    assert not verdict["is_valid"]
    assert verdict["reason"] == "wrong_size"


@pytest.mark.parametrize("container", [list, tuple])
def test_rejects_subclasses_with_misleading_type_and_length(container):
    class MisleadingType(type):
        def __eq__(cls, other):
            return other is container

    class MisleadingWitness(container, metaclass=MisleadingType):
        def __len__(self):
            return 2

    verdict = validate.verify(MisleadingWitness(range(validate.MAX_WITNESS_SIZE + 1)))
    assert not verdict["is_valid"]
    assert verdict["reason"] == "malformed_output"
    assert verdict["sum_count"] is None


@pytest.mark.parametrize("size", [1, validate.MAX_WITNESS_SIZE + 1])
def test_rechecks_size_if_list_changes_before_copy(monkeypatch, size):
    raw = [0, 1]

    def resize_after_length_check(value):
        length = len(value)
        if value is raw:
            raw[:] = range(size)
        return length

    monkeypatch.setattr(validate, "len", resize_after_length_check, raising=False)
    verdict = validate.verify(raw)
    assert not verdict["is_valid"]
    assert verdict["reason"] == "wrong_size"
    assert verdict["sum_count"] is None


def test_candidate_failures():
    for source in ("invalid syntax!", "x = 1", "def solve():\n raise ValueError()", "def solve():\n return [0, 0]"):
        result = validate.evaluate(source)
        assert result["is_valid"] is False
        assert result["theta"] == 0.0
        assert result["outputs"]["reason"]


def test_bundled_seed_through_problem_interface():
    problem = load_problem(PROBLEM)
    assert problem.primary_metric == "theta"
    seed = (PROBLEM / "initial_programs/seed.py").read_text()
    direct = validate.evaluate(seed)
    assert direct["is_valid"]
    result = CascadeEvaluator(problem).evaluate(seed, None)
    assert result.is_valid, (result.error, result.metadata, result.stderr)
    assert result.metrics["theta"] == direct["theta"]
    assert result.metadata["program_outputs"]["value"]["sum_count"] == direct["outputs"]["sum_count"]
