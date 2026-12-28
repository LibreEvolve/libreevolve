"""Offline contracts for bounded symbolic expression scoring."""
import math
import sys
from collections.abc import Sequence

import pytest

from libreevolve.problems.benchmarks.symbolic_regression import (
    evaluate_expression,
    score_expression,
)


def test_exact_and_bloated_expression_scores():
    samples = [({"x": x}, x * x + 2 * x + 1) for x in (-2.0, 0.0, 3.0)]
    exact = score_expression("x*x + 2*x + 1", samples)
    bloated = score_expression("x*x + 2*x + 1 + 0", samples)
    assert exact.neg_rmse == bloated.neg_rmse == 0.0
    assert exact.simplicity > bloated.simplicity
    # BinOp, Name and Constant nodes count, but operator and context nodes do not.
    assert exact.simplicity == 1 / 9


def test_functions_operators_and_rmse():
    assert evaluate_expression("sin(x) + sqrt(9) - abs(-2) + 2**3 / 4", {"x": 0}) == 3
    result = score_expression("x", [({"x": 0}, 1), ({"x": 2}, 0)])
    assert result.neg_rmse == pytest.approx(-math.sqrt(2.5))
    assert result.simplicity == 1


@pytest.mark.parametrize("expr", [
    "__import__('os')", "x.__class__", "sin(x, x)", "sin(x=1)",
    "unknown(x)", "sin(*[x])", "[x for x in (1,)]", "x[0]", "x < 1",
    "1 if x else 2", "True", "1; 2", "import os", "x // 2", "x % 2",
    "missing", "1e999", "'1'", "2 ** 1000", "2 ** -1000",
    "1 / 0", "sqrt(-1)", "log(0)", "(-1) ** 0.5", "exp(1000)",
    "1e308 * 1e308", "-" * 80 + "1", "1+" * 5000 + "1",
])
def test_invalid_expressions_fail(expr):
    with pytest.raises(ValueError):
        evaluate_expression(expr, {"x": 1})


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), True, "1", 10**400])
def test_nonfinite_or_invalid_sample_values_fail(value):
    with pytest.raises(ValueError):
        score_expression("x", [({"x": value}, 1)])
    with pytest.raises(ValueError):
        score_expression("x", [({"x": 1}, value)])


def test_invalid_samples_and_arithmetic_overflow_fail():
    with pytest.raises(ValueError):
        score_expression("x", [])
    with pytest.raises(ValueError):
        score_expression("x", [({"x": 1e308}, -1e308)])
    with pytest.raises(ValueError):
        evaluate_expression("x", {"x": 1, "bad": float("nan")})


def test_complexity_and_sample_limits():
    assert evaluate_expression("-" * 31 + "1", {}) == -1
    with pytest.raises(ValueError):
        evaluate_expression("-" * 32 + "1", {})
    # A balanced tree stays shallow while exceeding the node limit.
    tree = "x"
    for _ in range(8):
        tree = f"({tree}+{tree})"
    with pytest.raises(ValueError):
        evaluate_expression(tree, {"x": 1})
    with pytest.raises(ValueError):
        score_expression("1", [({}, 1)] * 10001)


def test_intermediate_nonfinite_and_stable_rmse():
    with pytest.raises(ValueError):
        evaluate_expression("(x*x)*0", {"x": 1e308})
    result = score_expression("0", [({}, 1e200), ({}, -1e200)])
    assert result.neg_rmse == pytest.approx(-1e200)


@pytest.mark.parametrize("target, size", [(5e-324, 9), (sys.float_info.max, 2)])
def test_equal_error_magnitudes_preserve_extreme_rmse(target, size):
    samples = [({}, target)] * size
    assert score_expression("0", samples).neg_rmse == -target


def test_mapping_and_sample_shape_validation():
    for variables in (None, {"__hidden": 1}, {"not a name": 1}):
        with pytest.raises(ValueError):
            evaluate_expression("1", variables)
    for samples in (None, [({},)], [({}, 1, 2)], [1]):
        with pytest.raises(ValueError):
            score_expression("1", samples)


def test_sample_names_follow_python_identifier_normalization():
    assert evaluate_expression("K", {"K": 2}) == 2
    assert score_expression("K", [({"K": 2}, 2)]).neg_rmse == 0


@pytest.mark.parametrize("variables", [{"K": 2, "K": 7}, {"K": 7, "K": 2}])
def test_ambiguous_sample_names_are_rejected(variables):
    with pytest.raises(ValueError, match="duplicate variable name"):
        score_expression("K", [(variables, 7)])


def test_normalized_private_name_is_rejected():
    with pytest.raises(ValueError, match="invalid variable name"):
        evaluate_expression("1", {"_＿hidden": 2})


def test_sample_length_overflow_is_a_validation_error():
    with pytest.raises(ValueError, match="expected a nonempty bounded sample sequence"):
        score_expression("1", range(10**30))


def test_expression_and_pair_length_overflow_are_validation_errors():
    class LongExpression(str):
        def __len__(self):
            return sys.maxsize + 1

    class LongPair(tuple):
        def __len__(self):
            return sys.maxsize + 1

    with pytest.raises(ValueError, match="invalid expression length"):
        evaluate_expression(LongExpression("1"), {})
    with pytest.raises(ValueError, match="sample pairs"):
        score_expression("1", [LongPair(({}, 1))])


def test_underreported_expression_length_is_rejected():
    class ShortExpression(str):
        def __len__(self):
            return 1

    with pytest.raises(ValueError, match="invalid expression length"):
        evaluate_expression(ShortExpression(" " * 1000000 + "1"), {})


def test_sample_iteration_is_bounded_and_must_not_be_empty():
    class MisreportedSamples(list):
        def __len__(self):
            return 1

    with pytest.raises(ValueError, match="nonempty bounded sample sequence"):
        score_expression("1", MisreportedSamples([({}, 1)] * 10001))
    with pytest.raises(ValueError, match="nonempty bounded sample sequence"):
        score_expression("1", MisreportedSamples())


def test_custom_sample_iteration_stops_at_the_limit():
    class EndlessSamples(Sequence):
        def __len__(self):
            return 1

        def __getitem__(self, index):
            return ({}, 1)

    assert score_expression("1", [({}, 1)] * 10000).neg_rmse == 0
    with pytest.raises(ValueError, match="nonempty bounded sample sequence"):
        score_expression("1", EndlessSamples())


def test_sample_pair_subclasses_cannot_misreport_shape():
    class MisreportedPair(tuple):
        def __len__(self):
            return 2

    with pytest.raises(ValueError, match="sample pairs"):
        score_expression("1", [MisreportedPair(({}, 1, 2))])

    class MisleadingIterator(list):
        def __iter__(self):
            return iter([{}, 1, 2])

    with pytest.raises(ValueError, match="sample pairs"):
        score_expression("1", [MisleadingIterator([{}, 1])])
