"""Offline diversity measurements and a standalone mode-collapse signal.

Supply one ordered snapshot per observation: cell coordinates include one entry
per occupant (duplicates represent frequencies), and program texts must already
be filtered for sampling eligibility. The two sequences need not have the same
length. No program text or tokens are kept after an observation.

Entropy is normalized by log(number of occupied cells); a single occupied cell
has entropy zero. Churn is the Jaccard distance between consecutive active cell
sets, or None for the first observation. Token diversity is the mean Jaccard
distance of the first max_pairs pairs in input order, using identifier/number and
punctuation tokens. It is None with fewer than two programs; two empty token
sets have distance zero. This bounded prefix is deterministic but can be biased.

Collapse means measurable token diversity strictly below the threshold. The
warning fires only on entry. Rescue lasts for the entry observation and at
most rescue_interval - 1 further observations. Continued collapse does not extend
or retrigger the interval; a measurable recovery rearms it and ends rescue.
Insufficient data ends rescue but does not count as recovery. The caller owns
sampling changes, event persistence, ordering, and synchronization.
"""

from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
from itertools import combinations, islice
import math
import random
import re
from typing import Iterable, Mapping


Cell = tuple[int, ...]
_TOKEN = re.compile(r"\w+|[^\w\s]", re.UNICODE)


@dataclass(frozen=True)
class DiversityMetrics:
    cell_entropy: float
    token_diversity: float | None
    cell_churn: float | None
    occupied_cells: int
    pairs_compared: int


@dataclass(frozen=True)
class DiversityObservation:
    metrics: DiversityMetrics
    rescue_active: bool
    warning: str | None


def _rescue_cell(
    observation: DiversityObservation,
    prior_visits: Mapping[Cell, int],
    rng: random.Random,
) -> Cell | None:
    """Choose a least-visited eligible cell during an active rescue window."""
    entries = tuple(prior_visits.items())
    for cell, count in entries:
        if not isinstance(cell, tuple) or not all(
            isinstance(axis, int) and not isinstance(axis, bool) for axis in cell
        ):
            raise ValueError("cell coordinates must be tuples of integers")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError("prior visit counts must be nonnegative integers")
    if not observation.rescue_active or not entries:
        return None

    least_visits = min(count for _, count in entries)
    candidates = sorted(cell for cell, count in entries if count == least_visits)
    return rng.choice(candidates)


def _positive_int(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")


def _cells(cells: Iterable[Cell]) -> tuple[Cell, ...]:
    result = tuple(cells)
    if any(not isinstance(cell, tuple) or not all(
        isinstance(axis, int) and not isinstance(axis, bool) for axis in cell
    ) for cell in result):
        raise ValueError("cells must be tuples of integer coordinates")
    return result


def measure_diversity(
    cells: Iterable[Cell],
    eligible_texts: Iterable[str],
    *,
    previous_cells: Iterable[Cell] | None = None,
    max_pairs: int = 256,
) -> DiversityMetrics:
    """Measure one ordered island snapshot without retaining program contents."""
    _positive_int(max_pairs, "max_pairs")
    counts = Counter(_cells(cells))
    active = set(counts)
    total = sum(counts.values())
    entropy = 0.0
    if len(counts) > 1:
        entropy = -math.fsum(
            (count / total) * math.log(count / total) for count in counts.values()
        ) / math.log(len(counts))
    churn = None
    if previous_cells is not None:
        previous = set(_cells(previous_cells))
        union = active | previous
        churn = len(active ^ previous) / len(union) if union else 0.0
    token_sets = []
    for text in eligible_texts:
        if not isinstance(text, str):
            raise ValueError("eligible program texts must be strings")
        token_sets.append(set(_TOKEN.findall(text)))
    # Round only the final mean so an exact threshold match counts as recovery.
    distance_sum = Fraction()
    pairs_compared = 0
    for left, right in islice(combinations(token_sets, 2), max_pairs):
        union = left | right
        if union:
            distance_sum += Fraction(len(left ^ right), len(union))
        pairs_compared += 1
    return DiversityMetrics(
        cell_entropy=entropy,
        token_diversity=float(distance_sum / pairs_compared) if pairs_compared else None,
        cell_churn=churn,
        occupied_cells=len(active),
        pairs_compared=pairs_compared,
    )


class DiversityMonitor:
    """Stateful, single-island detector; instantiate separately for each island."""

    def __init__(self, threshold: float = 0.1, rescue_interval: int = 3,
                 max_pairs: int = 256) -> None:
        if (isinstance(threshold, bool) or not isinstance(threshold, (int, float))
                or not math.isfinite(threshold) or not 0 <= threshold <= 1):
            raise ValueError("threshold must be finite and between 0 and 1")
        _positive_int(rescue_interval, "rescue_interval")
        _positive_int(max_pairs, "max_pairs")
        self.threshold = threshold
        self.rescue_interval = rescue_interval
        self.max_pairs = max_pairs
        self._previous_cells: frozenset[Cell] | None = None
        self._collapsed = False
        self._remaining = 0

    def observe(self, cells: Iterable[Cell], eligible_texts: Iterable[str]) -> DiversityObservation:
        current = _cells(cells)
        metrics = measure_diversity(current, eligible_texts,
                                    previous_cells=self._previous_cells,
                                    max_pairs=self.max_pairs)
        warning = None
        diversity = metrics.token_diversity
        if diversity is None:
            self._remaining = 0
        elif diversity >= self.threshold:
            self._collapsed = False
            self._remaining = 0
        elif not self._collapsed:
            self._collapsed = True
            self._remaining = self.rescue_interval
            warning = "mode_collapse_warning"
        active = self._remaining > 0
        if active:
            self._remaining -= 1
        self._previous_cells = frozenset(current)
        return DiversityObservation(metrics, active, warning)
