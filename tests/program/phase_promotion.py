"""Inert completeness check for fictional milestone receipts.

This checks declarations and supplied bytes only. It does not verify the truth
of assertions, authorize a release, or enforce a runtime promotion gate.
"""

from dataclasses import dataclass
from enum import Enum
import hashlib
import re


class Approval(Enum):
    APPROVED = "approved"
    PENDING = "pending"
    DENIED = "denied"


@dataclass(frozen=True)
class Evidence:
    content: bytes
    sha256: str
    status: Approval


@dataclass(frozen=True)
class MilestoneReceipt:
    benchmark: Evidence | None
    security: Evidence | None
    source_rights: Evidence | None


def complete(receipt: MilestoneReceipt) -> bool:
    """Return whether each required fictional receipt is complete and approved."""
    if type(receipt) is not MilestoneReceipt:
        return False
    for evidence in (receipt.benchmark, receipt.security, receipt.source_rights):
        if type(evidence) is not Evidence or evidence.status is not Approval.APPROVED:
            return False
        if (type(evidence.content) is not bytes or not evidence.content
                or type(evidence.sha256) is not str
                or re.fullmatch(r"[0-9a-f]{64}", evidence.sha256) is None):
            return False
        if hashlib.sha256(evidence.content).hexdigest() != evidence.sha256:
            return False
    return True
