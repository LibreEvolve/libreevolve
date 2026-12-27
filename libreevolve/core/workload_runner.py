"""Offline budgets and witnessed incumbent snapshots for inner workloads.

The caller publishes a complete file and separately supplies its byte length,
SHA-256 and reported score. Capture must happen before the monotonic deadline;
recovery only returns immutable bytes captured and independently scored in time.
This module does not run processes, charge budgets, or admit archive entries.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import math
from pathlib import Path
import tempfile
import time
from typing import Literal

from libreevolve.core.artifact_source_identity import (
    MAX_READ_BYTES,
    ArtifactSourceSelectionError,
    canonical_sha256,
    read_selected_artifact,
    select_artifact_sources,
)


Status = Literal['absent', 'partial', 'stale', 'score_mismatch', 'verified']


@dataclass(frozen=True)
class IncumbentWitness:
    """Completion record supplied alongside the candidate's reported score."""

    size: int
    sha256: str
    score: float


@dataclass(frozen=True)
class IncumbentResult:
    status: Status
    data: bytes | None = None
    score: float | None = None
    sha256: str | None = None


def _finite_number(value: object) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


@dataclass
class WorkloadBudget:
    inner_time_budget_sec: float
    incumbent_artifact_path: Path
    deadline: float
    max_bytes: int
    _clock: Callable[[], float] = field(repr=False)
    _last: IncumbentResult = field(default_factory=lambda: IncumbentResult('absent'), repr=False)
    _verified: IncumbentResult | None = field(default=None, repr=False)

    def capture(self, witness: IncumbentWitness, verifier: Callable[[bytes], float]) -> IncumbentResult:
        """Read and verify one completion witness; never trust the reported score alone.

        The verifier must be independent of the candidate and return its computed
        score for these exact bytes. Callers are responsible for that independence.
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
        if self._clock() >= self.deadline:
            return self._record(IncumbentResult('stale'))
        try:
            selected, skipped = select_artifact_sources(
                self.incumbent_artifact_path.parent, ['incumbent'], max_files=1
            )
        except ArtifactSourceSelectionError:
            return self._record(IncumbentResult('partial'))
        if not selected:
            return self._record(IncumbentResult('partial' if skipped else 'absent'))
        read = read_selected_artifact(selected[0], max_bytes=self.max_bytes)
        if not read.ok or read.data is None:
            return self._record(IncumbentResult('partial'))
        if len(read.data) != witness.size:
            return self._record(IncumbentResult('partial'))
        if read.content_sha256 != witness.sha256:
            return self._record(IncumbentResult('stale'))
        try:
            verified_score = verifier(read.data)
        except Exception:
            return self._record(IncumbentResult('partial'))
        if self._clock() >= self.deadline:
            return self._record(IncumbentResult('stale'))
        if not _finite_number(verified_score) or verified_score != witness.score:
            return self._record(IncumbentResult('score_mismatch'))
        result = IncumbentResult('verified', read.data, float(verified_score), read.content_sha256)
        self._verified = result
        return self._record(result)

    def _record(self, result: IncumbentResult) -> IncumbentResult:
        self._last = result
        return result

    def recover(self) -> IncumbentResult:
        """Return the last verified snapshot, or a reason it cannot be recovered."""
        if self._verified is not None:
            return self._verified
        if (self._last.status == 'absent' and self._clock() >= self.deadline
                and self.incumbent_artifact_path.exists()):
            return IncumbentResult('stale')
        return self._last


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

    Deadlines and the injected clock use the same monotonic time base. A fresh
    directory prevents a previous workload's incumbent from being mistaken for
    this one's output. The run owner is responsible for cleanup.
    """
    if kind not in {'inner_search', 'ml_training'}:
        raise ValueError('unsupported workload kind')
    if not _finite_number(inner_time_budget_sec) or inner_time_budget_sec <= 0:
        raise ValueError('inner time budget must be finite and positive')
    if not _finite_number(stage_deadline):
        raise ValueError('stage deadline must be finite')
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not 0 <= max_bytes <= MAX_READ_BYTES:
        raise ValueError('invalid incumbent byte limit')
    now = clock()
    if not _finite_number(now):
        raise ValueError('clock must return a finite time')
    allowance = min(inner_time_budget_sec, stage_deadline - now)
    deadline = now + allowance
    if not _finite_number(allowance) or allowance <= 0 or deadline <= now:
        raise ValueError('stage has no remaining time')
    directory = Path(tempfile.mkdtemp(prefix='workload-', dir=run_root))
    return WorkloadBudget(float(allowance), directory / 'incumbent', deadline, max_bytes, clock)
