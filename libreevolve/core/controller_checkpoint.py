"""Checkpoint and resume in-flight controller queues and pending evaluations.

An interrupted multi-hour run should resume mid-generation without repeating
finished work and without changing what the archive ends up holding. This
module provides that for the bounded asynchronous controller:

* :class:`ControllerCheckpoint` is a versioned record
  (``libreevolve.controller_checkpoint.v1``) holding the generation cursor,
  the ordered controller journal, the pending candidate descriptors (proposed
  but not yet admitted, with their evaluation result when one finished), the
  run-owned ``random.Random`` state, the :class:`RunBudget` snapshot and its
  deterministic counters, and an optional LLM scheduler state.
* :func:`write_controller_checkpoint` writes it atomically under
  ``run_dir/checkpoints/`` (temporary file, ``fsync``, ``os.replace``).
  :func:`load_controller_checkpoint` validates it and fails closed with typed
  errors: a missing file, unreadable or tampered content, an unknown schema or
  a checkpoint from a different run never resumes.
* :class:`CheckpointedGenerationController` drives generations through
  :class:`~libreevolve.core.async_coordinator.BoundedEvaluationCoordinator`
  and a :class:`~libreevolve.core.database.ProgramDatabase`, checkpointing
  after every proposal, admission and generation boundary.

Resume is replay-verified. A resumed controller starts from a fresh database
and RNG seeded like the interrupted run, re-applies the journal (recorded
proposals and recorded evaluation results; no LLM call and no evaluation),
and then requires the rebuilt RNG state and budget counters to equal the
checkpoint's before it restores the interrupted segment's wall clock and
resubmits the pending queue. Because the resumed run directory receives every
admission again, its ``archive_events.jsonl`` and ``history.jsonl`` are a
complete stream and ``ArchiveEventReplayEngine.replay_run_dir`` still verifies
it. Pending candidates whose evaluation already finished reuse the recorded
result instead of evaluating again.

Boundaries, stated plainly:

* The journal grows with the run and the whole checkpoint is rewritten at
  each boundary; this is sized for the bounded engineering-preview runs.
* Provider outputs are not replayed by the framework RNG; resume replays the
  recorded proposals instead of calling the LLM again.
* An evaluation still running when the process dies has no recorded result,
  so it runs again after resume. Results that finish while the coordinator is
  being closed on an interruption are written to the final checkpoint.
* Island migration stagnation clocks (``MigrationStagnationTracker``) are not
  persisted; replaying the generation boundaries rebuilds them because
  ``maybe_migrate`` is re-applied at each recorded generation.
* Evaluation runs on local threads; this is not a security sandbox.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path
import random
import threading
from typing import Any

from libreevolve.core.async_coordinator import (
    STATUS_EVALUATED,
    BoundedEvaluationCoordinator,
    CompletedEvaluation,
    EvaluationJob,
    workspace_digest,
)
from libreevolve.core.budget import BudgetSnapshotError, RunBudget
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import (
    EvaluationResult,
    EvaluationStageResult,
    evaluation_accounting,
)
from libreevolve.core.jsonl import (
    StrictJsonlError,
    reject_duplicate_json_object_names,
    strict_json_dump,
)
from libreevolve.population.program import (
    Program,
    format_generated_candidate_id,
    format_seed_candidate_id,
    validate_program_identity,
)


CONTROLLER_CHECKPOINT_SCHEMA = "libreevolve.controller_checkpoint.v1"
CONTROLLER_CHECKPOINT_DIRNAME = "checkpoints"
CONTROLLER_CHECKPOINT_FILENAME = "controller_checkpoint.json"
CONTROLLER_RNG_STATE_SCHEMA = "python.random.mt19937.v1"
CONTROLLER_FINGERPRINT_SCHEMA = "libreevolve.controller_checkpoint_fingerprint.v1"

JOURNAL_SEED = "seed"
JOURNAL_PROPOSAL = "proposal"
JOURNAL_ADMISSION = "admission"
JOURNAL_GENERATION_COMPLETE = "generation_complete"
JOURNAL_KINDS = frozenset(
    {JOURNAL_SEED, JOURNAL_PROPOSAL, JOURNAL_ADMISSION, JOURNAL_GENERATION_COMPLETE}
)

PARENT_STRATEGIES = frozenset({"mixed", "explore", "exploit"})

_RECORD_FIELDS = frozenset({"schema", "payload_sha256", "payload"})
_PAYLOAD_FIELDS = frozenset(
    {"run_fingerprint", "cursor", "journal", "pending", "rng", "budget", "scheduler_state"}
)
_CURSOR_FIELDS = frozenset(
    {
        "seeds_completed",
        "seed_count",
        "next_step",
        "total_steps",
        "proposals_per_generation",
        "generations_completed",
    }
)
_PENDING_FIELDS = frozenset(
    {"step", "candidate_id", "parent_id", "generation", "workspace", "result"}
)
_RNG_FIELDS = frozenset({"schema", "version", "internal_state", "gauss_next", "sha256"})
_BUDGET_FIELDS = frozenset({"snapshot", "counters"})
_JOURNAL_FIELDS = {
    JOURNAL_SEED: frozenset({"kind", "index", "candidate_id", "workspace", "result"}),
    JOURNAL_PROPOSAL: frozenset(
        {"kind", "step", "candidate_id", "parent_id", "strategy", "workspace"}
    ),
    JOURNAL_ADMISSION: frozenset({"kind", "step", "candidate_id", "status", "result"}),
    JOURNAL_GENERATION_COMPLETE: frozenset({"kind", "generation"}),
}
_MT19937_STATE_LENGTH = 625


# --------------------------------------------------------------------- errors


class ControllerCheckpointError(ValueError):
    """Base class for controller checkpoint failures; ``code`` is stable."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


class ControllerCheckpointMissingError(ControllerCheckpointError):
    """No checkpoint exists where one was required."""


class ControllerCheckpointCorruptError(ControllerCheckpointError):
    """The checkpoint is unreadable, malformed, tampered or of an unknown schema."""


