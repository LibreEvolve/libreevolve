"""Offline finite U-set validator and loader contract tests."""

import math
from pathlib import Path

import pytest

from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.loader import load_problem
from libreevolve.problems.benchmarks.sums_differences import validate


PROBLEM = Path(__file__).resolve().parents[2] / "libreevolve/problems/benchmarks/sums_differences"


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
