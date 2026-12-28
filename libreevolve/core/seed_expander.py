"""Bounded, offline seed expansion; integration and evaluation belong to callers.

Each proposal is an edit against a fresh copy of the original seed. The callback
returns None when its budget is exhausted; cancellation and callback failures
propagate. This helper does not assign islands or decide evaluator validity.
"""
from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from typing import Literal

from libreevolve.core.candidate import (
    MUTATION_MODES,
    CandidateWorkspace,
    apply_workspace_mutation,
    workspace_tree_sha256,
)
from libreevolve.core.evaluation_operation import canonical_workspace_sha256


@dataclass(frozen=True)
class Proposal:
    """A candidate mutation payload in one of the existing mutation modes."""

    text: object
    mode: str = "diff"


@dataclass(frozen=True)
class ExpandedSeed:
    workspace: CandidateWorkspace
    seed_idea_origin: str = "simple_baseline"
    seed_contribution_roles: list[str] = field(
        default_factory=lambda: ["automated_baseline_generator"]
    )


@dataclass(frozen=True)
class SeedExpansionResult:
    variants: tuple[ExpandedSeed, ...]
    seed_digest: str
    attempts: int
    rejections: dict[str, int]
    stop_reason: Literal["batch_full", "attempt_limit", "budget_exhausted"]


def _content_key(workspace: CandidateWorkspace) -> tuple[str, str]:
    """Compare the entry point and materialized files independently of provenance."""
    return workspace.primary_file, workspace_tree_sha256(workspace)


def expand_initial_seeds(
    seed: CandidateWorkspace,
    requested: int,
    attempt_limit: int,
    propose: Callable[[CandidateWorkspace, int], Proposal | None],
    *,
    editable_paths: Collection[str] | None = None,
) -> SeedExpansionResult:
    """Generate up to ``requested`` distinct edits, in callback order.

    Attempts are numbered from one and include a budget-exhaustion signal.
    Rejection counts have a fixed set of keys and sum to at most attempts.
    Editable path restrictions, when provided, use candidate mutation rules.
    """
    for name, value in (("requested", requested), ("attempt_limit", attempt_limit)):
        if type(value) is not int or value < 0:
            raise ValueError(f"{name} must be a non-negative integer")

    seed_record = seed.to_dict()
    original = CandidateWorkspace.from_dict(seed_record)
    seed_digest = canonical_workspace_sha256(original)
    seed_key = _content_key(original)
    seen: set[tuple[str, str]] = set()
    variants: list[ExpandedSeed] = []
    rejections = {"invalid": 0, "unchanged": 0, "duplicate": 0}
    attempts = 0
    stop_reason: Literal["batch_full", "attempt_limit", "budget_exhausted"] = "attempt_limit"
    while len(variants) < requested and attempts < attempt_limit:
        attempts += 1
        proposal = propose(CandidateWorkspace.from_dict(seed_record), attempts)
        if proposal is None:
            stop_reason = "budget_exhausted"
            break
        if (not isinstance(proposal, Proposal) or not isinstance(proposal.mode, str)
                or proposal.mode not in MUTATION_MODES):
            rejections["invalid"] += 1
            continue
        child, error = apply_workspace_mutation(
            original, proposal.text, proposal.mode, editable_paths=editable_paths
        )
        if error is not None:
            unchanged = error == "no_valid_changes" or error.endswith(":no_valid_changes")
            rejections["unchanged" if unchanged else "invalid"] += 1
            continue
        key = _content_key(child)
        if key == seed_key:
            rejections["unchanged"] += 1
        elif key in seen:
            rejections["duplicate"] += 1
        else:
            seen.add(key)
            variants.append(ExpandedSeed(child))
    if len(variants) == requested:
        stop_reason = "batch_full"
    return SeedExpansionResult(tuple(variants), seed_digest, attempts, rejections, stop_reason)
