"""Offline diagnostics for paired proxy scores and model configurations.

Numeric inputs must be finite integers, floats, or other real numbers that
provide an exact as_integer_ratio(). Comparisons preserve their ordering.

Observations must have unique, matching candidate IDs. Rank correlations use
average ranks for tied scores, after orienting each objective independently.
The diagnostic also reports Kendall tau-b, counting ties on either score axis.
Top-k contains exactly k candidates per stage: ties at the boundary are broken
by candidate ID in ascending lexical order. Recall is the overlap divided by k.
At least two pairs and variation in both stages are required for correlation;
recall remains descriptive even when correlation is unavailable.

Configuration comparisons assume the caller has matched the task, quality and
cost units, and evaluation conditions. Lower cost is better; quality direction
is explicit. Unknown costs are reported separately and never used for dominance.
These descriptive calculations make no model calls or routing decisions.
"""

from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
import math
from numbers import Integral, Real
from typing import Iterable, Literal

_Number = int | float | Fraction
Direction = Literal["maximize", "minimize"]


@dataclass(frozen=True)
class ScoreObservation:
    candidate_id: str
    score: _Number


@dataclass(frozen=True)
class ProxyDiagnostic:
    sample_size: int
    spearman: float | None
    top_k_recall: float
    status: Literal["insufficient_evidence", "below_threshold", "meets_threshold"]
    kendall_tau_b: float | None = None


@dataclass(frozen=True)
class ModelConfiguration:
    configuration_id: str
    cost: _Number | None
    quality: _Number


@dataclass(frozen=True)
class ConfigurationComparison:
    nondominated: tuple[str, ...]
    dominated: tuple[str, ...]
    unranked: tuple[str, ...]


def _number(value: object, name: str) -> _Number:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{name} must be a finite number")
    if isinstance(value, Integral):
        return int(value)
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError(f"{name} must be a finite number")
        return value
    # Rounding other reals to float can create ties or hide range violations.
    try:
        numerator, denominator = value.as_integer_ratio()
        return Fraction(int(numerator), int(denominator))
    except (AttributeError, OverflowError, TypeError, ValueError, ZeroDivisionError):
        raise ValueError(f"{name} must be a finite number with an exact integer ratio") from None


def _direction(value: str) -> None:
    if value not in ("maximize", "minimize"):
        raise ValueError("direction must be maximize or minimize")


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("ID must be a nonempty string")
    return value


def _observations(items: Iterable[ScoreObservation]) -> dict[str, _Number]:
    result: dict[str, _Number] = {}
    for item in items:
        if not isinstance(item, ScoreObservation):
            raise ValueError("expected ScoreObservation")
        candidate_id = _identifier(item.candidate_id)
        if candidate_id in result:
            raise ValueError("duplicate candidate ID")
        result[candidate_id] = _number(item.score, "score")
    return result


def _centered_ranks(values: dict[str, _Number], direction: Direction) -> dict[str, int]:
    """Return twice each centered average rank so half-ranks stay exact."""
    ordered = sorted(values, key=values.__getitem__, reverse=direction == "maximize")
    ranks = {}
    start = 0
    while start < len(ordered):
        end = start + 1
        while end < len(ordered) and values[ordered[end]] == values[ordered[start]]:
            end += 1
        rank = start + end - len(ordered)
        for candidate_id in ordered[start:end]:
            ranks[candidate_id] = rank
        start = end
    return ranks


def _top(values: dict[str, _Number], direction: Direction, k: int) -> set[str]:
    # Stable sorting preserves ascending ID order for equal scores.
    ordered = sorted(values)
    ordered.sort(key=values.__getitem__, reverse=direction == "maximize")
    return set(ordered[:k])


def _meets_threshold(dot: int, norm_product_squared: int, threshold: _Number) -> bool:
    num, den = threshold.as_integer_ratio()
    if (dot < 0) != (num < 0):
        return dot >= 0
    # Squaring reverses the ordering when both sides are negative.
    left = (dot * den) ** 2
    right = num ** 2 * norm_product_squared
    return left <= right if dot < 0 else left >= right


