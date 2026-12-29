"""Offline paired-score and model-comparison diagnostics."""

from fractions import Fraction
import math

import pytest

from libreevolve.tools import proxy_calibration
from libreevolve.tools.proxy_calibration import (
    ModelConfiguration,
    ScoreObservation,
    compare_configurations,
    evaluate_proxy,
)


def scores(values):
    return [ScoreObservation(str(i), value) for i, value in enumerate(values)]


@pytest.mark.parametrize("direction,threshold,expected", [
    ("maximize", Fraction(7, 10), "meets_threshold"),
    ("maximize", Fraction(7, 10) + Fraction(1, 10**20), "below_threshold"),
    ("minimize", Fraction(-7, 10), "meets_threshold"),
    ("minimize", -0.7, "below_threshold"),  # This float is just above -7/10.
])
def test_exact_threshold_with_rounded_correlation(direction, threshold, expected):
    result = evaluate_proxy(scores([1, 2, 3, 4, 5]), scores([2, 3, 1, 4, 5]),
                            k=1, threshold=threshold, full_direction=direction)
    assert result.spearman == (0.7 if direction == "maximize" else -0.7)
    assert result.status == expected


def test_maximum_threshold_requires_identical_ranks_despite_rounding():
    norm = 10**20
    dot = norm - 1
    assert dot / math.sqrt(norm ** 2) == 1.0
    assert not proxy_calibration._meets_threshold(dot, norm ** 2, 1)
    assert proxy_calibration._meets_threshold(norm, norm ** 2, 1)
    assert proxy_calibration._meets_threshold(dot, norm ** 2, 0.99)


def test_agreement_reversal_directions_and_threshold():
    full = scores([1, 2, 3, 4])
    result = evaluate_proxy(scores([1, 2, 3, 4]), full, k=2, threshold=1)
    assert result.spearman == pytest.approx(1)
    assert result.top_k_recall == 1
    assert result.status == "meets_threshold"
    result = evaluate_proxy(scores([4, 3, 2, 1]), full, k=2, threshold=0)
    assert result.spearman == pytest.approx(-1)
    assert result.top_k_recall == 0
    assert result.status == "below_threshold"
    result = evaluate_proxy(scores([4, 3, 2, 1]), full, k=2, threshold=1,
                            proxy_direction="minimize")
    assert result.status == "meets_threshold"
    assert result.top_k_recall == 1


def test_ties_use_average_ranks_and_boundary_id_order():
    proxy = [ScoreObservation("b", 2), ScoreObservation("a", 2), ScoreObservation("c", 1)]
    full = [ScoreObservation("c", 1), ScoreObservation("b", 3), ScoreObservation("a", 2)]
    result = evaluate_proxy(proxy, full, k=1, threshold=0)
    assert result.spearman == pytest.approx(math.sqrt(3) / 2)
    assert result.top_k_recall == 0  # proxy chooses a, full chooses b
    assert evaluate_proxy(proxy[::-1], full[::-1], k=1, threshold=0) == result


@pytest.mark.parametrize("proxy,full", [
    (scores([1]), scores([1, 2])),
    ([ScoreObservation("x", 1), ScoreObservation("x", 2)], scores([1, 2])),
    ([ScoreObservation("", 1)], [ScoreObservation("", 1)]),
    (scores([float("nan")]), scores([1])),
    (scores([1]), scores([float("inf")])),
    (scores([True]), scores([1])),
])
def test_invalid_observations_rejected(proxy, full):
    with pytest.raises(ValueError):
        evaluate_proxy(proxy, full, k=1, threshold=0)


@pytest.mark.parametrize("kwargs", [
    {"k": 0, "threshold": 0}, {"k": 3, "threshold": 0},
    {"k": True, "threshold": 0}, {"k": 1, "threshold": float("nan")},
    {"k": 1, "threshold": 1.1}, {"k": 1, "threshold": 0, "full_direction": "up"},
])
def test_invalid_parameters(kwargs):
    with pytest.raises(ValueError):
        evaluate_proxy(scores([1, 2]), scores([1, 2]), **kwargs)


def test_insufficient_evidence():
    for proxy, full in [(scores([1]), scores([2])),
                        (scores([1, 1]), scores([1, 2])),
                        (scores([1, 2]), scores([2, 2]))]:
        result = evaluate_proxy(proxy, full, k=1, threshold=0)
        assert result.status == "insufficient_evidence"
        assert result.spearman is None
        assert result.top_k_recall is not None


def test_pareto_comparison_deterministic_and_unknown():
    configs = [ModelConfiguration("small", 2, 8), ModelConfiguration("large", 5, 10),
               ModelConfiguration("worse", 5, 8), ModelConfiguration("equal", 2, 8),
               ModelConfiguration("unknown", None, 100)]
    result = compare_configurations(configs)
    assert result.nondominated == ("equal", "large", "small")
    assert result.dominated == ("worse",)
    assert result.unranked == ("unknown",)
    assert compare_configurations(configs[::-1]) == result
    assert compare_configurations(configs, quality_direction="minimize").nondominated == ("equal", "small")


@pytest.mark.parametrize("configs", [
    [ModelConfiguration("a", -1, 1)], [ModelConfiguration("a", float("inf"), 1)],
    [ModelConfiguration("a", 1, float("nan"))], [ModelConfiguration("", 1, 2)],
    [ModelConfiguration("a", 1, 1), ModelConfiguration("a", 2, 2)],
])
def test_invalid_configurations(configs):
    with pytest.raises(ValueError):
        compare_configurations(configs)


