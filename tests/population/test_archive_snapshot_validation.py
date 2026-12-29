from __future__ import annotations

from copy import deepcopy

import pytest

from libreevolve.core import database
from libreevolve.core.archive_snapshot_validation import (
    ArchiveStateRestoreError,
    validate_archive_state_snapshot,
)
from libreevolve.population.islands import ISLAND_STATE_RESUME_STATUS_RESTORE_SUPPORTED


def _snapshot():
    return {
        "schema": "libreevolve.island_state.v1",
        "resume_status": ISLAND_STATE_RESUME_STATUS_RESTORE_SUPPORTED,
        "cursor_policy": "advance_only_on_search_state_changed",
        "n_islands": 2,
        "next_island_id": 1,
        "archive_sequence": 0,
        "migration_sequence": 0,
        "metric_sample_index": 0,
        "archive_sequence_by_program_id": {},
        "islands": [
            {"island_id": i, "occupied_cell_count": 0, "elite_count": 0,
             "pareto_frontier_count": 0, "metric_cell_archive_count": 0}
            for i in range(2)
        ],
    }


def test_valid_snapshot_is_normalized_with_optional_defaults():
    result = validate_archive_state_snapshot(_snapshot())
    assert result["frontier_sample_index"] == 0
    assert result["lineage_sample_index"] == 0
    assert result["topology_policy"]["configured_n_islands"] == 2
    assert result["migration_replay"]["migration_sequence"] == 0


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s.update(next_island_id=2),
        lambda s: s.update(metric_sample_index=True),
        lambda s: s.update(topology_policy={"schema": "unsupported"}),
        lambda s: s["islands"].reverse(),
        lambda s: s["islands"].pop(),
    ],
)
def test_invalid_cursor_and_island_topology_are_rejected(change):
    snapshot = _snapshot()
    change(snapshot)
    with pytest.raises(ArchiveStateRestoreError):
        validate_archive_state_snapshot(snapshot)


def test_malformed_optional_archive_contents_is_rejected():
    snapshot = _snapshot()
    snapshot["archive_contents"] = {
        "schema": "libreevolve.island_archive_contents.v1",
        "restore_status": "snapshot_persisted_full_archive_restore_supported",
        "islands": [],
    }
    with pytest.raises(ArchiveStateRestoreError):
        validate_archive_state_snapshot(snapshot)


def test_database_keeps_legacy_import_and_exception_identity():
    assert database.validate_archive_state_snapshot is validate_archive_state_snapshot
    assert database.ArchiveStateRestoreError is ArchiveStateRestoreError
    snapshot = _snapshot()
    snapshot["next_island_id"] = 2
    with pytest.raises(
        ArchiveStateRestoreError,
        match="archive state snapshot next_island_id must be less than n_islands",
    ):
        database.validate_archive_state_snapshot(snapshot)


def test_validator_does_not_mutate_legacy_snapshot():
    snapshot = _snapshot()
    original = deepcopy(snapshot)
    validate_archive_state_snapshot(snapshot)
    assert snapshot == original
