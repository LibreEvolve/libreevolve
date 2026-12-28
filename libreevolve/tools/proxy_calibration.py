"""Offline diagnostics for paired proxy scores and model configurations.

Observations must have unique, matching candidate IDs. Rank correlations use
average ranks for tied scores, after orienting each objective independently.
Top-k contains exactly k candidates per stage: ties at the boundary are broken
by candidate ID in ascending lexical order. Recall is the overlap divided by k.
At least two pairs and variation in both stages are required for correlation;
recall remains descriptive even when correlation is unavailable.

Configuration comparisons assume the caller has matched the task, quality and
cost units, and evaluation conditions. Lower cost is better; quality direction
is explicit. Unknown costs are reported separately and never used for dominance.
These descriptive calculations make no model calls or routing decisions.
"""

from dataclasses import dataclass
import math
from numbers import Integral, Real
from typing import Iterable, Literal

Direction = Literal["maximize", "minimize"]


@dataclass(frozen=True)
class ScoreObservation:
    candidate_id: str
    score: float


@dataclass(frozen=True)
class ProxyDiagnostic:
    sample_size: int
    spearman: float | None
    top_k_recall: float
    status: Literal["insufficient_evidence", "below_threshold", "meets_threshold"]


@dataclass(frozen=True)
class ModelConfiguration:
    configuration_id: str
    cost: float | None
    quality: float


@dataclass(frozen=True)
class ConfigurationComparison:
    nondominated: tuple[str, ...]
    dominated: tuple[str, ...]
    unranked: tuple[str, ...]


def _number(value: object, name: str) -> int | float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{name} must be a finite number")
    # Converting adjacent large integers to float can create false ties.
    if isinstance(value, Integral):
        return int(value)
    try:
        result = float(value)
    except (OverflowError, ValueError):
        raise ValueError(f"{name} must be a finite number") from None
    if not math.isfinite(result):
        raise ValueError(f"{name} must be a finite number")
    return result


def _direction(value: str) -> None:
    if value not in ("maximize", "minimize"):
        raise ValueError("direction must be maximize or minimize")


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("ID must be a nonempty string")
    return value


def _observations(items: Iterable[ScoreObservation]) -> dict[str, float]:
    result: dict[str, float] = {}
    for item in items:
        if not isinstance(item, ScoreObservation):
            raise ValueError("expected ScoreObservation")
        candidate_id = _identifier(item.candidate_id)
        if candidate_id in result:
            raise ValueError("duplicate candidate ID")
        result[candidate_id] = _number(item.score, "score")
    return result


def _ranks(values: dict[str, float], direction: Direction) -> dict[str, float]:
    ordered = sorted(values, key=values.__getitem__, reverse=direction == "maximize")
    ranks = {}
    start = 0
    while start < len(ordered):
        end = start + 1
        while end < len(ordered) and values[ordered[end]] == values[ordered[start]]:
            end += 1
        rank = (start + 1 + end) / 2
        for candidate_id in ordered[start:end]:
            ranks[candidate_id] = rank
        start = end
    return ranks


def _top(values: dict[str, float], direction: Direction, k: int) -> set[str]:
    # Stable sorting preserves ascending ID order for equal scores.
    ordered = sorted(values)
    ordered.sort(key=values.__getitem__, reverse=direction == "maximize")
    return set(ordered[:k])


def _meets_threshold(correlation: float, threshold: float,
                     x: list[float], y: list[float]) -> bool:
    # A rounded correlation of 1 does not prove exact rank agreement.
    return x == y if threshold == 1 else correlation >= threshold


def evaluate_proxy(
    proxy: Iterable[ScoreObservation],
    full: Iterable[ScoreObservation],
    *,
    k: int,
    threshold: float,
    proxy_direction: Direction = "maximize",
    full_direction: Direction = "maximize",
) -> ProxyDiagnostic:
    """Evaluate matched scores; threshold 1 requires identical ranks.

    A displayed correlation of 1 can still fall below that threshold when
    floating-point rounding hides a difference in the ranks.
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
        return ProxyDiagnostic(n, None, recall, "insufficient_evidence")
    a, b = _ranks(cheap, proxy_direction), _ranks(expensive, full_direction)
    ids = sorted(cheap)
    mean = (n + 1) / 2
    x = [a[i] - mean for i in ids]
    y = [b[i] - mean for i in ids]
    numerator = sum(p * q for p, q in zip(x, y))
    xx = sum(p * p for p in x)
    yy = sum(q * q for q in y)
    # Avoid roundoff at the endpoints, especially for a threshold of 1.
    correlation = numerator / math.sqrt(xx * yy)
    if x == y:
        correlation = 1.0
    elif all(p == -q for p, q in zip(x, y)):
        correlation = -1.0
    correlation = max(-1.0, min(1.0, correlation))
    status = "meets_threshold" if _meets_threshold(correlation, threshold, x, y) else "below_threshold"
    return ProxyDiagnostic(n, correlation, recall, status)


def compare_configurations(
    configurations: Iterable[ModelConfiguration], *, quality_direction: Direction = "maximize"
) -> ConfigurationComparison:
    """Return ID-sorted Pareto classes; equal cost and quality do not dominate."""
    _direction(quality_direction)
    known: dict[str, tuple[float, float]] = {}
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
