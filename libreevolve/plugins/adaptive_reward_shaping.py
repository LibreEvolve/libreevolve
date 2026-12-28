"""Offline validation of proposed shaping values, without executing rules.

Each branch supplies one observation per candidate. ``shaped`` is the complete
proposed training reward, not an increment. Comparisons concern only candidates
valid in both branches. A successful batch is evidence for that batch, not a
guarantee for unseen candidates. This gate does not alter archive fitness.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from itertools import pairwise
from math import isfinite
from threading import RLock
from typing import Sequence

MAX_BATCH = 1000
MAX_HISTORY = 1000
MAX_ID_LENGTH = 256


@dataclass(frozen=True)
class Observation:
    candidate_id: str
    valid: bool
    primary: float
    shaped: float


@dataclass(frozen=True)
class Decision:
    accepted: bool
    reason: str
    total: int
    control_valid: int
    proposed_valid: int


def _ordering_changed(values: list[tuple[float, float]]) -> bool:
    # Tuple sorting puts each group's maximum next to the next group's minimum.
    # Minimization reverses both comparisons, so the same check applies.
    return any(
        primary < next_primary and shaped >= next_shaped
        for (primary, shaped), (next_primary, next_shaped) in pairwise(sorted(values))
    )


class AdaptiveRewardGate:
    """Serialize promotions and validations; retain one previous approved rule.

    Rule identifiers are inert strings. A rollback consumes the saved rule, so
    a further regression disables shaping until another promotion succeeds.
    Decisions are kept in a bounded, in-memory history.
    """

    def __init__(self, direction: str, *, history_limit: int = 100) -> None:
        if direction not in ("maximize", "minimize"):
            raise ValueError("direction must be maximize or minimize")
        if type(history_limit) is not int or not 1 <= history_limit <= MAX_HISTORY:
            raise ValueError("invalid history limit")
        self.direction = direction
        self._active: str | None = None
        self._previous: str | None = None
        self._decisions: deque[Decision] = deque(maxlen=history_limit)
        self._lock = RLock()

    @property
    def active_rule(self) -> str | None:
        with self._lock:
            return self._active

    @property
    def decisions(self) -> tuple[Decision, ...]:
        with self._lock:
            return tuple(self._decisions)

    def _record(self, accepted: bool, reason: str, total: int = 0,
                control_valid: int = 0, proposed_valid: int = 0) -> Decision:
        decision = Decision(accepted, reason, total, control_valid, proposed_valid)
        self._decisions.append(decision)
        return decision

    def _evidence(self, control: Sequence[Observation], proposed: Sequence[Observation]):
        """Return a reason and counts after validating bounded paired evidence."""
        if not isinstance(control, (list, tuple)) or not isinstance(proposed, (list, tuple)):
            return "invalid_evidence", 0, 0, 0, []
        if not control or len(control) > MAX_BATCH or len(proposed) > MAX_BATCH:
            return "invalid_evidence", 0, 0, 0, []
        def index(branch):
            result = {}
            for item in branch:
                if not isinstance(item, Observation):
                    return None
                if (not isinstance(item.candidate_id, str) or not item.candidate_id
                        or len(item.candidate_id) > MAX_ID_LENGTH
                        or type(item.valid) is not bool
                        or any(type(v) not in (int, float) or not isfinite(v)
                               for v in (item.primary, item.shaped))
                        or item.candidate_id in result):
                    return None
                result[item.candidate_id] = item
            return result

        try:
            left, right = index(control), index(proposed)
        except OverflowError:
            return "invalid_evidence", 0, 0, 0, []
        if left is None or right is None:
            return "invalid_evidence", 0, 0, 0, []
        if left.keys() != right.keys():
            return "unaligned_evidence", 0, 0, 0, []
        total = len(left)
        cv = sum(item.valid for item in left.values())
        pv = sum(item.valid for item in right.values())
        pairs = [(left[key], right[key]) for key in left]
        if any(a.valid and b.valid and a.primary != b.primary for a, b in pairs):
            return "primary_mismatch", total, cv, pv, []
        values = [(a.primary, b.shaped) for a, b in pairs if a.valid and b.valid]
        if any(not a.valid and b.valid for a, b in pairs):
            return "invalid_gained_eligibility", total, cv, pv, values
        return None, total, cv, pv, values

    def promote(self, rule: str, control: Sequence[Observation],
                proposed: Sequence[Observation]) -> Decision:
        with self._lock:
            if not isinstance(rule, str) or not rule or len(rule) > MAX_ID_LENGTH:
                return self._record(False, "invalid_rule")
            if rule == self._active:
                return self._record(False, "already_active")
            reason, total, cv, pv, values = self._evidence(control, proposed)
            if reason:
                return self._record(False, reason, total, cv, pv)
            if pv < cv:
                return self._record(False, "validity_regression", total, cv, pv)
            if len({primary for primary, _ in values}) < 2:
                return self._record(False, "insufficient_ordering_evidence", total, cv, pv)
            if _ordering_changed(values):
                return self._record(False, "ordering_changed", total, cv, pv)
            self._previous, self._active = self._active, rule
            return self._record(True, "promoted", total, cv, pv)

    def validate(self, control: Sequence[Observation],
                 proposed: Sequence[Observation], *, rule: str) -> Decision:
        """Check a later batch for the named active rule; roll back on regression."""
        with self._lock:
            if self._active is None:
                return self._record(False, "no_active_rule")
            if rule != self._active:
                return self._record(False, "stale_rule")
            reason, total, cv, pv, values = self._evidence(control, proposed)
            # Eligibility gains reject the batch but leave matched comparisons usable.
            if reason and reason != "invalid_gained_eligibility":
                return self._record(False, reason, total, cv, pv)
            if pv < cv:
                reason = "validity_regression"
            elif _ordering_changed(values):
                reason = "ordering_changed"
            elif reason:
                return self._record(False, reason, total, cv, pv)
            elif not cv:
                return self._record(False, "insufficient_valid_control", total, cv, pv)
            else:
                return self._record(True, "validated", total, cv, pv)
            self._active, self._previous = self._previous, None
            return self._record(False, reason, total, cv, pv)
