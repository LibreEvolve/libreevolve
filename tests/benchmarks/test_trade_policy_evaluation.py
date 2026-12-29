"""Candidate-facing bilateral-trade task and trusted evaluation boundary."""

from fractions import Fraction
from pathlib import Path

import pytest

from libreevolve.problems.benchmarks.bilateral_trade import validate


SEED = Path(
    "libreevolve/problems/benchmarks/bilateral_trade/initial_programs/seed.py"
)


def test_seed_path_matches_hand_computed_trade_example():
    result = validate.evaluate(SEED.read_text(encoding="utf-8"))

    assert result == {
        "fb_over_ro": float(Fraction(8, 7)),
        "first_best_gft": 0.5,
        "random_offerer_gft": 0.4375,
        "is_valid": True,
    }


@pytest.mark.parametrize(
    "source",
    [
        "def seller_cdf():\n    return (0.0, 0.5)\n",  # wrong length
        "def seller_cdf():\n    return (0, 0.5, 0.9)\n",  # does not end at one
        "def seller_cdf():\n    return (0, -0.1, 1)\n",  # negative mass
        "def seller_cdf():\n    return (0.5, 0.4, 1)\n",  # decreasing CDF
        "def seller_cdf():\n    return {'cdf': (1, 1, 1)}\n",
        "def seller_cdf():\n    return (float('nan'), 1, 1)\n",
        "def seller_cdf():\n    return (1, 1, 1)\n\nscore = 1.2\n",
        "def seller_cdf():\n    return (1, 1, 1)\n\nprecomputed_score = 1.2\n",
        "def seller_cdf():\n    return {'cdf': (1, 1, 1), 'score': 1.2}\n",
    ],
)
def test_malformed_cdfs_and_precomputed_scores_are_rejected(source):
    result = validate.evaluate(source)
    assert result["is_valid"] is False
    assert result["fb_over_ro"] == 0.0
    assert all(value >= 0 and value < float("inf") for value in result.values()
               if isinstance(value, float))


def test_zero_denominator_has_finite_zero_fitness():
    source = "def seller_cdf():\n    return (0, 0, 1)\n"
    result = validate.evaluate(source)
    assert result["is_valid"] is True
    assert result["fb_over_ro"] == 0.0
    assert result["first_best_gft"] == 0.0
    assert result["random_offerer_gft"] == 0.0


def test_oracle_ratio_is_exact_for_hand_example():
    assert validate.score(
        validate.distribution_from_cdf((0, 1, 2), (Fraction(1, 4), Fraction(1, 2), 1)),
        validate.equal_revenue_buyer(2),
    ).fb_over_ro == Fraction(8, 7)
