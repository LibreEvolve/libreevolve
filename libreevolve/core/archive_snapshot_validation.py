from __future__ import annotations

import copy

from libreevolve.population.islands import (
    ISLAND_ARCHIVE_CONTENTS_RESTORE_STATUS,
    ISLAND_MIGRATION_REPLAY_POLICY,
    ISLAND_MIGRATION_REPLAY_SCHEMA,
    ISLAND_MIGRATION_REPLAY_STATUS,
    ISLAND_STATE_ACCEPTED_RESUME_STATUSES,
    validate_island_topology_policy,
)
from libreevolve.population.program import validate_program_identity


class ArchiveStateRestoreError(ValueError):
    """Raised when persisted archive state cannot be validated for restore."""


def validate_archive_state_snapshot(snapshot: object) -> dict:
    """Validate compact runtime.history.archive_state before future resume use."""
    if not isinstance(snapshot, dict):
        raise ArchiveStateRestoreError("archive state snapshot must be an object")
    required = {
        "schema",
        "resume_status",
        "cursor_policy",
        "n_islands",
        "next_island_id",
        "archive_sequence",
        "migration_sequence",
        "metric_sample_index",
        "archive_sequence_by_program_id",
        "islands",
    }
    missing = required - set(snapshot)
    if missing:
        raise ArchiveStateRestoreError(
            f"archive state snapshot missing fields: {sorted(missing)}"
        )
    optional = {
        "archive_contents",
        "migration_replay",
        "topology_policy",
        "frontier_sample_index",
        "lineage_sample_index",
        "offspring_count_by_program_id",
    }
    unsupported = set(snapshot) - required - optional
    if unsupported:
        raise ArchiveStateRestoreError(
            f"archive state snapshot has unsupported fields: {sorted(unsupported)}"
        )
    if snapshot["schema"] != "libreevolve.island_state.v1":
        raise ArchiveStateRestoreError("archive state snapshot schema is unsupported")
    if snapshot["resume_status"] not in ISLAND_STATE_ACCEPTED_RESUME_STATUSES:
        raise ArchiveStateRestoreError("archive state snapshot resume status is unsupported")
    if snapshot["cursor_policy"] != "advance_only_on_search_state_changed":
        raise ArchiveStateRestoreError("archive state snapshot cursor policy is unsupported")

    n_islands = _validate_snapshot_positive_int(snapshot["n_islands"], "n_islands")
    next_island_id = _validate_snapshot_non_negative_int(
        snapshot["next_island_id"],
        "next_island_id",
    )
    if next_island_id >= n_islands:
        raise ArchiveStateRestoreError(
            "archive state snapshot next_island_id must be less than n_islands"
        )
    archive_sequence = _validate_snapshot_non_negative_int(
        snapshot["archive_sequence"],
        "archive_sequence",
    )
    migration_sequence = _validate_snapshot_non_negative_int(
        snapshot["migration_sequence"],
        "migration_sequence",
    )
    topology_policy = _validate_archive_topology_policy(
        snapshot.get("topology_policy"),
        n_islands,
    )
    migration_replay = _validate_archive_migration_replay_policy(
        snapshot.get("migration_replay"),
        migration_sequence,
    )
    metric_sample_index = _validate_snapshot_non_negative_int(
        snapshot["metric_sample_index"],
        "metric_sample_index",
    )
    frontier_sample_index = _validate_snapshot_non_negative_int(
        snapshot.get("frontier_sample_index", 0),
        "frontier_sample_index",
    )
    lineage_sample_index = _validate_snapshot_non_negative_int(
        snapshot.get("lineage_sample_index", 0),
        "lineage_sample_index",
    )
    sequence_by_program = _validate_archive_sequence_by_program(
        snapshot["archive_sequence_by_program_id"],
        archive_sequence,
    )
    islands = _validate_archive_island_summaries(snapshot["islands"], n_islands)
    restored = {
        "schema": snapshot["schema"],
        "resume_status": snapshot["resume_status"],
        "cursor_policy": snapshot["cursor_policy"],
        "n_islands": n_islands,
        "next_island_id": next_island_id,
        "archive_sequence": archive_sequence,
        "migration_sequence": migration_sequence,
        "metric_sample_index": metric_sample_index,
        "frontier_sample_index": frontier_sample_index,
        "lineage_sample_index": lineage_sample_index,
        "topology_policy": topology_policy,
        "migration_replay": migration_replay,
        "archive_sequence_by_program_id": sequence_by_program,
        "islands": islands,
    }
    if "offspring_count_by_program_id" in snapshot:
        restored["offspring_count_by_program_id"] = _validate_archive_offspring_counts(
            snapshot["offspring_count_by_program_id"]
        )
    if "archive_contents" in snapshot:
        restored["archive_contents"] = _validate_archive_contents_snapshot(
            snapshot["archive_contents"],
            n_islands,
        )
    return restored


def _validate_snapshot_positive_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ArchiveStateRestoreError(
            f"archive state snapshot {field} must be a positive integer"
        )
    return value


