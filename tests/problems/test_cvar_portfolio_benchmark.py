"""Offline tests for the synthetic portfolio scorer and bundled example."""
from collections import deque
from fractions import Fraction
from itertools import permutations
import json
from pathlib import Path

import numpy as np
import pytest

from libreevolve.cli_benchmarks import scaffold_problem
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.benchmarks.cvar_portfolio import (
    empirical_cvar, generate_scenario_sets, score_allocation, validate_allocation,
)
from libreevolve.problems.examples.cvar_portfolio_opt import validate
from libreevolve.problems.loader import load_problem


def test_scenarios_reproducible_independent_and_local():
    np.random.seed(17)
    expected = np.random.random()
    np.random.seed(17)
    first = generate_scenario_sets(4, 9, n_assets=3, n_scenarios=200)
    assert np.random.random() == expected
    again = generate_scenario_sets(4, 9, n_assets=3, n_scenarios=200)
    for a, b in zip(first, again):
        np.testing.assert_array_equal(a, b)
    different_stress = generate_scenario_sets(4, 10, n_assets=3, n_scenarios=200)
    np.testing.assert_array_equal(first[0], different_stress[0])
    np.testing.assert_array_equal(first[1], different_stress[1])
    assert not np.array_equal(first[2], different_stress[2])
    different_train = generate_scenario_sets(5, 9, n_assets=3, n_scenarios=200)
    np.testing.assert_array_equal(first[0], different_train[0])
    assert not np.array_equal(first[1], different_train[1])
    np.testing.assert_array_equal(first[2], different_train[2])
    assert not np.array_equal(first[1], first[2])
    assert np.corrcoef(first[1].T)[0, 1] > 0.1
    assert first[2].std() > first[1].std()


@pytest.mark.parametrize("seed", [0, 4, np.uint64(17)])
def test_equal_seeds_rejected(seed):
    with pytest.raises(ValueError, match="train_seed and stress_seed must differ"):
        generate_scenario_sets(int(seed), seed)


def test_fractional_tail_with_ties_and_small_samples():
    # 30 losses: worst loss 10 plus half of the next loss 4, divided by 1.5.
    losses = np.array([10, 4, 4] + [0] * 27)
    assert empirical_cvar(-losses) == pytest.approx(8.0)
    assert empirical_cvar([0.2, -0.3]) == pytest.approx(0.3)
    assert empirical_cvar([0.1]) == pytest.approx(-0.1)


def test_fractional_tail_cancels_exactly():
    # The worst loss cancels one tenth of the next loss.
    returns = np.array([-1e16] + [1e17] * 21)
    assert empirical_cvar(returns) == 0.0
    assert score_allocation([1], [0], returns[:, None], [1], 0) == 0.0


def test_two_whole_losses_cancel_half_the_next_loss():
    returns = np.array([-2e16, -1e16] + [6e16] * 48)
    assert empirical_cvar(returns) == 0.0
    assert score_allocation([1], [0], returns[:, None], [1], 0) == 0.0


def test_inverse_volatility_fixture_beats_equal_weights():
    scenarios = np.array([[-0.20, -0.02], [0.20, 0.02]] * 20)
    expected = [0.01, 0.01]
    equal = [0.5, 0.5]
    inverse_vol = [1 / 11, 10 / 11]
    assert score_allocation(inverse_vol, expected, scenarios, equal, 1) > score_allocation(
        equal, expected, scenarios, equal, 1
    )
    assert score_allocation(equal, expected, scenarios, equal, 0) == pytest.approx(-0.10)


def test_turnover_cap_is_inclusive_in_every_asset_order():
    current = np.array([0.75, 0.03, 0.03, 0.03, 0.16])
    previous = np.array([1, 0, 0, 0, 0])
    below = np.nextafter(0.5, 0.0)
    for order in permutations(range(5)):
        weights = current[list(order)]
        prior = previous[list(order)]
        validate_allocation(weights, 5, prior, 0.5)
        with pytest.raises(ValueError, match="turnover"):
            validate_allocation(weights, 5, prior, below)


