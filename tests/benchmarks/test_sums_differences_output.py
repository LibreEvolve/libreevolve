"""Regression tests for the finite C6 benchmark's JSON output."""

import base64
import json
import math
from pathlib import Path

import pytest

from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.benchmarks.sums_differences import validate
from libreevolve.problems.loader import load_problem

PROBLEM = Path(__file__).resolve().parents[2] / "libreevolve/problems/benchmarks/sums_differences"
LARGE_WITNESS = "def solve():\n    return [0, 1, 3, 10**5000]\n"


def _decode_maximum(encoded: dict[str, str]) -> int:
    assert encoded["encoding"] == "base64-big-endian"
    data = base64.b64decode(encoded["value"], validate=True)
    assert data[0] != 0
    return int.from_bytes(data, "big")


def test_large_maximum_round_trips_through_strict_json():
    maximum = 10**5000
    verdict = validate.verify([0, 1, 3, maximum])
    assert verdict["is_valid"] is True
    assert type(verdict["maximum"]) is int
    assert verdict["maximum"] == maximum

    result = json.loads(json.dumps(validate.evaluate(LARGE_WITNESS), allow_nan=False))
    assert result["is_valid"] is True
    assert math.isfinite(result["theta"])
    outputs = result["outputs"]
    assert outputs["sum_count"] == 10
    assert outputs["difference_count"] == 13
    assert outputs["theta"] == result["theta"] == verdict["theta"]
    assert _decode_maximum(outputs["maximum"]) == maximum


def test_cascade_accepts_large_witness_and_preserves_theta():
    direct = validate.evaluate(LARGE_WITNESS)
    result = CascadeEvaluator(load_problem(PROBLEM)).evaluate(LARGE_WITNESS, None)

    assert result.is_valid, (result.error, result.metadata, result.stderr)
    assert result.metrics["theta"] == direct["theta"]
    outputs = result.metadata["program_outputs"]["value"]
    assert outputs == direct["outputs"]
    assert _decode_maximum(outputs["maximum"]) == 10**5000


def test_maximum_encoding_boundary():
    last_integer = validate.evaluate("def solve():\n    return [0, 10**640 - 1]\n")
    first_encoded = validate.evaluate("def solve():\n    return [0, 10**640]\n")

    assert type(last_integer["outputs"]["maximum"]) is int
    assert last_integer["outputs"]["maximum"] == 10**640 - 1
    assert _decode_maximum(first_encoded["outputs"]["maximum"]) == 10**640


@pytest.mark.parametrize(
    ("witness", "is_valid", "maximum", "reason"),
    [([0, 1, 3, 7], True, 7, None), ([-1, 0, 2], False, None, "not_nonnegative_with_zero")],
)
def test_ordinary_and_invalid_maxima_keep_their_json_shape(witness, is_valid, maximum, reason):
    source = f"def solve():\n    return {witness!r}\n"
    direct = json.loads(json.dumps(validate.evaluate(source), allow_nan=False))

    assert direct["is_valid"] is is_valid
    outputs = direct["outputs"]
    assert type(outputs["maximum"]) is type(maximum)
    assert outputs["maximum"] == maximum
    assert outputs["reason"] == reason
    assert direct["theta"] == (outputs["theta"] if is_valid else 0.0)

    result = CascadeEvaluator(load_problem(PROBLEM)).evaluate(source, None)
    assert result.is_valid is is_valid
    assert result.metadata["program_outputs"]["value"] == outputs
