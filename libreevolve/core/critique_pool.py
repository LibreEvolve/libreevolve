"""Standalone critique aggregation over callbacks authorized by the controller.

The caller owns budgets, active-mode validation and any subsequent evaluation.
Rankings are reviewer preferences supplied by the caller, not fitness scores.
Reviewers are all awaited even for first_valid; the earliest valid completion wins.
Consensus ties go to the proposal whose first supporter is earliest in input order.
Best-ranked ties go to the earliest reviewer in input order; higher ranks win.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import CancelledError
from dataclasses import dataclass
from fractions import Fraction
import logging
import math
import re
import time
from typing import Literal

from libreevolve.core.redaction import contains_provider_credential, redact_sensitive_text
from libreevolve.llm.adapter_contract import ProviderAdapterError, ProviderErrorKind
from libreevolve.llm.anthropic import AnthropicCancelledError
from libreevolve.llm.codex_cli import CodexCallCancelledError
from libreevolve.llm.live_cancellation import ProviderCallCancelled
from libreevolve.llm.ollama import OllamaCallCancelledError


MAX_REVIEWERS = 32
logger = logging.getLogger(__name__)
Policy = Literal["first_valid", "consensus", "best_ranked"]
_PROVIDER_CANCELLATIONS = (
    CancelledError,
    ProviderCallCancelled, AnthropicCancelledError, CodexCallCancelledError, OllamaCallCancelledError,
)


def _is_provider_cancellation(exc: BaseException) -> bool:
    return isinstance(exc, _PROVIDER_CANCELLATIONS) or (
        isinstance(exc, ProviderAdapterError) and exc.kind is ProviderErrorKind.CANCELLED
    )


def _valid_reviewer_identity(identity: object) -> bool:
    return (
        isinstance(identity, str)
        and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", identity) is not None
        and not contains_provider_credential(identity)
        and redact_sensitive_text(identity) == identity
    )


@dataclass(frozen=True)
class Reviewer:
    identity: str
    callback: Callable[[str], Awaitable[str]]


@dataclass(frozen=True)
class ReviewerOutcome:
    identity: str
    latency_seconds: float
    status: Literal["accepted", "rejected", "error"]


@dataclass(frozen=True)
class ReviewResult:
    proposal: str
    selected_reviewers: tuple[str, ...]
    outcomes: tuple[ReviewerOutcome, ...]


def _log_review_improvement(
    original: str,
    result: ReviewResult,
    *,
    original_score: float | None = None,
    selected_score: float | None = None,
) -> None:
    """Log sanitized reviewer outcomes and any attributable score change."""
    if not isinstance(original, str) or not isinstance(result, ReviewResult):
        raise ValueError("original and review result are required")
    if (original_score is None) != (selected_score is None):
        raise ValueError("scores must be provided as a pair")
    try:
        if original_score is not None and any(
            isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score)
            for score in (original_score, selected_score)
        ):
            raise ValueError("scores must be finite numbers")
    except OverflowError as exc:
        raise ValueError("scores must be finite numbers") from exc

    identities: set[str] = set()
    for outcome in result.outcomes:
        if (not isinstance(outcome, ReviewerOutcome)
                or not _valid_reviewer_identity(outcome.identity)
                or outcome.status not in ("accepted", "rejected", "error")
                or outcome.identity in identities):
            raise ValueError("invalid or duplicate reviewer")
        identities.add(outcome.identity)
    if (not isinstance(result.selected_reviewers, tuple)
            or any(not _valid_reviewer_identity(identity) or identity not in identities
                   for identity in result.selected_reviewers)
            or len(set(result.selected_reviewers)) != len(result.selected_reviewers)):
        raise ValueError("invalid selected reviewers")

    selected = set(result.selected_reviewers)
    has_change = isinstance(result.proposal, str) and result.proposal != original
    try:
        # Convert only after subtraction so a large integer is not rounded to
        # its float neighbour before a small mixed-type difference is computed.
        delta = (float(Fraction(selected_score) - Fraction(original_score))
                 if original_score is not None and has_change else None)
        if delta is not None and not math.isfinite(delta):
            raise ValueError("score delta must be finite")
    except OverflowError as exc:
        raise ValueError("score delta must be finite") from exc
    delta_text = None if delta is None else f"{delta:.6f}"
    # Keep six fixed decimals only when they retain at least six significant
    # digits of relative accuracy; otherwise scientific notation preserves it.
    if delta and not math.isclose(float(delta_text), delta, rel_tol=1e-6, abs_tol=0.0):
        delta_text = f"{delta:.6e}"
    for outcome in result.outcomes:
        attributed_delta = delta_text if outcome.identity in selected else None
        logger.info(
            "critique improvement reviewer=%s status=%s selected=%s improvement_delta=%s",
            outcome.identity,
            outcome.status,
            str(outcome.identity in selected).lower(),
            "None" if attributed_delta is None else attributed_delta,
        )


async def review_proposal(
    original: str,
    reviewers: Sequence[Reviewer],
    validate: Callable[[str], bool],
    *,
    policy: Policy = "first_valid",
    rankings: Mapping[str, float] | None = None,
) -> ReviewResult:
    """Review an original proposal using a bounded set of authorized callbacks.

    Validation must return exactly True for an acceptable revision. Failures and
    invalid responses are recorded without exception text or revision contents.
    Cancellation is never converted to a reviewer failure. Empty pools and
    pools without valid revisions return the original unchanged.
    """
    reviewers = tuple(reviewers)
    if not isinstance(original, str) or not callable(validate):
        raise ValueError("original and validator are required")
    if len(reviewers) > MAX_REVIEWERS:
        raise ValueError("too many reviewers")
    if policy not in ("first_valid", "consensus", "best_ranked"):
        raise ValueError("unknown policy")
    identities: set[str] = set()
    for reviewer in reviewers:
        if (not isinstance(reviewer, Reviewer) or not _valid_reviewer_identity(reviewer.identity)
                or not callable(reviewer.callback) or reviewer.identity in identities):
            raise ValueError("invalid or duplicate reviewer")
        identities.add(reviewer.identity)
    if policy == "best_ranked":
        if rankings is None or set(rankings) != identities or any(
            isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) for value in rankings.values()
        ):
            raise ValueError("finite rankings for every reviewer are required")
        # Snapshot caller-owned data before invoking any callbacks.
        rankings = dict(rankings)
    elif rankings is not None:
        raise ValueError("rankings are only used by best_ranked")

    completion_order = 0

    async def invoke(reviewer: Reviewer) -> tuple[ReviewerOutcome, str | None, int]:
        nonlocal completion_order
        started = time.monotonic()
        revision = None
        status: Literal["accepted", "rejected", "error"] = "error"
        try:
            response = await reviewer.callback(original)
            status = "rejected"
            if isinstance(response, str) and validate(response) is True:
                revision = response
                status = "accepted"
        except ExceptionGroup as group:
            # Preserve the entire group, including failures alongside cancellation.
            if group.subgroup(_is_provider_cancellation) is not None:
                raise
        except Exception as exc:
            if _is_provider_cancellation(exc):
                raise
            # Keep "error" for callback failures and "rejected" for validation.
        latency = time.monotonic() - started
        order = completion_order
        completion_order += 1
        outcome = ReviewerOutcome(reviewer.identity, latency, status)
        logger.info("critique reviewer=%s status=%s latency_seconds=%.6f",
                    reviewer.identity, status, latency)
        return outcome, revision, order

    tasks = [asyncio.create_task(invoke(reviewer)) for reviewer in reviewers]
    try:
        entries = await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    outcomes = tuple(entry[0] for entry in entries)
    valid_entries = [(i, revision, order) for i, (_, revision, order) in enumerate(entries)
                     if revision is not None]
    if not valid_entries:
        return ReviewResult(original, (), outcomes)
    if policy == "first_valid":
        index, selected, _ = min(valid_entries, key=lambda entry: entry[2])
        selected_ids = (reviewers[index].identity,)
    elif policy == "consensus":
        counts = Counter(revision for _, revision, _ in valid_entries)
        _, selected, _ = max(valid_entries, key=lambda entry: counts[entry[1]])
        selected_ids = tuple(reviewers[i].identity for i, revision, _ in valid_entries
                             if revision == selected)
    else:
        assert rankings is not None
        index, selected, _ = max(valid_entries, key=lambda entry: rankings[reviewers[entry[0]].identity])
        selected_ids = (reviewers[index].identity,)
    return ReviewResult(selected, selected_ids, outcomes)
