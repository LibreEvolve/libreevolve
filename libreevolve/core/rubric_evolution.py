"""Offline criterion selection from explicitly designated training evidence.

Scores must already be direction-normalized so larger means better. Batch and
candidate identities are scoped to this pool; callers must establish that the
validator is trusted and the declared training data is not held out. This module
does not evaluate candidates or change their primary scores.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from fractions import Fraction
from itertools import combinations
from typing import Iterable

Score = int | float
ScoreRows = tuple[tuple[str, Score], ...]
Scores = dict[str, Score]


@dataclass(frozen=True)
class _Evidence:
    primary: Scores
    grades: dict[str, Scores]
    variances: dict[str, Fraction]


@dataclass(frozen=True)
class Batch:
    """One complete batch; sequences of pairs preserve duplicate detection."""

    batch_id: str
    primary: ScoreRows
    criteria: tuple[tuple[str, ScoreRows], ...]
    partition: str


@dataclass(frozen=True)
class PruningPolicy:
    """Thresholds: variance <= minimum and agreement < minimum are pruned.

    Agreement is the fraction of comparable pairs ordered in the same direction.
    Ties in either ranking are omitted, not counted as success or failure.
    Agreement cutoffs are compared to exact match-count ratios; diagnostic
    agreement floats are for display and may round to the supplied cutoff.
    """

    min_observations: int = 4
    min_pairs: int = 3
    min_variance: float = 0.0
    min_primary_agreement: float = 0.6
    min_peer_agreement: float = 0.5

    def __post_init__(self) -> None:
        for name, minimum in (("min_observations", 2), ("min_pairs", 1)):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                raise ValueError(f"{name} must be an integer >= {minimum}")
        for name in ("min_variance", "min_primary_agreement", "min_peer_agreement"):
            value = _number(getattr(self, name))
            if value < 0 or (name != "min_variance" and value > 1):
                raise ValueError(f"invalid {name}")


@dataclass(frozen=True)
class CriterionDiagnostic:
    criterion: str
    observations: int
    variance_observations: int
    variance: float | None
    primary_pairs: int
    primary_agreement: float | None
    peer_pairs: int
    peer_agreement: float | None
    reason: str


@dataclass(frozen=True)
class PruningResult:
    retained: tuple[str, ...]
    diagnostics: tuple[CriterionDiagnostic, ...]


def _identity(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("identities must be non-empty strings")
    return value


def _number(value: object) -> Score:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("scores and thresholds must be finite numbers")
    try:
        result = float(value)
    except OverflowError:
        raise ValueError("scores and thresholds must be finite numbers") from None
    if not math.isfinite(result):
        raise ValueError("scores and thresholds must be finite numbers")
    return int(value) if isinstance(value, int) else result


def _rows(rows: ScoreRows) -> Scores:
    result: Scores = {}
    for identity, value in rows:
        identity = _identity(identity)
        if identity in result:
            raise ValueError("duplicate candidate identity")
        result[identity] = _number(value)
    if not result:
        raise ValueError("batch must contain candidates")
    return result


def _direction(a: Score, b: Score) -> int:
    return (a > b) - (a < b)


class CriterionPool:
    """A pool of named criteria and complete, separately identified batches.

    Batches are validated and copied before admission. Each criterion's
    population variance must fit in a finite float. Integer scores retain
    their precision for ranking and variance calculation.

    Pruning uses all other criteria for peer votes, including those marked
    for exclusion in the same pass. Within-batch population variance is averaged
    weighted by candidate count, excluding single-candidate batches and avoiding
    artificial variance between batches. The cutoff uses exact variance; the
    diagnostic float may round to the cutoff or underflow to zero.
    For each candidate pair, peers vote on ordering; tied or absent votes are
    omitted. Comparisons never cross batch boundaries.
    """

    def __init__(self, criteria: Iterable[str]) -> None:
        names = tuple(_identity(name) for name in criteria)
        if len(set(names)) != len(names):
            raise ValueError("duplicate criterion identity")
        self._criteria = tuple(sorted(names))
        self._batches: dict[str, _Evidence] = {}

    def add_batch(self, batch: Batch) -> None:
        name = _identity(batch.batch_id)
        if name in self._batches:
            raise ValueError("duplicate batch identity")
        if batch.partition != "training":
            raise ValueError("only training evidence is accepted")
        primary = _rows(batch.primary)
        grades: dict[str, Scores] = {}
        for criterion, rows in batch.criteria:
            criterion = _identity(criterion)
            if criterion in grades:
                raise ValueError("duplicate criterion identity")
            grades[criterion] = _rows(rows)
            if grades[criterion].keys() != primary.keys():
                raise ValueError("candidate sets must match")
        if set(grades) != set(self._criteria):
            raise ValueError("criterion sets must match")
        # Keep exact variances so weighting cannot overflow or round a cutoff.
        variances = {}
        for criterion, scores in grades.items():
            variance = statistics.pvariance(map(Fraction, scores.values()))
            try:
                float(variance)
            except OverflowError:
                raise ValueError("criterion variance exceeds float range") from None
            variances[criterion] = variance
        self._batches[name] = _Evidence(primary, grades, variances)

    def prune(self, policy: PruningPolicy) -> PruningResult:
        diagnostics = []
        for criterion in self._criteria:
            observations = 0
            variance_observations = 0
            weighted_variance = Fraction()
            primary_count = primary_matches = peer_count = peer_matches = 0
            for batch_id in sorted(self._batches):
                evidence = self._batches[batch_id]
                primary, grades = evidence.primary, evidence.grades
                candidates = sorted(primary)
                count = len(candidates)
                observations += count
                if count >= 2:
                    variance_observations += count
                    weighted_variance += evidence.variances[criterion] * count
                for a, b in combinations(candidates, 2):
                    own = _direction(grades[criterion][a], grades[criterion][b])
                    reference = _direction(primary[a], primary[b])
                    if own and reference:
                        primary_count += 1
                        primary_matches += own == reference
                    votes = sum(_direction(grades[other][a], grades[other][b])
                                for other in self._criteria if other != criterion)
                    if own and votes:
                        peer_count += 1
                        peer_matches += own == (1 if votes > 0 else -1)
            exact_variance = (weighted_variance / variance_observations
                              if variance_observations else None)
            variance = float(exact_variance) if exact_variance is not None else None
            primary_agreement = primary_matches / primary_count if primary_count else None
            peer_agreement = peer_matches / peer_count if peer_count else None
            if variance_observations < policy.min_observations:
                reason = "insufficient_observations"
            elif exact_variance is not None and exact_variance <= policy.min_variance:
                reason = "low_variance"
            elif primary_count < policy.min_pairs:
                reason = "insufficient_primary_evidence"
            elif primary_count and Fraction(primary_matches, primary_count) < Fraction(
                policy.min_primary_agreement
            ):
                reason = "primary_disagreement"
            elif peer_count < policy.min_pairs:
                reason = "insufficient_peer_evidence"
            elif peer_count and Fraction(peer_matches, peer_count) < Fraction(
                policy.min_peer_agreement
            ):
                reason = "peer_disagreement"
            else:
                reason = "retained"
            diagnostics.append(CriterionDiagnostic(
                criterion, observations, variance_observations, variance, primary_count, primary_agreement,
                peer_count, peer_agreement, reason,
            ))
        excluded = {"low_variance", "primary_disagreement", "peer_disagreement"}
        return PruningResult(tuple(d.criterion for d in diagnostics if d.reason not in excluded),
                             tuple(diagnostics))
