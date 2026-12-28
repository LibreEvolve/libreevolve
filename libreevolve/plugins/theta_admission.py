"""Fictional inference-only duplicate admission replay, not ThetaEvolve parity.

Identities are exact nonempty strings supplied by the caller; validity is an
already-decided boolean. No scoring, evaluation, normalization, or database
integration occurs here. Slots are zero-based and replayed parent-major.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Literal


@dataclass(frozen=True)
class Child:
    parent: int
    response: int
    identity: str
    valid: bool


@dataclass(frozen=True)
class Decision:
    parent: int
    response: int
    identity: str
    reason: Literal["admitted", "invalid", "previously_present", "duplicate_in_batch"]


@dataclass(frozen=True)
class ReplayResult:
    decisions: tuple[Decision, ...]
    identities: tuple[str, ...]


def replay_admission(
    initial_identities: Iterable[str],
    parents: int,
    responses: int,
    children: Iterable[Child],
) -> ReplayResult:
    """Validate a complete B-by-n batch, then replay the mock policy.

    Invalid children never reserve an identity. Valid identities already in the
    initial population are distinguished from those admitted earlier in this
    batch. Duplicate or missing coordinates reject the entire request. Inputs
    are copied and never modified, including on failure.
    """
    if type(parents) is not int or type(responses) is not int or parents <= 0 or responses <= 0:
        raise ValueError("batch dimensions must be positive integers")
    initial = tuple(initial_identities)
    if any(not isinstance(identity, str) or not identity for identity in initial):
        raise ValueError("initial identities must be nonempty strings")
    initial_set = set(initial)
    if len(initial_set) != len(initial):
        raise ValueError("initial identities must be unique")

    slots: dict[tuple[int, int], Child] = {}
    for child in children:
        if not isinstance(child, Child):
            raise ValueError("each child must be a Child record")
        if (type(child.parent) is not int or type(child.response) is not int
                or not 0 <= child.parent < parents or not 0 <= child.response < responses):
            raise ValueError("child coordinates must be in the batch")
        if not isinstance(child.identity, str) or not child.identity or type(child.valid) is not bool:
            raise ValueError("child needs a nonempty identity and boolean validity")
        slot = (child.parent, child.response)
        if slot in slots:
            raise ValueError("duplicate batch slot")
        slots[slot] = child
    if len(slots) != parents * responses:
        raise ValueError("incomplete batch")

    identities = list(initial)
    admitted: set[str] = set()
    decisions = []
    for slot in sorted(slots):
        child = slots[slot]
        if not child.valid:
            reason = "invalid"
        elif child.identity in initial_set:
            reason = "previously_present"
        elif child.identity in admitted:
            reason = "duplicate_in_batch"
        else:
            reason = "admitted"
            admitted.add(child.identity)
            identities.append(child.identity)
        decisions.append(Decision(child.parent, child.response, child.identity, reason))
    return ReplayResult(tuple(decisions), tuple(identities))
