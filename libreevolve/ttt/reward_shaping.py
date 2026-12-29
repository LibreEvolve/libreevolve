"""Ordered proposal rejection before task evaluation."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import math
from typing import Callable, Generic, TypeVar

from libreevolve.ttt.gym_contract import Program, Proposal, Task

Parsed = TypeVar("Parsed")


class RejectionReason(str, Enum):
    """The first pre-evaluation check that decided a proposal."""

    ACCEPTED = "accepted"
    PARSE_FAILURE = "parse_failure"
    UNCHANGED = "unchanged"
    MISSING_SOLUTION = "missing_solution"
    INVALID_SOLUTION = "invalid_solution"


_SENTINELS = {
    RejectionReason.PARSE_FAILURE: -0.4,
    RejectionReason.UNCHANGED: -0.3,
    RejectionReason.MISSING_SOLUTION: -0.2,
    RejectionReason.INVALID_SOLUTION: -0.1,
}


@dataclass(frozen=True, slots=True)
class ProposalDecision:
    """A rejection sentinel or a real objective, distinguished by ``accepted``."""

    accepted: bool
    reason: RejectionReason
    objective: float


@dataclass(frozen=True, slots=True)
class EarlyRejectionCallbacks(Generic[Parsed]):
    """Task-local checks and evaluator used by :func:`decide_proposal`.

    Returning ``None`` from ``parse`` indicates a parse failure. The remaining
    callbacks run in declaration order and only until the first rejection.
    """

    parse: Callable[[Task, str], Parsed | None]
    unchanged: Callable[[Program, Parsed], bool]
    has_solution: Callable[[Task, Parsed], bool]
    valid_solution: Callable[[Task, Parsed], bool]
    evaluate: Callable[[Task, Parsed], float]


def decide_proposal(
    task: Task,
    parent: Program,
    proposal: Proposal,
    callbacks: EarlyRejectionCallbacks[Parsed],
) -> ProposalDecision:
    """Run four ordered pre-evaluation checks, evaluating accepted proposals once.

    The task identity is passed to every task-specific callback. A proposal
    must belong to the supplied parent and its episode before any callback runs.
    """
    if (type(task) is not Task or type(parent) is not Program
            or type(proposal) is not Proposal or proposal.parent is not parent
            or type(proposal.episode) is not int or proposal.episode != parent.episode
            or type(callbacks) is not EarlyRejectionCallbacks):
        raise ValueError("proposal context does not match its episode parent")

    parsed = callbacks.parse(task, proposal.code)
    if parsed is None:
        return _rejected(RejectionReason.PARSE_FAILURE)
    if callbacks.unchanged(parent, parsed):
        return _rejected(RejectionReason.UNCHANGED)
    if not callbacks.has_solution(task, parsed):
        return _rejected(RejectionReason.MISSING_SOLUTION)
    if not callbacks.valid_solution(task, parsed):
        return _rejected(RejectionReason.INVALID_SOLUTION)

    objective = callbacks.evaluate(task, parsed)
    if (type(objective) not in (int, float) or not math.isfinite(objective)):
        raise ValueError("evaluator must return a finite numeric objective")
    return ProposalDecision(True, RejectionReason.ACCEPTED, float(objective))


def _rejected(reason: RejectionReason) -> ProposalDecision:
    return ProposalDecision(False, reason, _SENTINELS[reason])
