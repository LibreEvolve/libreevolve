"""Finite exact encoding checks for bounded vector sequences."""

import inspect
import sys
from itertools import product

import pytest

from libreevolve.problems.benchmarks.sums_differences.sequence_verifier import (
    MAX_PAIR_COUNT,
    verify_finite_encoding,
)


def _brute_force(prefix, bound):
    base = 2 * bound + 1
    encoded = [sum(value * base**index for index, value in enumerate(vector))
               for vector in prefix]
    sums = {tuple(a + b for a, b in zip(left, right))
            for left in prefix for right in prefix}
    differences = {tuple(a - b for a, b in zip(left, right))
                   for left in prefix for right in prefix}
    scalar_sums = {left + right for left in encoded for right in encoded}
    scalar_differences = {left - right for left in encoded for right in encoded}
    return len(sums), len(differences), scalar_sums, scalar_differences


def test_matches_exhaustive_tiny_vector_examples():
    for bound in range(3):
        for dimension in range(1, 3):
            universe = list(product(range(bound + 1), repeat=dimension))
            for mask in range(1, 1 << len(universe)):
                prefix = [vector for index, vector in enumerate(universe)
                          if mask & (1 << index)]
                result = verify_finite_encoding(prefix, bound)
                sum_count, difference_count, scalar_sums, scalar_differences = _brute_force(prefix, bound)
                assert result["is_valid"]
                assert result["sum_count"] == sum_count == len(scalar_sums)
                assert result["difference_count"] == difference_count == len(scalar_differences)


def test_repeated_representations_of_one_sum_are_counted_once():
    result = verify_finite_encoding([(0, 0), (0, 1), (1, 0), (1, 1)], 1)
    assert result["sum_count"] == 9
    assert result["difference_count"] == 9


def test_negative_differences_and_boundary_digits():
    result = verify_finite_encoding([(0, 3), (3, 0)], 3)
    assert result["is_valid"]
    assert result["difference_count"] == 3
    assert result["base"] == 7


def test_encoding_uses_exact_arithmetic_for_large_bounds():
    bound = 10**200
    result = verify_finite_encoding([(0, bound), (bound, 0)], bound)
    assert result["is_valid"]
    assert result["base"] == 2 * bound + 1


@pytest.mark.parametrize(
    ("prefix", "bound", "reason"),
    [([], 1, "empty_prefix"), ([(0,), (0, 1)], 1, "ragged_vectors"),
     ([(0, True)], 1, "invalid_coordinate"), ([(0, 2)], 1, "coordinate_out_of_range"),
     ([(0,)], True, "invalid_bound"), ([(0,)], -1, "invalid_bound"),
     ([()], 1, "invalid_dimension")],
)
def test_rejects_malformed_prefixes(prefix, bound, reason):
    result = verify_finite_encoding(prefix, bound)
    assert not result["is_valid"]
    assert result["reason"] == reason


def test_rejects_boolean_bound():
    result = verify_finite_encoding([(0,)], True)
    assert result["reason"] == "invalid_bound"


def test_pair_limit_is_checked_before_pair_sets_are_built():
    prefix = [(0,), (1,), (2,)]
    result = verify_finite_encoding(prefix, 2, max_pairs=8)
    assert result["reason"] == "pair_limit_exceeded"
    assert result["pair_count"] == 9


def test_pair_limit_configuration_is_validated():
    for limit in (True, 0, -1, 1.5):
        result = verify_finite_encoding([(0,)], 0, max_pairs=limit)
        assert result["reason"] == "invalid_pair_limit"


def test_default_pair_bound_is_finite():
    assert MAX_PAIR_COUNT > 0


@pytest.mark.parametrize("container", [list, tuple])
@pytest.mark.parametrize("is_prefix", [True, False])
def test_rejects_containers_with_misleading_type_equality(container, is_prefix):
    class MisleadingType(type):
        def __eq__(cls, other):
            return other is container

    class MisleadingContainer(container, metaclass=MisleadingType):
        def __len__(self):
            return 1

    if is_prefix:
        prefix = MisleadingContainer([(0,)])
        reason = "invalid_prefix"
    else:
        prefix = [MisleadingContainer([0, 1])]
        reason = "invalid_vector"
    assert verify_finite_encoding(prefix, 1)["reason"] == reason


def test_row_mutation_after_validation_does_not_change_arithmetic():
    row = [0]
    source, start = inspect.getsourcelines(verify_finite_encoding)
    arithmetic_line = start + next(i for i, line in enumerate(source) if line.strip() == "base = 2 * bound + 1")

    def mutate_at_arithmetic(frame, event, arg):
        if frame.f_code is verify_finite_encoding.__code__ and event == "line" and frame.f_lineno == arithmetic_line:
            row[0] = 1
        return mutate_at_arithmetic

    previous_trace = sys.gettrace()
    try:
        sys.settrace(mutate_at_arithmetic)
        result = verify_finite_encoding([row, [1]], 1)
    finally:
        sys.settrace(previous_trace)
    assert row == [1]
    assert result["is_valid"]
    assert result["sum_count"] == 3
    assert result["difference_count"] == 3
