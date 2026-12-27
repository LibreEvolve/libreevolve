"""Read-only comparison and archive verification of two saved runs.

The caller supplies the archive configuration, performance bounds and metric
order used to create the runs. This module does not create or repair runs.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from libreevolve.core.archive_event_replay import (
    ArchiveEventReplayEngine,
    ArchiveEventReplayError,
)
from libreevolve.core.path_utils import is_path_link
from libreevolve.core.replay_audit import ReplayFinding, audit_replay_pair


@dataclass(frozen=True)
class SavedRunReplay:
    """A value-free replay outcome for one side."""

    status: str
    code: str | None = None
    event_index: int | None = None


@dataclass(frozen=True)
class SavedRunComparison:
    """Typed pairwise drift findings and independently checked replay outcomes."""

    findings: tuple[ReplayFinding, ...]
    ignored_volatile: dict[str, int]
    left_replay: SavedRunReplay
    right_replay: SavedRunReplay
    audit_ok: bool

    @property
    def ok(self) -> bool:
        return (
            self.audit_ok
            and self.left_replay.status == "verified"
            and self.right_replay.status == "verified"
        )


def _replay(run_dir: str | Path, engine: ArchiveEventReplayEngine) -> SavedRunReplay:
    directory = Path(run_dir)
    # The replay engine permits a missing manifest for diagnostic-only use.
    # A comparison needs the producer's commitment and final state instead.
    for name, code in (
        ("manifest.json", "manifest_unreadable"),
        ("archive_events.jsonl", "event_stream_unreadable"),
        ("history.jsonl", "history_unreadable"),
    ):
        path = directory / name
        if is_path_link(path) or not path.is_file():
            return SavedRunReplay("failed", code)
    try:
        replay = engine.replay_run_dir(directory)
    except ArchiveEventReplayError as exc:
        # Exception text and details can contain artifact values or paths.
        return SavedRunReplay("failed", exc.code, exc.event_index)
    except (OSError, UnicodeError):
        return SavedRunReplay("failed", "input_unreadable")
    if replay.get("status") != "verified":
        return SavedRunReplay("failed", "replay_unverified")
    return SavedRunReplay("verified")


def compare_saved_runs(
    left_run_dir: str | Path,
    right_run_dir: str | Path,
    config: Any,
    *,
    perf_bounds: tuple[float, float] = (0.0, 1.0),
    metric_order: Sequence[str] | None = None,
) -> SavedRunComparison:
    """Audit a pair and require complete, successful archive replay on each side.

    The configuration and archive parameters must match those used for both
    runs. Findings retain the audit's codes and JSON paths; replay diagnostics
    deliberately exclude exception text, details, and reconstructed state.
    """
    audit = audit_replay_pair(left_run_dir, right_run_dir)
    left_engine = ArchiveEventReplayEngine(
        config, perf_bounds=perf_bounds, metric_order=metric_order
    )
    right_engine = ArchiveEventReplayEngine(
        config, perf_bounds=perf_bounds, metric_order=metric_order
    )
    left = _replay(left_run_dir, left_engine)
    right = _replay(right_run_dir, right_engine)
    return SavedRunComparison(
        findings=audit.findings,
        ignored_volatile=dict(audit.ignored_volatile),
        left_replay=left,
        right_replay=right,
        audit_ok=audit.ok,
    )