def test_turnover_cap_preserves_small_weights_in_differences():
    t = 2**-56
    weights = [t, 3 * t, 0.75, 0.25 - 4 * t]
    cap = 2 - 16 * t
    validate_allocation(weights, 4, weights[::-1], cap)
    with pytest.raises(ValueError, match="turnover"):
        validate_allocation(weights, 4, weights[::-1], np.nextafter(cap, 0.0))


def test_turnover_just_above_cap_cannot_round_down_to_it():
    with pytest.raises(ValueError, match="turnover"):
        validate_allocation([0.75, 0.25, 2**-56], 3, [1, 0, 0], 0.5)


def test_simplex_excess_cannot_round_down_to_tolerance():
    with pytest.raises(ValueError, match="sum"):
        validate_allocation([1, Fraction(1, 10_000_000), 2**-80], 3, [1, 0, 0], 1)


def test_turnover_and_simplex_boundaries():
    validate_allocation([0.75, 0.25], 2, [0.5, 0.5], 0.5)
    with pytest.raises(ValueError, match="turnover"):
        validate_allocation([0.75, 0.25], 2, [0.5, 0.5], 0.499999)
    validate_allocation([1.0, 0.000000099], 2, [1, 0], 1)
    with pytest.raises(ValueError, match="sum"):
        validate_allocation([1.0, 0.000000101], 2, [1, 0], 1)


@pytest.mark.parametrize("previous", [False, True])
def test_simplex_tolerance_is_inclusive(previous):
    for excess, valid in [(1e-7, True), (np.nextafter(1e-7, np.inf), False)]:
        allocation = [1.0, excess]
        current, prior = ([1, 0], allocation) if previous else (allocation, [1, 0])
        if valid:
            validate_allocation(current, 2, prior, 1)
        else:
            with pytest.raises(ValueError, match="sum"):
                validate_allocation(current, 2, prior, 1)


@pytest.mark.parametrize("count", [30, 40, 60])
@pytest.mark.parametrize("value", [1e308, -1e308])
def test_large_finite_cvar_and_score(count, value):
    returns = np.full(count, value)
    assert empirical_cvar(returns) == pytest.approx(-value)
    assert score_allocation([1], [0], returns.reshape(-1, 1), [1], 0) == pytest.approx(value)


def test_large_mixed_fractional_tail_and_invalid_allocation():
    # Worst 1.5 losses are 1e308 and half of -1e308.
    assert empirical_cvar([-1e308] + [1e308] * 29) == pytest.approx(1e308 / 3)
    with pytest.raises(ValueError, match="sum"):
        validate_allocation([1e308, 1e308], 2, [1, 0], 1)


@pytest.mark.parametrize("weights", [
    [1], [0.5, 0.5, 0], [-0.1, 1.1], [float('nan'), 0.5],
    [float('inf'), 0], [0.5 + 0j, 0.5], [True, 0], ['0.5', 0.5],
    [[0.5, 0.5]], [0.4, 0.4],
])
def test_invalid_weights_rejected_without_mutation(weights):
    previous = np.array([0.5, 0.5])
    scenarios = np.array([[0.1, -0.1]])
    with pytest.raises(ValueError):
        score_allocation(weights, [0.1, 0.1], scenarios, previous, 1)
    np.testing.assert_array_equal(previous, [0.5, 0.5])
    np.testing.assert_array_equal(scenarios, [[0.1, -0.1]])


@pytest.mark.parametrize("previous,limit", [
    ([0.5], 1), ([-0.1, 1.1], 1), ([0.4, 0.4], 1),
    ([0.5, 0.5], -1), ([0.5, 0.5], float('nan')), ([0.5, 0.5], True),
])
def test_invalid_constraints_rejected(previous, limit):
    with pytest.raises(ValueError):
        validate_allocation([0.5, 0.5], 2, previous, limit)