class ControllerCheckpointMismatchError(ControllerCheckpointError):
    """The checkpoint belongs to a different run or its replay diverged."""


# ------------------------------------------------------------------ canonical


def _canonical_json(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _sha256_json(value: object) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _corrupt(message: str, code: str = "malformed_checkpoint") -> ControllerCheckpointCorruptError:
    return ControllerCheckpointCorruptError(message, code=code)


def _require_mapping(value: object, label: str, fields: frozenset[str]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _corrupt(f"{label} must be a mapping")
    keys = set(value)
    if keys != fields:
        missing = sorted(fields - keys)
        extra = sorted(keys - fields)
        raise _corrupt(f"{label} fields differ (missing={missing}, unsupported={extra})")
    return value


def _require_int(value: object, label: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise _corrupt(f"{label} must be an integer >= {minimum}")
    return value


def _require_id(value: object, label: str) -> str:
    try:
        validate_program_identity(value)
    except ValueError as exc:
        raise _corrupt(f"{label} is not a manifest-safe identifier") from exc
    assert isinstance(value, str)
    return value


def _require_sha256(value: object, label: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(ch not in "0123456789abcdef" for ch in value)
    ):
        raise _corrupt(f"{label} must be a lowercase SHA-256 hex digest")
    return value


# ------------------------------------------------------------------------ rng


def serialize_rng_state(rng: random.Random) -> dict:
    """Return a strict-JSON record of ``rng``'s Mersenne Twister state."""

    if not isinstance(rng, random.Random):
        raise TypeError("rng must be a random.Random")
    version, internal_state, gauss_next = rng.getstate()
    state = {
        "schema": CONTROLLER_RNG_STATE_SCHEMA,
        "version": version,
        "internal_state": list(internal_state),
        "gauss_next": gauss_next,
    }
    return {**state, "sha256": _sha256_json(state)}


def rng_state_tuple(record: object) -> tuple:
    """Validate a :func:`serialize_rng_state` record and return its state tuple."""

    record = _require_mapping(record, "rng state", _RNG_FIELDS)
    if record["schema"] != CONTROLLER_RNG_STATE_SCHEMA:
        raise _corrupt("rng state schema is not supported", "unsupported_rng_schema")
    version = _require_int(record["version"], "rng state version")
    internal = record["internal_state"]
    if not isinstance(internal, list) or len(internal) != _MT19937_STATE_LENGTH:
        raise _corrupt(f"rng internal state must list {_MT19937_STATE_LENGTH} integers")
    for index, item in enumerate(internal):
        if isinstance(item, bool) or not isinstance(item, int) or not 0 <= item < 2**32:
            raise _corrupt(f"rng internal state value {index} is out of range")
    if internal[-1] > _MT19937_STATE_LENGTH - 1:
        raise _corrupt("rng internal state position is out of range")
    gauss = record["gauss_next"]
    if gauss is not None and (
        isinstance(gauss, bool) or not isinstance(gauss, (int, float)) or not math.isfinite(gauss)
    ):
        raise _corrupt("rng gauss_next must be a finite number or null")
    expected = _sha256_json({key: record[key] for key in _RNG_FIELDS - {"sha256"}})
    if record["sha256"] != expected:
        raise _corrupt("rng state digest does not match its content", "rng_digest_mismatch")
    return (version, tuple(internal), None if gauss is None else float(gauss))


def restore_rng_state(rng: random.Random, record: object) -> None:
    """Set ``rng`` to the validated state in ``record``."""

    if not isinstance(rng, random.Random):
        raise TypeError("rng must be a random.Random")
    rng.setstate(rng_state_tuple(record))


# ----------------------------------------------------------- result records


def evaluation_result_record(result: EvaluationResult) -> dict:
    """Return the strict-JSON record of ``result`` stored in a checkpoint."""

    if not isinstance(result, EvaluationResult):
        raise TypeError("result must be an EvaluationResult")
    record = result.to_dict()
    record.pop("accounting", None)
    return json.loads(_canonical_json(record))


def evaluation_result_from_record(record: object) -> EvaluationResult:
    """Rebuild an :class:`EvaluationResult` from :func:`evaluation_result_record`."""

    if not isinstance(record, Mapping):
        raise _corrupt("evaluation result record must be a mapping")
    allowed = {
        "fitness", "metrics", "is_valid", "stages", "stdout", "stderr", "error",
        "elapsed_sec", "metadata",
    }
    if set(record) != allowed:
        raise _corrupt("evaluation result record fields differ")
    stages_record = record["stages"]
    if not isinstance(stages_record, list):
        raise _corrupt("evaluation result stages must be a list")
    try:
        stages = [EvaluationStageResult(**dict(stage)) for stage in stages_record]
        values = {key: record[key] for key in allowed - {"stages"}}
        return EvaluationResult(stages=stages, **values)
    except (TypeError, ValueError) as exc:
        raise _corrupt(f"evaluation result record is invalid: {exc}") from exc


def _workspace_from_record(record: object, label: str) -> CandidateWorkspace:
    try:
        workspace = CandidateWorkspace.from_dict(record)  # type: ignore[arg-type]
        if workspace.to_dict() != record:
            raise ValueError("workspace record is not canonical")
        return workspace
    except (TypeError, ValueError) as exc:
        raise _corrupt(f"{label} workspace is invalid: {exc}") from exc


# -------------------------------------------------------------------- records


@dataclass(frozen=True)
class ControllerCursor:
    """Where the controller stands: seeds done, next proposal step, generations."""

    seed_count: int
    seeds_completed: int
    next_step: int
    total_steps: int
    proposals_per_generation: int
    generations_completed: int

    def __post_init__(self) -> None:
        try:
            for name in (
                "seed_count", "seeds_completed", "next_step", "total_steps",
                "generations_completed",
            ):
                _require_int(getattr(self, name), f"cursor.{name}")
            _require_int(self.proposals_per_generation, "cursor.proposals_per_generation", minimum=1)
        except ControllerCheckpointCorruptError as exc:
            raise ValueError(str(exc)) from exc
        if self.seeds_completed > self.seed_count:
            raise ValueError("cursor.seeds_completed exceeds seed_count")
        if self.next_step > self.total_steps:
            raise ValueError("cursor.next_step exceeds total_steps")
        if self.total_steps % self.proposals_per_generation:
            raise ValueError("cursor.total_steps must be whole generations")
        if self.generations_completed * self.proposals_per_generation > self.next_step:
            raise ValueError("cursor.generations_completed is ahead of next_step")

    @property
    def generation(self) -> int:
        return self.next_step // self.proposals_per_generation

    @property
    def proposal_index(self) -> int:
        return self.next_step % self.proposals_per_generation

    def to_record(self) -> dict:
        return {name: getattr(self, name) for name in sorted(_CURSOR_FIELDS)}

    @classmethod
    def from_record(cls, record: object) -> "ControllerCursor":
        record = _require_mapping(record, "cursor", _CURSOR_FIELDS)
        try:
            return cls(**{name: record[name] for name in _CURSOR_FIELDS})
        except (TypeError, ValueError) as exc:
            raise _corrupt(f"cursor is invalid: {exc}") from exc


@dataclass(frozen=True)
class PendingCandidate:
    """A proposed candidate not yet admitted, with its result if one finished."""

    step: int
    candidate_id: str
    parent_id: str | None
    generation: int
    workspace: CandidateWorkspace
    result: EvaluationResult | None = None

    def __post_init__(self) -> None:
        validate_program_identity(self.candidate_id, self.parent_id)
        if isinstance(self.step, bool) or not isinstance(self.step, int) or self.step < 0:
            raise ValueError("pending step must be a non-negative integer")
        if (
            isinstance(self.generation, bool)
            or not isinstance(self.generation, int)
            or self.generation < 1
        ):
            raise ValueError("pending generation must be a positive integer")
        if not isinstance(self.workspace, CandidateWorkspace):
            raise ValueError("pending workspace must be a CandidateWorkspace")
        if self.result is not None and not isinstance(self.result, EvaluationResult):
            raise ValueError("pending result must be an EvaluationResult or None")

    def to_record(self) -> dict:
        return {
            "step": self.step,
            "candidate_id": self.candidate_id,
            "parent_id": self.parent_id,
            "generation": self.generation,
            "workspace": self.workspace.to_dict(),
            "result": None if self.result is None else evaluation_result_record(self.result),
        }

    @classmethod
    def from_record(cls, record: object) -> "PendingCandidate":
        record = _require_mapping(record, "pending candidate", _PENDING_FIELDS)
        result = record["result"]
        try:
            return cls(
                step=record["step"],
                candidate_id=record["candidate_id"],
                parent_id=record["parent_id"],
                generation=record["generation"],
                workspace=_workspace_from_record(record["workspace"], "pending"),
                result=None if result is None else evaluation_result_from_record(result),
            )
        except ControllerCheckpointError:
            raise
        except (TypeError, ValueError) as exc:
            raise _corrupt(f"pending candidate is invalid: {exc}") from exc


@dataclass(frozen=True)
class ControllerCheckpoint:
    """The versioned controller checkpoint (``libreevolve.controller_checkpoint.v1``)."""

    run_fingerprint: str
    cursor: ControllerCursor
    journal: tuple[dict, ...]
    pending: tuple[PendingCandidate, ...]
    rng_state: dict
    budget_snapshot: dict
    budget_counters: dict
    scheduler_state: dict | None = None

    def __post_init__(self) -> None:
        _validate_payload(self._payload())

    def _payload(self) -> dict:
        return {
            "run_fingerprint": self.run_fingerprint,
            "cursor": self.cursor.to_record(),
            "journal": [dict(event) for event in self.journal],
            "pending": [item.to_record() for item in self.pending],
            "rng": dict(self.rng_state),
            "budget": {
                "snapshot": self.budget_snapshot,
                "counters": self.budget_counters,
            },
            "scheduler_state": self.scheduler_state,
        }

    def to_record(self) -> dict:
        payload = json.loads(_canonical_json(self._payload()))
        return {
            "schema": CONTROLLER_CHECKPOINT_SCHEMA,
            "payload_sha256": _sha256_json(payload),
            "payload": payload,
        }

    def rng_state_tuple(self) -> tuple:
        return rng_state_tuple(self.rng_state)

    @classmethod
    def from_record(cls, record: object) -> "ControllerCheckpoint":
        if not isinstance(record, Mapping):
            raise _corrupt("controller checkpoint must be a JSON object")
        if record.get("schema") != CONTROLLER_CHECKPOINT_SCHEMA:
            raise _corrupt(
                f"unsupported controller checkpoint schema: {record.get('schema')!r}",
                "unsupported_schema",
            )
        record = _require_mapping(record, "controller checkpoint", _RECORD_FIELDS)
        payload = record["payload"]
        _require_sha256(record["payload_sha256"], "payload_sha256")
        try:
            digest = _sha256_json(payload)
        except (TypeError, ValueError) as exc:
            raise _corrupt(f"checkpoint payload is not strict JSON: {exc}") from exc
        if digest != record["payload_sha256"]:
            raise _corrupt("checkpoint payload digest mismatch", "payload_digest_mismatch")
        _validate_payload(payload)
        budget = payload["budget"]
        return cls(
            run_fingerprint=payload["run_fingerprint"],
            cursor=ControllerCursor.from_record(payload["cursor"]),
            journal=tuple(dict(event) for event in payload["journal"]),
            pending=tuple(PendingCandidate.from_record(item) for item in payload["pending"]),
            rng_state=dict(payload["rng"]),
            budget_snapshot=budget["snapshot"],
            budget_counters=budget["counters"],
            scheduler_state=payload["scheduler_state"],
        )


def _validate_journal_event(event: object, index: int) -> dict:
    if not isinstance(event, Mapping) or event.get("kind") not in JOURNAL_KINDS:
        raise _corrupt(f"journal[{index}] has no supported kind")
    kind = event["kind"]
    event = _require_mapping(event, f"journal[{index}]", _JOURNAL_FIELDS[kind])
    label = f"journal[{index}]"
    if kind == JOURNAL_SEED:
        _require_int(event["index"], f"{label}.index")
        _require_id(event["candidate_id"], f"{label}.candidate_id")
        _workspace_from_record(event["workspace"], label)
        evaluation_result_from_record(event["result"])
    elif kind == JOURNAL_PROPOSAL:
        _require_int(event["step"], f"{label}.step")
        _require_id(event["candidate_id"], f"{label}.candidate_id")
        _require_id(event["parent_id"], f"{label}.parent_id")
        if event["strategy"] not in {"explore", "exploit"}:
            raise _corrupt(f"{label}.strategy is not supported")
        _workspace_from_record(event["workspace"], label)
    elif kind == JOURNAL_ADMISSION:
        _require_int(event["step"], f"{label}.step")
        _require_id(event["candidate_id"], f"{label}.candidate_id")
        if not isinstance(event["status"], str) or not event["status"]:
            raise _corrupt(f"{label}.status must be a non-empty string")
        if event["status"] == STATUS_EVALUATED:
            evaluation_result_from_record(event["result"])
        elif event["result"] is not None:
            raise _corrupt(f"{label}.result must be null unless evaluated")
    else:
        _require_int(event["generation"], f"{label}.generation", minimum=1)
    return dict(event)


def _validate_payload(payload: object) -> None:
    payload = _require_mapping(payload, "checkpoint payload", _PAYLOAD_FIELDS)
    _require_sha256(payload["run_fingerprint"], "run_fingerprint")
    cursor = ControllerCursor.from_record(payload["cursor"])
    journal = payload["journal"]
    if not isinstance(journal, list):
        raise _corrupt("journal must be a list")
    events = [_validate_journal_event(event, index) for index, event in enumerate(journal)]
    pending = payload["pending"]
    if not isinstance(pending, list):
        raise _corrupt("pending must be a list")
    pending_items = [PendingCandidate.from_record(item) for item in pending]
    rng_state_tuple(payload["rng"])
    budget = _require_mapping(payload["budget"], "budget", _BUDGET_FIELDS)
    if not isinstance(budget["snapshot"], Mapping) or not isinstance(budget["counters"], Mapping):
        raise _corrupt("budget snapshot and counters must be mappings")
    scheduler = payload["scheduler_state"]
    if scheduler is not None and not isinstance(scheduler, Mapping):
        raise _corrupt("scheduler_state must be a mapping or null")
    _validate_journal_consistency(cursor, events, pending_items)


def _validate_journal_consistency(
    cursor: ControllerCursor,
    events: Sequence[Mapping[str, Any]],
    pending: Sequence[PendingCandidate],
) -> None:
    seeds = [event for event in events if event["kind"] == JOURNAL_SEED]
    if len(seeds) != cursor.seeds_completed:
        raise _corrupt("journal seed count does not match cursor", "journal_inconsistent")
    proposals: dict[str, Mapping[str, Any]] = {}
    admitted: set[str] = set()
    next_step = 0
    generations = 0
    for event in events:
        kind = event["kind"]
        if kind == JOURNAL_PROPOSAL:
            if event["step"] != next_step or event["candidate_id"] in proposals:
                raise _corrupt("journal proposals are out of order", "journal_inconsistent")
            proposals[event["candidate_id"]] = event
            next_step += 1
        elif kind == JOURNAL_ADMISSION:
            proposal = proposals.get(event["candidate_id"])
            if proposal is None or event["candidate_id"] in admitted or proposal["step"] != event["step"]:
                raise _corrupt("journal admission has no open proposal", "journal_inconsistent")
            admitted.add(event["candidate_id"])
        elif kind == JOURNAL_GENERATION_COMPLETE:
            generations += 1
            if event["generation"] != generations:
                raise _corrupt("journal generations are out of order", "journal_inconsistent")
    if next_step != cursor.next_step or generations != cursor.generations_completed:
        raise _corrupt("journal does not match cursor", "journal_inconsistent")
    open_ids = [cid for cid, event in proposals.items() if cid not in admitted]
    if [item.candidate_id for item in pending] != open_ids:
        raise _corrupt("pending queue does not match open journal proposals", "journal_inconsistent")
    for item in pending:
        proposal = proposals[item.candidate_id]
        if (
            item.step != proposal["step"]
            or item.parent_id != proposal["parent_id"]
            or item.workspace.to_dict() != proposal["workspace"]
        ):
            raise _corrupt("pending candidate differs from its proposal", "journal_inconsistent")


# ---------------------------------------------------------------------- files


def controller_checkpoint_path(run_dir: str | Path) -> Path:
    """Return ``run_dir/checkpoints/controller_checkpoint.json``."""

    return Path(run_dir) / CONTROLLER_CHECKPOINT_DIRNAME / CONTROLLER_CHECKPOINT_FILENAME


def write_controller_checkpoint(path: str | Path, checkpoint: ControllerCheckpoint) -> Path:
    """Atomically write ``checkpoint`` to ``path`` and return the path.

    The record is written to a temporary sibling, flushed and ``fsync``-ed,
    then moved into place with ``os.replace``; a crash leaves either the old
    checkpoint or the new one, never a torn file.
    """

    if not isinstance(checkpoint, ControllerCheckpoint):
        raise TypeError("checkpoint must be a ControllerCheckpoint")
    target = Path(path)
    try:
        strict_json_dump(checkpoint.to_record(), target, sort_keys=True)
    except StrictJsonlError as exc:
        raise _corrupt(f"checkpoint is not strict JSON: {exc}", "unserializable") from exc
    return target


def load_controller_checkpoint(
    path: str | Path,
    *,
    run_fingerprint: str | None = None,
) -> ControllerCheckpoint:
    """Load and validate a checkpoint; optionally require ``run_fingerprint``.

    Raises :class:`ControllerCheckpointMissingError`,
    :class:`ControllerCheckpointCorruptError` or
    :class:`ControllerCheckpointMismatchError`; never returns partial state.
    """

    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ControllerCheckpointMissingError(
            f"no controller checkpoint at {target.name}", code="missing_checkpoint"
        ) from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise _corrupt(f"controller checkpoint is unreadable: {exc}", "unreadable") from exc
    try:
        record = json.loads(
            text,
            object_pairs_hook=reject_duplicate_json_object_names,
            parse_constant=_reject_json_constant,
        )
    except ValueError as exc:
        raise _corrupt(f"controller checkpoint is not strict JSON: {exc}", "invalid_json") from exc
    checkpoint = ControllerCheckpoint.from_record(record)
    if run_fingerprint is not None and checkpoint.run_fingerprint != run_fingerprint:
        raise ControllerCheckpointMismatchError(
            "controller checkpoint belongs to a different run", code="run_fingerprint_mismatch"
        )
    return checkpoint


def _reject_json_constant(name: str) -> object:
    raise ValueError(f"non-finite JSON constant {name}")


# ----------------------------------------------------------------- controller


ProposeFn = Callable[[Program, int], CandidateWorkspace]
EvaluateFn = Callable[[CandidateWorkspace, object | None], EvaluationResult]


@dataclass(frozen=True)
class ControllerRunReport:
    """Outcome of :meth:`CheckpointedGenerationController.run`."""

    stop_reason: str
    resumed: bool
    replayed_event_count: int
    steps_completed: int
    generations_completed: int
    evaluations_run: int
    evaluations_reused: int
    checkpoint_path: str
    checkpoints_written: int
    archive_state_sha256: str


@dataclass
class _Pending:
    step: int
    candidate_id: str
    parent_id: str
    generation: int
    workspace: CandidateWorkspace
    digest: str


@dataclass
class _ConsistentState:
    cursor: ControllerCursor
    journal: list[dict]
    pending: list[_Pending]
    rng_state: dict
    budget_snapshot: dict
    budget_counters: dict
    scheduler_state: dict | None = field(default=None)


class CheckpointedGenerationController:
    """Run generations on the bounded async coordinator with resumable checkpoints.

    Each generation samples ``proposals_per_generation`` parents from
    ``database`` (strategy from ``rng`` when ``parent_strategy`` is
    ``"mixed"``), asks ``propose(parent, step)`` for a workspace, submits it to
    a :class:`BoundedEvaluationCoordinator`, then drains and admits results in
    submission order. Every parent of a generation is sampled before any of
    its candidates is admitted, so the archive does not depend on worker
    timing. A checkpoint is written after each seed, proposal, admission and
    generation boundary.

    ``rng`` must be the same object the database samples with. Pass
    ``resume_from`` (from :func:`load_controller_checkpoint`) together with a
    fresh database, a fresh RNG seeded as before and a fresh ``budget`` to
    resume; mismatches raise :class:`ControllerCheckpointMismatchError`.
    """

    def __init__(
        self,
        *,
        database: Any,
        rng: random.Random,
        budget: RunBudget,
        propose: ProposeFn,
        evaluate: EvaluateFn,
        seeds: Sequence[CandidateWorkspace],
        checkpoint_path: str | Path,
        max_generations: int,
        proposals_per_generation: int,
        parent_strategy: str = "mixed",
        explore_ratio: float = 0.3,
        threshold: float = 0.0,
        worker_count: int = 2,
        timeout_sec: float | None = None,
        run_identity: Mapping[str, object] | None = None,
        scheduler: Any = None,
        resume_from: ControllerCheckpoint | None = None,
    ) -> None:
        for name, fn in (("propose", propose), ("evaluate", evaluate)):
            if not callable(fn):
                raise ValueError(f"{name} must be callable")
        if not isinstance(rng, random.Random):
            raise ValueError("rng must be a random.Random")
        if not isinstance(budget, RunBudget):
            raise ValueError("budget must be a RunBudget")
        for name in ("admit", "log", "sample", "maybe_migrate", "archive_state_snapshot"):
            if not callable(getattr(database, name, None)):
                raise ValueError(f"database must provide {name}()")
        if parent_strategy not in PARENT_STRATEGIES:
            raise ValueError(f"parent_strategy must be one of {sorted(PARENT_STRATEGIES)}")
        if (
            isinstance(explore_ratio, bool)
            or not isinstance(explore_ratio, (int, float))
            or not 0.0 <= explore_ratio <= 1.0
        ):
            raise ValueError("explore_ratio must be a number in [0, 1]")
        seed_list = list(seeds)
        if not all(isinstance(seed, CandidateWorkspace) for seed in seed_list):
            raise ValueError("seeds must be CandidateWorkspace objects")
        if resume_from is not None and not isinstance(resume_from, ControllerCheckpoint):
            raise ValueError("resume_from must be a ControllerCheckpoint or None")
        if scheduler is not None and not (
            callable(getattr(scheduler, "scheduler_state", None))
            and callable(getattr(scheduler, "restore_scheduler_state", None))
        ):
            raise ValueError("scheduler must provide scheduler_state() and restore_scheduler_state()")
        self._db = database
        self._rng = rng
        self._budget = budget
        self._propose = propose
        self._evaluate_fn = evaluate
        self._seeds = seed_list
        self._checkpoint_path = Path(checkpoint_path)
        self._strategy = parent_strategy
        self._explore_ratio = float(explore_ratio)
        self._threshold = float(threshold)
        self._worker_count = worker_count
        self._timeout_sec = timeout_sec
        self._scheduler = scheduler
        self._resume_from = resume_from
        self._cursor = ControllerCursor(
            seed_count=len(seed_list),
            seeds_completed=0,
            next_step=0,
            total_steps=max_generations * proposals_per_generation,
            proposals_per_generation=proposals_per_generation,
            generations_completed=0,
        )
        self.run_fingerprint = _sha256_json(
            {
                "schema": CONTROLLER_FINGERPRINT_SCHEMA,
                "checkpoint_schema": CONTROLLER_CHECKPOINT_SCHEMA,
                "initial_rng_sha256": serialize_rng_state(rng)["sha256"],
                "seed_workspace_sha256": [workspace_digest(seed) for seed in seed_list],
                "max_generations": max_generations,
                "proposals_per_generation": proposals_per_generation,
                "parent_strategy": parent_strategy,
                "explore_ratio": self._explore_ratio,
                "threshold": self._threshold,
                "budget_limits": budget.snapshot()["limits"],
                "run_identity": json.loads(_canonical_json(dict(run_identity or {}))),
            }
        )
        self._journal: list[dict] = []
        self._pending: list[_Pending] = []
        self._results_lock = threading.Lock()
        self._finished_results: dict[str, EvaluationResult] = {}
        self._reusable_results: dict[str, EvaluationResult] = {}
        self._consistent: _ConsistentState | None = None
        self.evaluations_run = 0
        self.evaluations_reused = 0
        self.checkpoints_written = 0
        self._replayed_event_count = 0

    # ------------------------------------------------------------------ public

    @property
    def checkpoint_path(self) -> Path:
        return self._checkpoint_path

    def run(self) -> ControllerRunReport:
        """Run (or resume) to completion or budget exhaustion; see the class doc."""

        resumed = self._resume_from is not None
        if resumed:
            self._replay(self._resume_from)
        stop_reason = self._run_seeds()
        coordinator = BoundedEvaluationCoordinator(
            self._evaluate,
            worker_count=self._worker_count,
            queue_capacity=max(1, self._cursor.proposals_per_generation),
            timeout_sec=self._timeout_sec,
        )
        try:
            if stop_reason is None:
                stop_reason = self._run_generations(coordinator)
            self._drain(coordinator)
            self._complete_generation_if_due()
            coordinator.close()
        except BaseException as exc:
            self._checkpoint_after_interruption(coordinator, exc)
            raise
        if stop_reason is None:
            stop_reason = "max_generations"
        if self._budget.stop_reason is None:
            self._budget.stop_reason = stop_reason
        self._write_checkpoint()
        archive_state = self._db.archive_state_snapshot()
        self._record_manifest_runtime(archive_state)
        return ControllerRunReport(
            stop_reason=stop_reason,
            resumed=resumed,
            replayed_event_count=self._replayed_event_count,
            steps_completed=self._cursor.next_step,
            generations_completed=self._cursor.generations_completed,
            evaluations_run=self.evaluations_run,
            evaluations_reused=self.evaluations_reused,
            checkpoint_path=str(self._checkpoint_path),
            checkpoints_written=self.checkpoints_written,
            archive_state_sha256=_sha256_json(archive_state),
        )

    def checkpoint(self) -> ControllerCheckpoint:
        """Return a checkpoint of the last consistent controller boundary."""

        state = self._consistent
        if state is None:
            raise ControllerCheckpointMissingError(
                "no consistent controller boundary has been reached", code="no_boundary"
            )
        with self._results_lock:
            finished = dict(self._finished_results)
            finished.update(self._reusable_results)
        pending = tuple(
            PendingCandidate(
                step=item.step,
                candidate_id=item.candidate_id,
                parent_id=item.parent_id,
                generation=item.generation,
                workspace=item.workspace,
                result=finished.get(item.digest),
            )
            for item in state.pending
        )
        return ControllerCheckpoint(
            run_fingerprint=self.run_fingerprint,
            cursor=state.cursor,
            journal=tuple(state.journal),
            pending=pending,
            rng_state=state.rng_state,
            budget_snapshot=state.budget_snapshot,
            budget_counters=state.budget_counters,
            scheduler_state=state.scheduler_state,
        )

    # ------------------------------------------------------------------ replay

    def _replay(self, checkpoint: ControllerCheckpoint) -> None:
        if checkpoint.run_fingerprint != self.run_fingerprint:
            raise ControllerCheckpointMismatchError(
                "controller checkpoint belongs to a different run",
                code="run_fingerprint_mismatch",
            )
        if checkpoint.cursor.total_steps != self._cursor.total_steps:
            raise ControllerCheckpointMismatchError(
                "checkpoint cursor does not match the run shape", code="cursor_mismatch"
            )
        proposals: dict[str, _Pending] = {}
        for event in checkpoint.journal:
            kind = event["kind"]
            if kind == JOURNAL_SEED:
                result = evaluation_result_from_record(event["result"])
                workspace = _workspace_from_record(event["workspace"], "seed")
                self._admit_seed(event["index"], workspace, result, replaying=True)
            elif kind == JOURNAL_PROPOSAL:
                strategy, parent = self._select_parent()
                if strategy != event["strategy"] or parent is None or parent.id != event["parent_id"]:
                    raise ControllerCheckpointMismatchError(
                        f"replayed parent selection diverged at step {event['step']}",
                        code="replay_diverged",
                    )
                workspace = _workspace_from_record(event["workspace"], "proposal")
                self._budget.record_llm_call()
                item = self._open_proposal(event["step"], parent, strategy, workspace)
                if item.candidate_id != event["candidate_id"]:
                    raise ControllerCheckpointMismatchError(
                        f"replayed candidate id diverged at step {event['step']}",
                        code="replay_diverged",
                    )
                proposals[item.candidate_id] = item
            elif kind == JOURNAL_ADMISSION:
                item = proposals.pop(event["candidate_id"])
                result = (
                    evaluation_result_from_record(event["result"])
                    if event["status"] == STATUS_EVALUATED
                    else None
                )
                self._close_proposal(item, event["status"], result)
            else:
                self._complete_generation()
            self._replayed_event_count += 1
        if self._cursor != checkpoint.cursor or self._journal != list(checkpoint.journal):
            raise ControllerCheckpointMismatchError(
                "replayed journal does not match the checkpoint", code="replay_diverged"
            )
        if serialize_rng_state(self._rng) != checkpoint.rng_state:
            raise ControllerCheckpointMismatchError(
                "replayed RNG state does not match the checkpoint", code="rng_mismatch"
            )
        restore_rng_state(self._rng, checkpoint.rng_state)
        try:
            if self._budget.consumed_counters() != checkpoint.budget_counters:
                raise ControllerCheckpointMismatchError(
                    "replayed budget counters do not match the checkpoint",
                    code="budget_mismatch",
                )
            self._budget.resume_from_checkpoint_snapshot(checkpoint.budget_snapshot)
        except BudgetSnapshotError as exc:
            raise ControllerCheckpointMismatchError(str(exc), code="budget_mismatch") from exc
        if checkpoint.scheduler_state is not None:
            if self._scheduler is None:
                raise ControllerCheckpointMismatchError(
                    "checkpoint has scheduler state but no scheduler was supplied",
                    code="scheduler_mismatch",
                )
            self._scheduler.restore_scheduler_state(checkpoint.scheduler_state)
        for item in checkpoint.pending:
            if item.result is not None:
                self._reusable_results[workspace_digest(item.workspace)] = item.result
        self._capture_consistent()

    # ------------------------------------------------------------------- seeds

    def _run_seeds(self) -> str | None:
        while self._cursor.seeds_completed < self._cursor.seed_count:
            if self._budget.check_before_evaluation():
                return self._budget.stop_reason
            index = self._cursor.seeds_completed
            workspace = self._seeds[index]
            result = self._evaluate(workspace, None)
            self._admit_seed(index, workspace, result, replaying=False)
            self._write_checkpoint()
        return None

    def _admit_seed(
        self,
        index: int,
        workspace: CandidateWorkspace,
        result: EvaluationResult,
        *,
        replaying: bool,
    ) -> None:
        if index != self._cursor.seeds_completed or index >= len(self._seeds):
            raise ControllerCheckpointMismatchError(
                "seed journal is out of order", code="replay_diverged"
            )
        if replaying and workspace.to_dict() != self._seeds[index].to_dict():
            raise ControllerCheckpointMismatchError(
                "seed workspace differs from the checkpoint", code="replay_diverged"
            )
        candidate_id = format_seed_candidate_id(index, workspace_digest(workspace))
        self._budget.record_evaluation(
            result.elapsed_sec, seed=True, accounting=evaluation_accounting(result)
        )
        program = _program_from_result(candidate_id, workspace, result, generation=0, parent_id=None)
        program.metadata["candidate_type"] = "seed"
        self._db.admit(program, threshold=self._threshold)
        self._db.log(program)
        self._journal.append(
            {
                "kind": JOURNAL_SEED,
                "index": index,
                "candidate_id": candidate_id,
                "workspace": workspace.to_dict(),
                "result": evaluation_result_record(result),
            }
        )
        self._cursor = _advance(self._cursor, seeds_completed=index + 1)

    # ------------------------------------------------------------- generations

    def _run_generations(self, coordinator: BoundedEvaluationCoordinator) -> str | None:
        for item in list(self._pending):
            coordinator.submit(_job(item))
        self._complete_generation_if_due(coordinator)
        while self._cursor.next_step < self._cursor.total_steps:
            step = self._cursor.next_step
            if self._cursor.proposal_index == 0 and self._budget.check_before_generation():
                return self._budget.stop_reason
            if self._budget.check_before_evaluation():
                return self._budget.stop_reason
            if self._budget.check_before_llm_call(role="mutation"):
                return self._budget.stop_reason
            strategy, parent = self._select_parent()
            if parent is None:
                return "no_parent"
            workspace = self._propose(parent, step)
            if not isinstance(workspace, CandidateWorkspace):
                raise TypeError("propose must return a CandidateWorkspace")
            self._budget.record_llm_call()
            item = self._open_proposal(step, parent, strategy, workspace)
            coordinator.submit(_job(item))
            self._write_checkpoint()
            self._complete_generation_if_due(coordinator)
        return None

    def _select_parent(self) -> tuple[str, Program | None]:
        if self._strategy == "mixed":
            strategy = "explore" if self._rng.random() < self._explore_ratio else "exploit"
        else:
            strategy = self._strategy
        return strategy, self._db.sample(strategy=strategy)

    def _open_proposal(
        self, step: int, parent: Program, strategy: str, workspace: CandidateWorkspace
    ) -> _Pending:
        generation = step // self._cursor.proposals_per_generation + 1
        if step % self._cursor.proposals_per_generation == 0:
            self._budget.record_generation_start()
        digest = workspace_digest(workspace)
        candidate_id = format_generated_candidate_id(
            generation=generation,
            loop_generation_index=generation - 1,
            proposal_index=step % self._cursor.proposals_per_generation,
            payload_sha256=_sha256_json(
                {"run": self.run_fingerprint, "step": step, "parent_id": parent.id, "workspace": digest}
            ),
        )
        item = _Pending(step, candidate_id, parent.id, generation, workspace, digest)
        self._journal.append(
            {
                "kind": JOURNAL_PROPOSAL,
                "step": step,
                "candidate_id": candidate_id,
                "parent_id": parent.id,
                "strategy": strategy,
                "workspace": workspace.to_dict(),
            }
        )
        self._pending.append(item)
        self._cursor = _advance(self._cursor, next_step=step + 1)
        return item

    def _drain(self, coordinator: BoundedEvaluationCoordinator) -> None:
        while self._pending:
            released = coordinator.collect(wait=True)
            if not released and not coordinator.snapshot()["pending_admission_count"]:
                raise RuntimeError("pending candidates are missing from the coordinator")
            for completed in released:
                self._admit_completed(completed)

    def _admit_completed(self, completed: CompletedEvaluation) -> None:
        if not self._pending or self._pending[0].candidate_id != completed.candidate_id:
            raise RuntimeError("coordinator released a candidate out of controller order")
        item = self._pending[0]
        result = completed.result if completed.status == STATUS_EVALUATED else None
        self._close_proposal(item, completed.status, result)
        self._write_checkpoint()

    def _close_proposal(
        self, item: _Pending, status: str, result: EvaluationResult | None
    ) -> None:
        if not self._pending or self._pending[0] is not item:
            raise ControllerCheckpointMismatchError(
                "admission does not match the head of the pending queue",
                code="replay_diverged",
            )
        if status == STATUS_EVALUATED:
            assert result is not None
            self._budget.record_evaluation(
                result.elapsed_sec, seed=False, accounting=evaluation_accounting(result)
            )
            program = _program_from_result(
                item.candidate_id,
                item.workspace,
                result,
                generation=item.generation,
                parent_id=item.parent_id,
            )
            program.metadata["controller_checkpoint"] = {"step": item.step}
            self._db.admit(program, threshold=self._threshold)
            self._db.log(program)
        self._journal.append(
            {
                "kind": JOURNAL_ADMISSION,
                "step": item.step,
                "candidate_id": item.candidate_id,
                "status": status,
                "result": None if result is None else evaluation_result_record(result),
            }
        )
        self._pending.pop(0)
        with self._results_lock:
            self._finished_results.pop(item.digest, None)
            self._reusable_results.pop(item.digest, None)

    def _complete_generation_if_due(
        self, coordinator: BoundedEvaluationCoordinator | None = None
    ) -> None:
        due = (
            self._cursor.next_step > 0
            and self._cursor.proposal_index == 0
            and self._cursor.generation > self._cursor.generations_completed
        )
        if not due:
            return
        if coordinator is not None:
            self._drain(coordinator)
        if self._pending:
            raise RuntimeError("generation cannot complete with pending candidates")
        self._complete_generation()
        self._write_checkpoint()

    def _complete_generation(self) -> None:
        generation = self._cursor.generations_completed + 1
        self._budget.record_generation_complete()
        self._db.maybe_migrate(generation)
        self._journal.append({"kind": JOURNAL_GENERATION_COMPLETE, "generation": generation})
        self._cursor = _advance(self._cursor, generations_completed=generation)

    # -------------------------------------------------------------- evaluation

    def _evaluate(self, workspace: CandidateWorkspace, diff_error: object | None) -> EvaluationResult:
        digest = workspace_digest(workspace)
        with self._results_lock:
            reused = self._reusable_results.get(digest)
            if reused is not None:
                self.evaluations_reused += 1
                return reused
        result = self._evaluate_fn(workspace, diff_error)
        if not isinstance(result, EvaluationResult):
            raise TypeError("evaluate must return EvaluationResult")
        with self._results_lock:
            self.evaluations_run += 1
            self._finished_results[digest] = result
        return result

    # ------------------------------------------------------------- checkpoints

    def _capture_consistent(self) -> None:
        self._consistent = _ConsistentState(
            cursor=self._cursor,
            journal=list(self._journal),
            pending=list(self._pending),
            rng_state=serialize_rng_state(self._rng),
            budget_snapshot=self._budget.snapshot(),
            budget_counters=self._budget.consumed_counters(),
            scheduler_state=(
                None if self._scheduler is None else self._scheduler.scheduler_state()
            ),
        )

    def _write_checkpoint(self) -> None:
        self._capture_consistent()
        write_controller_checkpoint(self._checkpoint_path, self.checkpoint())
        self.checkpoints_written += 1

    def _checkpoint_after_interruption(
        self, coordinator: BoundedEvaluationCoordinator, exc: BaseException
    ) -> None:
        """Best effort: record results finished by now; keep the original exception."""

        try:
            coordinator.close(cancel_pending=True)
        except BaseException as close_exc:  # noqa: BLE001 - original exc wins
            _add_note(exc, f"controller coordinator close failed: {type(close_exc).__name__}")
        if self._consistent is None:
            return
        try:
            write_controller_checkpoint(self._checkpoint_path, self.checkpoint())
            self.checkpoints_written += 1
        except BaseException as write_exc:  # noqa: BLE001 - original exc wins
            _add_note(exc, f"controller checkpoint write failed: {type(write_exc).__name__}")

    def _record_manifest_runtime(self, archive_state: dict) -> None:
        update = getattr(self._db, "update_manifest_runtime", None)
        commitment = getattr(self._db, "admission_stream_commitment", None)
        if not callable(update) or not callable(commitment):
            return
        update(
            {
                "history": {
                    "archive_state": archive_state,
                    "archive_admission_stream_commitment": commitment(),
                },
                "controller_checkpoint": {
                    "schema": CONTROLLER_CHECKPOINT_SCHEMA,
                    "run_fingerprint": self.run_fingerprint,
                    "resumed": self._resume_from is not None,
                    "replayed_event_count": self._replayed_event_count,
                    "evaluations_run": self.evaluations_run,
                    "evaluations_reused": self.evaluations_reused,
                },
            }
        )


# -------------------------------------------------------------------- helpers


def _advance(cursor: ControllerCursor, **changes: int) -> ControllerCursor:
    values = cursor.to_record()
    values.update(changes)
    return ControllerCursor(**values)


def _job(item: _Pending) -> EvaluationJob:
    return EvaluationJob(
        candidate_id=item.candidate_id,
        workspace=item.workspace,
        context={"generation": item.generation, "parent_id": item.parent_id, "step": item.step},
    )


def _program_from_result(
    candidate_id: str,
    workspace: CandidateWorkspace,
    result: EvaluationResult,
    *,
    generation: int,
    parent_id: str | None,
) -> Program:
    return Program(
        id=candidate_id,
        code=workspace.code,
        files=dict(workspace.files),
        primary_file=workspace.primary_file,
        allowed_reserved_paths=workspace.allowed_reserved_paths,
        static_files=workspace.static_files,
        fitness=result.fitness,
        generation=generation,
        parent_id=parent_id,
        lineage=[] if parent_id is None else [parent_id],
        metrics=result.metrics,
        evaluation=result.to_dict(),
        metadata={},
    )


def _add_note(exc: BaseException, note: str) -> None:
    add_note = getattr(exc, "add_note", None)
    if callable(add_note):
        add_note(note)
