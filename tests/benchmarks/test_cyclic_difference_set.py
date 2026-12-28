"""Exact, offline checks for cyclic difference set scoring."""

from collections import Counter

import pytest

from libreevolve.problems.examples.cyclic_difference_set.validate import score_difference_set


WITNESSES = [
    (7, 3, 1, [0, 1, 3]),
    (13, 4, 1, [0, 1, 3, 9]),
    (21, 5, 1, [0, 1, 4, 14, 16]),
    (31, 6, 1, [0, 1, 3, 8, 12, 18]),
    (73, 9, 1, [0, 1, 3, 7, 15, 31, 36, 54, 63]),
]


@pytest.mark.parametrize(('v', 'k', 'lam', 'witness'), WITNESSES)
def test_exact_witness_and_translation(v, k, lam, witness):
    for shift in (0, 1, v - 1):
        result = score_difference_set(v, k, lam, [(x + shift) % v for x in witness])
        assert result == {
            'is_valid': True,
            'exact_lambda_match': 1,
            'negative_l1_deviation': 0,
            'reason': None,
        }


def test_near_miss_counts_all_nonzero_bins():
    v, k, lam, witness = WITNESSES[-1]
    perturbed = witness[:-1] + [64]
    counts = Counter((a - b) % v for a in perturbed for b in perturbed if a != b)
    deviation = sum(abs(counts[r] - lam) for r in range(1, v))
    assert deviation == 24
    assert sum(counts[r] == 0 for r in range(1, v)) == 12
    result = score_difference_set(v, k, lam, perturbed)
    assert result == {
        'is_valid': True,
        'exact_lambda_match': 0,
        'negative_l1_deviation': -deviation,
        'reason': 'non_uniform_differences',
    }


@pytest.mark.parametrize(('elements', 'reason'), [
    ([0, 1], 'wrong_cardinality'),
    ((0, 1, 3), 'wrong_cardinality'),
    ([0, 1, 1], 'duplicate_element'),
    ([0, 1, 7], 'invalid_element'),
    ([-1, 1, 3], 'invalid_element'),
    ([False, 1, 3], 'invalid_element'),
    ([0.0, 1, 3], 'invalid_element'),
])
def test_malformed_inputs_are_not_scored(elements, reason):
    assert score_difference_set(7, 3, 1, elements) == {
        'is_valid': False,
        'exact_lambda_match': 0,
        'negative_l1_deviation': None,
        'reason': reason,
    }


def test_unsupported_and_non_integer_parameters_are_rejected():
    for params in [(7, 3, 2), (True, 3, 1), (7.0, 3, 1), (7, 3, True)]:
        result = score_difference_set(*params, [0, 1, 3])
        assert result['is_valid'] is False
        assert result['reason'] == 'unsupported_parameters'
        assert result['negative_l1_deviation'] is None