@pytest.mark.parametrize("returns,scenarios", [
    ([0.1], [[0.1, 0.2]]), ([0.1, float('nan')], [[0.1, 0.2]]),
    ([0.1, 0.2], []), ([0.1, 0.2], [[0.1]]),
    ([0.1, 0.2], [[0.1, float('inf')]]),
])
def test_invalid_scoring_data_rejected(returns, scenarios):
    with pytest.raises(ValueError):
        score_allocation([0.5, 0.5], returns, scenarios, [0.5, 0.5], 1)


@pytest.mark.parametrize("kwargs", [
    {"train_seed": -1, "stress_seed": 1}, {"train_seed": 1, "stress_seed": True},
    {"train_seed": 1, "stress_seed": 2, "n_assets": 0},
    {"train_seed": 1, "stress_seed": 2, "n_scenarios": 0},
])
def test_invalid_scenario_parameters(kwargs):
    with pytest.raises(ValueError):
        generate_scenario_sets(**kwargs)


@pytest.mark.parametrize("returns", [[], [[0.1]], [float('nan')], [1j]])
def test_invalid_cvar_returns(returns):
    with pytest.raises(ValueError):
        empirical_cvar(returns)


@pytest.mark.parametrize("in_scenarios", [True, False])
def test_projections_preserve_cancellation_in_every_asset_order(in_scenarios):
    weights = [0.25] * 4
    constant = [0.125] * 4
    for row in permutations([1e16, -1, -1e16, 0]):
        expected, sample = (constant, row) if in_scenarios else (row, constant)
        assert score_allocation(weights, expected, [sample], weights, 0) == -0.125


@pytest.mark.parametrize("data", [
    np.array([1, 0], dtype="datetime64[ns]"),
    np.array([1, 0], dtype="timedelta64[ns]"),
    np.ma.array([1, 0], mask=[True, False]),
    np.array([1, 0], dtype="datetime64[ns]").flat,
    np.array([1, 0], dtype="timedelta64[ns]").flat,
], ids=["datetime", "duration", "masked", "flat-datetime", "flat-duration"])
@pytest.mark.parametrize("field", ["weights", "prev_weights", "expected_returns",
                                   "scenarios", "portfolio_returns"])
def test_temporal_and_masked_arrays_rejected(data, field):
    with pytest.raises(ValueError, match=field):
        if field == "portfolio_returns":
            empirical_cvar(data)
        elif field == "weights":
            validate_allocation(data, 2, [1, 0], 0)
        elif field == "prev_weights":
            validate_allocation([1, 0], 2, data, 0)
        elif field == "expected_returns":
            score_allocation([1, 0], data, [[0, 0]], [1, 0], 0)
        else:
            rows = [data] if isinstance(data, np.flatiter) else data[None, :]
            score_allocation([1, 0], [0, 0], rows, [1, 0], 0)


def test_numeric_flat_iterators_remain_valid():
    values = np.array([1, 0])
    assert score_allocation(values.flat, values.flat, [values.flat], values.flat, 0) == 2
    assert empirical_cvar(values.flat) == 0


@pytest.mark.skipif(np.finfo(np.longdouble).nmant <= np.finfo(float).nmant,
                    reason="long double has no extra precision")
def test_longdouble_turnover_boundaries():
    half = np.longdouble(0.5)
    below = np.nextafter(half, np.longdouble(0))
    with pytest.raises(ValueError, match="turnover"):
        validate_allocation([0.75, 0.25], 2, [half, half], below)
    delta = np.spacing(half)
    trade = np.array([half + delta, half - delta])
    validate_allocation(trade, 2, [half, half], 2 * delta)
    for current, previous in [(trade, [half, half]), ([half, half], trade)]:
        with pytest.raises(ValueError, match="turnover"):
            validate_allocation(current, 2, previous, 0)