def _kendall_tau_b(x: dict[str, int], y: dict[str, int]) -> float:
    """Compute tau-b in O(n log n) for two varying, oriented rank series."""
    # Sorting by y within equal x means strict y inversions are precisely
    # discordant pairs, excluding ties on either axis.
    pairs = sorted((x[key], y[key]) for key in x)
    n = len(pairs)
    discordant = 0
    # A Fenwick tree stores counts of prior y ranks. Twice-centered ranks
    # range from 1 - n to n - 1, so adding n gives a one-based index.
    tree = [0] * (2 * n)
    for seen, (_, rank) in enumerate(pairs):
        index = rank + n
        at_or_below = 0
        while index:
            at_or_below += tree[index]
            index -= index & -index
        discordant += seen - at_or_below

        index = rank + n
        while index < len(tree):
            tree[index] += 1
            index += index & -index

    total = math.comb(n, 2)
    x_ties = sum(math.comb(count, 2) for count in Counter(x.values()).values())
    y_ties = sum(math.comb(count, 2) for count in Counter(y.values()).values())
    joint_ties = sum(math.comb(count, 2) for count in Counter(pairs).values())
    comparable = total - x_ties - y_ties + joint_ties
    return (comparable - 2 * discordant) / math.sqrt((total - x_ties) * (total - y_ties))


def evaluate_proxy(
    proxy: Iterable[ScoreObservation],
    full: Iterable[ScoreObservation],
    *,
    k: int,
    threshold: _Number,
    proxy_direction: Direction = "maximize",
    full_direction: Direction = "maximize",
) -> ProxyDiagnostic:
    """Compare the exact rank correlation with the supplied threshold.

    The returned Spearman value is rounded for display. Kendall tau-b is an
    additional diagnostic and does not affect threshold status. Use a Fraction
    for an exact rational threshold such as 7/10.
    """
    _direction(proxy_direction)
    _direction(full_direction)
    threshold = _number(threshold, "threshold")
    if not -1 <= threshold <= 1:
        raise ValueError("threshold must be in [-1, 1]")
    cheap, expensive = _observations(proxy), _observations(full)
    if cheap.keys() != expensive.keys():
        raise ValueError("candidate IDs must match exactly")
    n = len(cheap)
    if type(k) is not int or not 1 <= k <= n:
        raise ValueError("k must be an integer between 1 and sample size")
    recall = len(_top(cheap, proxy_direction, k) & _top(expensive, full_direction, k)) / k
    if n < 2 or len(set(cheap.values())) < 2 or len(set(expensive.values())) < 2:
        return ProxyDiagnostic(n, None, recall, "insufficient_evidence", None)
    x = _centered_ranks(cheap, proxy_direction)
    y = _centered_ranks(expensive, full_direction)
    dot = sum(x[i] * y[i] for i in cheap)
    xx = sum(p * p for p in x.values())
    yy = sum(q * q for q in y.values())
    norm_product_squared = xx * yy
    if dot * dot == norm_product_squared:
        correlation = 1.0 if dot > 0 else -1.0
    else:
        correlation = dot / math.sqrt(norm_product_squared)
    correlation = max(-1.0, min(1.0, correlation))
    meets = _meets_threshold(dot, norm_product_squared, threshold)
    status = "meets_threshold" if meets else "below_threshold"
    kendall_tau_b = _kendall_tau_b(x, y)
    return ProxyDiagnostic(n, correlation, recall, status, kendall_tau_b)


def compare_configurations(
    configurations: Iterable[ModelConfiguration], *, quality_direction: Direction = "maximize"
) -> ConfigurationComparison:
    """Return ID-sorted Pareto classes; equal cost and quality do not dominate."""
    _direction(quality_direction)
    known: dict[str, tuple[_Number, _Number]] = {}
    unknown: list[str] = []
    seen: set[str] = set()
    for item in configurations:
        if not isinstance(item, ModelConfiguration):
            raise ValueError("expected ModelConfiguration")
        name = _identifier(item.configuration_id)
        if name in seen:
            raise ValueError("duplicate configuration ID")
        seen.add(name)
        quality = _number(item.quality, "quality")
        if item.cost is None:
            unknown.append(name)
        else:
            cost = _number(item.cost, "cost")
            if cost < 0:
                raise ValueError("cost must be nonnegative")
            known[name] = (cost, quality if quality_direction == "maximize" else -quality)
    nondominated, dominated = [], []
    for name, (cost, quality) in sorted(known.items()):
        is_dominated = any(
            other_cost <= cost and other_quality >= quality
            and (other_cost < cost or other_quality > quality)
            for other_cost, other_quality in known.values()
        )
        (dominated if is_dominated else nondominated).append(name)
    return ConfigurationComparison(tuple(nondominated), tuple(dominated), tuple(sorted(unknown)))
