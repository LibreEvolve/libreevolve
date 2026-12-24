"""Strict normalization for the optional compute-budget config.

This module deliberately returns plain JSON-safe mappings.  The compute-budget
runtime primitives own their resource, spend, and limit types; this boundary
only validates the configuration that will later be used to construct those
primitives and to identify a resumable run.
"""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
import math
import re
from typing import Any

from libreevolve.core.redaction import redact_sensitive_text


COMPUTE_BUDGET_CONFIG_SCHEMA = "libreevolve.compute_budget_config.v1"
_SAFE_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_COMPUTE_BUDGET_FIELDS = frozenset(
    {
        "enabled",
        "budget_id",
        "reservation_compute_hours",
        "reservation_lease_seconds",
        "resources",
        "limits",
        "checkpoint_policy",
    }
)
_RESOURCE_FIELDS = frozenset({"cpu_cores", "memory_gib", "gpu_count"})
_LIMIT_FIELDS = frozenset(
    {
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
)
_CHECKPOINT_POLICY_FIELDS = frozenset({"every_operation", "retention"})
_FLOAT_LIMIT_FIELDS = frozenset(
    {
        "max_compute_hours",
        "max_candidate_compute_hours",
        "max_cpu_cores",
        "max_memory_gib",
        "max_gpu_count",
    }
)
_DEFAULT_RESOURCES = {
    "cpu_cores": 1.0,
    "memory_gib": 0.0,
    "gpu_count": 0.0,
}
_DEFAULT_LIMITS_ENABLED = {
    "max_compute_hours": None,
    "max_candidate_compute_hours": None,
    "max_worker_leases": 1,
    "max_cpu_cores": None,
    "max_memory_gib": None,
    "max_gpu_count": None,
    "max_provider_attempts": None,
    "max_tokens": None,
    "max_cost_microusd": None,
}
_DEFAULT_LIMITS_DISABLED = {field: None for field in _LIMIT_FIELDS}
_DEFAULT_CHECKPOINT_POLICY = {
    "every_operation": True,
    "retention": "latest_and_event_stream",
}


class ComputeBudgetConfigError(ValueError):
    """Raised when an optional compute-budget configuration is invalid."""


def normalize_compute_budget_config(
    value: object,
    *,
    run_id: str,
) -> dict[str, Any] | None:
    """Validate and normalize one optional compute-budget mapping.

    ``None`` means the feature was absent and preserves the legacy synchronous
    budget path.  An explicit disabled mapping remains visible as a normalized
    mapping, but all of its limits are null and it cannot construct a runtime
    compute budget.  Returned mappings are newly allocated and contain only
    finite JSON-safe scalar values and plain nested dictionaries.
    """

    if value is None:
        return None
    data = _mapping(value, "compute_budget")
    _reject_unknown(data, _COMPUTE_BUDGET_FIELDS, "compute_budget")
    if "enabled" not in data:
        raise ComputeBudgetConfigError("compute_budget.enabled is required")
    enabled = _bool(data["enabled"], "compute_budget.enabled")

    safe_run_id = _safe_identifier(run_id, "run_id")
    if "budget_id" in data:
        budget_id = _safe_identifier(data["budget_id"], "compute_budget.budget_id")
    else:
        # Config.run_id is already validated and is unique to the run by
        # default.  Reusing it avoids a shared global "default" identity.
        budget_id = safe_run_id

    reservation_compute_hours = _positive_number(
        data.get("reservation_compute_hours", 0.001),
        "compute_budget.reservation_compute_hours",
    )
    reservation_lease_seconds = _positive_number(
        data.get("reservation_lease_seconds", 3600.0),
        "compute_budget.reservation_lease_seconds",
    )
    resources = _normalize_resources(data.get("resources"), "compute_budget.resources")
    limits = _normalize_limits(
        data.get("limits"),
        "compute_budget.limits",
        enabled=enabled,
    )
    checkpoint_policy = _normalize_checkpoint_policy(
        data.get("checkpoint_policy"),
        "compute_budget.checkpoint_policy",
        enabled=enabled,
    )

    return {
        "enabled": enabled,
        "budget_id": budget_id,
        "reservation_compute_hours": reservation_compute_hours,
        "reservation_lease_seconds": reservation_lease_seconds,
        "resources": resources,
        "limits": limits,
        "checkpoint_policy": checkpoint_policy,
    }


def compute_budget_config_sha256(value: Mapping[str, Any] | None) -> str:
    """Return the canonical SHA-256 of a normalized effective config.

    The input is expected to be the output of
    :func:`normalize_compute_budget_config`; ``None`` is the canonical JSON
    value for an absent feature.  Hashing the normalized JSON rather than raw
    YAML makes equivalent configuration spellings produce the same identity.
    """

    if value is not None and not isinstance(value, Mapping):
        raise ComputeBudgetConfigError("compute_budget config must be a mapping or null")
    try:
        payload = json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ComputeBudgetConfigError(
            "compute_budget config must be strict JSON with finite values"
        ) from exc
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _mapping(value: object, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ComputeBudgetConfigError(f"{field} must be a mapping")
    return dict(value)


def _reject_unknown(
    value: Mapping[object, object],
    allowed: set[str] | frozenset[str],
    field: str,
) -> None:
    non_string = sorted(repr(key) for key in value if not isinstance(key, str))
    if non_string:
        raise ComputeBudgetConfigError(
            f"{field} keys must be strings; got {', '.join(non_string)}"
        )
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ComputeBudgetConfigError(f"{field} has unknown field(s): {unknown}")


def _bool(value: object, field: str) -> bool:
    if not isinstance(value, bool):
        raise ComputeBudgetConfigError(f"{field} must be boolean")
    return value


def _number(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ComputeBudgetConfigError(f"{field} must be a finite number")
    try:
        normalized = float(value)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ComputeBudgetConfigError(f"{field} must be a finite number") from exc
    if not math.isfinite(normalized):
        raise ComputeBudgetConfigError(f"{field} must be a finite number")
    return normalized


def _non_negative_number(value: object, field: str) -> float:
    normalized = _number(value, field)
    if normalized < 0.0:
        raise ComputeBudgetConfigError(f"{field} must be >= 0")
    return normalized


def _positive_number(value: object, field: str) -> float:
    normalized = _number(value, field)
    if normalized <= 0.0:
        raise ComputeBudgetConfigError(f"{field} must be > 0")
    return normalized


def _non_negative_integer(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ComputeBudgetConfigError(f"{field} must be an integer >= 0")
    if value < 0:
        raise ComputeBudgetConfigError(f"{field} must be an integer >= 0")
    return value


def _safe_identifier(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise ComputeBudgetConfigError(f"{field} must be a manifest-safe identifier")
    if redact_sensitive_text(value) != value:
        raise ComputeBudgetConfigError(f"{field} must be a manifest-safe identifier")
    if _SAFE_IDENTIFIER_RE.fullmatch(value) is None:
        raise ComputeBudgetConfigError(f"{field} must be a manifest-safe identifier")
    return value


def _normalize_resources(value: object, field: str) -> dict[str, float]:
    data = {} if value is None else _mapping(value, field)
    _reject_unknown(data, _RESOURCE_FIELDS, field)
    return {
        name: _non_negative_number(data.get(name, default), f"{field}.{name}")
        for name, default in _DEFAULT_RESOURCES.items()
    }


def _normalize_limits(
    value: object,
    field: str,
    *,
    enabled: bool,
) -> dict[str, int | float | None]:
    data = {} if value is None else _mapping(value, field)
    _reject_unknown(data, _LIMIT_FIELDS, field)
    defaults = _DEFAULT_LIMITS_ENABLED if enabled else _DEFAULT_LIMITS_DISABLED
    normalized: dict[str, int | float | None] = {}
    for name in _LIMIT_FIELDS:
        raw = data.get(name, defaults[name])
        if name in _FLOAT_LIMIT_FIELDS:
            normalized[name] = (
                None
                if raw is None
                else _non_negative_number(raw, f"{field}.{name}")
            )
        else:
            normalized[name] = (
                None
                if raw is None
                else _non_negative_integer(raw, f"{field}.{name}")
            )
        if not enabled and name in data and normalized[name] is not None:
            raise ComputeBudgetConfigError(
                f"{field}.{name} must be null when compute_budget.enabled is false"
            )
    return {name: normalized[name] for name in sorted(normalized)}


def _normalize_checkpoint_policy(
    value: object,
    field: str,
    *,
    enabled: bool,
) -> dict[str, Any]:
    data = {} if value is None else _mapping(value, field)
    _reject_unknown(data, _CHECKPOINT_POLICY_FIELDS, field)
    every_operation = _bool(
        data.get("every_operation", _DEFAULT_CHECKPOINT_POLICY["every_operation"]),
        f"{field}.every_operation",
    )
    if enabled and not every_operation:
        raise ComputeBudgetConfigError(
            f"{field}.every_operation must be true when compute_budget.enabled is true"
        )
    retention = data.get("retention", _DEFAULT_CHECKPOINT_POLICY["retention"])
    if retention != "latest_and_event_stream":
        raise ComputeBudgetConfigError(
            f"{field}.retention must be 'latest_and_event_stream'"
        )
    return {
        "every_operation": every_operation,
        "retention": retention,
    }


__all__ = [
    "COMPUTE_BUDGET_CONFIG_SCHEMA",
    "ComputeBudgetConfigError",
    "compute_budget_config_sha256",
    "normalize_compute_budget_config",
]
