"""Synthetic metadata checks; these do not test runtime isolation."""

import pytest

from libreevolve.core.evidence_partition import (
    EvidenceMetadata,
    EvidencePartition,
    require_matching_metadata,
)


def test_matching_synthetic_metadata_for_each_partition():
    for partition in EvidencePartition:
        require_matching_metadata(
            EvidenceMetadata("synthetic-1", partition),
            EvidenceMetadata("synthetic-1", partition),
        )


@pytest.mark.parametrize("expected,actual", [
    (EvidencePartition.PUBLIC, EvidencePartition.HELD_OUT),
    (EvidencePartition.HELD_OUT, EvidencePartition.PUBLIC),
])
def test_rejects_cross_partition_metadata(expected, actual):
    with pytest.raises(ValueError, match="mismatch"):
        require_matching_metadata(EvidenceMetadata("synthetic-1", expected),
                                  EvidenceMetadata("synthetic-1", actual))


def test_rejects_different_identity():
    with pytest.raises(ValueError, match="mismatch"):
        require_matching_metadata(EvidenceMetadata("synthetic-1", EvidencePartition.PUBLIC),
                                  EvidenceMetadata("synthetic-2", EvidencePartition.PUBLIC))


@pytest.mark.parametrize("partition", ["public", "held_out", "other", None])
def test_rejects_untyped_or_unknown_partition(partition):
    with pytest.raises(ValueError, match="partition"):
        EvidenceMetadata("synthetic-1", partition)


@pytest.mark.parametrize("record_id", ["", "  ", None])
def test_rejects_missing_identity(record_id):
    with pytest.raises(ValueError, match="record_id"):
        EvidenceMetadata(record_id, EvidencePartition.PUBLIC)


def test_rejects_non_metadata_comparison():
    with pytest.raises(ValueError, match="EvidenceMetadata"):
        require_matching_metadata(EvidenceMetadata("synthetic-1", EvidencePartition.PUBLIC), None)
