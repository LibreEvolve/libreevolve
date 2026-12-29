"""Versioned local primitives for expensive evaluation budgets.

This module deliberately does not start workers, launch evaluators, or persist
JSONL.  It owns the state machine that a later evaluator/controller adapter can
use for reservations, leases, settlement, and resumable snapshots.  The
existing :class:`~libreevolve.core.budget.RunBudget` remains the synchronous
fallback; an instance of ``ComputeBudget`` is optional until the integration
phases add configuration and runtime dispatch.

:class:`EvaluatorResourceBudget` is the evaluator-facing adapter: it performs
pre-spawn allocation checks for per-attempt elapsed/CPU/memory caps,
concurrent CPU/memory/GPU reservations, and cumulative compute-, CPU- and
GPU-hour budgets, and records one accounting evidence record per attempt.
It still spawns nothing itself; the evaluator applies the returned limits.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from functools import wraps
import heapq
import math
import os
from pathlib import Path
import platform
import re
import time
from typing import Any
import uuid


COMPUTE_BUDGET_SCHEMA = "libreevolve.compute_budget.v1"
COMPUTE_BUDGET_LIMITS_SCHEMA = "libreevolve.compute_budget_limits.v1"
COMPUTE_BUDGET_EVENT_SCHEMA = "libreevolve.compute_budget_event.v1"

ACTIVE_LEASE_STATES = frozenset({"queued", "running", "checkpointed"})
# An expired worker may still be running outside the controller's view.  Keep
# its reservation until reconcile receives the worker's final accounting.
RESERVATION_LEASE_STATES = ACTIVE_LEASE_STATES | {"expired"}
TERMINAL_LEASE_STATES = frozenset(
    {"completed", "failed", "cancelled", "expired", "reconciled"}
)
LEASE_STATES = ACTIVE_LEASE_STATES | TERMINAL_LEASE_STATES
EVENT_KINDS = frozenset(
    {
        "lease_reserved",
        "lease_started",
        "lease_checkpointed",
        "lease_resumed",
        "lease_expired",
        "lease_settled",
        "lease_reconciled",
    }
)
TERMINAL_SETTLEMENT_STATES = frozenset({"completed", "failed", "cancelled"})
ACCOUNTED_LEASE_STATES = TERMINAL_SETTLEMENT_STATES | {"reconciled"}
_SAFE_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


class ComputeBudgetError(ValueError):
    """Base error for invalid compute-budget operations."""


class ComputeBudgetLimitExceeded(ComputeBudgetError):
    """Raised before a new reservation would exceed a limit."""


class ComputeBudgetStateError(ComputeBudgetError):
    """Raised when a lease transition is not valid for its current state."""


class ComputeBudgetSnapshotError(ComputeBudgetError):
    """Raised when a compute-budget snapshot is not strictly restorable."""


_MISSING = object()


def _copy_lease_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Copy one internal lease record without traversing budget history."""

    copied = dict(record)
    for field_name in ("resources", "spend_reserved", "settled_spend"):
        copied[field_name] = dict(record[field_name])
    return copied


def _copy_candidate_total(total: "_CandidateTotal") -> "_CandidateTotal":
    """Copy one mutable candidate total for a rollback journal."""

    return _CandidateTotal(
        compute_hours=total.compute_hours,
        spend=total.spend,
        evaluations=total.evaluations,
        max_mutation_chain_depth=total.max_mutation_chain_depth,
        shard_identities=set(total.shard_identities),
    )


class _MutationJournal:
    """Copy-on-write rollback state for one public budget mutation.

    The journal intentionally stores no copy of the event history.  Events are
    append-only during a mutation, so their original length is sufficient to
    remove all events emitted by a failed operation.  Lease and candidate
    records are copied lazily immediately before their first mutation.
    """

    def __init__(self, budget: "ComputeBudget") -> None:
        self._consumed_compute_hours = budget._consumed_compute_hours
        self._consumed_spend = budget._consumed_spend
        self._evaluations = budget._evaluations
        self._expiry_index_visits = budget._expiry_index_visits
        self._event_count = len(budget._events)
        self._leases: dict[str, dict[str, Any] | object] = {}
        self._candidate_totals: dict[str, _CandidateTotal | object] = {}
        self._expiry_heap_operations: list[
            tuple[str, tuple[float, str]]
        ] = []

    def touch_lease(self, budget: "ComputeBudget", lease_id: str) -> None:
        if lease_id in self._leases:
            return
        record = budget._leases.get(lease_id, _MISSING)
        self._leases[lease_id] = (
            _MISSING if record is _MISSING else _copy_lease_record(record)
        )

    def touch_candidate(self, budget: "ComputeBudget", candidate_id: str) -> None:
        if candidate_id in self._candidate_totals:
            return
        total = budget._candidate_totals.get(candidate_id, _MISSING)
        self._candidate_totals[candidate_id] = (
            _MISSING
            if total is _MISSING
            else _copy_candidate_total(total)
        )

    def expiry_pushed(self, entry: tuple[float, str]) -> None:
        self._expiry_heap_operations.append(("push", entry))

    def expiry_popped(self, entry: tuple[float, str]) -> None:
        self._expiry_heap_operations.append(("pop", entry))

    def rollback(self, budget: "ComputeBudget") -> None:
        budget._consumed_compute_hours = self._consumed_compute_hours
        budget._consumed_spend = self._consumed_spend
        budget._evaluations = self._evaluations
        budget._expiry_index_visits = self._expiry_index_visits
        for lease_id, record in self._leases.items():
            if record is _MISSING:
                budget._leases.pop(lease_id, None)
            else:
                budget._leases[lease_id] = record
        for candidate_id, total in self._candidate_totals.items():
            if total is _MISSING:
                budget._candidate_totals.pop(candidate_id, None)
            else:
                budget._candidate_totals[candidate_id] = total
        for operation, entry in reversed(self._expiry_heap_operations):
            if operation == "push":
                try:
                    budget._expiry_heap.remove(entry)
                except ValueError:
                    pass
            else:
                budget._expiry_heap.append(entry)
        if self._expiry_heap_operations:
            heapq.heapify(budget._expiry_heap)
            budget._expiry_positions = {
                lease_id: index
                for index, (_, lease_id) in enumerate(budget._expiry_heap)
            }
        del budget._events[self._event_count :]


def _atomic_mutation(method):
    """Rollback in-memory budget state when a public mutation fails."""

    @wraps(method)
    def wrapped(self, *args, **kwargs):
        # Public mutators are currently not nested, but reusing an enclosing
        # journal keeps the decorator safe if an adapter composes operations.
        if self._mutation_journal is not None:
            return method(self, *args, **kwargs)
        journal = _MutationJournal(self)
        self._mutation_journal = journal
        try:
            return method(self, *args, **kwargs)
        except Exception:
            journal.rollback(self)
            raise
        finally:
            self._mutation_journal = None

    return wrapped


@dataclass(frozen=True)
class ResourceRequest:
    """Resources reserved for one evaluator worker lease."""

    cpu_cores: float = 0.0
    memory_gib: float = 0.0
    gpu_count: float = 0.0

    def __post_init__(self) -> None:
        _non_negative_number(self.cpu_cores, "resources.cpu_cores")
        _non_negative_number(self.memory_gib, "resources.memory_gib")
        _non_negative_number(self.gpu_count, "resources.gpu_count")

    def to_snapshot(self) -> dict[str, float]:
        return {
            "cpu_cores": float(self.cpu_cores),
            "memory_gib": float(self.memory_gib),
            "gpu_count": float(self.gpu_count),
        }

    @classmethod
    def from_snapshot(cls, value: object, *, field: str = "resources") -> "ResourceRequest":
        data = _mapping(value, field)
        _exact_keys(data, {"cpu_cores", "memory_gib", "gpu_count"}, field)
        return cls(
            cpu_cores=_non_negative_number(data["cpu_cores"], f"{field}.cpu_cores"),
            memory_gib=_non_negative_number(data["memory_gib"], f"{field}.memory_gib"),
            gpu_count=_non_negative_number(data["gpu_count"], f"{field}.gpu_count"),
        )


@dataclass(frozen=True)
class Spend:
    """Evaluator-feedback spend attributed to one candidate lease."""

    provider_attempts: int = 0
    tokens: int = 0
    cost_microusd: int = 0

    def __post_init__(self) -> None:
        _non_negative_int(self.provider_attempts, "spend.provider_attempts")
        _non_negative_int(self.tokens, "spend.tokens")
        _non_negative_int(self.cost_microusd, "spend.cost_microusd")

    def to_snapshot(self) -> dict[str, int]:
        return {
            "provider_attempts": self.provider_attempts,
            "tokens": self.tokens,
            "cost_microusd": self.cost_microusd,
        }

    @classmethod
    def from_snapshot(cls, value: object, *, field: str = "spend") -> "Spend":
        data = _mapping(value, field)
        _exact_keys(data, {"provider_attempts", "tokens", "cost_microusd"}, field)
        return cls(
            provider_attempts=_non_negative_int(
                data["provider_attempts"], f"{field}.provider_attempts"
            ),
            tokens=_non_negative_int(data["tokens"], f"{field}.tokens"),
            cost_microusd=_non_negative_int(
                data["cost_microusd"], f"{field}.cost_microusd"
            ),
        )


@dataclass(frozen=True)
class ComputeBudgetLimits:
    """Finite cooperative limits for compute, resources, and evaluator spend."""

    max_compute_hours: float | None = None
    max_candidate_compute_hours: float | None = None
    max_worker_leases: int | None = None
    max_cpu_cores: float | None = None
    max_memory_gib: float | None = None
    max_gpu_count: float | None = None
    max_provider_attempts: int | None = None
    max_tokens: int | None = None
    max_cost_microusd: int | None = None

    def __post_init__(self) -> None:
        _optional_non_negative_number(self.max_compute_hours, "max_compute_hours")
        _optional_non_negative_number(
            self.max_candidate_compute_hours,
            "max_candidate_compute_hours",
        )
        _optional_non_negative_int(self.max_worker_leases, "max_worker_leases")
        _optional_non_negative_number(self.max_cpu_cores, "max_cpu_cores")
        _optional_non_negative_number(self.max_memory_gib, "max_memory_gib")
        _optional_non_negative_number(self.max_gpu_count, "max_gpu_count")
        _optional_non_negative_int(self.max_provider_attempts, "max_provider_attempts")
        _optional_non_negative_int(self.max_tokens, "max_tokens")
        _optional_non_negative_int(self.max_cost_microusd, "max_cost_microusd")

    def to_snapshot(self) -> dict[str, Any]:
        return {
            "schema": COMPUTE_BUDGET_LIMITS_SCHEMA,
            "max_compute_hours": self.max_compute_hours,
            "max_candidate_compute_hours": self.max_candidate_compute_hours,
            "max_worker_leases": self.max_worker_leases,
            "max_cpu_cores": self.max_cpu_cores,
            "max_memory_gib": self.max_memory_gib,
            "max_gpu_count": self.max_gpu_count,
            "max_provider_attempts": self.max_provider_attempts,
            "max_tokens": self.max_tokens,
            "max_cost_microusd": self.max_cost_microusd,
        }

    @classmethod
    def from_snapshot(cls, value: object, *, field: str = "limits") -> "ComputeBudgetLimits":
        data = _mapping(value, field)
        required = {
            "schema",
            "max_compute_hours",
            "max_candidate_compute_hours",
            "max_worker_leases",
            "max_cpu_cores",
            "max_memory_gib",
            "max_gpu_count",
            "max_provider_attempts",
            "max_tokens",
            "max_cost_microusd",
        }
        _exact_keys(data, required, field)
        if data["schema"] != COMPUTE_BUDGET_LIMITS_SCHEMA:
            raise ComputeBudgetSnapshotError(f"{field}.schema is unsupported")
        return cls(
            max_compute_hours=_optional_number_field(
                data["max_compute_hours"], f"{field}.max_compute_hours"
            ),
            max_candidate_compute_hours=_optional_number_field(
                data["max_candidate_compute_hours"],
                f"{field}.max_candidate_compute_hours",
            ),
            max_worker_leases=_optional_int_field(
                data["max_worker_leases"], f"{field}.max_worker_leases"
            ),
            max_cpu_cores=_optional_number_field(
                data["max_cpu_cores"], f"{field}.max_cpu_cores"
            ),
            max_memory_gib=_optional_number_field(
                data["max_memory_gib"], f"{field}.max_memory_gib"
            ),
            max_gpu_count=_optional_number_field(
                data["max_gpu_count"], f"{field}.max_gpu_count"
            ),
            max_provider_attempts=_optional_int_field(
                data["max_provider_attempts"], f"{field}.max_provider_attempts"
            ),
            max_tokens=_optional_int_field(data["max_tokens"], f"{field}.max_tokens"),
            max_cost_microusd=_optional_int_field(
                data["max_cost_microusd"], f"{field}.max_cost_microusd"
            ),
        )


