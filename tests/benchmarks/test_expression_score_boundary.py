"""Boundary checks for expression scores using completed records only."""

import decimal

import pytest

from libreevolve.problems.examples.candidate_runner_expression import validate


def record(stdout="42", returncode=0):
    return {
        "status": "completed",
        "language_runner": "expression",
        "build_system": "expression_copy",
        "execution_environment": {"type": "host_subprocess_v1"},
        "runner": {
            "returncode": returncode,
            "timed_out": False,
            "stdout_truncated": False,
            "stdout": stdout,
        },
    }


def score(execution):
    return validate.evaluate("", "", {"candidate_runner": execution})


INVALID = {"score": 0.0, "is_valid": False}


@pytest.mark.parametrize(
    "output",
    ["1e+999999999999999999999999", "1e-999999999999999999999999",
     "-1e+999999999999999999999999", "-1e-999999999999999999999999"],
)
def test_unrepresentable_decimal_is_invalid_and_next_call_is_repeatable(output):
    expected = score(record("4.2e1"))
    assert expected == {"score": 1.0, "is_valid": True}
    assert score(record(output)) == INVALID
    assert score(record("4.2e1")) == expected


@pytest.mark.parametrize("output", [42, 42.0, True, None, [], {}])
def test_stdout_must_be_text(output):
    assert score(record(output)) == INVALID


@pytest.mark.parametrize("returncode", [False, True, 0.0, "0", None])
def test_returncode_must_be_plain_integer(returncode):
    assert score(record(returncode=returncode)) == INVALID


@pytest.mark.parametrize(
    "execution",
    [None, [], "completed", 1, {"runner": []}, {"runner": "x"},
     {"execution_environment": []}, {"execution_environment": "x"}],
)
def test_malformed_nested_records_are_invalid(execution):
    if isinstance(execution, dict):
        execution = {**record(), **execution}
    assert score(execution) == INVALID


def test_valid_large_finite_value_can_underflow_float_score():
    assert score(record("1e400")) == {"score": 0.0, "is_valid": True}


def test_nonfinite_conversion_and_distance_are_invalid(monkeypatch):
    context = decimal.Context(prec=5, Emax=1, Emin=-1)
    context.traps[decimal.Overflow] = False
    monkeypatch.setattr(validate, "_CONTEXT", context)
    assert score(record("1e2")) == INVALID
    assert score(record("-99")) == INVALID


def test_representable_extreme_can_have_zero_score():
    assert score(record(f"1e{decimal.MAX_EMAX}")) == {"score": 0.0, "is_valid": True}
