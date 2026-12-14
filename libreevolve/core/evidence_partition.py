"""Inert labels for comparing synthetic evidence metadata.

These labels do not protect data, restrict access, or integrate with evaluation.
"""

from dataclasses import dataclass
from enum import Enum


class EvidencePartition(str, Enum):
    PUBLIC = "public"
    HELD_OUT = "held_out"


@dataclass(frozen=True)
class EvidenceMetadata:
    """An opaque synthetic record identifier and its declared partition."""

    record_id: str
    partition: EvidencePartition

    def __post_init__(self) -> None:
        if not isinstance(self.record_id, str) or not self.record_id.strip():
            raise ValueError("record_id must be a non-empty string")
        if not isinstance(self.partition, EvidencePartition):
            raise ValueError("partition must be an EvidencePartition")


def require_matching_metadata(expected: EvidenceMetadata, actual: EvidenceMetadata) -> None:
    """Reject a record identity or partition mismatch; do not infer trust from labels."""
    if not isinstance(expected, EvidenceMetadata) or not isinstance(actual, EvidenceMetadata):
        raise ValueError("both values must be EvidenceMetadata")
    if expected != actual:
        raise ValueError("evidence metadata mismatch")