@dataclass
class _CandidateTotal:
    compute_hours: float = 0.0
    spend: Spend = field(default_factory=Spend)
    evaluations: int = 0
    max_mutation_chain_depth: int = 0
    shard_identities: set[str] = field(default_factory=set)

    def to_snapshot(self, candidate_id: str) -> dict[str, Any]:
        return {
            "candidate_id": candidate_id,
            "compute_hours": self.compute_hours,
            "spend": self.spend.to_snapshot(),
            "evaluations": self.evaluations,
            "max_mutation_chain_depth": self.max_mutation_chain_depth,
            "shard_identities": sorted(self.shard_identities),
        }


class ComputeBudget:
    """Reservation and settlement state for expensive evaluations.

    The object is intentionally an in-memory primitive.  Its strict
    snapshot is the handoff format for a later durable checkpoint/controller;
    no file or worker side effect is performed here.
    """

    def __init__(
        self,
        limits: ComputeBudgetLimits,
        *,
        budget_id: str = "default",
        clock: Callable[[], float] | None = None,
        clock_domain: str | None = None,
    ) -> None:
        if not isinstance(limits, ComputeBudgetLimits):
            raise TypeError("limits must be a ComputeBudgetLimits instance")
        self.limits = limits
        self.budget_id = _safe_label(budget_id, "budget_id")
        self._clock = clock or time.monotonic
        self._clock_source = "custom" if clock is not None else "system_monotonic"
        self._clock_domain = _safe_label(
            clock_domain or _default_clock_domain(), "clock_domain"
        )
        self._consumed_compute_hours = 0.0
        self._consumed_spend = Spend()
        self._evaluations = 0
        self._candidate_totals: dict[str, _CandidateTotal] = {}
        self._leases: dict[str, dict[str, Any]] = {}
        self._events: list[dict[str, Any]] = []
        self._expiry_heap: list[tuple[float, str]] = []
        self._expiry_positions: dict[str, int] = {}
        self._expiry_index_visits = 0
        self._mutation_journal: _MutationJournal | None = None

    @property
    def consumed_compute_hours(self) -> float:
        return self._consumed_compute_hours

    @property
    def consumed_spend(self) -> Spend:
        return self._consumed_spend

    @property
    def evaluations(self) -> int:
        return self._evaluations

    @property
    def clock_domain(self) -> str:
        """Return the explicit domain in which monotonic lease times live."""
        return self._clock_domain

    @property
    def active_lease_count(self) -> int:
        return sum(
            record["state"] in ACTIVE_LEASE_STATES for record in self._leases.values()
        )

    @property
    def reserved_lease_count(self) -> int:
        """Return leases whose worker reservation has not been reconciled."""
        return sum(
            record["state"] in RESERVATION_LEASE_STATES
            for record in self._leases.values()
        )

    @property
    def expiration_index_visits(self) -> int:
        """Return heap entries examined by the expiration index."""
        return self._expiry_index_visits

    @_atomic_mutation
    def reserve(
        self,
        candidate_id: str,
        compute_hours: float,
        *,
        resources: ResourceRequest | None = None,
        spend: Spend | None = None,
        mutation_chain_depth: int = 0,
        shard_index: int = 0,
        shard_count: int = 1,
        shard_seed: int | str | None = None,
        lease_seconds: float = 3600.0,
        lease_id: str | None = None,
        now: float | None = None,
    ) -> str:
        """Reserve budget and resources, creating a queued lease."""
        # Validate identity before even expiring existing leases. bool is an
        # int subclass, but is not a valid seed in the durable event contract.
        if shard_seed is not None and (
            isinstance(shard_seed, bool)
            or not isinstance(shard_seed, (int, str))
        ):
            raise ComputeBudgetError("shard_seed must be an integer, text, or null")
        self._expire_due(now=now)
        candidate_id = _safe_label(candidate_id, "candidate_id")
        compute_hours = _positive_or_zero_number(compute_hours, "compute_hours")
        resources = resources or ResourceRequest()
        spend = spend or Spend()
        if not isinstance(resources, ResourceRequest):
            raise TypeError("resources must be a ResourceRequest instance")
        if not isinstance(spend, Spend):
            raise TypeError("spend must be a Spend instance")
        mutation_chain_depth = _non_negative_int(
            mutation_chain_depth, "mutation_chain_depth"
        )
        shard_index = _non_negative_int(shard_index, "shard_index")
        shard_count = _positive_int(shard_count, "shard_count")
        if shard_index >= shard_count:
            raise ComputeBudgetError("shard_index must be less than shard_count")
        lease_seconds = _positive_number(lease_seconds, "lease_seconds")
        lease_id = _safe_label(lease_id or f"lease-{len(self._leases)}", "lease_id")
        if lease_id in self._leases:
            raise ComputeBudgetError(f"lease_id {lease_id!r} is already reserved")
        shard_identity = _shard_identity(
            candidate_id,
            shard_index,
            shard_count,
            shard_seed,
        )
        existing = self._candidate_totals.get(candidate_id)
        if existing and shard_identity in existing.shard_identities:
            raise ComputeBudgetError(
                f"candidate shard identity {shard_identity!r} is already settled"
            )
        if any(
            lease["candidate_id"] == candidate_id
            and lease["shard_identity"] == shard_identity
            and lease["state"] in RESERVATION_LEASE_STATES
            for lease in self._leases.values()
        ):
            raise ComputeBudgetError(
                f"candidate shard identity {shard_identity!r} is already active"
            )
        self._check_reservation(
            candidate_id,
            compute_hours,
            resources,
            spend,
        )
        timestamp = self._now(now)
        record = {
            "lease_id": lease_id,
            "candidate_id": candidate_id,
            "state": "queued",
            "compute_hours_reserved": compute_hours,
            "resources": resources.to_snapshot(),
            "spend_reserved": spend.to_snapshot(),
            "mutation_chain_depth": mutation_chain_depth,
            "shard_index": shard_index,
            "shard_count": shard_count,
            "shard_seed": shard_seed,
            "shard_identity": shard_identity,
            "created_at": timestamp,
            "updated_at": timestamp,
            "expires_at": timestamp + lease_seconds,
            "checkpoint_id": None,
            "settled_compute_hours": 0.0,
            "settled_spend": Spend().to_snapshot(),
            "terminal_reason": None,
        }
        if self._mutation_journal is not None:
            self._mutation_journal.touch_lease(self, lease_id)
        self._leases[lease_id] = record
        self._push_expiry(record)
        self._append_event(
            "lease_reserved",
            lease_id,
            candidate_id,
            timestamp,
            state="queued",
            compute_hours=compute_hours,
            resources=resources.to_snapshot(),
            spend=spend.to_snapshot(),
            mutation_chain_depth=mutation_chain_depth,
            shard_index=shard_index,
            shard_count=shard_count,
            shard_seed=shard_seed,
            shard_identity=shard_identity,
            expires_at=timestamp + lease_seconds,
        )
        return lease_id

    @_atomic_mutation
    def start(self, lease_id: str, *, now: float | None = None) -> None:
        self._expire_due(now=now)
        self._transition(lease_id, "running", now=now, expected={"queued"})

    @_atomic_mutation
    def checkpoint(
        self,
        lease_id: str,
        checkpoint_id: str,
        *,
        now: float | None = None,
    ) -> None:
        checkpoint_id = _checkpoint_label(checkpoint_id)
        self._expire_due(now=now)
        record = self._record(lease_id)
        if record["state"] != "running":
            raise ComputeBudgetStateError(
                f"lease {lease_id!r} cannot checkpoint from {record['state']!r}"
            )
        timestamp = self._now(now)
        if self._mutation_journal is not None:
            self._mutation_journal.touch_lease(self, lease_id)
        record["state"] = "checkpointed"
        record["checkpoint_id"] = checkpoint_id
        record["updated_at"] = timestamp
        self._append_event(
            "lease_checkpointed",
            lease_id,
            record["candidate_id"],
            timestamp,
            state="checkpointed",
            checkpoint_id=checkpoint_id,
        )

    @_atomic_mutation
    def resume(
        self,
        lease_id: str,
        *,
        lease_seconds: float = 3600.0,
        now: float | None = None,
    ) -> None:
        lease_seconds = _positive_number(lease_seconds, "lease_seconds")
        self._expire_due(now=now)
        record = self._record(lease_id)
        if record["state"] != "checkpointed":
            raise ComputeBudgetStateError(
                f"lease {lease_id!r} cannot resume from {record['state']!r}"
            )
        timestamp = self._now(now)
        if self._mutation_journal is not None:
            self._mutation_journal.touch_lease(self, lease_id)
        record["state"] = "running"
        record["updated_at"] = timestamp
        record["expires_at"] = timestamp + lease_seconds
        self._push_expiry(record)
        self._append_event(
            "lease_resumed",
            lease_id,
            record["candidate_id"],
            timestamp,
            state="running",
            expires_at=record["expires_at"],
        )

    @_atomic_mutation
    def expire(self, *, now: float | None = None) -> list[str]:
        """Mark overdue leases expired while retaining their reservations.

        The worker may still have incurred unknown cost after its lease timed
        out.  ``reconcile`` is the only transition that releases that
        reservation and records the final consumption.
        """
        return self._expire_due(now=now)

    @_atomic_mutation
    def settle(
        self,
        lease_id: str,
        *,
        status: str = "completed",
        compute_hours: float | None = None,
        spend: Spend | None = None,
        reason: str | None = None,
        now: float | None = None,
    ) -> None:
        """Settle an active lease and account actual compute/spend."""
        if status not in TERMINAL_SETTLEMENT_STATES:
            raise ComputeBudgetError(
                f"settlement status must be one of {sorted(TERMINAL_SETTLEMENT_STATES)}"
            )
        terminal_reason = _optional_reason(reason) or status
        if compute_hours is not None:
            compute_hours = _positive_or_zero_number(compute_hours, "compute_hours")
        if spend is not None and not isinstance(spend, Spend):
            raise TypeError("spend must be a Spend instance")
        self._expire_due(now=now)
        record = self._record(lease_id)
        if record["state"] not in ACTIVE_LEASE_STATES:
            raise ComputeBudgetStateError(
                f"lease {lease_id!r} cannot settle from {record['state']!r}"
            )
        actual_compute = (
            record["compute_hours_reserved"]
            if compute_hours is None
            else compute_hours
        )
        actual_spend = Spend.from_snapshot(record["spend_reserved"])
        if spend is not None:
            actual_spend = spend
        timestamp = self._now(now)
        self._account_candidate(
            record,
            compute_hours=actual_compute,
            spend=actual_spend,
        )
        self._remove_expiry(lease_id)
        record["state"] = status
        record["updated_at"] = timestamp
        record["settled_compute_hours"] = actual_compute
        record["settled_spend"] = actual_spend.to_snapshot()
        record["terminal_reason"] = terminal_reason
        self._append_event(
            "lease_settled",
            lease_id,
            record["candidate_id"],
            timestamp,
            state=status,
            compute_hours=actual_compute,
            spend=actual_spend.to_snapshot(),
            terminal_reason=terminal_reason,
        )

    @_atomic_mutation
    def reconcile(
        self,
        lease_id: str,
        *,
        compute_hours: float = 0.0,
        spend: Spend | None = None,
        reason: str = "lease_expired",
        now: float | None = None,
    ) -> None:
        """Account an expired lease and mark its cleanup reconciled."""
        terminal_reason = _optional_reason(reason) or "lease_expired"
        compute_hours = _positive_or_zero_number(compute_hours, "compute_hours")
        if spend is not None and not isinstance(spend, Spend):
            raise TypeError("spend must be a Spend instance")
        timestamp = self._now(now)
        record = self._record(lease_id)
        actual_spend = spend or Spend()
        if record["state"] == "reconciled":
            if (
                record["settled_compute_hours"] != compute_hours
                or record["settled_spend"] != actual_spend.to_snapshot()
                or record["terminal_reason"] != terminal_reason
            ):
                raise ComputeBudgetStateError(
                    f"lease {lease_id!r} reconciliation conflicts with its final payload"
                )
            return
        if record["state"] != "expired":
            raise ComputeBudgetStateError(
                f"lease {lease_id!r} cannot reconcile from {record['state']!r}"
            )
        actual_compute = compute_hours
        self._account_candidate(
            record,
            compute_hours=actual_compute,
            spend=actual_spend,
        )
        record["state"] = "reconciled"
        record["updated_at"] = timestamp
        record["settled_compute_hours"] = actual_compute
        record["settled_spend"] = actual_spend.to_snapshot()
        record["terminal_reason"] = terminal_reason
        self._append_event(
            "lease_reconciled",
            lease_id,
            record["candidate_id"],
            timestamp,
            state="reconciled",
            compute_hours=actual_compute,
            spend=actual_spend.to_snapshot(),
            terminal_reason=terminal_reason,
        )

    def lease(self, lease_id: str) -> dict[str, Any]:
        return deepcopy(self._record(lease_id))

    def snapshot(self) -> dict[str, Any]:
        self.validate()
        active = [
            record
            for record in self._leases.values()
            if record["state"] in RESERVATION_LEASE_STATES
        ]
        reserved = {
            "compute_hours": sum(record["compute_hours_reserved"] for record in active),
            "resources": {
                key: sum(record["resources"][key] for record in active)
                for key in ("cpu_cores", "memory_gib", "gpu_count")
            },
            "spend": _sum_spend(
                Spend.from_snapshot(record["spend_reserved"]) for record in active
            ).to_snapshot(),
        }
        return {
            "schema": COMPUTE_BUDGET_SCHEMA,
            "budget_id": self.budget_id,
            "clock_domain": self._clock_domain,
            "clock_source": self._clock_source,
            "clock_reference": max(
                (event["at"] for event in self._events), default=0.0
            ),
            "limits": self.limits.to_snapshot(),
            "consumed": {
                "compute_hours": self._consumed_compute_hours,
                "spend": self._consumed_spend.to_snapshot(),
                "evaluations": self._evaluations,
            },
            "reserved": reserved,
            "candidate_totals": [
                total.to_snapshot(candidate_id)
                for candidate_id, total in sorted(self._candidate_totals.items())
            ],
            "leases": [deepcopy(self._leases[lease_id]) for lease_id in sorted(self._leases)],
            "events": deepcopy(self._events),
        }

    def validate(self) -> None:
        _validate_compute_budget_snapshot(self.snapshot_without_validation())

    def snapshot_without_validation(self) -> dict[str, Any]:
        """Build the snapshot without recursively invoking ``validate``."""
        active = [
            record
            for record in self._leases.values()
            if record["state"] in RESERVATION_LEASE_STATES
        ]
        reserved = {
            "compute_hours": sum(record["compute_hours_reserved"] for record in active),
            "resources": {
                key: sum(record["resources"][key] for record in active)
                for key in ("cpu_cores", "memory_gib", "gpu_count")
            },
            "spend": _sum_spend(
                Spend.from_snapshot(record["spend_reserved"]) for record in active
            ).to_snapshot(),
        }
        return {
            "schema": COMPUTE_BUDGET_SCHEMA,
            "budget_id": self.budget_id,
            "clock_domain": self._clock_domain,
            "clock_source": self._clock_source,
            "clock_reference": max(
                (event["at"] for event in self._events), default=0.0
            ),
            "limits": self.limits.to_snapshot(),
            "consumed": {
                "compute_hours": self._consumed_compute_hours,
                "spend": self._consumed_spend.to_snapshot(),
                "evaluations": self._evaluations,
            },
            "reserved": reserved,
            "candidate_totals": [
                total.to_snapshot(candidate_id)
                for candidate_id, total in sorted(self._candidate_totals.items())
            ],
            "leases": [deepcopy(self._leases[lease_id]) for lease_id in sorted(self._leases)],
            "events": deepcopy(self._events),
        }

    @classmethod
    def from_snapshot(
        cls,
        snapshot: object,
        *,
        expected_limits: ComputeBudgetLimits | None = None,
        expected_budget_id: str | None = None,
        clock: Callable[[], float] | None = None,
        expected_clock_domain: str | None = None,
    ) -> "ComputeBudget":
        validated = validate_compute_budget_snapshot(snapshot)
        limits = ComputeBudgetLimits.from_snapshot(validated["limits"])
        if expected_limits is not None and limits != expected_limits:
            raise ComputeBudgetSnapshotError("restored compute budget limits do not match")
        budget_id = validated["budget_id"]
        if expected_budget_id is not None and budget_id != expected_budget_id:
            raise ComputeBudgetSnapshotError("restored compute budget_id does not match")
        snapshot_domain = validated["clock_domain"]
        snapshot_source = validated["clock_source"]
        if expected_clock_domain is not None:
            expected_clock_domain = _safe_label(
                expected_clock_domain, "expected_clock_domain"
            )
            if expected_clock_domain != snapshot_domain:
                raise ComputeBudgetSnapshotError(
                    "restored compute budget clock domain does not match"
                )
        if snapshot_source == "custom" and (
            clock is None or expected_clock_domain is None
        ):
            raise ComputeBudgetSnapshotError(
                "custom-clock snapshots require clock and expected_clock_domain"
            )
        if snapshot_source == "system_monotonic":
            if clock is not None:
                raise ComputeBudgetSnapshotError(
                    "system-clock snapshots cannot restore with a custom clock"
                )
            if _default_clock_domain() != snapshot_domain:
                raise ComputeBudgetSnapshotError(
                    "restored compute budget clock domain is incompatible"
                )
        result = cls(
            limits,
            budget_id=budget_id,
            clock=clock,
            clock_domain=snapshot_domain,
        )
        consumed = validated["consumed"]
        result._consumed_compute_hours = consumed["compute_hours"]
        result._consumed_spend = Spend.from_snapshot(consumed["spend"])
        result._evaluations = consumed["evaluations"]
        for item in validated["candidate_totals"]:
            result._candidate_totals[item["candidate_id"]] = _CandidateTotal(
                compute_hours=item["compute_hours"],
                spend=Spend.from_snapshot(item["spend"]),
                evaluations=item["evaluations"],
                max_mutation_chain_depth=item["max_mutation_chain_depth"],
                shard_identities=set(item["shard_identities"]),
            )
        result._leases = {
            item["lease_id"]: deepcopy(item) for item in validated["leases"]
        }
        result._events = deepcopy(validated["events"])
        result._rebuild_expiry_index()
        if result._now(None) < validated["clock_reference"]:
            raise ComputeBudgetSnapshotError(
                "restored compute budget clock moved backwards"
            )
        # Resolve leases that are already past their deadline in a compatible
        # clock domain immediately.  Their reservations remain until
        # reconcile, so restore never silently reopens stale capacity.
        if any(
            lease["state"] in RESERVATION_LEASE_STATES
            for lease in validated["leases"]
        ):
            result._expire_due(now=None)
        result.validate()
        return result

    def _record(self, lease_id: str) -> dict[str, Any]:
        lease_id = _safe_label(lease_id, "lease_id")
        try:
            return self._leases[lease_id]
        except KeyError as exc:
            raise ComputeBudgetStateError(f"unknown lease_id {lease_id!r}") from exc

    def _push_expiry(self, record: Mapping[str, Any]) -> None:
        entry = (record["expires_at"], record["lease_id"])
        # Replace the old deadline rather than retaining a renewal tombstone.
        self._remove_expiry(entry[1])
        index = len(self._expiry_heap)
        self._expiry_heap.append(entry)
        self._expiry_positions[entry[1]] = index
        self._sift_expiry_up(index)
        if self._mutation_journal is not None:
            self._mutation_journal.expiry_pushed(entry)

    def _swap_expiry(self, left: int, right: int) -> None:
        heap = self._expiry_heap
        heap[left], heap[right] = heap[right], heap[left]
        self._expiry_positions[heap[left][1]] = left
        self._expiry_positions[heap[right][1]] = right

    def _sift_expiry_up(self, index: int) -> int:
        while index:
            parent = (index - 1) // 2
            if self._expiry_heap[parent] <= self._expiry_heap[index]:
                break
            self._swap_expiry(parent, index)
            index = parent
        return index

    def _sift_expiry_down(self, index: int) -> None:
        heap = self._expiry_heap
        while 2 * index + 1 < len(heap):
            child = 2 * index + 1
            if child + 1 < len(heap) and heap[child + 1] < heap[child]:
                child += 1
            if heap[index] <= heap[child]:
                break
            self._swap_expiry(index, child)
            index = child

    def _remove_expiry(self, lease_id: str) -> tuple[float, str] | None:
        index = self._expiry_positions.pop(lease_id, None)
        if index is None:
            return None
        entry = self._expiry_heap[index]
        last = self._expiry_heap.pop()
        if index < len(self._expiry_heap):
            self._expiry_heap[index] = last
            self._expiry_positions[last[1]] = index
            self._sift_expiry_down(self._sift_expiry_up(index))
        if self._mutation_journal is not None:
            self._mutation_journal.expiry_popped(entry)
        return entry

    def _rebuild_expiry_index(self) -> None:
        self._expiry_heap = [
            (record["expires_at"], lease_id)
            for lease_id, record in self._leases.items()
            if record["state"] in ACTIVE_LEASE_STATES
        ]
        heapq.heapify(self._expiry_heap)
        self._expiry_positions = {
            lease_id: index
            for index, (_, lease_id) in enumerate(self._expiry_heap)
        }

    def _now(self, now: float | None) -> float:
        timestamp = _non_negative_number(
            self._clock() if now is None else now, "now"
        )
        if self._events and timestamp < self._events[-1]["at"]:
            raise ComputeBudgetStateError("operation timestamp moved backwards")
        return timestamp

    def _transition(
        self,
        lease_id: str,
        state: str,
        *,
        now: float | None,
        expected: set[str],
    ) -> None:
        self._expire_due(now=now)
        record = self._record(lease_id)
        if record["state"] not in expected:
            raise ComputeBudgetStateError(
                f"lease {lease_id!r} cannot transition from {record['state']!r}"
            )
        timestamp = self._now(now)
        if self._mutation_journal is not None:
            self._mutation_journal.touch_lease(self, lease_id)
        record["state"] = state
        record["updated_at"] = timestamp
        kind = "lease_started" if state == "running" else "lease_resumed"
        self._append_event(
            kind,
            lease_id,
            record["candidate_id"],
            timestamp,
            state=state,
        )

    def _expire_due(self, *, now: float | None) -> list[str]:
        timestamp = self._now(now)
        due_lease_ids: set[str] = set()
        while self._expiry_heap and self._expiry_heap[0][0] <= timestamp:
            entry = self._remove_expiry(self._expiry_heap[0][1])
            if entry is None:
                raise ComputeBudgetStateError("expiry index is inconsistent")
            expires_at, lease_id = entry
            self._expiry_index_visits += 1
            record = self._leases.get(lease_id)
            if (
                record is not None
                and record["state"] in ACTIVE_LEASE_STATES
                and record["expires_at"] == expires_at
            ):
                due_lease_ids.add(lease_id)

        expired = []
        # The previous implementation traversed leases in sorted ID order.
        # Sort the small due set to retain that event order independently of
        # expiration deadlines and heap layout.
        for lease_id in sorted(due_lease_ids):
            record = self._leases[lease_id]
            if record["state"] not in ACTIVE_LEASE_STATES:
                continue
            if self._mutation_journal is not None:
                self._mutation_journal.touch_lease(self, lease_id)
            record["state"] = "expired"
            record["updated_at"] = timestamp
            record["terminal_reason"] = "lease_expired"
            self._append_event(
                "lease_expired",
                lease_id,
                record["candidate_id"],
                timestamp,
                state="expired",
            )
            expired.append(lease_id)
        return expired

    def _append_event(
        self,
        kind: str,
        lease_id: str,
        candidate_id: str,
        timestamp: float,
        *,
        state: str,
        **details: Any,
    ) -> None:
        event = {
            "schema": COMPUTE_BUDGET_EVENT_SCHEMA,
            "sequence": len(self._events),
            "kind": kind,
            "lease_id": lease_id,
            "candidate_id": candidate_id,
            "state": state,
            "at": timestamp,
        }
        event.update(details)
        self._events.append(event)

    def _check_reservation(
        self,
        candidate_id: str,
        compute_hours: float,
        resources: ResourceRequest,
        spend: Spend,
    ) -> None:
        active = [
            record
            for record in self._leases.values()
            if record["state"] in RESERVATION_LEASE_STATES
        ]
        if (
            self.limits.max_worker_leases is not None
            and len(active) >= self.limits.max_worker_leases
        ):
            raise ComputeBudgetLimitExceeded("max_worker_leases")
        reserved_compute = sum(record["compute_hours_reserved"] for record in active)
        self._check_compute_limit(
            self._consumed_compute_hours + reserved_compute + compute_hours,
            self.limits.max_compute_hours,
            "max_compute_hours",
        )
        candidate = self._candidate_totals.get(candidate_id)
        candidate_compute = candidate.compute_hours if candidate else 0.0
        candidate_reserved = sum(
            record["compute_hours_reserved"]
            for record in active
            if record["candidate_id"] == candidate_id
        )
        self._check_compute_limit(
            candidate_compute + candidate_reserved + compute_hours,
            self.limits.max_candidate_compute_hours,
            "max_candidate_compute_hours",
        )
        reserved_resources = {
            key: sum(record["resources"][key] for record in active)
            for key in ("cpu_cores", "memory_gib", "gpu_count")
        }
        for key, requested, limit_name in (
            ("cpu_cores", resources.cpu_cores, "max_cpu_cores"),
            ("memory_gib", resources.memory_gib, "max_memory_gib"),
            ("gpu_count", resources.gpu_count, "max_gpu_count"),
        ):
            self._check_compute_limit(
                reserved_resources[key] + requested,
                getattr(self.limits, limit_name),
                limit_name,
            )
        reserved_spend = _sum_spend(
            Spend.from_snapshot(record["spend_reserved"]) for record in active
        )
        self._check_spend_limit(
            _add_spend(self._consumed_spend, reserved_spend, spend),
        )

    def _check_compute_limit(
        self,
        value: float,
        limit: float | None,
        name: str,
    ) -> None:
        if limit is not None and value > limit + 1e-12:
            raise ComputeBudgetLimitExceeded(name)

    def _check_spend_limit(self, spend: Spend) -> None:
        for value, limit, name in (
            (spend.provider_attempts, self.limits.max_provider_attempts, "max_provider_attempts"),
            (spend.tokens, self.limits.max_tokens, "max_tokens"),
            (spend.cost_microusd, self.limits.max_cost_microusd, "max_cost_microusd"),
        ):
            if limit is not None and value > limit:
                raise ComputeBudgetLimitExceeded(name)

    def _account_candidate(
        self,
        record: Mapping[str, Any],
        *,
        compute_hours: float,
        spend: Spend,
    ) -> None:
        candidate_id = record["candidate_id"]
        if self._mutation_journal is not None:
            self._mutation_journal.touch_lease(self, record["lease_id"])
            self._mutation_journal.touch_candidate(self, candidate_id)
        total = self._candidate_totals.setdefault(candidate_id, _CandidateTotal())
        total.compute_hours += compute_hours
        total.spend = _add_spend(total.spend, Spend(), spend)
        total.evaluations += 1
        total.max_mutation_chain_depth = max(
            total.max_mutation_chain_depth,
            record["mutation_chain_depth"],
        )
        total.shard_identities.add(record["shard_identity"])
        self._consumed_compute_hours += compute_hours
        self._consumed_spend = _add_spend(self._consumed_spend, Spend(), spend)
        self._evaluations += 1


