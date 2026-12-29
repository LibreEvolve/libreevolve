"""Offline, callback-driven carry-forward runtime for bound co-evolution."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import json
import math
from typing import Callable

from libreevolve.core.prompt_guards import HoldoutLeakGuard
from libreevolve.problems.abstractions import (
    ArtifactIdentity,
    CandidateBinding,
    CoevolutionSpec,
)


class CoevolutionStopReason(str, Enum):
    COMPLETED = "completed"
    SEED_MISMATCH = "seed_mismatch"
    INVALID_BINDING = "invalid_binding"
    INVALID_ROUNDS = "invalid_rounds"
    INVALID_BUDGET = "invalid_budget"
    INVALID_CALLBACK = "invalid_callback"
    SEARCH_ERROR = "search_error"
    MALFORMED_WITNESS = "malformed_witness"
    HOLDOUT_CONTAMINATION = "holdout_contamination"
    VERIFICATION_ERROR = "verification_error"
    BUDGET_EXHAUSTED = "budget_exhausted"


@dataclass(frozen=True)
class CoevolutionResult:
    witness: object
    score: float | None
    rounds_completed: int
    stop_reason: CoevolutionStopReason


def _json_witness(value: object) -> str:
    """Canonical JSON encoding defines admissible witness values."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def run_coevolution(
    binding: CandidateBinding,
    seed_identity: ArtifactIdentity,
    rounds: int,
    search: Callable[[object, float | None], object],
    verify: Callable[[object], object],
    holdout_guard: HoldoutLeakGuard,
    *,
    round_budget_seconds: float | None = None,
) -> CoevolutionResult:
    """Carry forward the best verified witness; callbacks never execute candidate code.

    ``verify`` must return a finite ``int`` or ``float`` training score. Booleans,
    NaN and infinities are rejected. Equal scores preserve the earlier witness.
    A positive per-round budget is passed unchanged to ``search``; ``None`` uses
    the bound search specification's time budget.
    """
    prior = getattr(binding, "solution", None)
    if (
        not isinstance(binding, CandidateBinding)
        or not isinstance(binding.spec.detail, CoevolutionSpec)
    ):
        return CoevolutionResult(prior, None, 0, CoevolutionStopReason.INVALID_BINDING)
    if (
        not callable(search)
        or not callable(verify)
        or not isinstance(holdout_guard, HoldoutLeakGuard)
    ):
        return CoevolutionResult(prior, None, 0, CoevolutionStopReason.INVALID_CALLBACK)
    if not isinstance(seed_identity, ArtifactIdentity) or (
        seed_identity.sha256 != binding.workspace_identity.sha256
        or seed_identity.role != binding.workspace_identity.role
    ):
        return CoevolutionResult(prior, None, 0, CoevolutionStopReason.SEED_MISMATCH)
    if (
        isinstance(rounds, bool)
        or not isinstance(rounds, int)
        or rounds < 1
        or rounds > binding.spec.detail.max_rounds
    ):
        return CoevolutionResult(prior, None, 0, CoevolutionStopReason.INVALID_ROUNDS)
    budget = (
        binding.spec.detail.search.time_budget_seconds
        if round_budget_seconds is None
        else round_budget_seconds
    )
    if (
        isinstance(budget, bool)
        or not isinstance(budget, (int, float))
        or not math.isfinite(budget)
        or budget <= 0
    ):
        return CoevolutionResult(prior, None, 0, CoevolutionStopReason.INVALID_BUDGET)
    try:
        if holdout_guard.scan(_json_witness(prior)):
            return CoevolutionResult(
                prior, None, 0, CoevolutionStopReason.HOLDOUT_CONTAMINATION
            )
    except (TypeError, ValueError, OverflowError, RecursionError):
        return CoevolutionResult(prior, None, 0, CoevolutionStopReason.MALFORMED_WITNESS)
    best, best_score = prior, None
    completed = 0
    for _ in range(rounds):
        try:
            candidate = search(best, float(budget))
        except TimeoutError:
            return CoevolutionResult(
                best, best_score, completed, CoevolutionStopReason.BUDGET_EXHAUSTED
            )
        except Exception:
            return CoevolutionResult(best, best_score, completed, CoevolutionStopReason.SEARCH_ERROR)
        try:
            text = _json_witness(candidate)
        except (TypeError, ValueError, OverflowError, RecursionError):
            return CoevolutionResult(best, best_score, completed, CoevolutionStopReason.MALFORMED_WITNESS)
        if holdout_guard.scan(text):
            return CoevolutionResult(best, best_score, completed, CoevolutionStopReason.HOLDOUT_CONTAMINATION)
        try:
            score = verify(candidate)
        except TimeoutError:
            return CoevolutionResult(best, best_score, completed, CoevolutionStopReason.BUDGET_EXHAUSTED)
        except Exception:
            return CoevolutionResult(best, best_score, completed, CoevolutionStopReason.VERIFICATION_ERROR)
        try:
            finite_score = (
                not isinstance(score, bool)
                and isinstance(score, (int, float))
                and math.isfinite(score)
            )
        except OverflowError:
            finite_score = False
        if not finite_score:
            return CoevolutionResult(
                best, best_score, completed, CoevolutionStopReason.VERIFICATION_ERROR
            )
        completed += 1
        if best_score is None or score > best_score:
            best, best_score = candidate, float(score)
    return CoevolutionResult(best, best_score, completed, CoevolutionStopReason.COMPLETED)
