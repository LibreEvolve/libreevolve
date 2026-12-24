"""Operation context and bounded observations for evaluator-owned work.

This module is the small seam between the synchronous evaluator and a later
controller/compute-budget integration.  It deliberately does not reserve or
settle a budget.  A caller may attach an operation identity and a durable
observation callback to one evaluator invocation; the evaluator then reports
the work it actually performed after all candidate processes have joined.

The operation context is evaluator metadata only.  It is never added to the
stage context sent to a validator or to an embedded candidate evaluator.
Resource dimensions are intentionally reported as unavailable until a worker
implementation can measure them.  ``None`` is therefore meaningful here and
must not be interpreted as zero usage or as an enforced limit.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path
import re
import time
from typing import Any

from libreevolve.core.compute_budget import ResourceRequest
from libreevolve.core.redaction import redact_sensitive_text


OPERATION_CONTEXT_SCHEMA = "libreevolve.evaluation_operation_context.v1"
EVALUATION_CHECKPOINT_SCHEMA = "libreevolve.evaluation_checkpoint.v1"
EVALUATION_OBSERVATION_SCHEMA = "libreevolve.evaluation_operation_observation.v1"
EVALUATION_ACKNOWLEDGEMENT_SCHEMA = "libreevolve.evaluation_acknowledgement.v1"

_SAFE_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_MAX_ERROR_CHARS = 500
_MAX_RECEIPT_CHARS = 500
_MAX_STAGE_NAMES = 128
_DEFAULT_WORKER_ID = "evaluator:local:000"
_RESOURCE_FIELDS = ("cpu_cores", "memory_gib", "gpu_count")
_RESOURCE_DIMENSIONS = ("cpu_seconds", "memory_peak_bytes", "gpu_seconds")
_OBSERVED_RESOURCE_FIELDS = ("cpu_cores", "memory_gib", "gpu_count")


class EvaluationOperationContextError(ValueError):
    """Raised when an operation context cannot be safely bound to an evaluation."""


class EvaluationObservationError(RuntimeError):
    """Raised when a checkpoint/observation cannot be durably acknowledged."""

    def __init__(
        self,
        message: str,
        *,
        callback_kind: str,
        result: object | None = None,
        observation: "EvaluationObservation | None" = None,
    ) -> None:
        super().__init__(message)
        self.callback_kind = callback_kind
        self.result = result
        self.observation = observation


def _safe_label(value: object, field_name: str, *, allow_none: bool = False) -> str | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or _SAFE_LABEL.fullmatch(value) is None:
        raise EvaluationOperationContextError(
            f"{field_name} must be a manifest-safe label"
        )
    if redact_sensitive_text(value) != value:
        raise EvaluationOperationContextError(
            f"{field_name} must not contain secret-like text"
        )
    return value


def _sha256(value: object, field_name: str, *, allow_none: bool = True) -> str | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or _SHA256.fullmatch(value) is None:
        raise EvaluationOperationContextError(
            f"{field_name} must be a lowercase SHA-256 digest"
        )
    return value


def _non_negative_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise EvaluationOperationContextError(f"{field_name} must be a non-negative integer")
    return value


def _positive_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise EvaluationOperationContextError(f"{field_name} must be a positive integer")
    return value


def _number(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EvaluationOperationContextError(f"{field_name} must be a finite number")
    number = float(value)
    if not math.isfinite(number) or number < 0.0:
        raise EvaluationOperationContextError(
            f"{field_name} must be a finite non-negative number"
        )
    return number


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _canonical_value(value: object) -> object:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _canonical_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical_value(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        if isinstance(value, float) and not math.isfinite(value):
            raise EvaluationOperationContextError("operation identity contains a non-finite number")
        return value
    return str(value)


def canonical_workspace_sha256(workspace: object) -> str:
    """Hash the candidate workspace using the repository's stable file ordering."""

    try:
        primary_file = str(getattr(workspace, "primary_file"))
        files = getattr(workspace, "files")
        static_files = getattr(workspace, "static_files", ())
    except AttributeError as exc:
        raise EvaluationOperationContextError(
            "workspace must expose primary_file, files, and static_files"
        ) from exc
    if not isinstance(files, Mapping):
        raise EvaluationOperationContextError("workspace.files must be a mapping")
    static_payload = [_canonical_value(dict(item)) for item in static_files]
    static_payload.sort(
        key=lambda item: str(item.get("path", ""))
        if isinstance(item, Mapping)
        else str(item)
    )
    payload = {
        "primary_file": primary_file,
        "files": [[str(path), files[path]] for path in sorted(files)],
        "static_files": static_payload,
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def evaluator_contract_sha256(evaluator: object) -> str:
    """Hash the evaluator contract and validator source used by one evaluator."""

    problem = getattr(evaluator, "_problem", None)
    validate_path = getattr(problem, "validate_path", None)
    validator_sha256 = None
    if validate_path is not None:
        try:
            validator_sha256 = hashlib.sha256(Path(validate_path).read_bytes()).hexdigest()
        except OSError:
            validator_sha256 = None
    evaluator_source_sha256 = None
    try:
        evaluator_source_sha256 = hashlib.sha256(Path(__file__).with_name("evaluator.py").read_bytes()).hexdigest()
    except OSError:
        evaluator_source_sha256 = None
    payload = {
        "schema": "libreevolve.evaluator_contract_identity.v1",
        "problem_name": getattr(problem, "name", None),
        "validator_sha256": validator_sha256,
        "evaluator_source_sha256": evaluator_source_sha256,
        "timeout_sec": getattr(evaluator, "_timeout", None),
        "stages": getattr(evaluator, "_stages", []),
        "validator_network_policy": getattr(evaluator, "_validator_network_policy", None),
        "external_command_policy": getattr(evaluator, "_external_command_policy", None),
        "validator_env_allowlist": getattr(evaluator, "_validator_env_allowlist", []),
        "data_include": getattr(evaluator, "_data_include", []),
        "data_exclude": getattr(evaluator, "_data_exclude", []),
        "anti_cheat_policy": _anti_cheat_policy_identity(getattr(evaluator, "_anti_cheat", None)),
    }
    boundary = getattr(evaluator, "_execution_boundary", None)
    if getattr(boundary, "strict", False):
        # Only strict boundaries join the identity so existing host-mode
        # evaluator hashes stay stable.
        payload["execution_boundary"] = boundary.identity()
    return hashlib.sha256(_canonical_json(_canonical_value(payload)).encode("utf-8")).hexdigest()


def _anti_cheat_policy_identity(policy: object) -> dict | None:
    """Return the path-free anti-cheat policy record, or ``None`` when disabled.

    ``AntiCheatPolicy.to_dict`` reports holdout and protected paths as counts,
    so the evaluator identity never embeds host-specific held-out locations.
    """

    if policy is None:
        return None
    to_dict = getattr(policy, "to_dict", None)
    if not callable(to_dict):
        return None
    record = to_dict()
    return dict(record) if isinstance(record, Mapping) else None


def _normalise_resource_request(value: object) -> dict[str, float | None]:
    if value is None:
        return {field: None for field in _RESOURCE_FIELDS}
    if isinstance(value, ResourceRequest):
        value = value.to_snapshot()
    elif hasattr(value, "to_snapshot") and callable(value.to_snapshot):
        value = value.to_snapshot()
    if not isinstance(value, Mapping):
        raise EvaluationOperationContextError(
            "resource_request must be ResourceRequest, mapping, or None"
        )
    unexpected = set(value) - set(_RESOURCE_FIELDS)
    if unexpected:
        raise EvaluationOperationContextError(
            f"resource_request has unexpected fields: {sorted(map(str, unexpected))!r}"
        )
    # Preserve explicit unknowns, including the canonical all-null mapping
    # produced for an omitted request. Missing mapping fields retain their
    # historical zero defaults so existing serialized identities do not change.
    return {
        field: (
            None if value.get(field, 0.0) is None
            else _number(value.get(field, 0.0), f"resource_request.{field}")
        )
        for field in _RESOURCE_FIELDS
    }


@dataclass(frozen=True)
class EvaluationOperationContext:
    """Identity and requested resources for one evaluator operation."""

    operation_id: str
    budget_id: str
    candidate_id: str
    lineage_id: str | None = None
    shard_index: int = 0
    shard_count: int = 1
    resource_request: object | None = None
    workspace_sha256: str | None = None
    evaluator_sha256: str | None = None
    candidate_generation: int = 0
    parent_id: str | None = None
    mutation_chain_depth: int = 0
    shard_seed: int | str | None = None
    lease_id: str | None = None
    worker_id: str = _DEFAULT_WORKER_ID

    def __post_init__(self) -> None:
        object.__setattr__(self, "operation_id", _safe_label(self.operation_id, "operation_id"))
        object.__setattr__(self, "budget_id", _safe_label(self.budget_id, "budget_id"))
        object.__setattr__(self, "candidate_id", _safe_label(self.candidate_id, "candidate_id"))
        object.__setattr__(self, "lineage_id", _safe_label(self.lineage_id, "lineage_id", allow_none=True))
        shard_index = _non_negative_int(self.shard_index, "shard_index")
        shard_count = _positive_int(self.shard_count, "shard_count")
        if shard_index >= shard_count:
            raise EvaluationOperationContextError("shard_index must be less than shard_count")
        object.__setattr__(self, "shard_index", shard_index)
        object.__setattr__(self, "shard_count", shard_count)
        object.__setattr__(self, "resource_request", _normalise_resource_request(self.resource_request))
        object.__setattr__(self, "workspace_sha256", _sha256(self.workspace_sha256, "workspace_sha256"))
        object.__setattr__(self, "evaluator_sha256", _sha256(self.evaluator_sha256, "evaluator_sha256"))
        candidate_generation = _non_negative_int(
            self.candidate_generation, "candidate_generation"
        )
        mutation_chain_depth = _non_negative_int(
            self.mutation_chain_depth, "mutation_chain_depth"
        )
        object.__setattr__(self, "candidate_generation", candidate_generation)
        object.__setattr__(self, "mutation_chain_depth", mutation_chain_depth)
        if self.shard_seed is not None and (
            isinstance(self.shard_seed, bool)
            or not isinstance(self.shard_seed, (int, str))
        ):
            raise EvaluationOperationContextError(
                "shard_seed must be an integer, text, or null"
            )
        if isinstance(self.shard_seed, str):
            object.__setattr__(
                self,
                "shard_seed",
                _safe_label(self.shard_seed, "shard_seed"),
            )
        object.__setattr__(
            self,
            "parent_id",
            _safe_label(self.parent_id, "parent_id", allow_none=True),
        )
        object.__setattr__(
            self,
            "lease_id",
            _safe_label(self.lease_id, "lease_id", allow_none=True),
        )
        worker_id = _safe_label(self.worker_id, "worker_id")
        assert worker_id is not None
        object.__setattr__(self, "worker_id", worker_id)

    @property
    def context_sha256(self) -> str:
        return hashlib.sha256(_canonical_json(self._identity_payload()).encode("utf-8")).hexdigest()

    def _identity_payload(self) -> dict[str, object]:
        return {
            "schema": OPERATION_CONTEXT_SCHEMA,
            "operation_id": self.operation_id,
            "budget_id": self.budget_id,
            "candidate_id": self.candidate_id,
            "lineage_id": self.lineage_id,
            "shard_index": self.shard_index,
            "shard_count": self.shard_count,
            "resource_request": dict(self.resource_request),
            "workspace_sha256": self.workspace_sha256,
            "evaluator_sha256": self.evaluator_sha256,
            "candidate_generation": self.candidate_generation,
            "parent_id": self.parent_id,
            "mutation_chain_depth": self.mutation_chain_depth,
            "shard_seed": self.shard_seed,
            "lease_id": self.lease_id,
            "worker_id": self.worker_id,
        }

    def to_dict(self) -> dict[str, object]:
        return {**self._identity_payload(), "context_sha256": self.context_sha256}

    def with_hashes(self, *, workspace_sha256: str, evaluator_sha256: str) -> "EvaluationOperationContext":
        if self.workspace_sha256 is not None and self.workspace_sha256 != workspace_sha256:
            raise EvaluationOperationContextError(
                "operation context workspace_sha256 does not match the evaluated workspace"
            )
        if self.evaluator_sha256 is not None and self.evaluator_sha256 != evaluator_sha256:
            raise EvaluationOperationContextError(
                "operation context evaluator_sha256 does not match the evaluator contract"
            )
        return EvaluationOperationContext(
            operation_id=self.operation_id,
            budget_id=self.budget_id,
            candidate_id=self.candidate_id,
            lineage_id=self.lineage_id,
            shard_index=self.shard_index,
            shard_count=self.shard_count,
            resource_request=self.resource_request,
            workspace_sha256=workspace_sha256,
            evaluator_sha256=evaluator_sha256,
            candidate_generation=self.candidate_generation,
            parent_id=self.parent_id,
            mutation_chain_depth=self.mutation_chain_depth,
            shard_seed=self.shard_seed,
            lease_id=self.lease_id,
            worker_id=self.worker_id,
        )

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> "EvaluationOperationContext":
        if not isinstance(value, Mapping):
            raise EvaluationOperationContextError("operation_context must be a mapping")
        allowed = {
            "schema",
            "context_sha256",
            "operation_id",
            "budget_id",
            "candidate_id",
            "lineage_id",
            "candidate_generation",
            "parent_id",
            "mutation_chain_depth",
            "shard",
            "shard_index",
            "shard_count",
            "shard_seed",
            "resource_request",
            "resources",
            "workspace_sha256",
            "workspace_hash",
            "evaluator_sha256",
            "evaluator_hash",
            "lease_id",
            "worker_id",
        }
        unexpected = set(value) - allowed
        if unexpected:
            raise EvaluationOperationContextError(
                f"operation_context has unsupported fields: {sorted(map(str, unexpected))!r}"
            )
        schema = value.get("schema")
        if schema is not None and schema != OPERATION_CONTEXT_SCHEMA:
            raise EvaluationOperationContextError(
                f"operation_context.schema must be {OPERATION_CONTEXT_SCHEMA!r}"
            )
        shard = value.get("shard")
        shard_index = value.get("shard_index", 0)
        shard_count = value.get("shard_count", 1)
        if isinstance(shard, Mapping):
            shard_index = shard.get("index", shard_index)
            shard_count = shard.get("count", shard_count)
        context = cls(
            operation_id=value.get("operation_id"),
            budget_id=value.get("budget_id"),
            candidate_id=value.get("candidate_id"),
            lineage_id=value.get("lineage_id"),
            candidate_generation=value.get("candidate_generation", 0),
            parent_id=value.get("parent_id"),
            mutation_chain_depth=value.get("mutation_chain_depth", 0),
            shard_index=shard_index,
            shard_count=shard_count,
            shard_seed=value.get("shard_seed"),
            resource_request=value.get("resource_request", value.get("resources")),
            workspace_sha256=value.get("workspace_sha256", value.get("workspace_hash")),
            evaluator_sha256=value.get("evaluator_sha256", value.get("evaluator_hash")),
            lease_id=value.get("lease_id"),
            worker_id=value.get("worker_id", _DEFAULT_WORKER_ID),
        )
        provided_hash = value.get("context_sha256")
        if provided_hash is not None:
            if not isinstance(provided_hash, str) or provided_hash != context.context_sha256:
                raise EvaluationOperationContextError(
                    "operation_context.context_sha256 does not match its identity"
                )
        return context


def normalise_operation_context(value: object) -> EvaluationOperationContext | None:
    if value is None:
        return None
    if isinstance(value, EvaluationOperationContext):
        return value
    if isinstance(value, Mapping):
        return EvaluationOperationContext.from_mapping(value)
    raise EvaluationOperationContextError(
        "operation_context must be EvaluationOperationContext, mapping, or None"
    )


def _bounded_error(value: object) -> str | None:
    if value is None:
        return None
    text = redact_sensitive_text(str(value))
    if len(text) > _MAX_ERROR_CHARS:
        return text[: _MAX_ERROR_CHARS - 14] + "...<truncated>"
    return text


def _status_for_result(result: object) -> str:
    error = getattr(result, "error", None)
    if isinstance(error, str) and error in {"cancelled", "canceled"}:
        return "cancelled"
    if error is None and bool(getattr(result, "is_valid", False)):
        return "completed"
    return "failed"


def _resource_observation() -> dict[str, object]:
    unavailable = {
        "status": "unavailable",
        "measurement": "unavailable",
        "measured": False,
        "enforced": False,
    }
    return {
        "schema": "libreevolve.evaluation_resource_observation.v1",
        "usage": {dimension: None for dimension in _RESOURCE_DIMENSIONS},
        "capabilities": {
            dimension: {
                **unavailable,
            }
            for dimension in _RESOURCE_DIMENSIONS
        },
        "resources_observed": {
            field: None for field in _OBSERVED_RESOURCE_FIELDS
        },
        "resource_capabilities": {
            field: {**unavailable} for field in _OBSERVED_RESOURCE_FIELDS
        },
    }


def _compute_hours_observation() -> dict[str, object]:
    return {
        "status": "unavailable",
        "measurement": "unavailable",
        "measured": False,
        "enforced": False,
    }


def _observation_identity_payload(
    context: EvaluationOperationContext,
    *,
    status: str,
    error: str | None,
    is_valid: bool,
    accounting: Mapping[str, object],
    stage_names: list[str],
) -> dict[str, object]:
    return {
        "schema": EVALUATION_OBSERVATION_SCHEMA,
        "context_sha256": context.context_sha256,
        "status": status,
        "error": error,
        "is_valid": is_valid,
        "accounting": dict(accounting),
        "stage_names": list(stage_names),
    }


@dataclass
class EvaluationObservation:
    """Bounded terminal observation produced from an actual ``EvaluationResult``."""

    context: EvaluationOperationContext
    observation_id: str
    status: str
    is_valid: bool
    fitness: float
    error: str | None
    accounting: dict[str, object]
    evaluator_elapsed_sec: float
    wall_clock_elapsed_sec: float
    stage_names: list[str]
    resource_observation: dict[str, object] = field(default_factory=_resource_observation)
    acknowledgements: list[dict[str, object]] = field(default_factory=list)

    @property
    def checkpoint_id(self) -> str:
        return self.observation_id

    @property
    def operation_id(self) -> str:
        return self.context.operation_id

    @property
    def worker_id(self) -> str:
        return self.context.worker_id

    @property
    def compute_hours(self) -> None:
        return None

    @property
    def wall_seconds(self) -> float:
        return self.evaluator_elapsed_sec

    @property
    def resources_observed(self) -> dict[str, None]:
        return {field: None for field in _OBSERVED_RESOURCE_FIELDS}

    def to_dict(self) -> dict[str, object]:
        resource_observation = json.loads(_canonical_json(self.resource_observation))
        accounting = dict(self.accounting)
        return {
            "schema": EVALUATION_OBSERVATION_SCHEMA,
            "operation_id": self.context.operation_id,
            "observation_id": self.observation_id,
            "checkpoint_id": self.checkpoint_id,
            "context": self.context.to_dict(),
            "status": self.status,
            "terminal": True,
            "is_valid": self.is_valid,
            "fitness": self.fitness,
            "error": self.error,
            "compute_hours": None,
            "compute_hours_observation": _compute_hours_observation(),
            "wall_seconds": self.evaluator_elapsed_sec,
            "resources_observed": {
                field: None for field in _OBSERVED_RESOURCE_FIELDS
            },
            "worker_id": self.context.worker_id,
            "accounting": accounting,
            "evaluator_accounting": accounting,
            "evaluator_elapsed_sec": self.evaluator_elapsed_sec,
            "wall_clock_elapsed_sec": self.wall_clock_elapsed_sec,
            "stage_names": list(self.stage_names),
            "resource_observation": resource_observation,
            "acknowledgements": json.loads(_canonical_json(self.acknowledgements)),
        }


def state_artifact_sha256(observation: EvaluationObservation) -> str:
    """Hash the bounded evaluator state payload used by a checkpoint.

    The callback owns persistence of this payload.  Acknowledgements are
    excluded so checkpoint and terminal observation acknowledgements refer to
    the same state identity instead of changing the hash after each receipt.
    """

    payload = observation.to_dict()
    payload["acknowledgements"] = []
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class EvaluationCheckpoint:
    """A terminal evaluator checkpoint delivered to the checkpoint callback."""

    observation: EvaluationObservation
    kind: str = "terminal"
    at: float = field(default_factory=time.time)

    @property
    def checkpoint_id(self) -> str:
        return self.observation.checkpoint_id

    @property
    def operation_id(self) -> str:
        return self.observation.context.operation_id

    @property
    def lease_id(self) -> str | None:
        return self.observation.context.lease_id

    @property
    def state_artifact_sha256(self) -> str:
        return state_artifact_sha256(self.observation)

    def to_dict(self) -> dict[str, object]:
        payload = self.observation.to_dict()
        payload["schema"] = EVALUATION_CHECKPOINT_SCHEMA
        payload["kind"] = self.kind
        payload["at"] = self.at
        payload["state_artifact_sha256"] = self.state_artifact_sha256
        payload["lease_id"] = self.lease_id
        payload["workspace_sha256"] = self.observation.context.workspace_sha256
        payload["evaluator_sha256"] = self.observation.context.evaluator_sha256
        payload["resource_request"] = dict(self.observation.context.resource_request)
        payload["accounting_prefix"] = dict(self.observation.accounting)
        return payload


@dataclass(frozen=True)
class DurableObservationAcknowledgement:
    """Receipt returned by a callback after its record is durable."""

    operation_id: str
    checkpoint_id: str
    receipt: str
    state_artifact_sha256: str
    durable: bool = True
    acknowledged: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": EVALUATION_ACKNOWLEDGEMENT_SCHEMA,
            "operation_id": self.operation_id,
            "checkpoint_id": self.checkpoint_id,
            "receipt": self.receipt,
            "state_artifact_sha256": self.state_artifact_sha256,
            "durable": self.durable,
            "acknowledged": self.acknowledged,
        }