def validate_compute_budget_snapshot(snapshot: object) -> dict[str, Any]:
    """Strictly validate and defensively copy a compute-budget snapshot."""
    try:
        return _validate_compute_budget_snapshot(snapshot)
    except ComputeBudgetSnapshotError:
        raise
    except ComputeBudgetError as exc:
        # The lower-level value constructors are also used for live operations
        # and report ComputeBudgetError. At this boundary the same invalid
        # value came from persisted data, so expose the snapshot-specific type.
        raise ComputeBudgetSnapshotError(str(exc)) from exc


def _validate_compute_budget_snapshot(snapshot: object) -> dict[str, Any]:
    data = _mapping(snapshot, "compute budget snapshot")
    required = {
        "schema",
        "budget_id",
        "clock_domain",
        "clock_source",
        "clock_reference",
        "limits",
        "consumed",
        "reserved",
        "candidate_totals",
        "leases",
        "events",
    }
    _exact_keys(data, required, "compute budget snapshot")
    if data["schema"] != COMPUTE_BUDGET_SCHEMA:
        raise ComputeBudgetSnapshotError("compute budget snapshot schema is unsupported")
    _safe_label(data["budget_id"], "compute budget snapshot.budget_id")
    clock_domain = _safe_label(
        data["clock_domain"], "compute budget snapshot.clock_domain"
    )
    clock_source = data["clock_source"]
    if not isinstance(clock_source, str) or clock_source not in {
        "system_monotonic",
        "custom",
    }:
        raise ComputeBudgetSnapshotError(
            "compute budget snapshot.clock_source is unsupported"
        )
    clock_reference = _non_negative_number(
        data["clock_reference"], "compute budget snapshot.clock_reference"
    )
    limits = ComputeBudgetLimits.from_snapshot(
        data["limits"], field="compute budget snapshot.limits"
    )
    consumed = _validate_consumed(data["consumed"])
    reserved = _validate_reserved(data["reserved"])
    candidates = _validate_candidates(data["candidate_totals"])
    leases = _validate_leases(data["leases"])
    events = _validate_events(data["events"])
    expected_clock_reference = max(
        (event["at"] for event in events), default=0.0
    )
    if not math.isclose(
        clock_reference, expected_clock_reference, rel_tol=0.0, abs_tol=1e-12
    ):
        raise ComputeBudgetSnapshotError(
            "compute budget snapshot.clock_reference does not match events"
        )
    _validate_event_lifecycle(events, leases)
    _validate_reservation_history(events, limits)
    _validate_totals(consumed, reserved, candidates, leases, limits)
    result = deepcopy(data)
    # Parsed values are intentionally used to ensure booleans and non-canonical
    # numbers cannot survive validation under a different Python type.
    result["limits"] = limits.to_snapshot()
    result["clock_domain"] = clock_domain
    result["clock_source"] = clock_source
    result["clock_reference"] = clock_reference
    result["consumed"] = consumed
    result["reserved"] = reserved
    result["candidate_totals"] = candidates
    result["leases"] = leases
    result["events"] = events
    return result