def _validate_snapshot_non_negative_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ArchiveStateRestoreError(
            f"archive state snapshot {field} must be a non-negative integer"
        )
    return value


def _validate_archive_sequence_by_program(
    value: object,
    archive_sequence: int,
) -> dict[str, int]:
    if not isinstance(value, dict):
        raise ArchiveStateRestoreError(
            "archive state snapshot archive_sequence_by_program_id must be an object"
        )
    restored: dict[str, int] = {}
    for program_id, sequence in value.items():
        try:
            validate_program_identity(program_id)
        except ValueError as exc:
            raise ArchiveStateRestoreError(
                f"archive state snapshot archive_sequence_by_program_id invalid id: {exc}"
            ) from exc
        sequence = _validate_snapshot_positive_int(
            sequence,
            f"archive_sequence_by_program_id.{program_id}",
        )
        if sequence > archive_sequence:
            raise ArchiveStateRestoreError(
                "archive state snapshot archive_sequence_by_program_id value "
                "must be <= archive_sequence"
            )
        restored[program_id] = sequence
    return dict(sorted(restored.items()))


def _validate_archive_offspring_counts(value: object) -> dict[str, int]:
    if not isinstance(value, dict):
        raise ArchiveStateRestoreError(
            "archive state snapshot offspring_count_by_program_id must be an object"
        )
    restored: dict[str, int] = {}
    for program_id, count in value.items():
        try:
            validate_program_identity(program_id)
        except ValueError as exc:
            raise ArchiveStateRestoreError(
                f"archive state snapshot offspring_count_by_program_id invalid id: {exc}"
            ) from exc
        restored[program_id] = _validate_snapshot_positive_int(
            count, f"offspring_count_by_program_id.{program_id}"
        )
    return dict(sorted(restored.items()))


def _validate_archive_topology_policy(value: object, n_islands: int) -> dict:
    try:
        return validate_island_topology_policy(value, n_islands)
    except ValueError as exc:
        raise ArchiveStateRestoreError(
            f"archive state snapshot topology_policy {exc}"
        ) from exc


def _default_archive_migration_replay_policy(migration_sequence: int) -> dict:
    return {
        "schema": ISLAND_MIGRATION_REPLAY_SCHEMA,
        "status": ISLAND_MIGRATION_REPLAY_STATUS,
        "policy": ISLAND_MIGRATION_REPLAY_POLICY,
        "migration_sequence": migration_sequence,
        "replay_engine_supported": False,
        "archive_contents_restore_covers_current_placements": True,
        "limitations": [
            "migration_event_order_not_applied_as_restore_engine",
            "migration_skip_events_not_reconstructed",
            "controller_pending_work_not_restored",
        ],
    }


def _validate_archive_migration_replay_policy(
    value: object,
    migration_sequence: int,
) -> dict:
    if value is None:
        return _default_archive_migration_replay_policy(migration_sequence)
    if not isinstance(value, dict):
        raise ArchiveStateRestoreError(
            "archive state snapshot migration_replay must be an object"
        )
    required = {
        "schema",
        "status",
        "policy",
        "migration_sequence",
        "replay_engine_supported",
        "archive_contents_restore_covers_current_placements",
        "limitations",
    }
    missing = required - set(value)
    if missing:
        raise ArchiveStateRestoreError(
            f"archive state snapshot migration_replay missing fields: {sorted(missing)}"
        )
    unsupported = set(value) - required
    if unsupported:
        raise ArchiveStateRestoreError(
            "archive state snapshot migration_replay has unsupported fields: "
            f"{sorted(unsupported)}"
        )
    if value["schema"] != ISLAND_MIGRATION_REPLAY_SCHEMA:
        raise ArchiveStateRestoreError(
            "archive state snapshot migration_replay schema is unsupported"
        )
    if value["status"] != ISLAND_MIGRATION_REPLAY_STATUS:
        raise ArchiveStateRestoreError(
            "archive state snapshot migration_replay status is unsupported"
        )
    if value["policy"] != ISLAND_MIGRATION_REPLAY_POLICY:
        raise ArchiveStateRestoreError(
            "archive state snapshot migration_replay policy is unsupported"
        )
    if value["migration_sequence"] != migration_sequence:
        raise ArchiveStateRestoreError(
            "archive state snapshot migration_replay migration_sequence must match snapshot"
        )
    if value["replay_engine_supported"] is not False:
        raise ArchiveStateRestoreError(
            "archive state snapshot migration_replay must not claim replay engine support"
        )
    if value["archive_contents_restore_covers_current_placements"] is not True:
        raise ArchiveStateRestoreError(
            "archive state snapshot migration_replay must preserve archive-content restore coverage"
        )
    limitations = value["limitations"]
    if not isinstance(limitations, list) or not limitations:
        raise ArchiveStateRestoreError(
            "archive state snapshot migration_replay limitations must be a non-empty list"
        )
    for index, limitation in enumerate(limitations):
        if not isinstance(limitation, str) or not limitation.strip():
            raise ArchiveStateRestoreError(
                "archive state snapshot migration_replay limitations"
                f"[{index}] must be non-empty text"
            )
    return {
        "schema": value["schema"],
        "status": value["status"],
        "policy": value["policy"],
        "migration_sequence": value["migration_sequence"],
        "replay_engine_supported": value["replay_engine_supported"],
        "archive_contents_restore_covers_current_placements": value[
            "archive_contents_restore_covers_current_placements"
        ],
        "limitations": list(limitations),
    }