def durable_acknowledgement(
    payload: EvaluationObservation | EvaluationCheckpoint,
    *,
    receipt: str,
) -> DurableObservationAcknowledgement:
    """Build the acknowledgement shape expected from a durable callback."""

    observation = payload.observation if isinstance(payload, EvaluationCheckpoint) else payload
    receipt = _safe_label(receipt, "receipt")
    assert receipt is not None
    return DurableObservationAcknowledgement(
        operation_id=observation.context.operation_id,
        checkpoint_id=observation.checkpoint_id,
        receipt=receipt,
        state_artifact_sha256=state_artifact_sha256(observation),
    )


def build_evaluation_observation(
    context: EvaluationOperationContext,
    result: object,
    *,
    wall_clock_elapsed_sec: float,
    evaluation_accounting: Callable[[object], Mapping[str, object]],
) -> EvaluationObservation:
    """Build an observation from the evaluator's real result and accounting."""

    accounting = dict(evaluation_accounting(result))
    status = _status_for_result(result)
    error = _bounded_error(getattr(result, "error", None))
    stage_names = [
        str(getattr(stage, "name"))
        for stage in getattr(result, "stages", [])
        if isinstance(getattr(stage, "name", None), str)
    ][: _MAX_STAGE_NAMES]
    identity = _observation_identity_payload(
        context,
        status=status,
        error=error,
        is_valid=bool(getattr(result, "is_valid", False)),
        accounting=accounting,
        stage_names=stage_names,
    )
    observation_id = hashlib.sha256(_canonical_json(identity).encode("utf-8")).hexdigest()
    evaluator_elapsed_sec = float(getattr(result, "elapsed_sec", 0.0))
    wall_clock_elapsed_sec = float(wall_clock_elapsed_sec)
    if not math.isfinite(evaluator_elapsed_sec) or evaluator_elapsed_sec < 0.0:
        evaluator_elapsed_sec = 0.0
    if not math.isfinite(wall_clock_elapsed_sec) or wall_clock_elapsed_sec < 0.0:
        wall_clock_elapsed_sec = 0.0
    fitness = float(getattr(result, "fitness", 0.0))
    if not math.isfinite(fitness):
        fitness = 0.0
    return EvaluationObservation(
        context=context,
        observation_id=observation_id,
        status=status,
        is_valid=bool(getattr(result, "is_valid", False)),
        fitness=fitness,
        error=error,
        accounting=accounting,
        evaluator_elapsed_sec=evaluator_elapsed_sec,
        wall_clock_elapsed_sec=wall_clock_elapsed_sec,
        stage_names=stage_names,
    )


