"""Offline budgets and witnessed incumbent snapshots for inner workloads.

The caller publishes a complete file and separately supplies its byte length,
SHA-256 and reported score. Capture must happen before the monotonic deadline;
recovery only returns immutable bytes captured and independently scored in time.
This module does not run processes, charge budgets, or admit archive entries.
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import stat
import tempfile
import time
from typing import Literal

from libreevolve.core.artifact_source_identity import (
    MAX_READ_BYTES,
    ArtifactSourceSelection,
    ArtifactSourceSelectionError,
    canonical_sha256,
    read_selected_artifact,
    select_artifact_sources,
    _identity_is_complete,
    _identity_key,
    _identity_snapshot,
    _windows_snapshot_path,
    _windows_open_path,
    _windows_handle_identity,
    _windows_close_handle,
)
from libreevolve.core.cancellation import contains_cancellation


Status = Literal['absent', 'partial', 'stale', 'score_mismatch', 'verified']


@dataclass(frozen=True)
class IncumbentWitness:
    """Completion record supplied alongside the candidate's reported score."""

    size: int
    sha256: str
    score: int | float


@dataclass(frozen=True)
class IncumbentResult:
    status: Status
    data: bytes | None = None
    score: int | float | None = None
    sha256: str | None = None


def _finite_number(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _read_clock(clock: Callable[[], float]) -> float:
    now = clock()
    if not _finite_number(now):
        raise ValueError('clock must return a finite time')
    return now


def _builtin_score(score: int | float) -> int | float:
    # Subclass comparisons can round the other operand to floating point.
    return int.__int__(score) if isinstance(score, int) else float.__float__(score)


def _directory_key(path: Path) -> tuple[int, int] | None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        return None
    identity = (_windows_snapshot_path(path, directory=True) if os.name == 'nt'
                else _identity_snapshot(info))
    if identity.get('directory') is not True or identity.get('reparse_point') is True:
        return None
    return _identity_key(identity)


def _close_directory(handle: object) -> None:
    if os.name == 'nt':
        _windows_close_handle(handle)
    else:
        os.close(handle)


@dataclass
class WorkloadBudget:
    inner_time_budget_sec: float
    incumbent_artifact_path: Path
    deadline: float
    max_bytes: int
    _clock: Callable[[], float] = field(repr=False)
    _directory_identity: tuple[int, int] = field(repr=False)
    _directory_handle: object | None = field(repr=False)
    _last: IncumbentResult = field(default_factory=lambda: IncumbentResult('absent'), repr=False)
    _verified: IncumbentResult | None = field(default=None, repr=False)
    _last_identity: dict[str, object] | None = field(default=None, init=False, repr=False)
    _last_digest: str | None = field(default=None, init=False, repr=False)

    def close(self) -> None:
        """Release the pinned directory handle; further capture is unavailable."""
        handle, self._directory_handle = self._directory_handle, None
        if handle is not None:
            _close_directory(handle)

    def __enter__(self) -> WorkloadBudget:
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        if exc_type is None:
            self.close()
        else:
            # Cleanup must not replace an exception already leaving the block.
            with suppress(BaseException):
                self.close()

    def capture(self, witness: IncumbentWitness, verifier: Callable[[bytes], int | float]) -> IncumbentResult:
        """Read and verify one completion witness; never trust the reported score alone.

        The verifier must be independent of the candidate and return its computed
        score for these exact bytes. Callers are responsible for that independence.
        Cancellation propagates. Other verifier failures yield a partial result.
        Capture is serialized by the caller with its producer's completion records.
        """
        if not isinstance(witness, IncumbentWitness):
            raise ValueError('invalid incumbent witness')
        if (isinstance(witness.size, bool) or not isinstance(witness.size, int)
                or witness.size < 0 or witness.size > self.max_bytes
                or not _finite_number(witness.score)):
            raise ValueError('invalid incumbent witness')
        canonical_sha256(witness.sha256)
        if not callable(verifier):
            raise ValueError('verifier must be callable')
        if self._directory_handle is None:
            raise ValueError('workload budget is closed')
        source = self._select_incumbent()
        if isinstance(source, IncumbentResult):
            self._last_identity = None
            self._last_digest = None
            self._last = source
        else:
            result, digest = self._capture_selected(source, witness, verifier)
            self._last_identity = source.selection_identity.copy()
            self._last_digest = digest
            self._last = result
        return self._last

    def _capture_selected(
        self,
        source: ArtifactSourceSelection,
        witness: IncumbentWitness,
        verifier: Callable[[bytes], int | float],
    ) -> tuple[IncumbentResult, str | None]:
        """Return the outcome and the digest of the bytes actually read."""
        if _read_clock(self._clock) >= self.deadline:
            return IncumbentResult('stale'), None
        read = read_selected_artifact(source, max_bytes=self.max_bytes)
        if not read.ok or read.data is None:
            return IncumbentResult('partial'), None
        digest = read.content_sha256
        if len(read.data) != witness.size:
            return IncumbentResult('partial'), digest
        if digest != witness.sha256 or _read_clock(self._clock) >= self.deadline:
            return IncumbentResult('stale'), digest
        try:
            verified_score = verifier(read.data)
        except Exception as error:
            if contains_cancellation(error):
                raise
            return IncumbentResult('partial'), digest
        if _read_clock(self._clock) >= self.deadline:
            return IncumbentResult('stale'), digest
        if not _finite_number(verified_score):
            return IncumbentResult('score_mismatch'), digest
        verified_score = _builtin_score(verified_score)
        if verified_score != _builtin_score(witness.score):
            return IncumbentResult('score_mismatch'), digest
        result = IncumbentResult('verified', read.data, verified_score, digest)
        self._verified = result
        return result, digest

    def _select_incumbent(self) -> ArtifactSourceSelection | IncumbentResult:
        """Check the pinned destination without reading incumbent bytes."""
        root = self.incumbent_artifact_path.parent
        try:
            if _directory_key(root) != self._directory_identity:
                return IncumbentResult('partial')
            selected, skipped = select_artifact_sources(root, ['incumbent'], max_files=1)
            # An empty selection has no root snapshot to check for replacement.
            if _directory_key(root) != self._directory_identity:
                return IncumbentResult('partial')
        except (ArtifactSourceSelectionError, OSError):
            return IncumbentResult('partial')
        if not selected:
            return IncumbentResult('partial' if skipped else 'absent')
        if _identity_key(selected[0].root_identity) != self._directory_identity:
            return IncumbentResult('partial')
        return selected[0]

    def recover(self) -> IncumbentResult:
        """Return the last verified snapshot, or a reason it cannot be recovered."""
        if self._verified is not None:
            return self._verified
        if self._directory_handle is None:
            return self._last
        source = self._select_incumbent()
        if isinstance(source, IncumbentResult):
            return source
        if (self._last_digest is not None
                and _identity_is_complete(source.selection_identity)
                and source.selection_identity == self._last_identity):
            # An in-place rewrite can preserve size and both timestamps.
            read = read_selected_artifact(
                source, max_bytes=self.max_bytes, expected_sha256=self._last_digest,
            )
            if read.ok:
                return self._last
        return IncumbentResult('stale' if _read_clock(self._clock) >= self.deadline else 'partial')


def prepare_workload(
    kind: str,
    inner_time_budget_sec: float,
    stage_deadline: float,
    run_root: str | Path,
    *,
    clock: Callable[[], float] = time.monotonic,
    max_bytes: int = MAX_READ_BYTES,
) -> WorkloadBudget:
    """Allocate a private destination and a positive allowance within the stage.

    Deadlines and the injected clock use the same monotonic time base.
    Preparation, capture and recovery raise ValueError on any invalid clock
    reading. A fresh directory prevents a previous workload's incumbent from
    being mistaken for this one's output. Close the budget to release its
    directory handle. The run owner is responsible for destination cleanup.
    """
    if kind not in {'inner_search', 'ml_training'}:
        raise ValueError('unsupported workload kind')
    if not _finite_number(inner_time_budget_sec) or inner_time_budget_sec <= 0:
        raise ValueError('inner time budget must be finite and positive')
    if not _finite_number(stage_deadline):
        raise ValueError('stage deadline must be finite')
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not 0 <= max_bytes <= MAX_READ_BYTES:
        raise ValueError('invalid incumbent byte limit')
    now = _read_clock(clock)
    allowance = min(inner_time_budget_sec, stage_deadline - now)
    deadline = min(stage_deadline, now + allowance)
    if not _finite_number(allowance) or allowance <= 0 or deadline <= now:
        raise ValueError('stage has no remaining time')
    directory = Path(tempfile.mkdtemp(prefix='workload-', dir=run_root))
    handle = None
    budget = None
    try:
        if os.name == 'nt':
            handle = _windows_open_path(directory, directory=True)
            snapshot = _windows_handle_identity(handle)
        else:
            handle = os.open(directory, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0))
            snapshot = _identity_snapshot(os.fstat(handle))
        identity = _identity_key(snapshot)
        if (identity is None or snapshot.get('directory') is not True
                or snapshot.get('reparse_point') is True
                or _directory_key(directory) != identity):
            raise ValueError('workload directory identity unavailable')
        now = _read_clock(clock)
        allowance = min(allowance, deadline - now)
        if not _finite_number(allowance) or allowance <= 0:
            raise ValueError('stage has no remaining time')
        budget = WorkloadBudget(float(allowance), directory / 'incumbent', deadline, max_bytes, clock, identity, handle)
        return budget
    finally:
        if budget is None:
            # Attempt both releases without replacing the allocation error or cancellation.
            if handle is not None:
                with suppress(BaseException):
                    _close_directory(handle)
            with suppress(BaseException):
                directory.rmdir()
