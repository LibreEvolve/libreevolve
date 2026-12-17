"""Compare fictional seed receipt assertions without executing or evaluating code.

Identifiers and status are caller declarations, not proof of identity or validity.
"""
from dataclasses import dataclass
from enum import Enum


class ReceiptResult(str, Enum):
    ACCEPTED = "accepted"
    MISSING_IDENTITY = "missing_identity"
    IDENTITY_MISMATCH = "identity_mismatch"
    NOT_VALIDATED = "not_validated"


def _identifier(value):
    return isinstance(value, str) and bool(value) and value.strip() == value


@dataclass(frozen=True, slots=True)
class ExpectedSeed:
    seed_id: str
    evaluator_id: str

    def __post_init__(self):
        if not _identifier(self.seed_id) or not _identifier(self.evaluator_id):
            raise ValueError("expected identifiers must be nonempty canonical strings")


def validate_receipt(expected: ExpectedSeed, seed_id: str, evaluator_id: str,
                     validation_status: str) -> ReceiptResult:
    """Check declarations against a frozen expectation; never run an evaluator."""
    if not isinstance(expected, ExpectedSeed):
        raise TypeError("expected must be an ExpectedSeed")
    if not _identifier(seed_id) or not _identifier(evaluator_id):
        return ReceiptResult.MISSING_IDENTITY
    if seed_id != expected.seed_id or evaluator_id != expected.evaluator_id:
        return ReceiptResult.IDENTITY_MISMATCH
    if validation_status != "valid":
        return ReceiptResult.NOT_VALIDATED
    return ReceiptResult.ACCEPTED
