"""Pure classification of fictional outcomes; this module executes no evaluation."""

from dataclasses import dataclass
from enum import Enum
from math import isfinite


class Outcome(Enum):
    PARSE_FAILURE = "parse_failure"
    UNCHANGED = "unchanged"
    NO_SOLUTION = "no_solution"
    INVALID = "invalid"
    VALID = "valid"


@dataclass(frozen=True)
class Classification:
    outcome: Outcome
    score: float | None = None


def classify_outcome(*, parse_failure: bool, unchanged: bool, no_solution: bool,
                     invalid: bool, score: float | None = None) -> Classification:
    """Classify flags in argument order; only a valid outcome carries a score.

    All flags must be actual booleans. Rejected outcomes cannot carry scores;
    valid outcomes require a finite int or float (excluding bool).
    """
    flags = (parse_failure, unchanged, no_solution, invalid)
    if any(type(flag) is not bool for flag in flags):
        raise TypeError("outcome flags must be booleans")
    reasons = (Outcome.PARSE_FAILURE, Outcome.UNCHANGED, Outcome.NO_SOLUTION, Outcome.INVALID)
    for flag, reason in zip(flags, reasons):
        if flag:
            if score is not None:
                raise ValueError("rejected outcomes cannot carry a score")
            return Classification(reason)
    if type(score) not in (int, float):
        raise TypeError("valid outcomes require a numeric score")
    try:
        finite = isfinite(score)
    except OverflowError:
        finite = False
    if not finite:
        raise ValueError("score must be finite")
    return Classification(Outcome.VALID, score)
