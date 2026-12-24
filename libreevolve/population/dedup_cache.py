"""Durable cross-run duplicate-work cache with Python AST canonicalization.

The cache answers two questions about a candidate workspace before the
evaluator runs:

* Has this exact workspace, or one whose Python files parse to the same
  normalized syntax tree, been evaluated before under the same evaluator
  contract? If so, the stored deterministic metrics can be replayed instead of
  spending evaluator compute again.
* Has the generator produced this program before, in this run or an earlier
  one? Repeats can then carry a configurable *lazy duplicate penalty*: the
  penalty is applied only when the reward for a repeat is computed, never by
  rewriting earlier rewards.

Content identity
    The exact identity is :func:`libreevolve.problems.abstractions.workspace_sha256`,
    the digest behind :class:`~libreevolve.problems.abstractions.ArtifactIdentity`
    and the one the loop records. The normalized identity hashes, per file, the
    canonical AST dump of each ``.py`` text file that parses, and the exact
    byte digest from :func:`libreevolve.core.candidate.workspace_file_digests`
    of every other file. Candidate code is parsed with :mod:`ast` only: it is
    never imported, compiled to bytecode or executed.

Canonical form
    :func:`canonical_python_source` returns ``ast.dump`` without positions.
    Parsing discards comments, whitespace, blank lines, redundant parentheses,
    string quote style and trailing commas; docstrings, names, literals and the
    tree shape stay, because they can change behaviour. ``ast.dump`` output is
    only stable within one Python implementation and minor version, so the
    normalized digest is namespaced by :data:`CANONICALIZER_ID` and entries
    written by another interpreter only match exactly.

Storage
    One strict JSONL file, appended with
    :func:`libreevolve.core.jsonl.append_strict_jsonl` under its advisory file
    lock and read or compacted while holding the same lock, so concurrent runs
    on one host see whole records. A torn final line left by an interrupted
    append is truncated and described in the sibling ``*_invalid.jsonl``
    quarantine stream. The file keeps at most ``max_entries`` live
    entries; once it holds twice that many lines it is rewritten atomically
    with only the newest ``max_entries``. Every entry carries the evaluator
    contract SHA-256: a changed evaluator, metric set or stage list yields a
    different contract hash, so old entries no longer match and are never
    replayed.

Honesty boundary
    Only valid results with a finite fitness are stored, because failed or
    timed-out evaluations may not be deterministic. Replay assumes the
    evaluator is deterministic for a given contract; an evaluator that reads
    source bytes (for example a code-length metric) should keep the default
    ``replay_match="exact"``. Stage stdout, stderr and metadata are not
    persisted; replayed results carry metrics, validity, stage pass/score and
    the validator boundary the result was produced under, and the loop
    replays only when that boundary equals the current run's. The cache is a local-host cooperative store, not a security boundary.
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import platform
import sys
import tempfile
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from libreevolve.core import jsonl as _jsonl
from libreevolve.core.artifact_schema import DUPLICATE_WORK_CACHE_INDEX_RECORD_SCHEMA
from libreevolve.core.candidate import CandidateWorkspace, workspace_file_digests
from libreevolve.core.evaluator import EvaluationResult, EvaluationStageResult
from libreevolve.problems.abstractions import workspace_sha256

__all__ = [
    "CANONICALIZER_ID",
    "DEDUP_CACHE_RECORD_SCHEMA",
    "DuplicateObservation",
    "DuplicateWorkCache",
    "DuplicateWorkCacheError",
    "DuplicateWorkHit",
    "WorkspaceFingerprint",
    "canonical_python_source",
    "python_ast_sha256",
    "workspace_fingerprint",
]

DEDUP_CACHE_RECORD_SCHEMA = DUPLICATE_WORK_CACHE_INDEX_RECORD_SCHEMA
FINGERPRINT_SCHEMA = "libreevolve.duplicate_work_ast_fingerprint.v1"
CACHE_KEY_SCHEMA = "libreevolve.duplicate_work_cache_key.v1"
CANONICALIZER_ID = (
    f"python-ast-dump.v1:{platform.python_implementation().lower()}-"
    f"{sys.version_info[0]}.{sys.version_info[1]}"
)
REPLAY_MATCHES = frozenset({"exact", "ast"})
DEFAULT_MAX_ENTRIES = 10_000
_SHA256_CHARS = frozenset("0123456789abcdef")
_RECORD_FIELDS = frozenset(
    {
        "schema",
        "cache_key_sha256",
        "evaluator_contract_sha256",
        "exact_sha256",
        "ast_sha256",
        "canonicalizer",
        "result",
        "source",
    }
)
_SOURCE_FIELDS = frozenset({"run_id", "program_id", "generation", "candidate_type"})
_RESULT_FIELDS = frozenset({"fitness", "metrics", "is_valid", "stages", "validator_boundary"})
_STAGE_FIELDS = frozenset({"name", "passed", "score", "metrics"})


class DuplicateWorkCacheError(ValueError):
    """Raised when the cache file or an argument is malformed."""


# -- canonicalization -------------------------------------------------------


def canonical_python_source(source: str) -> str | None:
    """Return the position-free AST dump of ``source``, or ``None``.

    ``None`` means the text does not parse as Python here (syntax error, null
    byte, or nesting too deep), so callers fall back to its exact digest.
    """
    if not isinstance(source, str):
        raise DuplicateWorkCacheError("Python source must be a string")
    try:
        with warnings.catch_warnings():
            # Invalid escape sequences and similar only warn; the warning is
            # about the candidate, not about the cache.
            warnings.simplefilter("ignore")
            tree = ast.parse(source, filename="<candidate>", mode="exec")
        return ast.dump(tree, annotate_fields=True, include_attributes=False)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def python_ast_sha256(source: str) -> str | None:
    """Return the SHA-256 of the canonical AST of ``source``, or ``None``."""
    canonical = canonical_python_source(source)
    if canonical is None:
        return None
    return _sha256_text(f"{CANONICALIZER_ID}\n{canonical}")


@dataclass(frozen=True)
class WorkspaceFingerprint:
    """Exact and AST-normalized identities of one candidate workspace."""

    exact_sha256: str
    ast_sha256: str
    canonicalizer: str
    normalized_python_files: tuple[str, ...]
    exact_files: tuple[str, ...]

    def to_record(self) -> dict[str, Any]:
        return {
            "exact_sha256": self.exact_sha256,
            "ast_sha256": self.ast_sha256,
            "canonicalizer": self.canonicalizer,
            "normalized_python_files": list(self.normalized_python_files),
            "exact_files": list(self.exact_files),
        }


def workspace_fingerprint(workspace: CandidateWorkspace) -> WorkspaceFingerprint:
    """Fingerprint ``workspace`` without importing or executing its code."""
    if not isinstance(workspace, CandidateWorkspace):
        raise DuplicateWorkCacheError("workspace must be a CandidateWorkspace")
    exact = workspace_sha256(workspace)
    file_digests = workspace_file_digests(workspace)
    entries: list[list[str]] = []
    normalized: list[str] = []
    exact_files: list[str] = []
    for path in sorted(file_digests):
        text = workspace.files.get(path)
        digest = None
        if isinstance(text, str) and path.endswith(".py"):
            digest = python_ast_sha256(text)
        if digest is not None:
            entries.append([path, "python_ast", digest])
            normalized.append(path)
        else:
            entries.append([path, "exact", file_digests[path]])
            exact_files.append(path)
    metadata_only = [
        dict(item)
        for item in workspace.static_files
        if str(item.get("path")) not in file_digests
    ]
    payload = {
        "schema": FINGERPRINT_SCHEMA,
        "canonicalizer": CANONICALIZER_ID,
        "primary_file": workspace.primary_file,
        "files": entries,
        "metadata_only_static_files": sorted(
            metadata_only, key=lambda item: str(item.get("path"))
        ),
    }
    return WorkspaceFingerprint(
        exact_sha256=exact,
        ast_sha256=_sha256_json(payload),
        canonicalizer=CANONICALIZER_ID,
        normalized_python_files=tuple(normalized),
        exact_files=tuple(exact_files),
    )


# -- observations, hits and penalties ---------------------------------------


@dataclass(frozen=True)
class DuplicateObservation:
    """How often a fingerprint was seen before the current candidate."""

    exact_sha256: str
    ast_sha256: str
    prior_exact_in_run: int
    prior_ast_in_run: int
    seen_in_cache: str | None
    lazy_duplicate_penalty: float

    @property
    def match(self) -> str | None:
        """``"exact"``, ``"ast"`` or ``None`` for the strongest prior match."""
        if self.prior_exact_in_run or self.seen_in_cache == "exact":
            return "exact"
        if self.prior_ast_in_run or self.seen_in_cache == "ast":
            return "ast"
        return None

    @property
    def is_duplicate(self) -> bool:
        return self.match is not None

    @property
    def applied_penalty(self) -> float:
        return self.lazy_duplicate_penalty if self.is_duplicate else 0.0

    def penalize(self, reward: float, *, floor: float | None = None) -> float:
        """Return ``reward`` minus the penalty for a repeat, kept ``>= floor``."""
        if isinstance(reward, bool) or not isinstance(reward, (int, float)):
            raise DuplicateWorkCacheError("reward must be a number")
        value = float(reward) - self.applied_penalty
        if floor is not None:
            value = max(float(floor), value)
        return value

    def to_record(self) -> dict[str, Any]:
        return {
            "schema": "libreevolve.duplicate_work_observation.v1",
            "exact_sha256": self.exact_sha256,
            "ast_sha256": self.ast_sha256,
            "prior_exact_in_run": self.prior_exact_in_run,
            "prior_ast_in_run": self.prior_ast_in_run,
            "seen_in_cache": self.seen_in_cache,
            "match": self.match,
            "is_duplicate": self.is_duplicate,
            "lazy_duplicate_penalty": self.lazy_duplicate_penalty,
            "applied_penalty": self.applied_penalty,
        }


@dataclass(frozen=True)
class DuplicateWorkHit:
    """A stored evaluation that may replace a fresh evaluator call."""

    match: str
    entry: Mapping[str, Any]

    @property
    def cache_key_sha256(self) -> str:
        return str(self.entry["cache_key_sha256"])

    @property
    def source_program_id(self) -> str:
        return str(self.entry["source"]["program_id"])

    @property
    def validator_boundary(self) -> dict[str, Any] | None:
        """The validator boundary the stored result was evaluated under."""
        boundary = self.entry["result"]["validator_boundary"]
        return dict(boundary) if isinstance(boundary, dict) else None

    def replay_result(self) -> EvaluationResult:
        """Rebuild the stored deterministic result with zero elapsed time."""
        stored = self.entry["result"]
        stages = [
            EvaluationStageResult(
                name=stage["name"],
                passed=stage["passed"],
                score=stage["score"],
                metrics=dict(stage["metrics"]),
            )
            for stage in stored["stages"]
        ]
        metadata: dict[str, Any] = {}
        if isinstance(stored["validator_boundary"], dict):
            metadata["validator_boundary"] = json.loads(
                json.dumps(stored["validator_boundary"])
            )
        return EvaluationResult(
            fitness=stored["fitness"],
            metrics=dict(stored["metrics"]),
            is_valid=stored["is_valid"],
            stages=stages,
            elapsed_sec=0.0,
            metadata=metadata,
        )


# -- the cache --------------------------------------------------------------


class DuplicateWorkCache:
    """Bounded, lock-protected JSONL cache shared across runs on one host.

    ``replay_match`` is ``"exact"`` (replay only byte-identical workspaces) or
    ``"ast"`` (also replay AST-normalized duplicates). ``lazy_duplicate_penalty``
    is subtracted from LLM-backend and prompt rewards for a repeated program;
    ``0.0`` disables it.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        replay_match: str = "exact",
        lazy_duplicate_penalty: float = 0.0,
    ) -> None:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
            raise DuplicateWorkCacheError("max_entries must be a positive integer")
        if replay_match not in REPLAY_MATCHES:
            raise DuplicateWorkCacheError("replay_match must be 'exact' or 'ast'")
        if (
            isinstance(lazy_duplicate_penalty, bool)
            or not isinstance(lazy_duplicate_penalty, (int, float))
            or not math.isfinite(float(lazy_duplicate_penalty))
            or float(lazy_duplicate_penalty) < 0.0
        ):
            raise DuplicateWorkCacheError(
                "lazy_duplicate_penalty must be a finite non-negative number"
            )
        self.path = Path(path)
        self.quarantine_path = self.path.with_name(f"{self.path.stem}_invalid.jsonl")
        self.max_entries = max_entries
        self.replay_match = replay_match
        self.lazy_duplicate_penalty = float(lazy_duplicate_penalty)
        self._by_exact: dict[tuple[str, str], dict[str, Any]] = {}
        self._by_ast: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._line_count = 0
        self._file_stamp: tuple[int, int] | None = None
        self._loaded = False
        self._run_exact: dict[str, int] = {}
        self._run_ast: dict[str, int] = {}
        self.stats = {"hits": 0, "misses": 0, "stored": 0, "compactions": 0}

    # -- reading ---------------------------------------------------------
    def refresh(self) -> None:
        """Reload the index if the file changed since it was last read."""
        stamp = self._stamp()
        if self._loaded and stamp == self._file_stamp:
            return
        with _jsonl._locked_jsonl_paths(self.path, self.quarantine_path):
            records = self._read_records_locked()
            stamp = self._stamp()
        self._index(records)
        self._file_stamp = stamp
        self._loaded = True

    def __len__(self) -> int:
        self.refresh()
        return len(self._by_exact)

    def lookup(
        self, fingerprint: WorkspaceFingerprint, evaluator_contract_sha256: str
    ) -> DuplicateWorkHit | None:
        """Return a replayable hit for ``fingerprint`` under this contract."""
        _require_sha256(evaluator_contract_sha256, "evaluator_contract_sha256")
        self.refresh()
        entry = self._by_exact.get((evaluator_contract_sha256, fingerprint.exact_sha256))
        if entry is not None:
            self.stats["hits"] += 1
            return DuplicateWorkHit("exact", entry)
        if self.replay_match == "ast":
            entry = self._by_ast.get(
                (evaluator_contract_sha256, fingerprint.canonicalizer, fingerprint.ast_sha256)
            )
            if entry is not None:
                self.stats["hits"] += 1
                return DuplicateWorkHit("ast", entry)
        self.stats["misses"] += 1
        return None

    def observe(
        self, fingerprint: WorkspaceFingerprint, evaluator_contract_sha256: str
    ) -> DuplicateObservation:
        """Count one generation of ``fingerprint`` and report earlier ones."""
        _require_sha256(evaluator_contract_sha256, "evaluator_contract_sha256")
        self.refresh()
        seen_in_cache: str | None = None
        if (evaluator_contract_sha256, fingerprint.exact_sha256) in self._by_exact:
            seen_in_cache = "exact"
        elif (
            evaluator_contract_sha256,
            fingerprint.canonicalizer,
            fingerprint.ast_sha256,
        ) in self._by_ast:
            seen_in_cache = "ast"
        observation = DuplicateObservation(
            exact_sha256=fingerprint.exact_sha256,
            ast_sha256=fingerprint.ast_sha256,
            prior_exact_in_run=self._run_exact.get(fingerprint.exact_sha256, 0),
            prior_ast_in_run=self._run_ast.get(fingerprint.ast_sha256, 0),
            seen_in_cache=seen_in_cache,
            lazy_duplicate_penalty=self.lazy_duplicate_penalty,
        )
        self._run_exact[fingerprint.exact_sha256] = observation.prior_exact_in_run + 1
        self._run_ast[fingerprint.ast_sha256] = observation.prior_ast_in_run + 1
        return observation

    # -- writing ---------------------------------------------------------
    def store(
        self,
        fingerprint: WorkspaceFingerprint,
        evaluator_contract_sha256: str,
        result: EvaluationResult,
        *,
        run_id: str,
        program_id: str,
        generation: int,
        candidate_type: str,
    ) -> bool:
        """Persist ``result`` if it is replayable and not already stored."""
        _require_sha256(evaluator_contract_sha256, "evaluator_contract_sha256")
        if not isinstance(result, EvaluationResult):
            raise DuplicateWorkCacheError("result must be an EvaluationResult")
        if not result.is_valid or not math.isfinite(result.fitness):
            return False
        self.refresh()
        if (evaluator_contract_sha256, fingerprint.exact_sha256) in self._by_exact:
            return False
        record = {
            "schema": DEDUP_CACHE_RECORD_SCHEMA,
            "cache_key_sha256": cache_key_sha256(
                evaluator_contract_sha256, fingerprint.exact_sha256
            ),
            "evaluator_contract_sha256": evaluator_contract_sha256,
            "exact_sha256": fingerprint.exact_sha256,
            "ast_sha256": fingerprint.ast_sha256,
            "canonicalizer": fingerprint.canonicalizer,
            "result": {
                "fitness": result.fitness,
                "metrics": dict(result.metrics),
                "is_valid": result.is_valid,
                "stages": [
                    {
                        "name": stage.name,
                        "passed": stage.passed,
                        "score": stage.score,
                        "metrics": dict(stage.metrics),
                    }
                    for stage in result.stages
                ],
                "validator_boundary": _json_mapping_or_none(
                    result.metadata.get("validator_boundary")
                ),
            },
            "source": {
                "run_id": str(run_id),
                "program_id": str(program_id),
                "generation": int(generation),
                "candidate_type": str(candidate_type),
            },
        }
        record = _validate_record(record, source="new cache record")
        _jsonl.append_strict_jsonl(self.path, record, quarantine_path=self.quarantine_path)
        self._add(record)
        self._line_count += 1
        self.stats["stored"] += 1
        if self._line_count > 2 * self.max_entries:
            self.compact()
        else:
            self._file_stamp = self._stamp()
        return True

    def compact(self) -> int:
        """Rewrite the file with only the newest ``max_entries`` entries."""
        with _jsonl._locked_jsonl_paths(self.path, self.quarantine_path):
            records = self._read_records_locked()
            kept = _newest_unique(records, self.max_entries)
            if self.path.exists() or kept:
                _atomic_write_lines(self.path, kept)
            stamp = self._stamp()
        self._index(kept)
        self._file_stamp = stamp
        self._loaded = True
        self.stats["compactions"] += 1
        return len(kept)

    # -- internals -------------------------------------------------------
    def _stamp(self) -> tuple[int, int] | None:
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            return None
        return (stat.st_size, stat.st_mtime_ns)

    def _read_records_locked(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        # A torn tail is an interrupted append; its diagnostic goes to the
        # sibling quarantine stream, never into the cache itself.
        _jsonl.repair_trailing_partial_jsonl(
            self.path, quarantine_path=self.quarantine_path, _lock_held=True
        )
        label = "duplicate-work cache"
        return [
            _validate_record(record, source=f"{label} line {number}")
            for number, record in enumerate(
                _jsonl.iter_strict_jsonl_objects(self.path, stream_name=label), start=1
            )
        ]

    def _index(self, records: list[dict[str, Any]]) -> None:
        self._by_exact = {}
        self._by_ast = {}
        self._line_count = len(records)
        for record in _newest_unique(records, self.max_entries):
            self._add(record)

    def _add(self, record: dict[str, Any]) -> None:
        contract = record["evaluator_contract_sha256"]
        self._by_exact[(contract, record["exact_sha256"])] = record
        self._by_ast.setdefault(
            (contract, record["canonicalizer"], record["ast_sha256"]), record
        )


def cache_key_sha256(evaluator_contract_sha256: str, exact_sha256: str) -> str:
    """Return the entry key binding a workspace digest to an evaluator contract."""
    return _sha256_json(
        {
            "schema": CACHE_KEY_SCHEMA,
            "evaluator_contract_sha256": evaluator_contract_sha256,
            "exact_sha256": exact_sha256,
        }
    )


def _newest_unique(records: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    seen: set[str] = set()
    kept: list[dict[str, Any]] = []
    for record in reversed(records):
        key = record["cache_key_sha256"]
        if key in seen:
            continue
        seen.add(key)
        kept.append(record)
        if len(kept) == limit:
            break
    kept.reverse()
    return kept


def _atomic_write_lines(path: Path, records: list[dict[str, Any]]) -> None:
    text = "".join(_jsonl.strict_json_dumps(record) + "\n" for record in records)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink()


def _validate_record(record: object, *, source: str) -> dict[str, Any]:
    def fail(message: str) -> DuplicateWorkCacheError:
        return DuplicateWorkCacheError(f"Malformed {source}: {message}")

    if not isinstance(record, dict) or set(record) != _RECORD_FIELDS:
        raise fail(f"expected exactly the fields {sorted(_RECORD_FIELDS)}")
    if record["schema"] != DEDUP_CACHE_RECORD_SCHEMA:
        raise fail(f"unsupported schema {record['schema']!r}")
    for name in ("cache_key_sha256", "evaluator_contract_sha256", "exact_sha256", "ast_sha256"):
        if not _is_sha256(record[name]):
            raise fail(f"{name} must be a lowercase SHA-256 digest")
    if record["cache_key_sha256"] != cache_key_sha256(
        record["evaluator_contract_sha256"], record["exact_sha256"]
    ):
        raise fail("cache_key_sha256 does not match its contract and workspace digests")
    if not isinstance(record["canonicalizer"], str) or not record["canonicalizer"]:
        raise fail("canonicalizer must be a non-empty string")
    source_record = record["source"]
    if not isinstance(source_record, dict) or set(source_record) != _SOURCE_FIELDS:
        raise fail(f"source must have exactly {sorted(_SOURCE_FIELDS)}")
    for name in ("run_id", "program_id", "candidate_type"):
        if not isinstance(source_record[name], str) or not source_record[name]:
            raise fail(f"source.{name} must be a non-empty string")
    generation = source_record["generation"]
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
        raise fail("source.generation must be a non-negative integer")
    result = record["result"]
    if not isinstance(result, dict) or set(result) != _RESULT_FIELDS:
        raise fail(f"result must have exactly {sorted(_RESULT_FIELDS)}")
    if not isinstance(result["stages"], list) or any(
        not isinstance(stage, dict) or set(stage) != _STAGE_FIELDS for stage in result["stages"]
    ):
        raise fail(f"result.stages entries must have exactly {sorted(_STAGE_FIELDS)}")
    if result["validator_boundary"] is not None and not isinstance(
        result["validator_boundary"], dict
    ):
        raise fail("result.validator_boundary must be an object or null")
    if result["is_valid"] is not True:
        raise fail("only valid results are cached")
    try:
        replayed = DuplicateWorkHit("exact", record).replay_result()
    except (TypeError, ValueError, KeyError) as exc:
        raise fail(f"result does not form an evaluation result: {exc}") from exc
    if not math.isfinite(replayed.fitness):
        raise fail("result.fitness must be finite")
    return record


def _json_mapping_or_none(value: object) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    return json.loads(_jsonl.strict_json_dumps(dict(value)))


def _require_sha256(value: object, label: str) -> None:
    if not _is_sha256(value):
        raise DuplicateWorkCacheError(f"{label} must be a lowercase SHA-256 digest")


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= _SHA256_CHARS


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_json(payload: object) -> str:
    return _sha256_text(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    )