@pytest.mark.parametrize("dtype", ["datetime64[ns]", "timedelta64[ns]"])
def test_temporal_rows_rejected_in_mixed_scenarios(dtype):
    rows = [np.array([1, 0], dtype=dtype), [0.0, 0.0]]
    with pytest.raises(ValueError, match="scenarios"):
        score_allocation([1, 0], [0, 0], rows, [1, 0], 0)


@pytest.mark.parametrize("container", [list, tuple, deque])
def test_masked_scenario_row_rejected(container):
    rows = container([np.ma.array([-0.9], mask=[True]), [0.1]])
    with pytest.raises(ValueError, match="scenarios"):
        score_allocation([1], [0], rows, [1], 0)


@pytest.mark.parametrize("samples", [
    np.ma.array([[-0.9], [0.1]], mask=False),
    memoryview(np.array([[-0.9], [0.1]])),
])
def test_unmasked_entries_remain_valid(samples):
    assert score_allocation([1], [0], samples, [1], 0) == -0.9


def test_duration_is_neither_a_cap_nor_an_integer_parameter():
    duration = np.timedelta64(1, "ns")
    with pytest.raises(ValueError, match="turnover_limit"):
        validate_allocation([1], 1, [1], duration)
    with pytest.raises(ValueError, match="n_assets"):
        validate_allocation([1], duration, [1], 0)
    with pytest.raises(ValueError, match="train_seed"):
        generate_scenario_sets(duration, 2)
    with pytest.raises(ValueError, match="n_scenarios"):
        generate_scenario_sets(1, 2, n_scenarios=duration)


def test_fractional_constraints_before_float_conversion():
    tiny = Fraction(1, 2**1100)
    with pytest.raises(ValueError, match="nonnegative"):
        validate_allocation([1, -tiny], 2, [1, 0], 1)
    with pytest.raises(ValueError, match="sum"):
        validate_allocation([1, Fraction(1, 10_000_000) + tiny], 2, [1, 0], 1)
    with pytest.raises(ValueError, match="turnover"):
        validate_allocation([0.75, 0.25], 2, [0.5, 0.5], Fraction(1, 2) - tiny)


@pytest.mark.parametrize("in_scenarios", [True, False])
def test_projection_products_cancel_before_rounding(in_scenarios):
    weights = [0.75, 0.25]
    row = [2**53 + 2, -(3 * 2**53 + 8)]
    constant = [0.25, 0.25]
    expected, sample = (constant, row) if in_scenarios else (row, constant)
    assert score_allocation(weights, expected, [sample], weights, 0) == -0.25


def test_integer_tail_preserves_unit_residual():
    returns = [-(10**17 + 1)] + [10**18] * 21
    assert empirical_cvar(returns) == 10 / 11
    assert score_allocation([1], [0], [[x] for x in returns], [1], 0) == -10 / 11


def test_validated_weights_can_be_scored_at_zero_turnover():
    weights = [Fraction(1, 3), Fraction(2, 3)]
    validated = validate_allocation(weights, 2, weights, 0)

    assert score_allocation(validated, [3, 0], [[0, 0]], weights, 0) == 1
    assert validated.tolist() == weights


def test_score_preserves_exact_weights_and_tail_until_subtraction():
    weights = [Fraction(1, 3), Fraction(2, 3)]
    base = 10**18
    scenarios = [[-base, -base], [-base - 1, -base]]
    assert score_allocation(weights, [3 * base, 0], scenarios, weights, 0) == -1 / 3


@pytest.mark.parametrize("previous", [False, True])
def test_exact_decimal_simplex_boundary(previous):
    limit = Fraction(1, 10_000_000)
    allocation = [1, limit]
    current, prior = ([1, 0], allocation) if previous else (allocation, [1, 0])
    validate_allocation(current, 2, prior, 1)
    allocation[1] += Fraction(1, 2**1100)
    with pytest.raises(ValueError, match="sum"):
        validate_allocation(current, 2, prior, 1)