def _validate_archive_island_summaries(value: object, n_islands: int) -> list[dict]:
    if not isinstance(value, list):
        raise ArchiveStateRestoreError("archive state snapshot islands must be a list")
    if len(value) != n_islands:
        raise ArchiveStateRestoreError(
            "archive state snapshot islands length must equal n_islands"
        )
    restored = []
    for index, island in enumerate(value):
        if not isinstance(island, dict):
            raise ArchiveStateRestoreError(
                f"archive state snapshot islands[{index}] must be an object"
            )
        required = {"island_id", "occupied_cell_count", "elite_count"}
        optional = {"pareto_frontier_count", "metric_cell_archive_count"}
        missing = required - set(island)
        if missing:
            raise ArchiveStateRestoreError(
                f"archive state snapshot islands[{index}] missing fields: {sorted(missing)}"
            )
        unsupported = set(island) - required - optional
        if unsupported:
            raise ArchiveStateRestoreError(
                "archive state snapshot islands"
                f"[{index}] has unsupported fields: {sorted(unsupported)}"
            )
        island_id = _validate_snapshot_non_negative_int(
            island["island_id"],
            f"islands[{index}].island_id",
        )
        if island_id != index:
            raise ArchiveStateRestoreError(
                f"archive state snapshot islands[{index}].island_id must equal {index}"
            )
        restored.append(
            {
                "island_id": island_id,
                "occupied_cell_count": _validate_snapshot_non_negative_int(
                    island["occupied_cell_count"],
                    f"islands[{index}].occupied_cell_count",
                ),
                "elite_count": _validate_snapshot_non_negative_int(
                    island["elite_count"],
                    f"islands[{index}].elite_count",
                ),
                "pareto_frontier_count": _validate_snapshot_non_negative_int(
                    island.get("pareto_frontier_count", 0),
                    f"islands[{index}].pareto_frontier_count",
                ),
                "metric_cell_archive_count": _validate_snapshot_non_negative_int(
                    island.get("metric_cell_archive_count", 0),
                    f"islands[{index}].metric_cell_archive_count",
                ),
            }
        )
    return restored


def _validate_archive_contents_snapshot(value: object, n_islands: int) -> dict:
    if not isinstance(value, dict):
        raise ArchiveStateRestoreError(
            "archive state snapshot archive_contents must be an object"
        )
    required = {"schema", "restore_status", "islands"}
    missing = required - set(value)
    if missing:
        raise ArchiveStateRestoreError(
            f"archive state snapshot archive_contents missing fields: {sorted(missing)}"
        )
    unsupported = set(value) - required
    if unsupported:
        raise ArchiveStateRestoreError(
            "archive state snapshot archive_contents has unsupported fields: "
            f"{sorted(unsupported)}"
        )
    if value["schema"] != "libreevolve.island_archive_contents.v1":
        raise ArchiveStateRestoreError(
            "archive state snapshot archive_contents schema is unsupported"
        )
    if value["restore_status"] != ISLAND_ARCHIVE_CONTENTS_RESTORE_STATUS:
        raise ArchiveStateRestoreError(
            "archive state snapshot archive_contents restore status is unsupported"
        )
    islands = value["islands"]
    if not isinstance(islands, list) or len(islands) != n_islands:
        raise ArchiveStateRestoreError(
            "archive state snapshot archive_contents islands length must equal n_islands"
        )
    restored = []
    for index, island in enumerate(islands):
        if not isinstance(island, dict):
            raise ArchiveStateRestoreError(
                "archive state snapshot archive_contents islands"
                f"[{index}] must be an object"
            )
        required_island = {"island_id", "archive"}
        missing_island = required_island - set(island)
        if missing_island:
            raise ArchiveStateRestoreError(
                "archive state snapshot archive_contents islands"
                f"[{index}] missing fields: {sorted(missing_island)}"
            )
        unsupported_island = set(island) - required_island
        if unsupported_island:
            raise ArchiveStateRestoreError(
                "archive state snapshot archive_contents islands"
                f"[{index}] has unsupported fields: {sorted(unsupported_island)}"
            )
        if island["island_id"] != index:
            raise ArchiveStateRestoreError(
                "archive state snapshot archive_contents islands"
                f"[{index}].island_id must equal {index}"
            )
        if not isinstance(island["archive"], dict):
            raise ArchiveStateRestoreError(
                "archive state snapshot archive_contents islands"
                f"[{index}].archive must be an object"
            )
        restored.append(
            {
                "island_id": index,
                "archive": copy.deepcopy(island["archive"]),
            }
        )
    return {
        "schema": value["schema"],
        "restore_status": value["restore_status"],
        "islands": restored,
    }
