import math

import numpy as np
import pytest

from libreevolve.problems.benchmarks.low_rank_completion import (
    CompletionCase,
    make_cases,
)


def test_exact_and_hand_computed_missing_error():
    truth = np.array([[3.0, 4.0], [0.0, 12.0]])
    case = CompletionCase(truth, np.array([[True, False], [True, False]]))
    assert case.relative_error(truth) == 0.0
    recovered = np.array([[3.0, 7.0], [0.0, 8.0]])
    assert case.relative_error(recovered) == pytest.approx(5 / np.sqrt(160))


@pytest.mark.parametrize("truth, recovered, expected", [
    ([[0., 1.]], [[0., 1e200]], 1e200),
    ([[0., 1., 0.]], [[0., 1., 1e-200]], 1e-200),
    ([[0., 1e-200]], [[0., 1e200]], np.inf),
    ([[0., 1e308]], [[0., -1e308]], 2.0),
])
def test_missing_error_at_extreme_scales(truth, recovered, expected):
    mask = [[True] + [False] * (len(truth[0]) - 1)]
    case = CompletionCase(truth, mask)
    assert case.relative_error(recovered) == pytest.approx(expected, rel=1e-12, abs=0)


def test_combined_small_residuals_produce_subnormal_relative_error():
    truth = [[0.0, 2.0**1023, 0.0, 0.0, 0.0, 0.0]]
    recovered = [[0.0, 2.0**1023, *([2.0**-52] * 4)]]
    case = CompletionCase(truth, [[True, False, False, False, False, False]])
    assert case.relative_error(recovered) == math.ulp(0.0)


def test_zero_reference_norm():
    case = CompletionCase(np.zeros((2, 2)), np.array([[True, False], [True, False]]))
    assert case.relative_error(np.zeros((2, 2))) == 0.0
    with pytest.raises(ValueError, match="zero"):
        case.relative_error(np.array([[0.0, 1.0], [0.0, 0.0]]))


@pytest.mark.parametrize("recovered", [
    [[1.0, 2.0]],
    [[1.0, np.nan], [3.0, 4.0]],
    [[1.0, np.inf], [3.0, 4.0]],
    [[1.0, 2j], [3.0, 4.0]],
    [[1.0, 2.0], [9.0, 4.0]],
    [["1", "2"], ["3", "4"]],
])
def test_invalid_recovery_is_rejected(recovered):
    case = CompletionCase(np.array([[1., 2.], [3., 4.]]),
                          np.array([[True, False], [True, False]]))
    with pytest.raises(ValueError):
        case.relative_error(recovered)


def test_fidelity_tolerance_and_inputs_are_independent():
    truth = np.array([[1., 2.], [3., 4.]])
    mask = np.array([[True, False], [True, False]])
    case = CompletionCase(truth, mask)
    truth[:] = 0
    mask[:] = False
    observed, exposed_mask = case.inputs()
    np.testing.assert_array_equal(observed, [[1., 0.], [3., 0.]])
    observed[:] = 99
    exposed_mask[:] = False
    assert case.relative_error([[1. + 1e-9, 2.], [3., 4.]]) == 0
    np.testing.assert_array_equal(case.inputs()[0], [[1., 0.], [3., 0.]])


def test_seeded_disjoint_fixtures_replay_without_global_rng_changes():
    np.random.seed(123)
    expected = np.random.random(3)
    np.random.seed(123)
    train, test = make_cases(seed=42, shape=(8, 7), rank=2,
                             train_density=0.6, test_density=0.3)
    np.testing.assert_array_equal(np.random.random(3), expected)
    train2, test2 = make_cases(seed=42, shape=(8, 7), rank=2,
                               train_density=0.6, test_density=0.3)
    for a, b in [(train, train2), (test, test2)]:
        observed, mask = a.inputs()
        observed2, mask2 = b.inputs()
        np.testing.assert_array_equal(observed, observed2)
        np.testing.assert_array_equal(mask, mask2)
        assert mask.any() and (~mask).any()
    assert test.inputs()[1].sum() < train.inputs()[1].sum()
    # The two fixtures are independent matrices as well as independent masks.
    assert not np.array_equal(train.inputs()[0], test.inputs()[0])
    other_train, _ = make_cases(seed=43, shape=(8, 7), rank=2,
                                train_density=0.6, test_density=0.3)
    assert not np.array_equal(train.inputs()[0], other_train.inputs()[0])


@pytest.mark.parametrize("kwargs", [
    {"shape": (1, 1)}, {"shape": (0, 4)}, {"shape": (3, 4), "rank": 4},
    {"train_density": 1.0}, {"test_density": 0},
    {"train_density": 0.3, "test_density": 0.3},
    {"shape": (2, 2), "train_density": 0.4, "test_density": 0.3},
])
def test_invalid_fixture_parameters(kwargs):
    with pytest.raises(ValueError):
        make_cases(seed=1, **kwargs)


@pytest.mark.parametrize("truth, mask", [
    ([[1., 2.]], [[True, True]]),
    ([[1., 2.]], [[False, False]]),
    ([[1., np.nan]], [[True, False]]),
    ([[1., 2.]], [[1, 0]]),
    ([[1., 2.]], [[True], [False]]),
])
def test_invalid_case(truth, mask):
    with pytest.raises(ValueError):
        CompletionCase(truth, mask)