@pytest.mark.parametrize("low", [2**53, 10**400], ids=["float-rounding", "float-overflow"])
def test_adjacent_large_scores_preserve_order(low):
    result = evaluate_proxy(scores([low, low + 1]), scores([1, 2]), k=1, threshold=1)
    assert result.top_k_recall == 1
    assert result.spearman == 1
    assert result.status == "meets_threshold"


def test_adjacent_large_costs_and_qualities_preserve_dominance():
    low = 2**53
    result = compare_configurations([
        ModelConfiguration("best", low, low),
        ModelConfiguration("pricier", low + 1, low),
        ModelConfiguration("worse", low, low + 1),
    ], quality_direction="minimize")
    assert result.nondominated == ("best",)
    assert result.dominated == ("pricier", "worse")


def test_fractional_scores_preserve_order():
    high = 1 + Fraction(1, 2**54)
    result = evaluate_proxy(scores([Fraction(1), high]), scores([1, 2]), k=1, threshold=1)
    assert result.top_k_recall == 1
    assert result.spearman == 1
    assert result.status == "meets_threshold"


def test_fractional_cost_and_quality_preserve_dominance():
    high = 1 + Fraction(1, 2**54)
    result = compare_configurations([
        ModelConfiguration("best", 1.0, 1.0),
        ModelConfiguration("pricier", high, 1.0),
        ModelConfiguration("worse", 1.0, high),
    ], quality_direction="minimize")
    assert result.dominated == ("pricier", "worse")


def test_fractional_threshold_above_one_is_rejected():
    with pytest.raises(ValueError, match="threshold"):
        evaluate_proxy(scores([1, 2]), scores([1, 2]), k=1, threshold=1 + Fraction(1, 2**54))


def test_tiny_negative_cost_is_rejected():
    with pytest.raises(ValueError, match="cost"):
        compare_configurations([ModelConfiguration("negative", -Fraction(1, 10**400), 1)])


def test_kendall_tau_b_agreement_reversal_and_direction_reversal():
    full = scores([1, 2, 3, 4])
    assert evaluate_proxy(scores([1, 2, 3, 4]), full, k=2, threshold=0).kendall_tau_b == 1
    assert evaluate_proxy(scores([4, 3, 2, 1]), full, k=2, threshold=0).kendall_tau_b == -1
    result = evaluate_proxy(scores([4, 3, 2, 1]), full, k=2, threshold=0,
                            proxy_direction="minimize")
    assert result.kendall_tau_b == 1


def test_kendall_tau_b_counts_one_sided_and_joint_ties():
    one_sided = evaluate_proxy(scores([1, 1, 3]), scores([1, 2, 3]),
                               k=1, threshold=0)
    assert one_sided.kendall_tau_b == pytest.approx(math.sqrt(2 / 3))

    # One pair is tied on both sides; the other two pairs are concordant.
    joint = evaluate_proxy(scores([1, 1, 2]), scores([1, 1, 3]),
                           k=1, threshold=0)
    assert joint.kendall_tau_b == 1

    # A proxy tie and a different full tie leave one concordant pair.
    mixed = evaluate_proxy(scores([1, 1, 2]), scores([1, 2, 2]),
                           k=1, threshold=0)
    assert mixed.kendall_tau_b == 0.5


def test_kendall_tau_b_is_undefined_without_variation_or_pairs():
    assert evaluate_proxy(scores([1]), scores([2]), k=1, threshold=0).kendall_tau_b is None
    assert evaluate_proxy(scores([1, 1]), scores([1, 2]), k=1,
                          threshold=0).kendall_tau_b is None
    assert evaluate_proxy(scores([1, 2]), scores([2, 2]), k=1,
                          threshold=0).kendall_tau_b is None


def test_kendall_tau_b_preserves_exact_large_and_fractional_ordering():
    low = 2**53
    assert evaluate_proxy(scores([low, low + 1]), scores([1, 2]),
                          k=1, threshold=0).kendall_tau_b == 1
    high = 1 + Fraction(1, 2**54)
    assert evaluate_proxy(scores([Fraction(1), high]), scores([1, 2]),
                          k=1, threshold=0).kendall_tau_b == 1


def test_kendall_avoids_quadratic_score_comparisons(monkeypatch):
    comparisons = 0

    class CountedScore(int):
        def __lt__(self, other):
            nonlocal comparisons
            comparisons += 1
            return super().__lt__(other)

        def __gt__(self, other):
            nonlocal comparisons
            comparisons += 1
            return super().__gt__(other)

    # Instrument scores after validation, which normalizes integers to plain int.
    observations = proxy_calibration._observations

    def counted(items):
        return {key: CountedScore(value) for key, value in observations(items).items()}

    monkeypatch.setattr(proxy_calibration, "_observations", counted)
    n = 512
    # Swapping the halves inverts exactly half the sample against the other half.
    full = [(i + n // 2) % n for i in range(n)]
    result = evaluate_proxy(scores(range(n)), scores(full), k=1, threshold=0)
    assert result.kendall_tau_b == pytest.approx(-1 / (n - 1))
    assert comparisons < 10 * n * n.bit_length()