def test_numpy_fraction_weights_cannot_wrap_to_valid_sum():
    weights = [Fraction(np.int64(2**62), 1)] * 4 + [1]
    with pytest.raises(ValueError, match="sum"):
        validate_allocation(weights, 5, [0, 0, 0, 0, 1], 0)


def test_numpy_fraction_tail_does_not_overflow():
    returns = [Fraction(np.int64(10**18), 1)] * 20
    assert empirical_cvar(returns) == -1e18


def test_numpy_fraction_denominator_does_not_overflow_in_projection():
    weights = [0.25, 0.75]
    tiny = Fraction(1, np.int64(2**62))
    assert score_allocation(weights, [0, 0], [[tiny, 0]], weights, 0) == 2**-64


def test_oversized_projection_outside_loss_tail():
    weights = [0.56, 0.34, 0.1]
    samples = [[np.finfo(float).max] * 3, [-1] * 3]
    assert score_allocation(weights, [0] * 3, samples, weights, 0) == -1.0


def test_oversized_projections_cancel_before_score_conversion():
    weights = [0.56, 0.34, 0.1]
    largest = np.finfo(float).max
    assert score_allocation(weights, [largest] * 3, [[-largest] * 3], weights, 0) == 0.0
    with pytest.raises(ValueError, match="score"):
        score_allocation(weights, [largest] * 3, [[0] * 3], weights, 0)


EXAMPLE = Path(validate.__file__).parent
SEED = (EXAMPLE / "initial_programs/seed.py").read_text(encoding="utf-8")
INVERSE_VOL = """
import numpy as np
def allocate_weights(expected_returns, scenarios, prev_weights, turnover_limit):
    inverse = 1 / np.std(scenarios, axis=0)
    delta = inverse / inverse.sum() - prev_weights
    step = min(1.0, 0.99 * turnover_limit / np.abs(delta).sum())
    return (prev_weights + step * delta).tolist()
"""


@pytest.mark.parametrize("evaluate", [validate.evaluate, validate.evaluate_holdout])
def test_example_inverse_volatility_vs_equal_weight_seed(evaluate):
    equal = evaluate(SEED)
    inverse = evaluate(INVERSE_VOL)
    assert equal["is_valid"] is inverse["is_valid"] is True
    assert equal == evaluate("def allocate_weights(*args): return [0.25] * 4")
    assert inverse["return_minus_cvar"] > equal["return_minus_cvar"]
    assert inverse == evaluate(INVERSE_VOL)


def test_only_training_inputs_reach_candidate_and_prior_is_carried(capsys):
    # Reuse a single output buffer and mutate every input after recording it.
    decisions = [[0.5, 0, 0.25, 0.25], [0.75, 0, 0, 0.25], [1, 0, 0, 0], [0.75, 0.25, 0, 0]]
    code = f"""
import json
choices = iter({decisions!r})
buffer = []
def allocate_weights(expected_returns, scenarios, prev_weights, turnover_limit):
    print(json.dumps([expected_returns, scenarios, prev_weights, turnover_limit]))
    expected_returns.clear()
    scenarios[0][:] = [100.0] * 4
    prev_weights.clear()
    buffer[:] = next(choices)
    return buffer
"""
    training = validate.evaluate(code)
    snapshots = capsys.readouterr().out.splitlines()
    reporting = validate.evaluate_holdout(code)
    assert snapshots == capsys.readouterr().out.splitlines()
    assert len(snapshots) == 4
    scores = [[], []]
    previous = [0.25] * 4
    for line, decision, train_seed, stress_seed in zip(
        snapshots, decisions, validate._TRAIN_SEEDS, validate._stress_seeds(), strict=True,
    ):
        expected, train, stress = generate_scenario_sets(train_seed, stress_seed, n_scenarios=200)
        assert json.loads(line) == [expected.tolist(), train.tolist(), previous, 0.5]
        for values, rows in zip(scores, (train, stress)):
            # Independent oracle: 5% of 200 is exactly ten rows.
            values.append(expected @ decision + np.sort(rows @ decision)[:10].mean())
        previous = decision
    for result, values in zip((training, reporting), scores):
        assert result == {"return_minus_cvar": pytest.approx(np.mean(values)), "is_valid": True}
    assert training != reporting


