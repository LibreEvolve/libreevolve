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
from itertools import combinations
from typing import Iterable

ScoreRows = tuple[tuple[str, float], ...]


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


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("scores and thresholds must be finite numbers")
    try:
        result = float(value)
    except OverflowError:
        raise ValueError("scores and thresholds must be finite numbers") from None
    if not math.isfinite(result):
        raise ValueError("scores and thresholds must be finite numbers")
    return result


def _rows(rows: ScoreRows) -> dict[str, float]:
    result: dict[str, float] = {}
    for identity, value in rows:
        identity = _identity(identity)
        if identity in result:
            raise ValueError("duplicate candidate identity")
        result[identity] = _number(value)
    if not result:
        raise ValueError("batch must contain candidates")
    return result


def _direction(a: float, b: float) -> int:
    return (a > b) - (a < b)


class CriterionPool:
    """A pool of named criteria and complete, separately identified batches.

    Batches are validated and copied before admission. Pruning is a read-only,
    simultaneous decision: peer votes use all other criteria, including ones
    also marked for exclusion. Within-batch population variance is averaged
    weighted by candidate count, excluding single-candidate batches and avoiding
    artificial variance between batches.
    For each candidate pair, peers vote on ordering; tied or absent votes are
    omitted. Comparisons never cross batch boundaries.
    """

    def __init__(self, criteria: Iterable[str]) -> None:
        names = tuple(_identity(name) for name in criteria)
        if len(set(names)) != len(names):
            raise ValueError("duplicate criterion identity")
        self._criteria = tuple(sorted(names))
        self._batches: dict[str, tuple[dict[str, float], dict[str, dict[str, float]]]] = {}

    def add_batch(self, batch: Batch) -> None:
        name = _identity(batch.batch_id)
        if name in self._batches:
            raise ValueError("duplicate batch identity")
        if batch.partition != "training":
            raise ValueError("only training evidence is accepted")
        primary = _rows(batch.primary)
        grades: dict[str, dict[str, float]] = {}
        for criterion, rows in batch.criteria:
            criterion = _identity(criterion)
            if criterion in grades:
                raise ValueError("duplicate criterion identity")
            grades[criterion] = _rows(rows)
            if grades[criterion].keys() != primary.keys():
                raise ValueError("candidate sets must match")
        if set(grades) != set(self._criteria):
            raise ValueError("criterion sets must match")
        self._batches[name] = (primary, grades)

    def prune(self, policy: PruningPolicy) -> PruningResult:
        diagnostics = []
        for criterion in self._criteria:
            observations = 0
            variances = []
            primary_count = primary_matches = peer_count = peer_matches = 0
            for batch_id in sorted(self._batches):
                primary, grades = self._batches[batch_id]
                candidates = sorted(primary)
                values = [grades[criterion][c] for c in candidates]
                observations += len(values)
                if len(values) >= 2:
                    variances.append((statistics.pvariance(values), len(values)))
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
            variance_observations = sum(n for _, n in variances)
            variance = (math.fsum(v * (n / variance_observations) for v, n in variances)
                        if variance_observations else None)
            primary_agreement = primary_matches / primary_count if primary_count else None
            peer_agreement = peer_matches / peer_count if peer_count else None
            if variance_observations < policy.min_observations:
                reason = "insufficient_observations"
            elif variance is not None and variance <= policy.min_variance:
                reason = "low_variance"
            elif primary_count < policy.min_pairs:
                reason = "insufficient_primary_evidence"
            elif primary_agreement is not None and primary_agreement < policy.min_primary_agreement:
                reason = "primary_disagreement"
            elif peer_count < policy.min_pairs:
                reason = "insufficient_peer_evidence"
            elif peer_agreement is not None and peer_agreement < policy.min_peer_agreement:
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