def _validate_consumed(value: object) -> dict[str, Any]:
    data = _mapping(value, "compute budget snapshot.consumed")
    _exact_keys(data, {"compute_hours", "spend", "evaluations"}, "consumed")
    return {
        "compute_hours": _non_negative_number(data["compute_hours"], "consumed.compute_hours"),
        "spend": Spend.from_snapshot(data["spend"], field="consumed.spend").to_snapshot(),
        "evaluations": _non_negative_int(data["evaluations"], "consumed.evaluations"),
    }


def _validate_reserved(value: object) -> dict[str, Any]:
    data = _mapping(value, "compute budget snapshot.reserved")
    _exact_keys(data, {"compute_hours", "resources", "spend"}, "reserved")
    return {
        "compute_hours": _non_negative_number(data["compute_hours"], "reserved.compute_hours"),
        "resources": ResourceRequest.from_snapshot(
            data["resources"], field="reserved.resources"
        ).to_snapshot(),
        "spend": Spend.from_snapshot(data["spend"], field="reserved.spend").to_snapshot(),
    }


def _validate_candidates(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ComputeBudgetSnapshotError("candidate_totals must be a list")
    output = []
    seen = set()
    for index, raw in enumerate(value):
        data = _mapping(raw, f"candidate_totals[{index}]")
        required = {
            "candidate_id",
            "compute_hours",
            "spend",
            "evaluations",
            "max_mutation_chain_depth",
            "shard_identities",
        }
        _exact_keys(data, required, f"candidate_totals[{index}]")
        candidate_id = _safe_label(data["candidate_id"], f"candidate_totals[{index}].candidate_id")
        if candidate_id in seen:
            raise ComputeBudgetSnapshotError(f"duplicate candidate_id {candidate_id!r}")
        seen.add(candidate_id)
        identities = data["shard_identities"]
        if not isinstance(identities, list) or any(
            not isinstance(identity, str) or not identity for identity in identities
        ):
            raise ComputeBudgetSnapshotError(
                f"candidate_totals[{index}].shard_identities must be non-empty text list"
            )
        if identities != sorted(set(identities)):
            raise ComputeBudgetSnapshotError(
                f"candidate_totals[{index}].shard_identities must be sorted and unique"
            )
        output.append(
            {
                "candidate_id": candidate_id,
                "compute_hours": _non_negative_number(
                    data["compute_hours"], f"candidate_totals[{index}].compute_hours"
                ),
                "spend": Spend.from_snapshot(
                    data["spend"], field=f"candidate_totals[{index}].spend"
                ).to_snapshot(),
                "evaluations": _non_negative_int(
                    data["evaluations"], f"candidate_totals[{index}].evaluations"
                ),
                "max_mutation_chain_depth": _non_negative_int(
                    data["max_mutation_chain_depth"],
                    f"candidate_totals[{index}].max_mutation_chain_depth",
                ),
                "shard_identities": list(identities),
            }
        )
    return output


def _validate_leases(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ComputeBudgetSnapshotError("leases must be a list")
    output = []
    seen = set()
    required = {
        "lease_id",
        "candidate_id",
        "state",
        "compute_hours_reserved",
        "resources",
        "spend_reserved",
        "mutation_chain_depth",
        "shard_index",
        "shard_count",
        "shard_seed",
        "shard_identity",
        "created_at",
        "updated_at",
        "expires_at",
        "checkpoint_id",
        "settled_compute_hours",
        "settled_spend",
        "terminal_reason",
    }
    for index, raw in enumerate(value):
        data = _mapping(raw, f"leases[{index}]")
        _exact_keys(data, required, f"leases[{index}]")
        lease_id = _safe_label(data["lease_id"], f"leases[{index}].lease_id")
        if lease_id in seen:
            raise ComputeBudgetSnapshotError(f"duplicate lease_id {lease_id!r}")
        seen.add(lease_id)
        candidate_id = _safe_label(data["candidate_id"], f"leases[{index}].candidate_id")
        state = data["state"]
        if not isinstance(state, str) or state not in LEASE_STATES:
            raise ComputeBudgetSnapshotError(f"leases[{index}].state is unsupported")
        shard_count = _positive_int(data["shard_count"], f"leases[{index}].shard_count")
        shard_index = _non_negative_int(data["shard_index"], f"leases[{index}].shard_index")
        if shard_index >= shard_count:
            raise ComputeBudgetSnapshotError(
                f"leases[{index}].shard_index must be less than shard_count"
            )
        shard_seed = data["shard_seed"]
        if shard_seed is not None and (
            isinstance(shard_seed, bool)
            or not isinstance(shard_seed, (int, str))
        ):
            raise ComputeBudgetSnapshotError(f"leases[{index}].shard_seed is invalid")
        # Identity construction converts these values to decimal text, which can
        # fail for integers exceeding Python's configured digit limit.
        for name, value in (
            ("shard_index", shard_index),
            ("shard_count", shard_count),
            ("shard_seed", shard_seed),
        ):
            if isinstance(value, int):
                try:
                    str(value)
                except ValueError as exc:
                    raise ComputeBudgetSnapshotError(
                        f"leases[{index}].{name} is too large to form a shard identity"
                    ) from exc
        shard_identity = _shard_identity(candidate_id, shard_index, shard_count, shard_seed)
        if data["shard_identity"] != shard_identity:
            raise ComputeBudgetSnapshotError(f"leases[{index}].shard_identity is inconsistent")
        checkpoint_id = data["checkpoint_id"]
        if checkpoint_id is not None:
            checkpoint_id = _checkpoint_label(checkpoint_id)
        terminal_reason = data["terminal_reason"]
        if terminal_reason is not None:
            terminal_reason = _optional_reason(terminal_reason)
        created_at = _non_negative_number(
            data["created_at"], f"leases[{index}].created_at"
        )
        updated_at = _non_negative_number(
            data["updated_at"], f"leases[{index}].updated_at"
        )
        expires_at = _non_negative_number(
            data["expires_at"], f"leases[{index}].expires_at"
        )
        if updated_at < created_at or expires_at < created_at:
            raise ComputeBudgetSnapshotError(
                f"leases[{index}] timestamps must be ordered"
            )
        settled_compute_hours = _non_negative_number(
            data["settled_compute_hours"],
            f"leases[{index}].settled_compute_hours",
        )
        settled_spend = Spend.from_snapshot(
            data["settled_spend"], field=f"leases[{index}].settled_spend"
        )
        if state in ACTIVE_LEASE_STATES and (
            settled_compute_hours != 0.0 or settled_spend != Spend()
        ):
            raise ComputeBudgetSnapshotError(
                f"leases[{index}] active state cannot have settled consumption"
            )
        if state == "checkpointed" and checkpoint_id is None:
            raise ComputeBudgetSnapshotError(
                f"leases[{index}] checkpointed state requires checkpoint_id"
            )
        if state in TERMINAL_LEASE_STATES and state != "expired" and terminal_reason is None:
            raise ComputeBudgetSnapshotError(
                f"leases[{index}] terminal state requires terminal_reason"
            )
        output.append(
            {
                "lease_id": lease_id,
                "candidate_id": candidate_id,
                "state": state,
                "compute_hours_reserved": _non_negative_number(
                    data["compute_hours_reserved"],
                    f"leases[{index}].compute_hours_reserved",
                ),
                "resources": ResourceRequest.from_snapshot(
                    data["resources"], field=f"leases[{index}].resources"
                ).to_snapshot(),
                "spend_reserved": Spend.from_snapshot(
                    data["spend_reserved"], field=f"leases[{index}].spend_reserved"
                ).to_snapshot(),
                "mutation_chain_depth": _non_negative_int(
                    data["mutation_chain_depth"],
                    f"leases[{index}].mutation_chain_depth",
                ),
                "shard_index": shard_index,
                "shard_count": shard_count,
                "shard_seed": shard_seed,
                "shard_identity": shard_identity,
                "created_at": created_at,
                "updated_at": updated_at,
                "expires_at": expires_at,
                "checkpoint_id": checkpoint_id,
                "settled_compute_hours": settled_compute_hours,
                "settled_spend": settled_spend.to_snapshot(),
                "terminal_reason": terminal_reason,
            }
        )
    return output


def _validate_events(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ComputeBudgetSnapshotError("events must be a list")
    output = []
    base = {"schema", "sequence", "kind", "lease_id", "candidate_id", "state", "at"}
    detail_fields = {
        "lease_reserved": {
            "compute_hours",
            "resources",
            "spend",
            "mutation_chain_depth",
            "shard_index",
            "shard_count",
            "shard_seed",
            "shard_identity",
            "expires_at",
        },
        "lease_started": set(),
        "lease_checkpointed": {"checkpoint_id"},
        "lease_resumed": {"expires_at"},
        "lease_expired": set(),
        "lease_settled": {"compute_hours", "spend", "terminal_reason"},
        "lease_reconciled": {"compute_hours", "spend", "terminal_reason"},
    }
    for index, raw in enumerate(value):
        data = _mapping(raw, f"events[{index}]")
        missing = base - set(data)
        if missing:
            raise ComputeBudgetSnapshotError(
                f"events[{index}] is missing fields: {sorted(missing)}"
            )
        if data["schema"] != COMPUTE_BUDGET_EVENT_SCHEMA:
            raise ComputeBudgetSnapshotError(f"events[{index}].schema is unsupported")
        if data["sequence"] != index:
            raise ComputeBudgetSnapshotError(
                "compute budget events must have contiguous sequence numbers"
            )
        kind = data["kind"]
        if not isinstance(kind, str) or kind not in EVENT_KINDS:
            raise ComputeBudgetSnapshotError(f"events[{index}].kind is unsupported")
        lease_id = _safe_label(data["lease_id"], f"events[{index}].lease_id")
        candidate_id = _safe_label(data["candidate_id"], f"events[{index}].candidate_id")
        state = data["state"]
        if not isinstance(state, str) or state not in LEASE_STATES:
            raise ComputeBudgetSnapshotError(f"events[{index}].state is unsupported")
        expected_details = detail_fields[kind]
        provided_details = set(data) - base
        missing_details = expected_details - provided_details
        unsupported_details = provided_details - expected_details
        if missing_details:
            raise ComputeBudgetSnapshotError(
                f"events[{index}] is missing fields: {sorted(missing_details)}"
            )
        if unsupported_details:
            raise ComputeBudgetSnapshotError(
                f"events[{index}] has unsupported fields: {sorted(unsupported_details)}"
            )
        event = {
            "schema": data["schema"],
            "sequence": index,
            "kind": kind,
            "lease_id": lease_id,
            "candidate_id": candidate_id,
            "state": state,
            "at": _non_negative_number(data["at"], f"events[{index}].at"),
        }
        if kind == "lease_reserved":
            event["compute_hours"] = _non_negative_number(
                data["compute_hours"], f"events[{index}].compute_hours"
            )
            event["resources"] = ResourceRequest.from_snapshot(
                data["resources"], field=f"events[{index}].resources"
            ).to_snapshot()
            event["spend"] = Spend.from_snapshot(
                data["spend"], field=f"events[{index}].spend"
            ).to_snapshot()
            event["mutation_chain_depth"] = _non_negative_int(
                data["mutation_chain_depth"],
                f"events[{index}].mutation_chain_depth",
            )
            event["shard_index"] = _non_negative_int(
                data["shard_index"], f"events[{index}].shard_index"
            )
            event["shard_count"] = _positive_int(
                data["shard_count"], f"events[{index}].shard_count"
            )
            if event["shard_index"] >= event["shard_count"]:
                raise ComputeBudgetSnapshotError(
                    f"events[{index}].shard_index must be less than shard_count"
                )
            shard_seed = data["shard_seed"]
            if shard_seed is not None and (
                isinstance(shard_seed, bool)
                or not isinstance(shard_seed, (int, str))
            ):
                raise ComputeBudgetSnapshotError(
                    f"events[{index}].shard_seed is invalid"
                )
            event["shard_seed"] = shard_seed
            shard_identity = data["shard_identity"]
            if not isinstance(shard_identity, str) or not shard_identity:
                raise ComputeBudgetSnapshotError(
                    f"events[{index}].shard_identity is invalid"
                )
            event["shard_identity"] = shard_identity
            event["expires_at"] = _non_negative_number(
                data["expires_at"], f"events[{index}].expires_at"
            )
            if event["expires_at"] <= event["at"]:
                raise ComputeBudgetSnapshotError(
                    f"events[{index}].expires_at must be after event timestamp"
                )
        elif kind == "lease_checkpointed":
            event["checkpoint_id"] = _checkpoint_label(data["checkpoint_id"])
        elif kind == "lease_resumed":
            event["expires_at"] = _non_negative_number(
                data["expires_at"], f"events[{index}].expires_at"
            )
            if event["expires_at"] <= event["at"]:
                raise ComputeBudgetSnapshotError(
                    f"events[{index}].expires_at must be after event timestamp"
                )
        elif kind in {"lease_settled", "lease_reconciled"}:
            event["compute_hours"] = _non_negative_number(
                data["compute_hours"], f"events[{index}].compute_hours"
            )
            event["spend"] = Spend.from_snapshot(
                data["spend"], field=f"events[{index}].spend"
            ).to_snapshot()
            terminal_reason = _optional_reason(data["terminal_reason"])
            if terminal_reason is None:
                raise ComputeBudgetSnapshotError(
                    f"events[{index}].terminal_reason is required"
                )
            event["terminal_reason"] = terminal_reason
        output.append(event)
    return output


def _validate_event_lifecycle(events: list[dict[str, Any]], leases: list[dict[str, Any]]) -> None:
    lease_by_id = {lease["lease_id"]: lease for lease in leases}
    replays: dict[str, dict[str, Any]] = {}
    previous_at = 0.0
    for event in events:
        lease_id = event["lease_id"]
        if lease_id not in lease_by_id:
            raise ComputeBudgetSnapshotError(f"event references unknown lease_id {lease_id!r}")
        if event["at"] < previous_at:
            raise ComputeBudgetSnapshotError("compute budget event timestamps must be monotonic")
        previous_at = event["at"]
        replay = replays.get(lease_id)
        prior = replay["state"] if replay is not None else None
        if event["kind"] == "lease_reserved":
            valid = prior is None and event["state"] == "queued"
            if valid:
                replay = {
                    "lease_id": lease_id,
                    "candidate_id": event["candidate_id"],
                    "state": "queued",
                    "compute_hours_reserved": event["compute_hours"],
                    "resources": event["resources"],
                    "spend_reserved": event["spend"],
                    "mutation_chain_depth": event["mutation_chain_depth"],
                    "shard_index": event["shard_index"],
                    "shard_count": event["shard_count"],
                    "shard_seed": event["shard_seed"],
                    "shard_identity": event["shard_identity"],
                    "created_at": event["at"],
                    "updated_at": event["at"],
                    "expires_at": event["expires_at"],
                    "checkpoint_id": None,
                    "settled_compute_hours": 0.0,
                    "settled_spend": Spend().to_snapshot(),
                    "terminal_reason": None,
                }
        elif event["kind"] == "lease_started":
            valid = prior == "queued" and event["state"] == "running"
        elif event["kind"] == "lease_checkpointed":
            valid = prior == "running" and event["state"] == "checkpointed"
        elif event["kind"] == "lease_resumed":
            valid = prior == "checkpointed" and event["state"] == "running"
        elif event["kind"] == "lease_expired":
            valid = prior in ACTIVE_LEASE_STATES and event["state"] == "expired"
        elif event["kind"] == "lease_settled":
            valid = (
                prior in ACTIVE_LEASE_STATES
                and event["state"] in TERMINAL_SETTLEMENT_STATES
            )
        else:
            valid = prior == "expired" and event["state"] == "reconciled"
        if not valid:
            raise ComputeBudgetSnapshotError(
                f"invalid lifecycle transition for {lease_id!r}: "
                f"{prior!r} -> {event['kind']} -> {event['state']!r}"
            )
        if replay is None:
            raise ComputeBudgetSnapshotError(
                f"event replay did not initialize lease {lease_id!r}"
            )
        if event["candidate_id"] != replay["candidate_id"]:
            raise ComputeBudgetSnapshotError(f"event candidate identity changed for {lease_id!r}")
        if event["kind"] in {
            "lease_started",
            "lease_checkpointed",
            "lease_resumed",
            "lease_settled",
        } and event["at"] >= replay["expires_at"]:
            raise ComputeBudgetSnapshotError(
                f"event {event['kind']} occurs after lease expiry"
            )
        if event["kind"] == "lease_expired" and event["at"] < replay["expires_at"]:
            raise ComputeBudgetSnapshotError(
                "lease_expired event occurs before lease expiry"
            )
        if event["kind"] != "lease_reserved":
            replay["state"] = event["state"]
            replay["updated_at"] = event["at"]
        if event["kind"] == "lease_checkpointed":
            replay["checkpoint_id"] = event["checkpoint_id"]
        elif event["kind"] == "lease_resumed":
            replay["expires_at"] = event["expires_at"]
        elif event["kind"] == "lease_expired":
            replay["terminal_reason"] = "lease_expired"
        elif event["kind"] in {"lease_settled", "lease_reconciled"}:
            replay["settled_compute_hours"] = event["compute_hours"]
            replay["settled_spend"] = event["spend"]
            replay["terminal_reason"] = event["terminal_reason"]
        replays[lease_id] = replay
    for lease in leases:
        replay = replays.get(lease["lease_id"])
        if replay is None or replay != lease:
            raise ComputeBudgetSnapshotError(
                f"lease {lease['lease_id']!r} does not match lifecycle events"
            )


def _validate_reservation_history(
    events: list[dict[str, Any]], limits: ComputeBudgetLimits
) -> None:
    """Replay admission decisions so reservation evidence cannot be forged."""
    leases: dict[str, dict[str, Any]] = {}
    settled_shards: set[str] = set()
    consumed_compute = 0.0
    consumed_spend = Spend()
    candidate_consumed: dict[str, float] = {}
    candidate_reserved: dict[str, float] = {}
    reserved_compute = 0.0
    reserved_resources = {key: 0.0 for key in ("cpu_cores", "memory_gib", "gpu_count")}
    reserved_spend = Spend()

    def active_records() -> list[dict[str, Any]]:
        return [
            lease
            for lease in leases.values()
            if lease["state"] in RESERVATION_LEASE_STATES
        ]

    def check_compute(value: float, limit: float | None, name: str) -> None:
        if limit is not None and value > limit + 1e-12:
            raise ComputeBudgetSnapshotError(
                f"reservation history exceeds {name}"
            )

    def check_spend(value: int, limit: int | None, name: str) -> None:
        if limit is not None and value > limit:
            raise ComputeBudgetSnapshotError(
                f"reservation history exceeds {name}"
            )

    for event in events:
        lease_id = event["lease_id"]
        kind = event["kind"]
        if kind == "lease_reserved":
            if lease_id in leases:
                raise ComputeBudgetSnapshotError(
                    f"reservation history repeats lease_id {lease_id!r}"
                )
            if event["shard_identity"] in settled_shards or any(
                lease["shard_identity"] == event["shard_identity"]
                for lease in active_records()
            ):
                raise ComputeBudgetSnapshotError(
                    f"reservation history repeats shard {event['shard_identity']!r}"
                )
            active = active_records()
            if limits.max_worker_leases is not None and len(active) >= limits.max_worker_leases:
                raise ComputeBudgetSnapshotError(
                    "reservation history exceeds max_worker_leases"
                )
            check_compute(
                consumed_compute + reserved_compute + event["compute_hours"],
                limits.max_compute_hours,
                "max_compute_hours",
            )
            candidate = event["candidate_id"]
            check_compute(
                candidate_consumed.get(candidate, 0.0)
                + candidate_reserved.get(candidate, 0.0)
                + event["compute_hours"],
                limits.max_candidate_compute_hours,
                "max_candidate_compute_hours",
            )
            for key, limit_name in (
                ("cpu_cores", "max_cpu_cores"),
                ("memory_gib", "max_memory_gib"),
                ("gpu_count", "max_gpu_count"),
            ):
                check_compute(
                    reserved_resources[key] + event["resources"][key],
                    getattr(limits, limit_name),
                    limit_name,
                )
            requested_spend = Spend.from_snapshot(event["spend"])
            projected_spend = _add_spend(consumed_spend, reserved_spend, requested_spend)
            for value, limit, name in (
                (projected_spend.provider_attempts, limits.max_provider_attempts, "max_provider_attempts"),
                (projected_spend.tokens, limits.max_tokens, "max_tokens"),
                (projected_spend.cost_microusd, limits.max_cost_microusd, "max_cost_microusd"),
            ):
                check_spend(value, limit, name)
            leases[lease_id] = {
                "candidate_id": candidate,
                "state": "queued",
                "compute_hours_reserved": event["compute_hours"],
                "resources": event["resources"],
                "spend_reserved": event["spend"],
                "shard_identity": event["shard_identity"],
            }
            reserved_compute += event["compute_hours"]
            candidate_reserved[candidate] = candidate_reserved.get(candidate, 0.0) + event["compute_hours"]
            for key in reserved_resources:
                reserved_resources[key] += event["resources"][key]
            reserved_spend = _add_spend(reserved_spend, requested_spend)
            continue

        lease = leases[lease_id]
        if kind == "lease_started":
            lease["state"] = "running"
        elif kind == "lease_checkpointed":
            lease["state"] = "checkpointed"
        elif kind == "lease_resumed":
            lease["state"] = "running"
        elif kind == "lease_expired":
            lease["state"] = "expired"
        elif kind in {"lease_settled", "lease_reconciled"}:
            reserved_compute -= lease["compute_hours_reserved"]
            candidate = lease["candidate_id"]
            candidate_reserved[candidate] -= lease["compute_hours_reserved"]
            for key in reserved_resources:
                reserved_resources[key] -= lease["resources"][key]
            reserved_spend = _subtract_spend(
                reserved_spend, Spend.from_snapshot(lease["spend_reserved"])
            )
            actual_spend = Spend.from_snapshot(event["spend"])
            consumed_compute += event["compute_hours"]
            consumed_spend = _add_spend(consumed_spend, actual_spend)
            candidate_consumed[candidate] = candidate_consumed.get(candidate, 0.0) + event["compute_hours"]
            settled_shards.add(lease["shard_identity"])
            lease["state"] = event["state"]
    if any(value < -1e-12 for value in reserved_resources.values()) or reserved_compute < -1e-12:
        raise ComputeBudgetSnapshotError("reservation history released unknown capacity")


def _validate_totals(
    consumed: dict[str, Any],
    reserved: dict[str, Any],
    candidates: list[dict[str, Any]],
    leases: list[dict[str, Any]],
    limits: ComputeBudgetLimits,
) -> None:
    derived: dict[str, dict[str, Any]] = {}
    for lease in leases:
        if lease["state"] not in ACCOUNTED_LEASE_STATES:
            continue
        candidate = derived.setdefault(
            lease["candidate_id"],
            {
                "compute_hours": 0.0,
                "spend": Spend(),
                "evaluations": 0,
                "max_mutation_chain_depth": 0,
                "shard_identities": set(),
            },
        )
        candidate["compute_hours"] += lease["settled_compute_hours"]
        candidate["spend"] = _add_spend(
            candidate["spend"], Spend.from_snapshot(lease["settled_spend"])
        )
        candidate["evaluations"] += 1
        candidate["max_mutation_chain_depth"] = max(
            candidate["max_mutation_chain_depth"], lease["mutation_chain_depth"]
        )
        candidate["shard_identities"].add(lease["shard_identity"])
    candidate_by_id = {candidate["candidate_id"]: candidate for candidate in candidates}
    if set(candidate_by_id) != set(derived):
        raise ComputeBudgetSnapshotError(
            "candidate totals do not match terminal lease identities"
        )
    for candidate_id, expected in derived.items():
        actual = candidate_by_id[candidate_id]
        if not math.isclose(
            actual["compute_hours"], expected["compute_hours"], rel_tol=0.0, abs_tol=1e-12
        ):
            raise ComputeBudgetSnapshotError(
                f"candidate total {candidate_id!r} does not match terminal compute"
            )
        if Spend.from_snapshot(actual["spend"]) != expected["spend"]:
            raise ComputeBudgetSnapshotError(
                f"candidate total {candidate_id!r} does not match terminal spend"
            )
        if actual["evaluations"] != expected["evaluations"]:
            raise ComputeBudgetSnapshotError(
                f"candidate total {candidate_id!r} does not match terminal evaluations"
            )
        if actual["max_mutation_chain_depth"] != expected["max_mutation_chain_depth"]:
            raise ComputeBudgetSnapshotError(
                f"candidate total {candidate_id!r} has mismatched mutation depth"
            )
        if set(actual["shard_identities"]) != expected["shard_identities"]:
            raise ComputeBudgetSnapshotError(
                f"candidate total {candidate_id!r} has mismatched shard identities"
            )
    candidate_compute = sum(item["compute_hours"] for item in candidates)
    candidate_spend = _sum_spend(Spend.from_snapshot(item["spend"]) for item in candidates)
    candidate_evaluations = sum(item["evaluations"] for item in candidates)
    if not math.isclose(candidate_compute, consumed["compute_hours"], rel_tol=0.0, abs_tol=1e-12):
        raise ComputeBudgetSnapshotError("candidate totals do not match consumed compute hours")
    if candidate_spend != Spend.from_snapshot(consumed["spend"]):
        raise ComputeBudgetSnapshotError("candidate totals do not match consumed spend")
    if candidate_evaluations != consumed["evaluations"]:
        raise ComputeBudgetSnapshotError("candidate totals do not match consumed evaluations")
    active = [
        lease for lease in leases if lease["state"] in RESERVATION_LEASE_STATES
    ]
    expected_reserved = {
        "compute_hours": sum(lease["compute_hours_reserved"] for lease in active),
        "resources": {
            key: sum(lease["resources"][key] for lease in active)
            for key in ("cpu_cores", "memory_gib", "gpu_count")
        },
        "spend": _sum_spend(
            Spend.from_snapshot(lease["spend_reserved"]) for lease in active
        ).to_snapshot(),
    }
    if expected_reserved != reserved:
        raise ComputeBudgetSnapshotError("reserved totals do not match active leases")
    if (
        limits.max_compute_hours is not None
        and consumed["compute_hours"] <= limits.max_compute_hours + 1e-12
        and consumed["compute_hours"] + reserved["compute_hours"]
        > limits.max_compute_hours + 1e-12
        and not any(_lease_compute_overrun(lease) for lease in leases)
    ):
        raise ComputeBudgetSnapshotError("compute budget snapshot exceeds max_compute_hours")
    candidate_limits = limits.max_candidate_compute_hours
    if candidate_limits is not None:
        candidates_by_id = {candidate["candidate_id"]: candidate for candidate in candidates}
        candidate_ids = set(candidates_by_id)
        candidate_ids.update(lease["candidate_id"] for lease in active)
        for candidate_id in candidate_ids:
            candidate = candidates_by_id.get(candidate_id)
            candidate_compute = candidate["compute_hours"] if candidate else 0.0
            reserved_candidate = sum(
                lease["compute_hours_reserved"]
                for lease in active
                if lease["candidate_id"] == candidate_id
            )
            if (
                candidate_compute <= candidate_limits + 1e-12
                and candidate_compute + reserved_candidate
                > candidate_limits + 1e-12
                and not any(
                    _lease_compute_overrun(lease)
                    for lease in leases
                    if lease["candidate_id"] == candidate_id
                )
            ):
                raise ComputeBudgetSnapshotError(
                    "compute budget snapshot exceeds per-candidate limit"
                )
    if limits.max_worker_leases is not None and len(active) > limits.max_worker_leases:
        raise ComputeBudgetSnapshotError("compute budget snapshot exceeds worker lease limit")
    for key, limit_name in (
        ("cpu_cores", "max_cpu_cores"),
        ("memory_gib", "max_memory_gib"),
        ("gpu_count", "max_gpu_count"),
    ):
        limit = getattr(limits, limit_name)
        if limit is not None and reserved["resources"][key] > limit + 1e-12:
            raise ComputeBudgetSnapshotError(f"compute budget snapshot exceeds {limit_name}")
    _validate_spend_reservation(
        Spend.from_snapshot(consumed["spend"]),
        Spend.from_snapshot(reserved["spend"]),
        limits,
        leases,
    )


def _validate_spend_reservation(
    consumed: Spend,
    reserved: Spend,
    limits: ComputeBudgetLimits,
    leases: list[dict[str, Any]],
) -> None:
    """Validate reservations while preserving recorded post-call overruns.

    A settlement may discover that a provider consumed more than the
    reservation.  Once that has happened, ``consumed`` can be over its limit;
    the next reservation is blocked by ``_check_reservation``.  A snapshot
    with an in-limit consumed total still has to obey the reservation bound.
    """
    for consumed_value, reserved_value, limit, name, overrun in (
        (
            consumed.provider_attempts,
            reserved.provider_attempts,
            limits.max_provider_attempts,
            "max_provider_attempts",
            any(_lease_spend_overrun(lease, "provider_attempts") for lease in leases),
        ),
        (
            consumed.tokens,
            reserved.tokens,
            limits.max_tokens,
            "max_tokens",
            any(_lease_spend_overrun(lease, "tokens") for lease in leases),
        ),
        (
            consumed.cost_microusd,
            reserved.cost_microusd,
            limits.max_cost_microusd,
            "max_cost_microusd",
            any(_lease_spend_overrun(lease, "cost_microusd") for lease in leases),
        ),
    ):
        if (
            limit is not None
            and consumed_value <= limit
            and consumed_value + reserved_value > limit
            and not overrun
        ):
            raise ComputeBudgetSnapshotError(f"compute budget snapshot exceeds {name}")


def _lease_compute_overrun(lease: Mapping[str, Any]) -> bool:
    return (
        lease["state"] in ACCOUNTED_LEASE_STATES
        and lease["settled_compute_hours"]
        > lease["compute_hours_reserved"] + 1e-12
    )


def _lease_spend_overrun(lease: Mapping[str, Any], field: str) -> bool:
    return (
        lease["state"] in ACCOUNTED_LEASE_STATES
        and lease["settled_spend"][field] > lease["spend_reserved"][field]
    )


def _sum_spend(values: Any) -> Spend:
    total = Spend()
    for value in values:
        if not isinstance(value, Spend):
            raise TypeError("_sum_spend expects Spend values")
        total = Spend(
            provider_attempts=total.provider_attempts + value.provider_attempts,
            tokens=total.tokens + value.tokens,
            cost_microusd=total.cost_microusd + value.cost_microusd,
        )
    return total


def _add_spend(*values: Spend) -> Spend:
    return _sum_spend(values)


def _subtract_spend(total: Spend, amount: Spend) -> Spend:
    if (
        amount.provider_attempts > total.provider_attempts
        or amount.tokens > total.tokens
        or amount.cost_microusd > total.cost_microusd
    ):
        raise ComputeBudgetSnapshotError("reservation history released unknown spend")
    return Spend(
        provider_attempts=total.provider_attempts - amount.provider_attempts,
        tokens=total.tokens - amount.tokens,
        cost_microusd=total.cost_microusd - amount.cost_microusd,
    )


def _shard_identity(
    candidate_id: str,
    shard_index: int,
    shard_count: int,
    shard_seed: int | str | None,
) -> str:
    seed = "null" if shard_seed is None else str(shard_seed)
    return f"{candidate_id}:{shard_index}/{shard_count}:{seed}"


def _mapping(value: object, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ComputeBudgetSnapshotError(f"{field} must be a mapping")
    return dict(value)


def _exact_keys(value: Mapping[str, Any], required: set[str], field: str) -> None:
    missing = required - set(value)
    if missing:
        raise ComputeBudgetSnapshotError(f"{field} missing fields: {sorted(missing)}")
    unsupported = set(value) - required
    if unsupported:
        raise ComputeBudgetSnapshotError(f"{field} has unsupported fields: {sorted(unsupported)}")


def _safe_label(value: object, field: str) -> str:
    if not isinstance(value, str) or _SAFE_LABEL_RE.fullmatch(value) is None:
        raise ComputeBudgetError(f"{field} must be a manifest-safe label")
    return value


def _checkpoint_label(value: object) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise ComputeBudgetError("checkpoint_id must be a lowercase SHA-256 digest")
    return value


def _optional_reason(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > 256:
        raise ComputeBudgetError("terminal_reason must be non-empty text <= 256 characters")
    return value


def _default_clock_domain() -> str:
    """Return a boot-scoped monotonic domain, failing closed when unknown."""
    override = os.environ.get("LIBREEVOLVE_COMPUTE_CLOCK_DOMAIN")
    if override:
        return _safe_label(override, "clock_domain")
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            kernel32.GetTickCount64.restype = ctypes.c_ulonglong
            ticks_100ns = int(kernel32.GetTickCount64()) * 10_000
            file_time = ctypes.c_ulonglong()
            kernel32.GetSystemTimeAsFileTime(ctypes.byref(file_time))
            boot_seconds = (int(file_time.value) - ticks_100ns) // 10_000_000
            return _safe_label(f"windows-boot-{boot_seconds}", "clock_domain")
        except Exception:
            return _safe_label(
                f"process-{uuid.uuid4().hex}", "clock_domain"
            )
    try:
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        if boot_id:
            return _safe_label(f"linux-boot-{boot_id}", "clock_domain")
    except (OSError, ValueError):
        pass
    return _safe_label(
        f"{platform.system().lower()}-process-{uuid.uuid4().hex}",
        "clock_domain",
    )


def _non_negative_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ComputeBudgetError(f"{field} must be a non-negative integer")
    return value


def _positive_int(value: object, field: str) -> int:
    number = _non_negative_int(value, field)
    if number <= 0:
        raise ComputeBudgetError(f"{field} must be a positive integer")
    return number


def _non_negative_number(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ComputeBudgetError(f"{field} must be a finite non-negative number")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise ComputeBudgetError(
            f"{field} must be a finite non-negative number"
        ) from exc
    if not math.isfinite(number) or number < 0.0:
        raise ComputeBudgetError(f"{field} must be a finite non-negative number")
    return number


def _positive_or_zero_number(value: object, field: str) -> float:
    return _non_negative_number(value, field)


def _positive_number(value: object, field: str) -> float:
    number = _non_negative_number(value, field)
    if number <= 0.0:
        raise ComputeBudgetError(f"{field} must be positive")
    return number


def _optional_non_negative_int(value: object, field: str) -> int | None:
    if value is None:
        return None
    return _non_negative_int(value, field)


def _optional_int_field(value: object, field: str) -> int | None:
    try:
        return _optional_non_negative_int(value, field)
    except ComputeBudgetError as exc:
        raise ComputeBudgetSnapshotError(str(exc)) from exc


def _optional_non_negative_number(value: object, field: str) -> float | None:
    if value is None:
        return None
    return _non_negative_number(value, field)


def _optional_number_field(value: object, field: str) -> float | None:
    try:
        return _optional_non_negative_number(value, field)
    except ComputeBudgetError as exc:
        raise ComputeBudgetSnapshotError(str(exc)) from exc


# ---------------------------------------------------------------------------
# Evaluator attempt resource caps and cumulative budget ledger.
#
# ``EvaluatorResourceBudget`` is the evaluator-facing adapter over
# ``ComputeBudget``.  It decides *before* an evaluator subprocess is spawned
# whether the attempt fits every configured cap, and it records one accounting
# evidence record per attempt, including refused attempts.  The enforcement
# plan states which per-attempt caps the host platform can actually enforce;
# unenforceable caps are never reported as enforced, and ``strict`` mode
# refuses allocation instead of running with an unenforced cap.
# ---------------------------------------------------------------------------

EVALUATOR_RESOURCE_CAPS_SCHEMA = "libreevolve.evaluator_resource_caps.v1"
EVALUATOR_RESOURCE_PLAN_SCHEMA = "libreevolve.evaluator_resource_enforcement_plan.v1"
EVALUATOR_RESOURCE_ACCOUNTING_SCHEMA = "libreevolve.evaluator_resource_accounting.v1"
EVALUATOR_RESOURCE_LEDGER_SCHEMA = "libreevolve.evaluator_resource_ledger.v1"
RESOURCE_BUDGET_EXHAUSTED_ERROR = "resource_budget_exhausted"

_BYTES_PER_MIB = 1024 * 1024
_SECONDS_PER_HOUR = 3600.0
# Leases outlive the attempt's elapsed cap by this slack so a slow cleanup is
# settled, not expired, while the controller still observes the attempt.
_EVALUATOR_LEASE_SLACK_SEC = 300.0


@dataclass(frozen=True)
class EvaluatorResourceCaps:
    """Per-attempt, concurrent, and cumulative evaluator resource caps.

    Per-attempt caps (``max_attempt_*``) bound one evaluator subprocess
    attempt.  Concurrent caps (``max_concurrent_*``) bound reservations that
    are in flight at once.  Cumulative caps (``max_cumulative_*`` and
    ``max_attempts``) bound the total work a budget may allocate; an
    exhausted cumulative cap refuses new allocations before spawning.

    ``attempt_cpu_cores`` and ``attempt_gpu_count`` are the reservation
    weights of one attempt: compute-hours are charged as elapsed hours times
    ``attempt_cpu_cores`` and GPU-hours as elapsed hours times
    ``attempt_gpu_count``.
    """

    max_attempt_elapsed_sec: float | None = None
    max_attempt_cpu_sec: float | None = None
    max_attempt_memory_mib: int | None = None
    attempt_cpu_cores: float = 1.0
    attempt_memory_gib: float = 0.0
    attempt_gpu_count: float = 0.0
    max_concurrent_cpu_cores: float | None = None
    max_concurrent_memory_gib: float | None = None
    max_concurrent_gpu_count: float | None = None
    max_cumulative_compute_hours: float | None = None
    max_cumulative_cpu_hours: float | None = None
    max_cumulative_gpu_hours: float | None = None
    max_attempts: int | None = None
    strict: bool = False

    def __post_init__(self) -> None:
        if self.max_attempt_elapsed_sec is not None:
            _positive_number(self.max_attempt_elapsed_sec, "max_attempt_elapsed_sec")
        if self.max_attempt_cpu_sec is not None:
            _positive_number(self.max_attempt_cpu_sec, "max_attempt_cpu_sec")
        if self.max_attempt_memory_mib is not None:
            _positive_int(self.max_attempt_memory_mib, "max_attempt_memory_mib")
        _positive_number(self.attempt_cpu_cores, "attempt_cpu_cores")
        _non_negative_number(self.attempt_memory_gib, "attempt_memory_gib")
        _non_negative_number(self.attempt_gpu_count, "attempt_gpu_count")
        for name in (
            "max_concurrent_cpu_cores",
            "max_concurrent_memory_gib",
            "max_concurrent_gpu_count",
            "max_cumulative_compute_hours",
            "max_cumulative_cpu_hours",
            "max_cumulative_gpu_hours",
        ):
            _optional_non_negative_number(getattr(self, name), name)
        _optional_non_negative_int(self.max_attempts, "max_attempts")
        if not isinstance(self.strict, bool):
            raise ComputeBudgetError("strict must be a boolean")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": EVALUATOR_RESOURCE_CAPS_SCHEMA,
            "max_attempt_elapsed_sec": _optional_float(self.max_attempt_elapsed_sec),
            "max_attempt_cpu_sec": _optional_float(self.max_attempt_cpu_sec),
            "max_attempt_memory_mib": self.max_attempt_memory_mib,
            "attempt_cpu_cores": float(self.attempt_cpu_cores),
            "attempt_memory_gib": float(self.attempt_memory_gib),
            "attempt_gpu_count": float(self.attempt_gpu_count),
            "max_concurrent_cpu_cores": _optional_float(self.max_concurrent_cpu_cores),
            "max_concurrent_memory_gib": _optional_float(self.max_concurrent_memory_gib),
            "max_concurrent_gpu_count": _optional_float(self.max_concurrent_gpu_count),
            "max_cumulative_compute_hours": _optional_float(
                self.max_cumulative_compute_hours
            ),
            "max_cumulative_cpu_hours": _optional_float(self.max_cumulative_cpu_hours),
            "max_cumulative_gpu_hours": _optional_float(self.max_cumulative_gpu_hours),
            "max_attempts": self.max_attempts,
            "strict": self.strict,
        }

    @classmethod
    def from_dict(cls, value: object) -> "EvaluatorResourceCaps":
        data = _mapping(value, "evaluator_resource_caps")
        allowed = set(cls().to_dict())
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise ComputeBudgetError(
                f"evaluator_resource_caps has unknown field(s): {unknown}"
            )
        schema = data.get("schema", EVALUATOR_RESOURCE_CAPS_SCHEMA)
        if schema != EVALUATOR_RESOURCE_CAPS_SCHEMA:
            raise ComputeBudgetError("evaluator_resource_caps.schema is unsupported")
        kwargs = {key: item for key, item in data.items() if key != "schema"}
        return cls(**kwargs)

    def compute_budget_limits(self) -> ComputeBudgetLimits:
        return ComputeBudgetLimits(
            max_compute_hours=self.max_cumulative_compute_hours,
            max_cpu_cores=self.max_concurrent_cpu_cores,
            max_memory_gib=self.max_concurrent_memory_gib,
            max_gpu_count=self.max_concurrent_gpu_count,
        )


def _optional_float(value: float | int | None) -> float | None:
    return None if value is None else float(value)


def resource_enforcement_plan(
    caps: EvaluatorResourceCaps,
    *,
    os_name: str | None = None,
    system: str | None = None,
    has_posix_resource: bool | None = None,
) -> dict[str, Any]:
    """Describe how each requested per-attempt cap is enforced on a platform.

    The plan never claims enforcement the platform cannot provide.  On POSIX
    hosts CPU time uses ``RLIMIT_CPU`` (per process, inherited by children
    individually) and memory uses ``RLIMIT_AS`` on Linux only; macOS and
    other POSIX kernels do not reliably enforce address-space limits, so the
    memory cap is reported as unenforced there.  On Windows the evaluator's
    kill-on-close Job Object carries ``JOB_OBJECT_LIMIT_JOB_TIME`` (user-mode
    CPU time for the whole job) and ``JOB_OBJECT_LIMIT_JOB_MEMORY``.  GPU
    reservations are accounted but never isolated.  Local subprocess limits
    are resource bounds, not a security sandbox.
    """

    os_name = os.name if os_name is None else os_name
    system = platform.system() if system is None else system
    if has_posix_resource is None:
        has_posix_resource = _posix_resource_available()
    posix = os_name == "posix" and has_posix_resource
    windows = os_name == "nt"
    linux = posix and system == "Linux"
    caps_plan: dict[str, dict[str, Any]] = {
        "elapsed": {
            "requested": _optional_float(caps.max_attempt_elapsed_sec),
            "enforced": True,
            "mechanism": "subprocess_timeout_process_tree_kill",
            "scope": "attempt",
        }
    }
    if caps.max_attempt_cpu_sec is None:
        caps_plan["cpu_time"] = _unrequested_cap()
    elif posix:
        caps_plan["cpu_time"] = {
            "requested": float(caps.max_attempt_cpu_sec),
            "enforced": True,
            "mechanism": "posix_setrlimit_RLIMIT_CPU",
            "scope": "per_process_inherited",
        }
    elif windows:
        caps_plan["cpu_time"] = {
            "requested": float(caps.max_attempt_cpu_sec),
            "enforced": True,
            "mechanism": "windows_job_object_per_job_user_time",
            "scope": "job_user_mode_time",
        }
    else:
        caps_plan["cpu_time"] = _unenforced_cap(
            float(caps.max_attempt_cpu_sec), "no_cpu_time_limit_mechanism"
        )
    if caps.max_attempt_memory_mib is None:
        caps_plan["memory"] = _unrequested_cap()
    elif linux:
        caps_plan["memory"] = {
            "requested": caps.max_attempt_memory_mib,
            "enforced": True,
            "mechanism": "posix_setrlimit_RLIMIT_AS",
            "scope": "per_process_inherited_address_space",
        }
    elif windows:
        caps_plan["memory"] = {
            "requested": caps.max_attempt_memory_mib,
            "enforced": True,
            "mechanism": "windows_job_object_job_memory",
            "scope": "job_committed_memory",
        }
    else:
        caps_plan["memory"] = _unenforced_cap(
            caps.max_attempt_memory_mib,
            "address_space_limit_not_reliable_on_platform",
        )
    if caps.attempt_gpu_count > 0.0:
        caps_plan["gpu"] = _unenforced_cap(
            float(caps.attempt_gpu_count),
            "accounting_only_no_device_isolation",
        )
    else:
        caps_plan["gpu"] = _unrequested_cap()
    unenforced = sorted(
        name
        for name, record in caps_plan.items()
        if record["requested"] is not None and not record["enforced"]
    )
    return {
        "schema": EVALUATOR_RESOURCE_PLAN_SCHEMA,
        "platform": {"os_name": os_name, "system": system},
        "caps": caps_plan,
        "unenforced_caps": unenforced,
        "strict": caps.strict,
        "allocatable": not (caps.strict and unenforced),
        "security_sandbox": "unsupported",
    }


def _unrequested_cap() -> dict[str, Any]:
    return {"requested": None, "enforced": False, "mechanism": "not_requested"}


def _unenforced_cap(requested: float | int, reason: str) -> dict[str, Any]:
    return {
        "requested": requested,
        "enforced": False,
        "mechanism": "unenforced",
        "reason": reason,
    }


def _posix_resource_available() -> bool:
    if os.name != "posix":
        return False
    try:
        import resource  # noqa: F401
    except ImportError:
        return False
    return True


@dataclass(frozen=True)
class EvaluatorResourceAllocation:
    """The outcome of one pre-spawn allocation check."""

    allocation_id: str
    stage_name: str
    granted: bool
    refusal_reason: str | None
    requested_elapsed_sec: float
    elapsed_limit_sec: float | None
    cpu_limit_sec: float | None
    memory_limit_bytes: int | None
    lease_id: str | None
    plan: Mapping[str, Any]

    def process_limits(self) -> dict[str, Any]:
        """Return only the limits the platform plan says it enforces."""
        caps = self.plan["caps"]
        return {
            "cpu_time_sec": self.cpu_limit_sec if caps["cpu_time"]["enforced"] else None,
            "memory_bytes": self.memory_limit_bytes if caps["memory"]["enforced"] else None,
        }


@dataclass
class EvaluatorResourceUsage:
    """Measured usage of one attempt; ``None`` fields were not measured."""

    elapsed_sec: float
    cpu_user_sec: float | None = None
    cpu_system_sec: float | None = None
    peak_memory_bytes: int | None = None
    measurement: str = "wall_clock_only"
    limit_signals: list[str] = field(default_factory=list)

    @property
    def cpu_sec(self) -> float | None:
        if self.cpu_user_sec is None and self.cpu_system_sec is None:
            return None
        return float(self.cpu_user_sec or 0.0) + float(self.cpu_system_sec or 0.0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "elapsed_sec": float(self.elapsed_sec),
            "cpu_user_sec": _optional_float(self.cpu_user_sec),
            "cpu_system_sec": _optional_float(self.cpu_system_sec),
            "cpu_sec": self.cpu_sec,
            "peak_memory_bytes": self.peak_memory_bytes,
            "measurement": self.measurement,
            "limit_signals": sorted(set(self.limit_signals)),
        }


class EvaluatorResourceBudget:
    """Thread-safe pre-allocation gate and accounting ledger for attempts.

    ``allocate`` runs before an evaluator subprocess is spawned and refuses
    the attempt when any cumulative, concurrent, or strict-mode cap would be
    violated.  ``settle`` records the measured usage of a granted attempt.
    Both append one accounting evidence record to :attr:`ledger`; a refused
    attempt never reaches a subprocess.
    """

    def __init__(
        self,
        caps: EvaluatorResourceCaps,
        *,
        budget_id: str = "evaluator",
        clock: Callable[[], float] | None = None,
        plan: Mapping[str, Any] | None = None,
    ) -> None:
        import threading

        if not isinstance(caps, EvaluatorResourceCaps):
            raise TypeError("caps must be an EvaluatorResourceCaps instance")
        self.caps = caps
        self.budget_id = _safe_label(budget_id, "budget_id")
        self._clock = clock or time.monotonic
        self.plan = deepcopy(dict(plan)) if plan is not None else resource_enforcement_plan(caps)
        self._compute = ComputeBudget(
            caps.compute_budget_limits(),
            budget_id=self.budget_id,
            clock=self._clock,
        )
        self._lock = threading.Lock()
        self._sequence = 0
        self._attempts_allocated = 0
        self._attempts_refused = 0
        self._consumed_cpu_sec = 0.0
        self._consumed_gpu_hours = 0.0
        self._reserved_gpu_hours: dict[str, float] = {}
        self._open: dict[str, EvaluatorResourceAllocation] = {}
        self._ledger: list[dict[str, Any]] = []

    @property
    def ledger(self) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy(self._ledger)

    @property
    def compute_budget(self) -> ComputeBudget:
        return self._compute

    def evidence_for(self, allocation_id: str) -> dict[str, Any]:
        """Return the latest accounting record for one allocation."""
        with self._lock:
            for record in reversed(self._ledger):
                if record["allocation_id"] == allocation_id:
                    return deepcopy(record)
        raise ComputeBudgetStateError(f"allocation {allocation_id!r} has no evidence")

    def exhausted_reason(self) -> str | None:
        """Return the cumulative cap that already blocks every new attempt."""
        with self._lock:
            return self._cumulative_exhaustion()

    def allocate(
        self,
        *,
        stage_name: str,
        requested_elapsed_sec: float,
    ) -> EvaluatorResourceAllocation:
        requested = _positive_number(requested_elapsed_sec, "requested_elapsed_sec")
        with self._lock:
            self._sequence += 1
            allocation_id = f"{self.budget_id}-attempt-{self._sequence}"
            elapsed_limit = requested
            if self.caps.max_attempt_elapsed_sec is not None:
                elapsed_limit = min(elapsed_limit, float(self.caps.max_attempt_elapsed_sec))
            reason = self._refusal_reason(elapsed_limit)
            lease_id = None
            if reason is None:
                try:
                    lease_id = self._compute.reserve(
                        allocation_id,
                        elapsed_limit / _SECONDS_PER_HOUR * self.caps.attempt_cpu_cores,
                        resources=ResourceRequest(
                            cpu_cores=self.caps.attempt_cpu_cores,
                            memory_gib=self.caps.attempt_memory_gib,
                            gpu_count=self.caps.attempt_gpu_count,
                        ),
                        lease_seconds=elapsed_limit + _EVALUATOR_LEASE_SLACK_SEC,
                        lease_id=allocation_id,
                    )
                    self._compute.start(lease_id)
                except ComputeBudgetLimitExceeded as exc:
                    reason = _compute_limit_reason(str(exc))
                    lease_id = None
            allocation = EvaluatorResourceAllocation(
                allocation_id=allocation_id,
                stage_name=str(stage_name),
                granted=reason is None,
                refusal_reason=reason,
                requested_elapsed_sec=requested,
                elapsed_limit_sec=elapsed_limit if reason is None else None,
                cpu_limit_sec=self._cpu_limit_sec() if reason is None else None,
                memory_limit_bytes=(
                    None
                    if reason is not None or self.caps.max_attempt_memory_mib is None
                    else int(self.caps.max_attempt_memory_mib) * _BYTES_PER_MIB
                ),
                lease_id=lease_id,
                plan=self.plan,
            )
            if reason is None:
                self._attempts_allocated += 1
                self._reserved_gpu_hours[allocation_id] = (
                    elapsed_limit / _SECONDS_PER_HOUR * self.caps.attempt_gpu_count
                )
                self._open[allocation_id] = allocation
            else:
                self._attempts_refused += 1
                self._ledger.append(self._record(allocation, None, "refused"))
            return allocation

    def settle(
        self,
        allocation: EvaluatorResourceAllocation,
        usage: EvaluatorResourceUsage,
        *,
        status: str = "completed",
    ) -> dict[str, Any]:
        """Account one granted attempt and return its evidence record."""
        if status not in TERMINAL_SETTLEMENT_STATES:
            raise ComputeBudgetError(
                f"settlement status must be one of {sorted(TERMINAL_SETTLEMENT_STATES)}"
            )
        if not isinstance(usage, EvaluatorResourceUsage):
            raise TypeError("usage must be an EvaluatorResourceUsage instance")
        elapsed = _non_negative_number(usage.elapsed_sec, "usage.elapsed_sec")
        with self._lock:
            if self._open.pop(allocation.allocation_id, None) is None:
                raise ComputeBudgetStateError(
                    f"allocation {allocation.allocation_id!r} is not open"
                )
            self._reserved_gpu_hours.pop(allocation.allocation_id, None)
            elapsed_hours = elapsed / _SECONDS_PER_HOUR
            assert allocation.lease_id is not None
            self._compute.settle(
                allocation.lease_id,
                status=status,
                compute_hours=elapsed_hours * self.caps.attempt_cpu_cores,
            )
            if usage.cpu_sec is not None:
                self._consumed_cpu_sec += max(0.0, usage.cpu_sec)
            self._consumed_gpu_hours += elapsed_hours * self.caps.attempt_gpu_count
            record = self._record(allocation, usage, status)
            self._ledger.append(record)
            return deepcopy(record)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "schema": EVALUATOR_RESOURCE_LEDGER_SCHEMA,
                "budget_id": self.budget_id,
                "caps": self.caps.to_dict(),
                "plan": deepcopy(self.plan),
                "totals": self._totals(),
                "exhausted_reason": self._cumulative_exhaustion(),
                "attempts": deepcopy(self._ledger),
            }

    # -- internals (lock held) ---------------------------------------------

    def _refusal_reason(self, elapsed_limit: float) -> str | None:
        if not self.plan.get("allocatable", True):
            unenforced = ",".join(self.plan.get("unenforced_caps", []))
            return f"strict_unenforceable_cap:{unenforced}"
        exhausted = self._cumulative_exhaustion()
        if exhausted is not None:
            return exhausted
        gpu_limit = self.caps.max_cumulative_gpu_hours
        if gpu_limit is not None:
            reserved = sum(self._reserved_gpu_hours.values())
            needed = elapsed_limit / _SECONDS_PER_HOUR * self.caps.attempt_gpu_count
            if self._consumed_gpu_hours + reserved + needed > gpu_limit + 1e-12:
                return "max_cumulative_gpu_hours"
        return None

    def _cumulative_exhaustion(self) -> str | None:
        caps = self.caps
        if (
            caps.max_attempts is not None
            and self._attempts_allocated >= caps.max_attempts
        ):
            return "max_attempts"
        if (
            caps.max_cumulative_cpu_hours is not None
            and self._consumed_cpu_sec
            >= caps.max_cumulative_cpu_hours * _SECONDS_PER_HOUR - 1e-9
        ):
            return "max_cumulative_cpu_hours"
        if (
            caps.max_cumulative_compute_hours is not None
            and self._compute.consumed_compute_hours
            >= caps.max_cumulative_compute_hours - 1e-12
        ):
            return "max_cumulative_compute_hours"
        if (
            caps.max_cumulative_gpu_hours is not None
            and caps.attempt_gpu_count > 0.0
            and self._consumed_gpu_hours >= caps.max_cumulative_gpu_hours - 1e-12
        ):
            return "max_cumulative_gpu_hours"
        return None

    def _cpu_limit_sec(self) -> float | None:
        limits = []
        if self.caps.max_attempt_cpu_sec is not None:
            limits.append(float(self.caps.max_attempt_cpu_sec))
        if self.caps.max_cumulative_cpu_hours is not None:
            remaining = (
                self.caps.max_cumulative_cpu_hours * _SECONDS_PER_HOUR
                - self._consumed_cpu_sec
            )
            limits.append(max(1.0, remaining))
        return min(limits) if limits else None

    def _totals(self) -> dict[str, Any]:
        return {
            "attempts_allocated": self._attempts_allocated,
            "attempts_refused": self._attempts_refused,
            "attempts_open": len(self._open),
            "compute_hours": self._compute.consumed_compute_hours,
            "cpu_hours": self._consumed_cpu_sec / _SECONDS_PER_HOUR,
            "gpu_hours": self._consumed_gpu_hours,
        }

    def _record(
        self,
        allocation: EvaluatorResourceAllocation,
        usage: EvaluatorResourceUsage | None,
        status: str,
    ) -> dict[str, Any]:
        limit_hits: list[str] = []
        if usage is not None:
            limit_hits.extend(usage.limit_signals)
            if (
                allocation.elapsed_limit_sec is not None
                and usage.elapsed_sec >= allocation.elapsed_limit_sec
            ):
                limit_hits.append("elapsed")
        return {
            "schema": EVALUATOR_RESOURCE_ACCOUNTING_SCHEMA,
            "budget_id": self.budget_id,
            "allocation_id": allocation.allocation_id,
            "stage_name": allocation.stage_name,
            "status": status,
            "granted": allocation.granted,
            "refusal_reason": allocation.refusal_reason,
            "allocation": {
                "requested_elapsed_sec": allocation.requested_elapsed_sec,
                "elapsed_limit_sec": allocation.elapsed_limit_sec,
                "cpu_limit_sec": allocation.cpu_limit_sec,
                "memory_limit_bytes": allocation.memory_limit_bytes,
                "cpu_cores": float(self.caps.attempt_cpu_cores),
                "memory_gib": float(self.caps.attempt_memory_gib),
                "gpu_count": float(self.caps.attempt_gpu_count),
                "enforced_process_limits": (
                    allocation.process_limits() if allocation.granted else None
                ),
            },
            "usage": None if usage is None else usage.to_dict(),
            "limit_hits": sorted(set(limit_hits)),
            "unenforced_caps": list(self.plan.get("unenforced_caps", [])),
            "totals_after": self._totals(),
        }


def _compute_limit_reason(limit_name: str) -> str:
    mapping = {
        "max_compute_hours": "max_cumulative_compute_hours",
        "max_cpu_cores": "max_concurrent_cpu_cores",
        "max_memory_gib": "max_concurrent_memory_gib",
        "max_gpu_count": "max_concurrent_gpu_count",
    }
    return mapping.get(limit_name, limit_name)


# POSIX launch bootstrap: lower rlimits in a fresh interpreter, then exec the
# real command.  Unlike ``preexec_fn`` this is safe in threaded parents.  The
# limits only ever tighten an existing hard limit.  Whenever any limit is
# applied the bootstrap also sets ``RLIMIT_CORE`` to ``(0, 0)`` so a child
# killed by ``SIGXCPU`` (or crashing with ``SIGSEGV``/``SIGABRT``) never
# writes a core file into its working directory (#645).  Lowering to zero is
# always permitted; a platform that still refuses it keeps the launch going.
POSIX_RLIMIT_BOOTSTRAP = (
    "import json,os,resource,sys\n"
    "_limits=json.loads(sys.argv[1])\n"
    "for _name,_value in _limits.items():\n"
    "    _which=getattr(resource,_name)\n"
    "    _soft,_hard=resource.getrlimit(_which)\n"
    "    _v=int(_value)\n"
    "    if _hard!=resource.RLIM_INFINITY and _hard<_v: _v=_hard\n"
    "    _h=_v+1 if _name=='RLIMIT_CPU' else _v\n"
    "    if _hard!=resource.RLIM_INFINITY and _hard<_h: _h=_hard\n"
    "    resource.setrlimit(_which,(_v,_h))\n"
    "if _limits and hasattr(resource,'RLIMIT_CORE'):\n"
    "    try: resource.setrlimit(resource.RLIMIT_CORE,(0,0))\n"
    "    except (OSError,ValueError): pass\n"
    "os.execvp(sys.argv[2],sys.argv[2:])\n"
)


def posix_rlimit_launch_args(
    args: list[str],
    *,
    cpu_time_sec: float | None,
    memory_bytes: int | None,
    python_executable: str,
) -> list[str]:
    """Wrap ``args`` so the child applies POSIX rlimits before exec."""
    limits: dict[str, int] = {}
    if cpu_time_sec is not None:
        limits["RLIMIT_CPU"] = max(1, math.ceil(float(cpu_time_sec)))
    if memory_bytes is not None:
        limits["RLIMIT_AS"] = int(memory_bytes)
    if not limits:
        return list(args)
    import json

    return [
        python_executable,
        "-c",
        POSIX_RLIMIT_BOOTSTRAP,
        json.dumps(limits, sort_keys=True),
        *args,
    ]