def test_training_never_generates_stress_or_reads_its_seeds(monkeypatch):
    sample = validate._sample_regime

    def training_only(*args, stress):
        assert not stress
        return sample(*args, stress=False)

    monkeypatch.setattr(validate, "_sample_regime", training_only)
    monkeypatch.setattr(validate, "_stress_seeds", lambda: pytest.fail("read stress seeds"))
    assert validate.evaluate(SEED)["is_valid"] is True


@pytest.mark.parametrize("output", [
    "[0.51, -0.01, 0.25, 0.25]",  # negative but within turnover from the first choice
    "[0.5, 0, 0.25, 0.25000011]",  # outside the simplex
    "[0.25, 0.25, 0.25, 0.25 + 2**-54]",  # L1 just over 0.5
    "[float('nan')] * 4", "[True, 0, 0, 0]", "[0.5, 0.5]", "(0.25,) * 4",
])
def test_invalid_second_choice_discards_all_credit(output):
    code = f"""
def allocate_weights(expected, scenarios, prior, limit):
    if prior == [0.25] * 4:
        return [0.5, 0, 0.25, 0.25]
    return {output}
"""
    for evaluate in (validate.evaluate, validate.evaluate_holdout):
        assert evaluate(code) == {"is_valid": False, "return_minus_cvar": 0.0}


def test_stress_fixture_changes_only_reporting_and_rejects_reuse(tmp_path, monkeypatch):
    training = validate.evaluate(SEED)
    stress = validate.evaluate_holdout(SEED)
    monkeypatch.setattr(validate, "__file__", str(tmp_path / "validate.py"))
    fixture = tmp_path / "held_out" / "seeds.json"
    fixture.parent.mkdir()
    fixture.write_text("[21, 22, 23, 24]", encoding="utf-8")
    assert validate.evaluate(SEED) == training
    assert validate.evaluate_holdout(SEED) != stress
    for seeds in ([21, 22, 23, 21], [21, 22, 23, validate._TRAIN_SEEDS[0]]):
        fixture.write_text(json.dumps(seeds), encoding="utf-8")
        with pytest.raises(ValueError, match="distinct non-training"):
            validate.evaluate_holdout(SEED)
        assert validate.evaluate(SEED) == training


def test_scaffold_and_subprocess_training_controls(tmp_path):
    destination = tmp_path / "task"
    report = scaffold_problem("cvar_portfolio_opt", destination)
    assert report.seed_count == 1
    assert not (destination / "held_out").exists()
    problem = load_problem(destination)
    assert problem.primary_metric == "return_minus_cvar"
    assert all(str(seed) not in problem.task_description + SEED for seed in validate._stress_seeds())
    evaluator = CascadeEvaluator(problem)
    valid = evaluator.evaluate(SEED, None)
    assert valid.is_valid, (valid.error, valid.stderr)
    assert valid.metrics == validate.evaluate(SEED)
    assert valid.metrics["return_minus_cvar"] < 0 < valid.fitness < 1
    bundled = CascadeEvaluator(load_problem(EXAMPLE)).evaluate(SEED, None)
    assert bundled.metrics == valid.metrics and bundled.fitness == valid.fitness
    invalid = evaluator.evaluate('''
def allocate_weights(expected, scenarios, prior, limit):
    print("return_minus_cvar=0.01 is_valid=True")
    prior[:] = [1, 0, 0, 0]
    return prior
''', None)
    assert "is_valid=True" in invalid.stdout
    assert invalid.error == "domain_invalid"
    assert not invalid.is_valid and invalid.fitness < 0
    assert invalid.metrics == {"is_valid": False, "return_minus_cvar": 0.0}
