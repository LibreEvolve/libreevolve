"""Static, offline provider capability lookup records and their validation.

A capability record says, for one configured backend, what LibreEvolve knows
locally about that provider: which request parameters and client-context
fields it accepts, where its credential comes from (never the credential),
and why no local prompt token counter is enabled.  Every value is derived
from the backend registry (:mod:`libreevolve.llm.backend_registry`),
:mod:`libreevolve.llm.request_params`, :mod:`libreevolve.llm.client_context`
and :mod:`libreevolve.llm.tokenization`; this module adds no provider facts
of its own, so the policy cannot drift from what the runtime enforces.

Nothing is looked up remotely.  Live model registries, provider API
versions and account availability are recorded as not queried, and the
validator rejects any record that claims otherwise.  Client-context values
such as ``base_url`` or ``host`` are recorded by field name only, so
endpoints and internal hostnames never reach the policy.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.llm.backend_registry import (
    BACKEND_REGISTRY_SCHEMA,
    BACKEND_TYPES,
    CUSTOM_BACKEND_TYPE,
    builtin_backend_registry,
    validate_backend_registry_specs,
)
from libreevolve.llm.client_context import PROVIDER_CLIENT_CONTEXT_FIELDS
from libreevolve.llm.diagnostics_policy import find_sensitive_material
from libreevolve.llm.ensemble import validate_backend_model_id
from libreevolve.llm.request_params import provider_request_parameter_fields
from libreevolve.llm.tokenization import provider_token_counter_unavailable_reason

PROVIDER_CAPABILITY_LOOKUP_POLICY_SCHEMA = "libreevolve.provider_capability_lookup_policy.v1"
PROVIDER_CAPABILITY_LOOKUP_READINESS_SCHEMA = (
    "libreevolve.provider_capability_lookup_readiness.v1"
)
PROVIDER_CAPABILITY_RECORD_SCHEMA = "libreevolve.provider_capability_record.v1"
PROVIDER_CAPABILITY_LOOKUP_POLICY = "local_static_validation_no_live_provider_lookup"
CUSTOM_BACKEND_CREDENTIAL_SOURCE = "custom_backend_not_recorded"
OPENAI_API_MODE_POLICY_REF = "libreevolve.llm.openai_compat.resolve_openai_api_mode"
_MAX_ERROR_CHARS = 300

CORE_LOCAL_VALIDATION = (
    "backend_type_and_supported_key_schema",
    "manifest_safe_model_identifier",
    "provider_request_parameter_bounds",
    "manifest_safe_client_context_fields",
)
OPENAI_LOCAL_VALIDATION = (
    "openai_api_mode_enum_and_reasoning_effort_route",
    "openai_model_family_reasoning_effort_static_compatibility",
)
CUSTOM_LOCAL_VALIDATION = (
    "custom_backend_import_path_syntax",
    "custom_backend_kwargs_manifest_safety",
)
_LOCAL_VALIDATION_VOCABULARY = frozenset(
    (*CORE_LOCAL_VALIDATION, *OPENAI_LOCAL_VALIDATION, *CUSTOM_LOCAL_VALIDATION)
)
_READINESS_FALSE_FIELDS = (
    "live_model_registry_lookup",
    "provider_service_api_version_lookup",
    "provider_account_availability_validation",
)
_RECORD_FALSE_FIELDS = (
    "live_model_registry_lookup",
    "provider_service_api_version_lookup",
    "provider_account_availability_check",
)
_REMAINING_GAP = (
    "live_model_registry_lookup",
    "provider_service_api_version_lookup",
    "provider_account_availability_validation",
)
_POLICY_CONSTANTS = {
    "schema": PROVIDER_CAPABILITY_LOOKUP_POLICY_SCHEMA,
    "policy": PROVIDER_CAPABILITY_LOOKUP_POLICY,
    "backend_registry_schema": BACKEND_REGISTRY_SCHEMA,
    "live_lookup": "unsupported",
    "offline_operation": "supported",
    "network_calls_before_run": "none_for_capability_discovery",
    "provider_model_registry": "not_queried",
    "provider_service_api_version": "not_queried",
    "provider_account_availability": "not_checked",
}
_POLICY_FIELDS = frozenset(
    (*_POLICY_CONSTANTS, "capability_readiness", "record_count", "records", "records_sha256")
)
_READINESS_FIELDS = frozenset(("schema", *_READINESS_FALSE_FIELDS, "remaining_gap"))
_RECORD_FIELDS = frozenset(
    {
        "schema",
        "backend_index",
        "provider",
        "model",
        "credential_source",
        "optional_dependency",
        "request_parameter_fields",
        "request_parameters_configured",
        "client_context_fields",
        "client_context_configured",
        "prompt_token_counter_reason",
        "local_validation",
        "api_mode_policy_ref",
        "offline_compatible",
        *_RECORD_FALSE_FIELDS,
    }
)


class ProviderCapabilityPolicyError(ValueError):
    """Backend specs could not be turned into capability records."""


@dataclass(frozen=True)
class ProviderCapabilityIssue:
    code: str
    message: str


@dataclass(frozen=True)
class ProviderCapabilityValidation:
    ok: bool
    static_lookup_ready: bool
    live_lookup_ready: bool
    record_count: int
    issues: tuple[ProviderCapabilityIssue, ...]


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------


def expected_provider_capabilities(provider: str) -> dict[str, object]:
    """Return the registry-derived capability fields for ``provider``.

    Raises :class:`ProviderCapabilityPolicyError` for an unknown type.
    """
    if provider not in BACKEND_TYPES:
        raise ProviderCapabilityPolicyError(
            f"provider must be one of {sorted(BACKEND_TYPES)}"
        )
    if provider == CUSTOM_BACKEND_TYPE:
        credential_source: str = CUSTOM_BACKEND_CREDENTIAL_SOURCE
        optional_dependency = None
        local_validation = [*CORE_LOCAL_VALIDATION, *CUSTOM_LOCAL_VALIDATION]
    else:
        entry = builtin_backend_registry()[provider]
        credential_source = str(entry["credential_source"])
        optional_dependency = entry["optional_dependency"]
        local_validation = list(CORE_LOCAL_VALIDATION)
        if provider == "openai":
            local_validation.extend(OPENAI_LOCAL_VALIDATION)
    return {
        "credential_source": credential_source,
        "optional_dependency": optional_dependency,
        "request_parameter_fields": sorted(provider_request_parameter_fields(provider)),
        "client_context_fields": sorted(PROVIDER_CLIENT_CONTEXT_FIELDS.get(provider, frozenset())),
        "prompt_token_counter_reason": provider_token_counter_unavailable_reason(provider),
        "local_validation": local_validation,
        "api_mode_policy_ref": OPENAI_API_MODE_POLICY_REF if provider == "openai" else None,
    }


def build_provider_capability_record(spec: Mapping[str, Any], backend_index: int) -> dict:
    """Build one capability record from an already-normalized backend spec."""
    provider = spec.get("type")
    if not isinstance(provider, str):
        raise ProviderCapabilityPolicyError(f"backends[{backend_index}].type must be a string")
    expected = expected_provider_capabilities(provider)
    model = spec.get("model")
    if model is not None:
        try:
            model = validate_backend_model_id(model, field=f"backends[{backend_index}].model")
        except ValueError as exc:
            raise ProviderCapabilityPolicyError(_safe_error(exc)) from None
    configured_params = sorted(set(spec) & set(expected["request_parameter_fields"]))  # type: ignore[arg-type]
    configured_context = sorted(set(spec) & set(expected["client_context_fields"]))  # type: ignore[arg-type]
    record: dict[str, object] = {
        "schema": PROVIDER_CAPABILITY_RECORD_SCHEMA,
        "backend_index": backend_index,
        "provider": provider,
        "model": model,
        **expected,
        "request_parameters_configured": configured_params,
        "client_context_configured": configured_context,
        "offline_compatible": True,
    }
    for field in _RECORD_FALSE_FIELDS:
        record[field] = False
    return record


def build_provider_capability_lookup_policy(specs: Sequence[Mapping[str, Any]]) -> dict:
    """Build the manifest-visible capability policy for configured backends.

    ``specs`` are raw backend specs; they pass through the registry's own
    validation first, so a policy is only built for configs the runtime
    would accept.  Errors are redacted before they are raised.
    """
    try:
        normalized = validate_backend_registry_specs(list(specs))
    except (TypeError, ValueError) as exc:
        raise ProviderCapabilityPolicyError(_safe_error(exc)) from None
    if not normalized:
        raise ProviderCapabilityPolicyError("at least one backend spec is required")
    records = [build_provider_capability_record(spec, index) for index, spec in enumerate(normalized)]
    return {
        **_POLICY_CONSTANTS,
        "capability_readiness": {
            "schema": PROVIDER_CAPABILITY_LOOKUP_READINESS_SCHEMA,
            **{field: False for field in _READINESS_FALSE_FIELDS},
            "remaining_gap": list(_REMAINING_GAP),
        },
        "record_count": len(records),
        "records": records,
        "records_sha256": _records_sha256(records),
    }


def _records_sha256(records: object) -> str:
    payload = json.dumps(records, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _safe_error(exc: BaseException) -> str:
    return redact_sensitive_text(str(exc))[:_MAX_ERROR_CHARS]


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def validate_provider_capability_lookup_policy(
    policy: object | str | Path,
) -> ProviderCapabilityValidation:
    """Strictly validate a capability policy dict or JSON file."""
    data, read_issues = _load_policy(policy)
    if data is None:
        return ProviderCapabilityValidation(False, False, False, 0, tuple(read_issues))
    issues: list[ProviderCapabilityIssue] = []
    for finding in find_sensitive_material(data):
        issues.append(
            ProviderCapabilityIssue(
                f"sensitive_{finding.code}",
                f"{finding.path} carries sensitive material ({finding.code})",
            )
        )
    _fields(data, _POLICY_FIELDS, "policy", issues)
    for field, expected in _POLICY_CONSTANTS.items():
        if data.get(field) != expected:
            issues.append(
                ProviderCapabilityIssue(f"invalid_{field}", f"{field} must be {expected!r}")
            )
    _validate_readiness(data.get("capability_readiness"), issues)
    records = _validate_records(data.get("records"), issues)
    count = data.get("record_count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        issues.append(
            ProviderCapabilityIssue("invalid_record_count", "record_count must be a non-negative integer")
        )
    elif isinstance(data.get("records"), list) and count != len(data["records"]):
        issues.append(
            ProviderCapabilityIssue("record_count_mismatch", "record_count must match records")
        )
    _validate_hash(data.get("records_sha256"), data.get("records"), issues)
    ok = not issues
    return ProviderCapabilityValidation(
        ok=ok,
        static_lookup_ready=ok,
        live_lookup_ready=False,
        record_count=len(records),
        issues=tuple(issues),
    )


def _load_policy(
    policy: object | str | Path,
) -> tuple[dict[str, Any] | None, list[ProviderCapabilityIssue]]:
    if isinstance(policy, Mapping):
        return dict(policy), []
    if isinstance(policy, (str, Path)):
        try:
            loaded = json.loads(
                Path(policy).read_text(encoding="utf-8"), parse_constant=_reject_constant
            )
        except OSError as exc:
            return None, [
                ProviderCapabilityIssue(
                    "read_error",
                    f"failed to read provider capability policy ({exc.__class__.__name__})",
                )
            ]
        except ValueError:
            return None, [
                ProviderCapabilityIssue("invalid_json", "provider capability policy is not strict JSON")
            ]
        if isinstance(loaded, dict):
            return loaded, []
    return None, [
        ProviderCapabilityIssue("invalid_shape", "provider capability policy must be a JSON object")
    ]


def _reject_constant(token: str) -> float:
    raise ValueError(f"non-finite JSON constant {token}")


def _fields(
    data: Mapping[str, Any],
    allowed: frozenset[str],
    scope: str,
    issues: list[ProviderCapabilityIssue],
) -> None:
    unknown = [key for key in data if key not in allowed]
    if unknown:
        issues.append(
            ProviderCapabilityIssue(
                f"unknown_{scope}_fields", f"{scope} has {len(unknown)} unsupported field(s)"
            )
        )
    missing = sorted(allowed - set(data))
    if missing:
        issues.append(
            ProviderCapabilityIssue(
                f"missing_{scope}_fields", f"{scope} is missing required fields: {missing}"
            )
        )


def _validate_readiness(value: object, issues: list[ProviderCapabilityIssue]) -> None:
    if not isinstance(value, Mapping):
        issues.append(
            ProviderCapabilityIssue(
                "invalid_capability_readiness", "capability_readiness must be an object"
            )
        )
        return
    _fields(value, _READINESS_FIELDS, "capability_readiness", issues)
    if value.get("schema") != PROVIDER_CAPABILITY_LOOKUP_READINESS_SCHEMA:
        issues.append(
            ProviderCapabilityIssue(
                "invalid_capability_readiness_schema", "capability_readiness schema is unsupported"
            )
        )
    for field in _READINESS_FALSE_FIELDS:
        if value.get(field) is not False:
            issues.append(
                ProviderCapabilityIssue(
                    f"{field}_overclaim",
                    f"capability_readiness.{field} must remain false until implemented",
                )
            )
    gap = value.get("remaining_gap")
    if not isinstance(gap, list) or not all(isinstance(item, str) and item for item in gap):
        issues.append(
            ProviderCapabilityIssue(
                "invalid_capability_readiness_remaining_gap",
                "capability_readiness.remaining_gap must be a string list",
            )
        )
    elif not set(_REMAINING_GAP) <= set(gap):
        issues.append(
            ProviderCapabilityIssue(
                "incomplete_capability_readiness_remaining_gap",
                "capability_readiness.remaining_gap must name every unimplemented lookup",
            )
        )


def _validate_records(value: object, issues: list[ProviderCapabilityIssue]) -> list[dict]:
    if not isinstance(value, list) or not value:
        issues.append(
            ProviderCapabilityIssue("invalid_records", "records must be a non-empty list")
        )
        return []
    records: list[dict] = []
    for position, item in enumerate(value):
        scope = f"records[{position}]"
        if not isinstance(item, Mapping):
            issues.append(ProviderCapabilityIssue("invalid_record", f"{scope} must be an object"))
            continue
        records.append(dict(item))
        index = item.get("backend_index")
        if index != position or isinstance(index, bool):
            issues.append(
                ProviderCapabilityIssue(
                    "invalid_backend_index",
                    f"{scope}.backend_index must equal its position in records",
                )
            )
        _validate_record(item, scope, issues)
    return records


def _validate_record(
    record: Mapping[str, Any], scope: str, issues: list[ProviderCapabilityIssue]
) -> None:
    _fields(record, _RECORD_FIELDS, "record", issues)
    if record.get("schema") != PROVIDER_CAPABILITY_RECORD_SCHEMA:
        issues.append(
            ProviderCapabilityIssue("invalid_record_schema", f"{scope}.schema is unsupported")
        )
    provider = record.get("provider")
    if not isinstance(provider, str) or provider not in BACKEND_TYPES:
        issues.append(
            ProviderCapabilityIssue(
                "invalid_provider", f"{scope}.provider must be one of {sorted(BACKEND_TYPES)}"
            )
        )
        return
    model = record.get("model")
    if model is None:
        if provider != CUSTOM_BACKEND_TYPE:
            issues.append(
                ProviderCapabilityIssue("invalid_model", f"{scope}.model is required for {provider}")
            )
    else:
        try:
            validate_backend_model_id(model)
        except ValueError:
            issues.append(
                ProviderCapabilityIssue(
                    "invalid_model", f"{scope}.model must be a manifest-safe model identifier"
                )
            )
    expected = expected_provider_capabilities(provider)
    for field, value in expected.items():
        if field == "local_validation":
            continue
        if record.get(field) != value:
            issues.append(
                ProviderCapabilityIssue(
                    f"registry_mismatch_{field}",
                    f"{scope}.{field} must match the backend registry for {provider}",
                )
            )
    _validate_local_validation(
        record.get("local_validation"), expected["local_validation"], scope, issues  # type: ignore[arg-type]
    )
    for field, universe in (
        ("request_parameters_configured", expected["request_parameter_fields"]),
        ("client_context_configured", expected["client_context_fields"]),
    ):
        configured = record.get(field)
        if (
            not isinstance(configured, list)
            or not all(isinstance(item, str) for item in configured)
            or configured != sorted(set(configured))
        ):
            issues.append(
                ProviderCapabilityIssue(
                    f"invalid_{field}", f"{scope}.{field} must be a sorted unique string list"
                )
            )
        elif not set(configured) <= set(universe):  # type: ignore[arg-type]
            issues.append(
                ProviderCapabilityIssue(
                    f"unsupported_{field}",
                    f"{scope}.{field} names fields {provider} does not accept",
                )
            )
    for field in _RECORD_FALSE_FIELDS:
        if record.get(field) is not False:
            issues.append(
                ProviderCapabilityIssue(
                    f"{field}_overclaim", f"{scope}.{field} must be false for static lookup"
                )
            )
    if record.get("offline_compatible") is not True:
        issues.append(
            ProviderCapabilityIssue(
                "invalid_offline_compatible", f"{scope}.offline_compatible must be true"
            )
        )


def _validate_local_validation(
    value: object,
    required: list[str],
    scope: str,
    issues: list[ProviderCapabilityIssue],
) -> None:
    if not isinstance(value, list) or not value or not all(
        isinstance(item, str) and item for item in value
    ):
        issues.append(
            ProviderCapabilityIssue(
                "invalid_local_validation", f"{scope}.local_validation must be a non-empty string list"
            )
        )
        return
    if len(set(value)) != len(value):
        issues.append(
            ProviderCapabilityIssue(
                "duplicate_local_validation", f"{scope}.local_validation entries must be unique"
            )
        )
    if not set(value) <= _LOCAL_VALIDATION_VOCABULARY:
        issues.append(
            ProviderCapabilityIssue(
                "unknown_local_validation", f"{scope}.local_validation names unknown checks"
            )
        )
    missing = sorted(set(required) - set(value))
    if missing:
        issues.append(
            ProviderCapabilityIssue(
                "missing_required_local_validation",
                f"{scope}.local_validation is missing {missing}",
            )
        )


def _validate_hash(value: object, records: object, issues: list[ProviderCapabilityIssue]) -> None:
    if not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        issues.append(
            ProviderCapabilityIssue(
                "invalid_records_sha256", "records_sha256 must be a lowercase SHA-256 hex digest"
            )
        )
        return
    if not isinstance(records, list):
        return
    try:
        expected = _records_sha256(records)
    except (TypeError, ValueError):
        issues.append(ProviderCapabilityIssue("records_not_json", "records must be strict JSON"))
        return
    if value != expected:
        issues.append(
            ProviderCapabilityIssue(
                "records_sha256_mismatch", "records_sha256 must match the capability records"
            )
        )


__all__ = [
    "CORE_LOCAL_VALIDATION",
    "CUSTOM_BACKEND_CREDENTIAL_SOURCE",
    "OPENAI_LOCAL_VALIDATION",
    "PROVIDER_CAPABILITY_LOOKUP_POLICY",
    "PROVIDER_CAPABILITY_LOOKUP_POLICY_SCHEMA",
    "PROVIDER_CAPABILITY_LOOKUP_READINESS_SCHEMA",
    "PROVIDER_CAPABILITY_RECORD_SCHEMA",
    "ProviderCapabilityIssue",
    "ProviderCapabilityPolicyError",
    "ProviderCapabilityValidation",
    "build_provider_capability_lookup_policy",
    "build_provider_capability_record",
    "expected_provider_capabilities",
    "validate_provider_capability_lookup_policy",
]
