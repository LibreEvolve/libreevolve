"""Offline checks for the small NumPy router experiment."""
import numpy as np
import pytest

from libreevolve.problems.benchmarks import moe_load_balance as moe


def test_ties_capacity_and_stable_softmax():
    routed = moe.route(np.array([[1000., 1000., -1000.]] * 4), k=2, capacity_factor=0.5)
    np.testing.assert_array_equal(routed.selected, [[1, 1, 0]] * 4)
    np.testing.assert_array_equal(routed.accepted, [[1, 1, 0], [1, 1, 0], [0, 0, 0], [0, 0, 0]])
    assert routed.capacity == 2
    assert routed.drop_rate == 0.5
    np.testing.assert_allclose(routed.probs[0], [0.5, 0.5, 0])


def test_aux_gradient_fixed_decisions_and_copies():
    x = np.array([[1.]])
    w = np.array([[0., 0.]])
    def loss(p, mask, load):
        assert mask.tolist() == [[1, 0]]
        assert load.tolist() == [1., 0.]
        value = p[0, 0]
        p[:] = 0
        mask[:] = 0
        load[:] = 0
        return value
    np.testing.assert_allclose(moe.aux_gradient(x, w, loss, k=1), [[0.25, -0.25]], atol=1e-8)
    np.testing.assert_array_equal(w, [[0, 0]])


def test_seeded_training_and_holdout_are_independent():
    x = np.array([[1., 0.], [0., 1.], [1., 1.], [-1., 1.]])
    y = np.array([0, 1, 1, 0])
    a = moe.train([(x, y)], 2, moe.switch_loss, seed=7, steps=4)
    b = moe.train([(x, y)], 2, moe.switch_loss, seed=7, steps=4)
    np.testing.assert_array_equal(a, b)
    before = a.copy()
    train = moe.evaluate([(x, y)], a)
    holdout = moe.evaluate_holdout([(np.ones((4, 2)), np.zeros(4, dtype=int))], a)
    np.testing.assert_array_equal(a, before)
    assert train != holdout
    assert set(holdout) == {'neg_load_cv', 'neg_drop_rate', 'task_loss'}


def test_switch_improves_skew_against_zero():
    rng = np.random.default_rng(5)
    x = np.vstack([rng.normal([1, 0], .3, (9, 2)),
                   rng.normal([0, 1], .3, (3, 2))])
    y = np.zeros(12, dtype=int)
    zero = lambda p, m, f: 0.0
    initial = np.array([[0.4, 0., -0.1], [0.4, 0., -0.1]])
    plain = moe.train([(x, y)], 3, zero, initial_weights=initial, steps=20, learning_rate=0.3, task_weight=0, capacity_factor=1)
    balanced = moe.train([(x, y)], 3, moe.switch_loss, initial_weights=initial, steps=20, learning_rate=0.3, task_weight=0, capacity_factor=1)
    a = moe.evaluate([(x, y)], plain, capacity_factor=1)
    b = moe.evaluate([(x, y)], balanced, capacity_factor=1)
    assert b['neg_load_cv'] > a['neg_load_cv']
    assert b['neg_drop_rate'] > a['neg_drop_rate']
    np.testing.assert_array_equal(plain, initial)
    assert b['task_loss'] > a['task_loss']  # The tradeoff is measured, not hidden.


def test_task_gradient_reduces_cross_entropy():
    x = np.ones((4, 1))
    y = np.zeros(4, dtype=int)
    initial = np.zeros((1, 2))
    trained = moe.train([(x, y)], 2, lambda p, m, f: 0.,
                        initial_weights=initial, steps=4)
    assert moe.evaluate([(x, y)], trained)['task_loss'] < moe.evaluate([(x, y)], initial)['task_loss']


@pytest.mark.parametrize('bad', [lambda p, m, f: [1.], lambda p, m, f: np.nan, lambda p, m, f: np.inf])
def test_reject_invalid_loss_without_mutating_inputs(bad):
    x = np.ones((2, 1))
    initial = np.zeros((1, 2))
    with pytest.raises(ValueError):
        moe.train([(x, np.array([0, 1]))], 2, bad, initial_weights=initial)
    np.testing.assert_array_equal(initial, 0)
    np.testing.assert_array_equal(x, 1)


def test_reject_nonfinite_update_and_invalid_inputs():
    with pytest.raises(ValueError):
        moe.train([(np.ones((2, 1)), np.array([0, 1]))], 2, lambda p, m, f: 0., initial_weights=np.array([[1e308, -1e308]]), learning_rate=1e308, task_weight=1e308)
    with pytest.raises(ValueError):
        moe.route(np.ones((2, 2)), k=3)
    with pytest.raises(ValueError):
        moe.evaluate([(np.ones((1, 1)), np.array([3]))], np.ones((1, 2)))
