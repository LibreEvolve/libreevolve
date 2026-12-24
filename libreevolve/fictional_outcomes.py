"""Pure classification of fictional outcomes; this module executes no evaluation.

.. deprecated::
    Legacy engineering-preview module. It maps caller-supplied boolean flags
    to an outcome label and is not evidence that any candidate ran. No
    runtime module (loop, database, evaluator, CLI) imports it;
    ``tests/test_no_inert_runtime_stubs.py`` enforces that. Its one remaining
    importer is the legacy ``libreevolve.stage_receipts`` contract. It stays
    importable for backward compatibility and emits a ``DeprecationWarning``
    on first import.

    Real replacements: ``libreevolve.core.evaluator`` produces executed
    ``evaluate()`` results (the frozen ``libreevolve.evaluate_io.v1`` and
    ``libreevolve.evaluator_result.v1`` records, see
    ``docs/adr/alphaevolve_data_contracts.md``), and
    ``libreevolve.core.reference_verifier`` produces independent
    reference-verifier receipts bound to the execution that made them.
"""

import warnings
from dataclasses import dataclass
from enum import Enum
from math import isfinite

warnings.warn(
    "libreevolve.fictional_outcomes is deprecated legacy engineering-preview code: "
    "it labels caller-supplied flags and executes no evaluation. Use "
    "libreevolve.core.evaluator for executed evaluation results and "
    "libreevolve.core.reference_verifier for independent reference-verifier "
    "receipts instead.",
    DeprecationWarning,
    stacklevel=2,
)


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
    if type(score) is float and not isfinite(score):
        raise ValueError("score must be finite")
    return Classification(Outcome.VALID, score)