def _acknowledgement_mapping(value: object) -> Mapping[str, object] | None:
    if isinstance(value, DurableObservationAcknowledgement):
        return value.to_dict()
    if isinstance(value, Mapping):
        return value
    return None


def validate_durable_acknowledgement(
    value: object,
    *,
    operation_id: str,
    checkpoint_id: str,
    state_artifact_sha256: str | None = None,
) -> dict[str, object]:
    """Validate and bound a callback acknowledgement."""

    mapping = _acknowledgement_mapping(value)
    if mapping is None:
        raise EvaluationObservationError(
            "observation callback must return a durable acknowledgement object",
            callback_kind="acknowledgement",
        )
    if mapping.get("operation_id") != operation_id:
        raise EvaluationObservationError(
            "durable acknowledgement operation_id does not match the evaluation",
            callback_kind="acknowledgement",
        )
    ack_checkpoint_id = mapping.get("checkpoint_id", mapping.get("observation_id"))
    if ack_checkpoint_id != checkpoint_id:
        raise EvaluationObservationError(
            "durable acknowledgement checkpoint_id does not match the evaluation",
            callback_kind="acknowledgement",
        )
    if state_artifact_sha256 is not None and mapping.get("state_artifact_sha256") != state_artifact_sha256:
        raise EvaluationObservationError(
            "durable acknowledgement state_artifact_sha256 does not match the checkpoint",
            callback_kind="acknowledgement",
        )
    if mapping.get("durable") is not True or mapping.get("acknowledged") is not True:
        raise EvaluationObservationError(
            "callback acknowledgement must set durable=true and acknowledged=true",
            callback_kind="acknowledgement",
        )
    receipt = mapping.get("receipt")
    if not isinstance(receipt, str) or not receipt or len(receipt) > _MAX_RECEIPT_CHARS:
        raise EvaluationObservationError(
            "durable acknowledgement receipt must be bounded non-empty text",
            callback_kind="acknowledgement",
        )
    return {
        "schema": EVALUATION_ACKNOWLEDGEMENT_SCHEMA,
        "operation_id": operation_id,
        "checkpoint_id": checkpoint_id,
        "state_artifact_sha256": state_artifact_sha256
        if state_artifact_sha256 is not None
        else mapping.get("state_artifact_sha256"),
        "receipt": redact_sensitive_text(receipt),
        "durable": True,
        "acknowledged": True,
    }


OperationObservationCallback = Callable[[EvaluationObservation], object]
OperationCheckpointCallback = Callable[[EvaluationCheckpoint], object]
