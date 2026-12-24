"""At-least-once completion delivery with an exactly-once admission reducer.

A transport that may lose acknowledgements has to redeliver evaluation
completions until one is acknowledged, so the receiver sees duplicates and
retries that arrive out of order. :class:`AdmissionReducer` turns that stream
into exactly one archive admission and exactly one budget charge per
completion:

* Every :class:`CompletionMessage` names a ``completion_id`` (its idempotency
  key) and a ``sequence`` (its slot in the canonical admission order, such as
  the submission sequence a :class:`~libreevolve.core.async_coordinator.
  BoundedEvaluationCoordinator` ticket carries). Its identity digest covers
  the id, the sequence, the canonical program record and the budget cost, and
  never the transport's ``delivery_id``.
* Completions are applied strictly in increasing contiguous ``sequence``.
  Early arrivals wait in a bounded buffer, so the order deliveries arrive in
  does not change the order :meth:`ProgramDatabase.admit` sees them.
* A completion that was already applied is a duplicate: it is acknowledged
  again and changes nothing. A different payload under an applied id, a second
  completion for an applied or buffered sequence, or a reused program id is a
  conflict: it is rejected, recorded, and not acknowledged.
* Each applied completion is appended to an admission ledger through
  :class:`~libreevolve.core.jsonl_writer.JsonlWriter` with an operation id
  derived from its ``completion_id``. A new reducer opened on the same ledger
  re-admits the ledgered completions in order into a fresh target and checks
  every recomputed decision, budget charge and chain digest against the
  ledger, so the exactly-once guarantee holds across a crash and restart.

A delivery is acknowledged (:attr:`DeliveryOutcome.acknowledged`) only once
its completion is applied and, with a ledger, durably journalled. Buffered or
deferred deliveries are not acknowledged and must be redelivered; buffered
state is deliberately not persisted.

Boundaries, stated plainly:

* This is a local, single-owner reducer. The ledger relies on the cooperative
  advisory locks of ``JsonlWriter``; it is not a distributed lease, consensus
  protocol or authenticated log. A coherent rewrite of the ledger cannot be
  detected without an external trusted record.
* Restart rebuilds archive state by replaying admissions into the target the
  caller supplies, which must start empty and admit deterministically (for
  ``ProgramDatabase``: a fresh run directory and the same config and seed).
  Replay fails closed with :class:`AdmissionReplayError` when it diverges.
* Two different payloads for one ``completion_id`` are corruption, not
  duplication. The first payload applied wins and later ones are rejected;
  which one arrives first is not something the reducer can make
  order-independent.
* If ``admit`` or the ledger append raises, the target may hold a partial
  mutation, so the reducer refuses further work. Reopen it from the ledger
  against a fresh target to continue.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
import hashlib
import json
import math
from pathlib import Path
import re
import threading
from typing import Any

from libreevolve.core import jsonl as _jsonl
from libreevolve.core.jsonl_writer import JsonlWriter
from libreevolve.population.program import Program


ADMISSION_REDUCER_SCHEMA = "libreevolve.admission_reducer.v1"
ADMISSION_LEDGER_RECORD_SCHEMA = "libreevolve.admission_ledger_record.v1"
PROGRAM_RECORD_SCHEMA = "libreevolve.admission_program_record.v1"
DELIVERY_SEMANTICS = "at_least_once_delivery_exactly_once_admission"
MAX_BUFFER_WINDOW = 4096
DEFAULT_BUFFER_WINDOW = 1024
MAX_RECORDED_CONFLICTS = 256

STATUS_APPLIED = "applied"
STATUS_DUPLICATE = "duplicate"
STATUS_BUFFERED = "buffered"
STATUS_DEFERRED = "deferred"
STATUS_CONFLICT = "conflict"
DELIVERY_STATUSES = frozenset(
    {
        STATUS_APPLIED,
        STATUS_DUPLICATE,
        STATUS_BUFFERED,
        STATUS_DEFERRED,
        STATUS_CONFLICT,
    }
)

REASON_BUDGET_EXHAUSTED = "budget_exhausted"
REASON_PAYLOAD_CONFLICT = "payload_conflict"
REASON_SEQUENCE_CONFLICT = "sequence_conflict"
REASON_PROGRAM_ID_CONFLICT = "program_id_conflict"
REASON_OUTSIDE_WINDOW = "outside_buffer_window"
REASON_AWAITING_SEQUENCE = "awaiting_earlier_sequence"

_COMPLETION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_GENESIS_CHAIN = hashlib.sha256(ADMISSION_REDUCER_SCHEMA.encode("utf-8")).hexdigest()
_LEDGER_FIELDS = frozenset(
    {
        "schema",
        "completion_id",
        "sequence",
        "payload_sha256",
        "program",
        "budget_cost",
        "budget_limit",
        "budget_charge",
        "budget_spent",
        "decision",
        "decision_sha256",
        "chain_sha256",
    }
)


class AdmissionReducerError(RuntimeError):
    """Base class for admission reducer failures."""


class AdmissionReplayError(AdmissionReducerError):
    """Raised when a ledger cannot be replayed to the recorded result."""


class AdmissionReducerFailed(AdmissionReducerError):
    """Raised for work offered after ``admit`` or the ledger append failed."""


# --------------------------------------------------------------------------- canon


def _canonical_text(value: object) -> str:
    try:
        return _jsonl.strict_json_dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(f"value is not canonical strict JSON: {exc}") from exc


def _canonical(value: object) -> Any:
    return json.loads(_canonical_text(value))


def canonical_sha256(value: object) -> str:
    """SHA-256 of ``value`` as sorted, compact, strict (finite) JSON."""

    return hashlib.sha256(_canonical_text(value).encode("utf-8")).hexdigest()


def program_to_record(program: Program) -> dict[str, Any]:
    """Return a canonical, JSON-safe record that rebuilds ``program`` exactly."""

    if not isinstance(program, Program):
        raise ValueError("program must be a Program")
    fitness = program.fitness if math.isfinite(program.fitness) else None
    return _canonical(
        {
            "schema": PROGRAM_RECORD_SCHEMA,
            "id": program.id,
            "files": dict(program.files),
            "primary_file": program.primary_file,
            "allowed_reserved_paths": sorted(program.allowed_reserved_paths),
            "static_files": [dict(item) for item in program.static_files],
            "fitness": fitness,
            "generation": program.generation,
            "parent_id": program.parent_id,
            "lineage": list(program.lineage),
            "metadata": program.metadata,
            "metrics": program.metrics,
            "evaluation": program.evaluation,
        }
    )


def program_from_record(record: Mapping[str, Any]) -> Program:
    """Rebuild a fresh ``Program`` from :func:`program_to_record` output."""

    if not isinstance(record, Mapping):
        raise ValueError("program record must be a mapping")
    expected = {
        "schema",
        "id",
        "files",
        "primary_file",
        "allowed_reserved_paths",
        "static_files",
        "fitness",
        "generation",
        "parent_id",
        "lineage",
        "metadata",
        "metrics",
        "evaluation",
    }
    if set(record) != expected:
        missing = sorted(expected - set(record))
        extra = sorted(set(record) - expected)
        raise ValueError(
            f"program record fields mismatch: missing={missing} extra={extra}"
        )
    if record["schema"] != PROGRAM_RECORD_SCHEMA:
        raise ValueError(f"program record schema must be {PROGRAM_RECORD_SCHEMA!r}")
    record = _canonical(dict(record))
    for name in ("files", "metadata", "metrics", "evaluation"):
        if not isinstance(record[name], dict):
            raise ValueError(f"program record {name} must be an object")
    for name in ("allowed_reserved_paths", "static_files", "lineage"):
        if not isinstance(record[name], list):
            raise ValueError(f"program record {name} must be a list")
    kwargs: dict[str, Any] = {
        "id": record["id"],
        "files": record["files"],
        "primary_file": record["primary_file"],
        "allowed_reserved_paths": frozenset(record["allowed_reserved_paths"]),
        "static_files": tuple(record["static_files"]),
        "generation": record["generation"],
        "parent_id": record["parent_id"],
        "lineage": record["lineage"],
        "metadata": record["metadata"],
        "metrics": record["metrics"],
        "evaluation": record["evaluation"],
    }
    if record["fitness"] is not None:
        kwargs["fitness"] = record["fitness"]
    return Program(**kwargs)


def _validate_completion_id(value: object) -> str:
    if not isinstance(value, str) or not _COMPLETION_ID.fullmatch(value):
        raise ValueError(
            "completion_id must be 1-128 characters using letters, numbers, "
            "period, underscore, colon, or hyphen, starting with a letter or number"
        )
    return value


def _validate_sequence(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("sequence must be a non-negative integer")
    return value


def _validate_cost(name: str, value: object) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError(f"{name} must be a finite non-negative number")
    return float(value)


# --------------------------------------------------------------------------- data


@dataclass(frozen=True)
class CompletionMessage:
    """One delivery of an evaluation completion.

    ``program`` is a :func:`program_to_record` record. ``delivery_id`` is
    transport metadata (for example a retry counter); it is excluded from the
    identity digest, so redeliveries with different ids are duplicates.
    """

    completion_id: str
    sequence: int
    program: Mapping[str, Any]
    budget_cost: float = 0.0
    delivery_id: str | None = None

    def __post_init__(self) -> None:
        _validate_completion_id(self.completion_id)
        _validate_sequence(self.sequence)
        object.__setattr__(
            self, "budget_cost", _validate_cost("budget_cost", self.budget_cost)
        )
        if self.delivery_id is not None and not isinstance(self.delivery_id, str):
            raise ValueError("delivery_id must be a string or None")
        # Round-trip through Program so the stored record is validated and
        # canonical regardless of how the caller spelled it.
        canonical = program_to_record(program_from_record(self.program))
        object.__setattr__(self, "program", canonical)
        object.__setattr__(
            self, "_payload_sha256", canonical_sha256(self.identity_record())
        )

    @classmethod
    def from_program(
        cls,
        completion_id: str,
        sequence: int,
        program: Program,
        *,
        budget_cost: float = 0.0,
        delivery_id: str | None = None,
    ) -> "CompletionMessage":
        return cls(
            completion_id=completion_id,
            sequence=sequence,
            program=program_to_record(program),
            budget_cost=budget_cost,
            delivery_id=delivery_id,
        )

    @property
    def program_id(self) -> str:
        return str(self.program["id"])

    @property
    def payload_sha256(self) -> str:
        return self._payload_sha256  # type: ignore[attr-defined]

    def identity_record(self) -> dict[str, Any]:
        return {
            "completion_id": self.completion_id,
            "sequence": self.sequence,
            "program": self.program,
            "budget_cost": self.budget_cost,
        }

    def redelivered(self, delivery_id: str | None) -> "CompletionMessage":
        """The same completion under another transport delivery id."""

        return replace(self, delivery_id=delivery_id)


@dataclass(frozen=True)
class AppliedCompletion:
    """The single, final effect of one completion on archive and budget."""

    completion_id: str
    sequence: int
    payload_sha256: str
    decision: Mapping[str, Any]
    decision_sha256: str
    budget_charge: float
    budget_spent: float
    chain_sha256: str


@dataclass(frozen=True)
class DeliveryOutcome:
    """What one delivery did. ``applied`` lists completions it unblocked."""

    status: str
    completion_id: str
    sequence: int
    acknowledged: bool
    applied: tuple[AppliedCompletion, ...] = ()
    reason: str | None = None


@dataclass(frozen=True)
class AdmissionTarget:
    """Where applied completions go.

    ``admit`` receives a fresh ``Program`` and returns the admission decision
    as a JSON-safe mapping. ``archive_state`` (optional) returns a JSON-safe
    snapshot of the resulting archive for :meth:`AdmissionReducer.archive_digest`.
    """

    admit: Callable[[Program], Mapping[str, Any]]
    archive_state: Callable[[], Mapping[str, Any]] | None = None

    def __post_init__(self) -> None:
        if not callable(self.admit):
            raise ValueError("admit must be callable")
        if self.archive_state is not None and not callable(self.archive_state):
            raise ValueError("archive_state must be callable or None")

    @classmethod
    def for_program_database(
        cls, database: Any, *, threshold: float = 0.0
    ) -> "AdmissionTarget":
        """Target ``ProgramDatabase.admit`` and its archive state snapshot."""

        if not callable(getattr(database, "admit", None)):
            raise ValueError("database must provide admit(program, threshold)")
        snapshot = getattr(database, "archive_state_snapshot", None)

        def admit(program: Program) -> Mapping[str, Any]:
            return database.admit(program, threshold=threshold)

        return cls(admit=admit, archive_state=snapshot if callable(snapshot) else None)


def _operation_id(completion_id: str) -> str:
    digest = hashlib.sha256(completion_id.encode("utf-8")).hexdigest()
    return f"admission-{digest[:48]}"


def _chain(previous: str, payload_sha256: str, decision_sha256: str, charge: float) -> str:
    return canonical_sha256(
        {
            "previous": previous,
            "payload_sha256": payload_sha256,
            "decision_sha256": decision_sha256,
            "budget_charge": charge,
        }
    )


# --------------------------------------------------------------------------- reducer


class AdmissionReducer:
    """Reduce at-least-once completion deliveries to exactly-once admissions."""

    def __init__(
        self,
        target: AdmissionTarget,
        ledger_path: Path | str | None = None,
        *,
        budget_limit: float | None = None,
        buffer_window: int = DEFAULT_BUFFER_WINDOW,
    ) -> None:
        if not isinstance(target, AdmissionTarget):
            raise ValueError("target must be an AdmissionTarget")
        if budget_limit is not None:
            budget_limit = _validate_cost("budget_limit", budget_limit)
        if (
            isinstance(buffer_window, bool)
            or not isinstance(buffer_window, int)
            or not 1 <= buffer_window <= MAX_BUFFER_WINDOW
        ):
            raise ValueError(
                f"buffer_window must be an integer between 1 and {MAX_BUFFER_WINDOW}"
            )
        self._target = target
        self._budget_limit = budget_limit
        self._buffer_window = buffer_window
        self._lock = threading.Lock()
        self._failure: BaseException | None = None

        self._next_sequence = 0
        self._budget_spent = 0.0
        self._chain_sha256 = _GENESIS_CHAIN
        self._applied: dict[str, AppliedCompletion] = {}
        self._applied_order: list[AppliedCompletion] = []
        self._applied_program_ids: set[str] = set()
        self._buffer: dict[int, CompletionMessage] = {}
        self._buffered_ids: dict[str, int] = {}
        self._buffered_program_ids: dict[str, int] = {}
        self._delivery_counts = {status: 0 for status in sorted(DELIVERY_STATUSES)}
        self._conflicts: list[dict[str, Any]] = []
        self._replayed = 0

        self._ledger_path = None if ledger_path is None else Path(ledger_path)
        self._writer: JsonlWriter | None = None
        if self._ledger_path is not None:
            self._writer = JsonlWriter(self._ledger_path)
            self._writer.recover()
            self._replay_ledger()

    # ------------------------------------------------------------------ replay

    def _replay_ledger(self) -> None:
        assert self._ledger_path is not None
        if not self._ledger_path.exists():
            return
        try:
            records = list(
                _jsonl.iter_strict_jsonl_objects(
                    self._ledger_path, stream_name="admission ledger"
                )
            )
        except _jsonl.StrictJsonlError as exc:
            raise AdmissionReplayError(f"admission ledger is unreadable: {exc}") from exc
        for index, record in enumerate(records):
            self._replay_record(index, record)
            self._replayed += 1

    def _replay_record(self, index: int, record: Mapping[str, Any]) -> None:
        where = f"admission ledger record {index}"
        if set(record) != _LEDGER_FIELDS:
            raise AdmissionReplayError(f"{where} has unexpected fields")
        if record["schema"] != ADMISSION_LEDGER_RECORD_SCHEMA:
            raise AdmissionReplayError(f"{where} has schema {record['schema']!r}")
        if record["sequence"] != index:
            raise AdmissionReplayError(
                f"{where} has sequence {record['sequence']!r}; ledger must be "
                "contiguous from 0"
            )
        if record["budget_limit"] != self._budget_limit:
            raise AdmissionReplayError(
                f"{where} was written with budget_limit {record['budget_limit']!r}, "
                f"not {self._budget_limit!r}"
            )
        try:
            message = CompletionMessage(
                completion_id=record["completion_id"],
                sequence=record["sequence"],
                program=record["program"],
                budget_cost=record["budget_cost"],
            )
        except ValueError as exc:
            raise AdmissionReplayError(f"{where} is invalid: {exc}") from exc
        if message.payload_sha256 != record["payload_sha256"]:
            raise AdmissionReplayError(f"{where} payload digest does not match")
        if message.completion_id in self._applied:
            raise AdmissionReplayError(f"{where} repeats completion_id")
        if message.program_id in self._applied_program_ids:
            raise AdmissionReplayError(f"{where} repeats program id")
        try:
            applied = self._apply_locked(message, persist=False)
        except Exception as exc:
            raise AdmissionReplayError(
                f"{where} could not be re-admitted ({type(exc).__name__}: {exc}); "
                "the target must start empty"
            ) from exc
        recorded = (
            record["decision_sha256"],
            record["budget_charge"],
            record["budget_spent"],
            record["chain_sha256"],
        )
        recomputed = (
            applied.decision_sha256,
            applied.budget_charge,
            applied.budget_spent,
            applied.chain_sha256,
        )
        if recorded != recomputed or _canonical(record["decision"]) != applied.decision:
            raise AdmissionReplayError(
                f"{where} replayed to a different decision or budget; the target "
                "must start empty and admit deterministically"
            )

    # ------------------------------------------------------------------ delivery

    def deliver(self, message: CompletionMessage) -> DeliveryOutcome:
        """Offer one delivery; apply every completion it makes contiguous."""

        if not isinstance(message, CompletionMessage):
            raise ValueError("message must be a CompletionMessage")
        with self._lock:
            if self._failure is not None:
                raise AdmissionReducerFailed(
                    "admission reducer stopped after a failed admission; reopen it "
                    "from the ledger against a fresh target"
                ) from self._failure
            outcome = self._deliver_locked(message)
            self._delivery_counts[outcome.status] += 1
            return outcome

    def _deliver_locked(self, message: CompletionMessage) -> DeliveryOutcome:
        cid = message.completion_id
        seq = message.sequence
        applied = self._applied.get(cid)
        if applied is not None:
            if applied.payload_sha256 == message.payload_sha256:
                return DeliveryOutcome(STATUS_DUPLICATE, cid, seq, True)
            return self._conflict(message, REASON_PAYLOAD_CONFLICT)
        if seq < self._next_sequence:
            return self._conflict(message, REASON_SEQUENCE_CONFLICT)
        buffered_seq = self._buffered_ids.get(cid)
        if buffered_seq is not None:
            if self._buffer[buffered_seq].payload_sha256 == message.payload_sha256:
                return DeliveryOutcome(
                    STATUS_BUFFERED, cid, seq, False, reason=REASON_AWAITING_SEQUENCE
                )
            return self._conflict(message, REASON_PAYLOAD_CONFLICT)
        if seq in self._buffer:
            return self._conflict(message, REASON_SEQUENCE_CONFLICT)
        if (
            message.program_id in self._applied_program_ids
            or message.program_id in self._buffered_program_ids
        ):
            return self._conflict(message, REASON_PROGRAM_ID_CONFLICT)
        if seq >= self._next_sequence + self._buffer_window:
            return DeliveryOutcome(
                STATUS_DEFERRED, cid, seq, False, reason=REASON_OUTSIDE_WINDOW
            )

        self._buffer[seq] = message
        self._buffered_ids[cid] = seq
        self._buffered_program_ids[message.program_id] = seq
        drained: list[AppliedCompletion] = []
        while self._next_sequence in self._buffer:
            head = self._buffer[self._next_sequence]
            try:
                applied_head = self._apply_locked(head, persist=True)
            except BaseException as exc:
                self._failure = exc
                raise
            del self._buffer[head.sequence]
            del self._buffered_ids[head.completion_id]
            del self._buffered_program_ids[head.program_id]
            drained.append(applied_head)
        if cid in self._applied:
            return DeliveryOutcome(STATUS_APPLIED, cid, seq, True, tuple(drained))
        return DeliveryOutcome(
            STATUS_BUFFERED,
            cid,
            seq,
            False,
            tuple(drained),
            reason=REASON_AWAITING_SEQUENCE,
        )

    def _conflict(self, message: CompletionMessage, reason: str) -> DeliveryOutcome:
        if len(self._conflicts) < MAX_RECORDED_CONFLICTS:
            self._conflicts.append(
                {
                    "completion_id": message.completion_id,
                    "sequence": message.sequence,
                    "program_id": message.program_id,
                    "payload_sha256": message.payload_sha256,
                    "reason": reason,
                }
            )
        return DeliveryOutcome(
            STATUS_CONFLICT,
            message.completion_id,
            message.sequence,
            False,
            reason=reason,
        )

    def _apply_locked(self, message: CompletionMessage, *, persist: bool) -> AppliedCompletion:
        assert message.sequence == self._next_sequence
        cost = message.budget_cost
        limit = self._budget_limit
        if limit is not None and self._budget_spent + cost > limit:
            charge = 0.0
            decision = _canonical(
                {
                    "program_id": message.program_id,
                    "admitted": False,
                    "reason": REASON_BUDGET_EXHAUSTED,
                    "budget_cost": cost,
                    "budget_spent": self._budget_spent,
                    "budget_limit": limit,
                }
            )
        else:
            charge = cost
            raw = self._target.admit(program_from_record(message.program))
            if not isinstance(raw, Mapping):
                raise TypeError("admit must return a mapping")
            decision = _canonical(dict(raw))
        decision_sha256 = canonical_sha256(decision)
        spent = self._budget_spent + charge
        chain = _chain(self._chain_sha256, message.payload_sha256, decision_sha256, charge)
        applied = AppliedCompletion(
            completion_id=message.completion_id,
            sequence=message.sequence,
            payload_sha256=message.payload_sha256,
            decision=decision,
            decision_sha256=decision_sha256,
            budget_charge=charge,
            budget_spent=spent,
            chain_sha256=chain,
        )
        if persist and self._writer is not None:
            self._writer.append(
                _canonical(
                    {
                        "schema": ADMISSION_LEDGER_RECORD_SCHEMA,
                        "completion_id": message.completion_id,
                        "sequence": message.sequence,
                        "payload_sha256": message.payload_sha256,
                        "program": message.program,
                        "budget_cost": cost,
                        "budget_limit": limit,
                        "budget_charge": charge,
                        "budget_spent": spent,
                        "decision": decision,
                        "decision_sha256": decision_sha256,
                        "chain_sha256": chain,
                    }
                ),
                operation_id=_operation_id(message.completion_id),
            )
        self._applied[message.completion_id] = applied
        self._applied_order.append(applied)
        self._applied_program_ids.add(message.program_id)
        self._budget_spent = spent
        self._chain_sha256 = chain
        self._next_sequence += 1
        return applied

    # ------------------------------------------------------------------ digests

    @property
    def next_sequence(self) -> int:
        with self._lock:
            return self._next_sequence

    @property
    def budget_spent(self) -> float:
        with self._lock:
            return self._budget_spent

    def applied(self) -> tuple[AppliedCompletion, ...]:
        with self._lock:
            return tuple(self._applied_order)

    def admission_digest(self) -> str:
        """Chain digest over every applied payload, decision and charge."""

        with self._lock:
            return self._chain_sha256

    def archive_digest(self) -> str:
        """Digest of the target archive, or of the ordered decisions without one."""

        with self._lock:
            if self._target.archive_state is not None:
                return canonical_sha256(self._target.archive_state())
            return canonical_sha256(
                [
                    [item.sequence, item.completion_id, item.decision_sha256]
                    for item in self._applied_order
                ]
            )

    def budget_digest(self) -> str:
        """Digest of the budget limit, total spent and every per-completion charge."""

        with self._lock:
            return canonical_sha256(
                {
                    "budget_limit": self._budget_limit,
                    "budget_spent": self._budget_spent,
                    "charges": [
                        [item.sequence, item.completion_id, item.budget_charge]
                        for item in self._applied_order
                    ],
                }
            )

    def snapshot(self) -> dict[str, Any]:
        """Telemetry. Delivery counters depend on the transport, digests do not."""

        archive = self.archive_digest()
        budget = self.budget_digest()
        with self._lock:
            return {
                "schema": ADMISSION_REDUCER_SCHEMA,
                "delivery_semantics": DELIVERY_SEMANTICS,
                "execution_model": "local_single_owner",
                "distributed": False,
                "ledger": self._ledger_path is not None,
                "failed": self._failure is not None,
                "next_sequence": self._next_sequence,
                "applied_count": len(self._applied_order),
                "replayed_count": self._replayed,
                "buffered_sequences": sorted(self._buffer),
                "buffer_window": self._buffer_window,
                "delivery_counts": dict(self._delivery_counts),
                "conflicts": [dict(item) for item in self._conflicts],
                "budget_limit": self._budget_limit,
                "budget_spent": self._budget_spent,
                "admission_digest": self._chain_sha256,
                "archive_digest": archive,
                "budget_digest": budget,
            }
