"""Durable, per-run index of already collected training evidence.

Callers supply evaluator metadata and excerpts, never candidate paths. The
stored-byte digest is the evaluator's digest, not a hash of the excerpt.
This standalone index does not select prompts or integrate with the database.
All cooperating readers and writers must use this API and the same run path.
"""
from __future__ import annotations

import json
import math
import os
import re
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterator

from libreevolve.core.evidence_partition import (
    HeldOutPartition,
    count_held_out_labels,
    verify_prompt_material,
)
from libreevolve.core.prompt import neutralize_prompt_injection_markers
from libreevolve.core.prompt_guards import HoldoutLeakGuard
from libreevolve.core.redaction import redact_sensitive_text

MAX_EXCERPT_CHARS = 300
MAX_RESULTS = 32
MAX_RECORDS = 10000
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_METRICS = 32
SCHEMA = "libreevolve.artifact_index.v1"
_IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class ArtifactObservation:
    program_id: str
    artifact_type: str
    stored_sha256: str
    excerpt: str
    metrics: dict[str, float]
    novelty: float | None
    partition: str = "training"
    schema: str = SCHEMA


def _identifier(value: object) -> bool:
    return isinstance(value, str) and bool(_IDENTIFIER.fullmatch(value)) and ".." not in value


def _number(value: object) -> bool:
    if not isinstance(value, (float, int)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


@contextmanager
def _locked(file: object) -> Iterator[None]:
    # Lock the index inode for the complete read/check/append transaction.
    if os.name == "nt":
        import msvcrt
        file.seek(0)  # type: ignore[attr-defined]
        msvcrt.locking(file.fileno(), msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]
        try:
            yield
        finally:
            file.seek(0)  # type: ignore[attr-defined]
            msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
    else:
        import fcntl
        fcntl.flock(file.fileno(), fcntl.LOCK_EX)  # type: ignore[attr-defined]
        try:
            yield
        finally:
            fcntl.flock(file.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]


class ArtifactIndex:
    """Index trusted evaluator observations for one run directory.

    ``held_out`` must be the problem's discovered partition (or explicitly
    None if the problem has none). An optional configured guard can carry
    additional problem-specific labels. Redaction is best effort.
    """

    def __init__(self, run_dir: str | os.PathLike[str], *, held_out: HeldOutPartition | None,
                 guard: HoldoutLeakGuard | None = None) -> None:
        self.path = Path(run_dir) / "artifact_index.jsonl"
        self.held_out = held_out
        self.guard = guard or HoldoutLeakGuard.from_partition(held_out)
        self.partition_guard = HoldoutLeakGuard.from_partition(held_out)

    def _clean(self, *, program_id: str, artifact_type: str, stored_sha256: str,
               excerpt: str, metrics: dict[str, float], novelty: float | None,
               partition: str) -> ArtifactObservation:
        if not _identifier(program_id) or not _identifier(artifact_type):
            raise ValueError("invalid program identity or artifact type")
        if not isinstance(stored_sha256, str) or not _DIGEST.fullmatch(stored_sha256):
            raise ValueError("invalid stored-byte digest")
        if partition != "training" or not isinstance(excerpt, str):
            raise ValueError("only training text can be indexed")
        if not isinstance(metrics, dict) or len(metrics) > MAX_METRICS:
            raise ValueError("invalid metrics")
        if any(not _identifier(k) or not _number(v) for k, v in metrics.items()):
            raise ValueError("invalid metric")
        if novelty is not None and not _number(novelty):
            raise ValueError("invalid novelty")
        values = [program_id, artifact_type, excerpt, *metrics.keys()]
        if count_held_out_labels(values):
            raise ValueError("held-out labeled evidence")
        if self.held_out is not None and stored_sha256 in self.held_out.digests():
            raise ValueError("held-out evidence digest")
        try:
            for value in values:
                verify_prompt_material(self.held_out, {"evidence": value})
                self.partition_guard.require_clean(value)
                self.guard.require_clean(value)
        except Exception as exc:
            raise ValueError("evidence failed the holdout guard") from exc
        # Scan the entire input before truncation, then sanitize before retention.
        cleaned = neutralize_prompt_injection_markers(redact_sensitive_text(excerpt))[0]
        cleaned = cleaned[:MAX_EXCERPT_CHARS]
        for value in [program_id, artifact_type, *metrics.keys()]:
            if redact_sensitive_text(value) != value or neutralize_prompt_injection_markers(value)[0] != value:
                raise ValueError("unsafe metadata")
        for guard in (self.partition_guard, self.guard):
            try:
                guard.require_clean(cleaned)
            except Exception as exc:
                raise ValueError("evidence failed the holdout guard") from exc
        return ArtifactObservation(program_id, artifact_type, stored_sha256, cleaned,
                                   {k: float(v) for k, v in sorted(metrics.items())},
                                   float(novelty) if novelty is not None else None)

    def _read(self, file: object) -> list[ArtifactObservation]:
        file.seek(0, os.SEEK_END)  # type: ignore[attr-defined]
        if file.tell() > MAX_FILE_BYTES:  # type: ignore[attr-defined]
            raise ValueError("index exceeds size limit")
        file.seek(0)  # type: ignore[attr-defined]
        rows = []
        for line in file:  # type: ignore[attr-defined]
            if len(rows) >= MAX_RECORDS:
                raise ValueError("index exceeds record limit")
            try:
                value = json.loads(line)
                if not isinstance(value, dict) or set(value) != set(ArtifactObservation.__dataclass_fields__):
                    continue
                if value.pop("schema") != SCHEMA:
                    continue
                row = self._clean(**value)
                if asdict(row) != {**value, "schema": SCHEMA}:
                    continue
                rows.append(row)
            except (ValueError, TypeError, OverflowError, UnicodeError):
                continue
        return rows

    def insert(self, *, program_id: str, artifact_type: str, stored_sha256: str,
               excerpt: str, metrics: dict[str, float], novelty: float | None = None,
               partition: str) -> bool:
        """Append one observation, returning False for an identical observation."""
        row = self._clean(program_id=program_id, artifact_type=artifact_type,
                          stored_sha256=stored_sha256, excerpt=excerpt, metrics=metrics,
                          novelty=novelty, partition=partition)
        encoded = json.dumps(asdict(row), sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n"
        with self.path.open("a+", encoding="utf-8", errors="replace") as file, _locked(file):
            rows = self._read(file)
            if row in rows:
                return False
            if len(rows) >= MAX_RECORDS or file.tell() + len(encoded) > MAX_FILE_BYTES:
                raise ValueError("index capacity exceeded")
            file.seek(0, os.SEEK_END)
            if file.tell():
                file.seek(file.tell() - 1)
                if file.read(1) != "\n":
                    raise ValueError("index has an incomplete final record")
            file.seek(0, os.SEEK_END)
            file.write(encoded)
            file.flush()
            os.fsync(file.fileno())
        return True

    def query(self, *, k: int, artifact_type: str | None = None,
              rank: str = "metric", metric: str | None = None,
              direction: str = "max") -> list[ArtifactObservation]:
        """Return up to 32 observations, ordered by rank then stable identity.

        With no metric, order by identity. Missing ranking values are excluded.
        Novelty is ranked high first. Metric direction is explicitly max or min.
        """
        if type(k) is not int or not 0 <= k <= MAX_RESULTS:
            raise ValueError("invalid result cap")
        if artifact_type is not None and not _identifier(artifact_type):
            raise ValueError("invalid artifact type")
        if rank not in ("metric", "novelty") or direction not in ("max", "min"):
            raise ValueError("invalid ranking")
        if metric is not None and (not _identifier(metric) or count_held_out_labels(metric)):
            raise ValueError("invalid metric")
        if rank == "novelty" and metric is not None:
            raise ValueError("metric is incompatible with novelty")
        try:
            with self.path.open("r", encoding="utf-8", errors="replace") as file, _locked(file):
                rows = self._read(file)
        except FileNotFoundError:
            return []
        rows = [row for row in rows if artifact_type is None or row.artifact_type == artifact_type]
        if rank == "novelty":
            rows = [row for row in rows if row.novelty is not None]
        elif metric is not None:
            rows = [row for row in rows if metric in row.metrics]
        def key(row: ArtifactObservation) -> tuple:
            value = row.novelty if rank == "novelty" else row.metrics.get(metric, 0.0)
            score = float(value or 0.0)
            if rank == "novelty" or direction == "max":
                score = -score
            return (score, row.program_id, row.artifact_type, row.stored_sha256,
                    json.dumps(asdict(row), sort_keys=True))
        result: list[ArtifactObservation] = []
        seen: set[str] = set()
        for row in sorted(rows, key=key):
            if row.program_id not in seen and len(result) < k:
                result.append(row)
                seen.add(row.program_id)
        return result
