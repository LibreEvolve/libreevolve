"""Strict validation and redaction of LLM provider diagnostics summaries.

``LLMEnsemble.provider_diagnostics_summary`` aggregates the bounded call
history into per-backend counters.  This module checks that a summary (live
or loaded from a saved run) has exactly the documented shape, that its
totals agree with its backend records, that it claims no live pricing, raw
provider payloads or remote provider defaults, and that it carries no
sensitive material.

Sensitive material is detected three ways, and the same scanner is shared by
the capability and feedback-calibration policies:

* **exact keys**: mapping keys such as ``api_key``, ``authorization``,
  ``headers``, ``cookie`` or ``raw_prompt`` are never allowed, whatever
  their value;
* **secret patterns**: any key or string that
  :func:`libreevolve.core.redaction.redact_sensitive_text` would change;
* **internal hostnames**: URLs, IPv4 addresses, ``localhost`` and private
  DNS suffixes such as ``.internal``, ``.local`` or ``.corp``.

Issue messages name a field path, never the offending value, so a rejected
summary can be logged safely.  Validation is local and makes no network
calls.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.llm.quarantine_cooldown import QUARANTINE_COOLDOWN_STATE_SCHEMA
from libreevolve.llm.usage_provenance import validate_usage_provenance_summary
from libreevolve.llm.ensemble import (
    LLM_PROVIDER_DIAGNOSTICS_SCHEMA,
    LLM_PROVIDER_PRICING_READINESS_SCHEMA,
)

LLM_PROVIDER_DIAGNOSTICS_POLICY = "bounded_retained_call_history_provider_diagnostics"
LLM_PROVIDER_DIAGNOSTICS_VALIDATION_SCHEMA = (
    "libreevolve.llm_provider_diagnostics_validation.v1"
)
SENSITIVE_MATERIAL_POLICY = "exact_key_pattern_and_internal_host_scan_v1"
REDACTED_PLACEHOLDER = "[REDACTED]"
REDACTED_HOST_PLACEHOLDER = "[REDACTED_HOST]"
REDACTED_KEY_PLACEHOLDER = "[REDACTED_KEY]"

# Keys that may never appear in a manifest-visible record, compared after
# lower-casing and mapping ``-`` to ``_``.
FORBIDDEN_EXACT_KEYS = frozenset(
    {
        "access_token",
        "api_key",
        "apikey",
        "auth",
        "authorization",
        "bearer",
        "bearer_token",
        "client_secret",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "headers",
        "http_headers",
        "id_token",
        "messages",
        "password",
        "private_key",
        "prompt",
        "prompt_text",
        "proxy_authorization",
        "raw_prompt",
        "refresh_token",
        "request_headers",
        "response_headers",
        "secret",
        "session_token",
        "set_cookie",
        "system_prompt",
        "token",
        "x_api_key",
    }
)
# Substrings that mark a key as credential-bearing even when the exact name
# is new (``openai_api_key``, ``db_password``, ...).
FORBIDDEN_KEY_MARKERS = (
    "api_key",
    "apikey",
    "authorization",
    "client_secret",
    "cookie",
    "password",
    "private_key",
    "secret_key",
)

_URL_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]{1,20}://\S+")
_IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_INTERNAL_HOST_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"(?:localhost"
    r"|(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:internal|local|localdomain|lan|corp|intranet|home\.arpa|svc))"
    r"(?![A-Za-z0-9-])"
)
_HEX_64 = re.compile(r"[0-9a-f]{64}")
_MAX_SCAN_DEPTH = 32

_EXPECTED_STATUS = "snapshot"
_EXPECTED_SOURCE = "LLMEnsemble.call_history"
_TOP_LEVEL_FIELDS = frozenset(
    {
        "schema",
        "policy",
        "status",
        "source",
        "call_history_retention",
        "totals",
        "backend_count",
        "backends",
        "records_sha256",
        "pricing_readiness",
        "limitations",
    }
)
_RETENTION_FIELDS = frozenset(
    {"policy", "max_records", "retained_records", "total_records", "dropped_records"}
)
_REQUIRED_LIMITATIONS = frozenset(
    {
        "retained_call_history_window_only",
        "provider_response_error_text_retention_follows_configured_modes",
        "bounded_scalar_provider_diagnostics_not_full_raw_provider_payloads",
        "configured_cost_estimates_not_live_provider_pricing",
        "local_backend_defaults_not_remote_provider_defaults",
    }
)
_SHARED_COUNT_FIELDS = (
    "usage_record_count",
    "provider_response_retention_record_count",
    "provider_response_hash_count",
    "provider_response_text_retained_count",
    "provider_response_stored_chars",
    "provider_response_redacted_count",
    "provider_response_truncated_count",
    "provider_error_retention_record_count",
    "provider_error_hash_count",
    "provider_error_text_retained_count",
    "provider_error_stored_chars",
    "provider_error_redacted_count",
    "provider_error_truncated_count",
    "provider_diagnostics_record_count",
    "provider_diagnostic_item_count",
    "provider_diagnostic_omitted_item_count",
    "cost_estimate_count",
    "cost_not_estimated_count",
    "configured_pricing_estimate_count",
    "live_pricing_record_count",
    "backend_defaults_record_count",
)
_TOTAL_COUNT_FIELDS = ("call_count", *_SHARED_COUNT_FIELDS)
_BACKEND_COUNT_FIELDS = (
    "calls",
    "successes",
    "failures",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    *_SHARED_COUNT_FIELDS,
)
_RETENTION_COUNTER_FIELDS = (
    "provider_response_retention_modes",
    "provider_response_retention_policies",
    "provider_error_retention_modes",
    "provider_error_retention_policies",
)
_BACKEND_ONLY_COUNTER_FIELDS = (
    "diagnostic_keys",
    "cost_status_reasons",
    "backend_default_api_modes",
)
_TOTAL_FIELDS = frozenset((*_TOTAL_COUNT_FIELDS, *_RETENTION_COUNTER_FIELDS))
_BACKEND_FIELDS = frozenset(
    (
        "backend_idx",
        "backend_name",
        "api_mode",
        *_BACKEND_COUNT_FIELDS,
        *_RETENTION_COUNTER_FIELDS,
        *_BACKEND_ONLY_COUNTER_FIELDS,
    )
)
_PRICING_READINESS_FIELDS = frozenset(
    {
        "schema",
        "live_provider_pricing",
        "provider_default_rate_capture",
        "account_model_specific_pricing",
        "remaining_gap",
    }
)
_PRICING_READINESS_FALSE_FIELDS = (
    "live_provider_pricing",
    "provider_default_rate_capture",
    "account_model_specific_pricing",
)
_CONFIGURED_ESTIMATE_REASON = "estimated_from_configured_rate_and_provider_total_tokens"


# ---------------------------------------------------------------------------
# Sensitive-material scanning (shared with capability and calibration policy)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SensitiveFinding:
    """One piece of sensitive material, located by a value-free path."""

    code: str
    path: str


def is_forbidden_key(key: object) -> bool:
    """Return whether ``key`` names a credential, header or prompt field."""
    if not isinstance(key, str):
        return False
    normalized = key.strip().lower().replace("-", "_")
    if normalized in FORBIDDEN_EXACT_KEYS:
        return True
    return any(marker in normalized for marker in FORBIDDEN_KEY_MARKERS)


def contains_internal_host(text: str) -> bool:
    """Return whether ``text`` names a URL, IPv4 address or private host."""
    return bool(
        _URL_RE.search(text) or _IPV4_RE.search(text) or _INTERNAL_HOST_RE.search(text)
    )


def contains_secret_pattern(text: str) -> bool:
    """Return whether the shared redaction grammar would change ``text``."""
    return redact_sensitive_text(text) != text


def find_sensitive_material(value: object, path: str = "$") -> list[SensitiveFinding]:
    """Scan keys and strings of a JSON-like value for sensitive material.

    Paths never contain the offending text: a key that is itself sensitive
    is shown as ``[REDACTED_KEY]``.
    """
    findings: list[SensitiveFinding] = []
    _scan(value, path, 0, findings)
    return findings


def _scan(value: object, path: str, depth: int, findings: list[SensitiveFinding]) -> None:
    if depth > _MAX_SCAN_DEPTH:
        findings.append(SensitiveFinding("value_too_deep", path))
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_text = key if isinstance(key, str) else repr(key)
            key_codes = _string_codes(key_text)
            if is_forbidden_key(key_text):
                key_codes.insert(0, "forbidden_key")
            child = f"{path}.{REDACTED_KEY_PLACEHOLDER if key_codes else key_text}"
            for code in key_codes:
                findings.append(SensitiveFinding(code, child))
            if "forbidden_key" in key_codes:
                continue
            _scan(item, child, depth + 1, findings)
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _scan(item, f"{path}[{index}]", depth + 1, findings)
        return
    if isinstance(value, str):
        for code in _string_codes(value):
            findings.append(SensitiveFinding(code, path))


def _string_codes(text: str) -> list[str]:
    codes: list[str] = []
    if contains_secret_pattern(text):
        codes.append("secret_pattern")
    if contains_internal_host(text):
        codes.append("internal_hostname")
    return codes


def redact_sensitive_value(value: object) -> object:
    """Return a JSON-like copy with sensitive material replaced.

    Forbidden keys keep their position with a ``[REDACTED]`` value; other
    sensitive keys are renamed to numbered ``[REDACTED_KEY]`` placeholders;
    strings go through the shared redaction grammar and internal hosts are
    replaced.  Non-finite floats become ``None`` so the copy stays JSON.
    """
    return _redact(value, 0)


def _redact(value: object, depth: int) -> object:
    if depth > _MAX_SCAN_DEPTH:
        return REDACTED_PLACEHOLDER
    if isinstance(value, Mapping):
        result: dict[str, object] = {}
        renamed = 0
        for key, item in value.items():
            key_text = key if isinstance(key, str) else repr(key)
            out_key = key_text
            if _string_codes(key_text):
                out_key = f"{REDACTED_KEY_PLACEHOLDER}{renamed}"
                renamed += 1
            result[out_key] = (
                REDACTED_PLACEHOLDER if is_forbidden_key(key_text) else _redact(item, depth + 1)
            )
        return result
    if isinstance(value, (list, tuple)):
        return [_redact(item, depth + 1) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def redact_text(text: str) -> str:
    """Apply the shared secret grammar, then replace internal hosts."""
    text = redact_sensitive_text(text)
    text = _URL_RE.sub(REDACTED_HOST_PLACEHOLDER, text)
    text = _IPV4_RE.sub(REDACTED_HOST_PLACEHOLDER, text)
    return _INTERNAL_HOST_RE.sub(REDACTED_HOST_PLACEHOLDER, text)


def sensitive_material_policy_record() -> dict[str, object]:
    """Describe the scanner for manifests, without any matched values."""
    return {
        "policy": SENSITIVE_MATERIAL_POLICY,
        "forbidden_exact_keys": sorted(FORBIDDEN_EXACT_KEYS),
        "forbidden_key_markers": list(FORBIDDEN_KEY_MARKERS),
        "pattern_grammar": "libreevolve.core.redaction.redact_sensitive_text",
        "internal_host_patterns": ["url_scheme", "ipv4", "localhost", "private_dns_suffix"],
        "placeholder": REDACTED_PLACEHOLDER,
    }


# ---------------------------------------------------------------------------
# Diagnostics summary validation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LLMProviderDiagnosticsIssue:
    code: str
    message: str


@dataclass(frozen=True)
class LLMProviderDiagnosticsValidation:
    ok: bool
    snapshot_ready: bool
    live_pricing_ready: bool
    raw_payload_replay_ready: bool
    backend_count: int
    issues: tuple[LLMProviderDiagnosticsIssue, ...]

    def to_record(self) -> dict[str, object]:
        return {
            "schema": LLM_PROVIDER_DIAGNOSTICS_VALIDATION_SCHEMA,
            "ok": self.ok,
            "snapshot_ready": self.snapshot_ready,
            "live_pricing_ready": self.live_pricing_ready,
            "raw_payload_replay_ready": self.raw_payload_replay_ready,
            "backend_count": self.backend_count,
            "issues": [{"code": item.code, "message": item.message} for item in self.issues],
        }


def validate_llm_provider_diagnostics_summary(
    summary: object | str | Path,
) -> LLMProviderDiagnosticsValidation:
    """Validate a provider diagnostics summary dict or JSON file."""
    data, read_issues = _load_summary(summary)
    if data is None:
        return LLMProviderDiagnosticsValidation(False, False, False, False, 0, tuple(read_issues))
    issues: list[LLMProviderDiagnosticsIssue] = []
    for finding in find_sensitive_material(data):
        issues.append(
            LLMProviderDiagnosticsIssue(
                f"sensitive_{finding.code}",
                f"{finding.path} carries sensitive material ({finding.code})",
            )
        )
    # ``usage_provenance`` (#331) is optional so older manifests still validate.
    has_usage_provenance = "usage_provenance" in data
    # ``provider_quarantine_cooldown`` (#361) appears only when a cooldown is configured.
    has_cooldown = "provider_quarantine_cooldown" in data
    allowed = set(_TOP_LEVEL_FIELDS)
    if has_usage_provenance:
        allowed.add("usage_provenance")
    if has_cooldown:
        allowed.add("provider_quarantine_cooldown")
    _unknown_fields(data, frozenset(allowed), "summary", issues)
    if has_usage_provenance:
        for code, message in validate_usage_provenance_summary(data["usage_provenance"]):
            issues.append(LLMProviderDiagnosticsIssue(code, message))
    if has_cooldown:
        cooldown = data["provider_quarantine_cooldown"]
        if not isinstance(cooldown, dict) or cooldown.get("schema") != QUARANTINE_COOLDOWN_STATE_SCHEMA:
            issues.append(
                LLMProviderDiagnosticsIssue(
                    "invalid_provider_quarantine_cooldown",
                    f"provider_quarantine_cooldown must carry schema {QUARANTINE_COOLDOWN_STATE_SCHEMA}",
                )
            )
    _expect(data, "schema", LLM_PROVIDER_DIAGNOSTICS_SCHEMA, issues)
    _expect(data, "policy", LLM_PROVIDER_DIAGNOSTICS_POLICY, issues)
    _expect(data, "status", _EXPECTED_STATUS, issues)
    _expect(data, "source", _EXPECTED_SOURCE, issues)
    _validate_retention(data.get("call_history_retention"), issues)
    totals = _validate_totals(data.get("totals"), issues)
    backends = _validate_backends(data.get("backends"), issues)
    _validate_backend_count(data.get("backend_count"), backends, data.get("backends"), issues)
    _validate_records_hash(data.get("records_sha256"), data.get("backends"), issues)
    _validate_limitations(data.get("limitations"), issues)
    _validate_pricing_readiness(data.get("pricing_readiness"), issues)
    for scope, record in _count_scopes(totals, backends):
        _validate_record_consistency(record, scope, issues)
    if totals is not None:
        _validate_totals_match_backends(totals, backends, data.get("call_history_retention"), issues)
    ok = not issues
    return LLMProviderDiagnosticsValidation(
        ok=ok,
        snapshot_ready=ok,
        live_pricing_ready=False,
        raw_payload_replay_ready=False,
        backend_count=len(backends),
        issues=tuple(issues),
    )


def render_llm_provider_diagnostics_summary(summary: object | str | Path) -> str:
    """Render a Markdown table of a validated summary, redacting every string."""
    data, _ = _load_summary(summary)
    validation = validate_llm_provider_diagnostics_summary(
        data if data is not None else summary
    )
    lines = [
        "LLM provider diagnostics",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| schema_status | {'ok' if validation.ok else 'invalid'} |",
        f"| backend_count | {validation.backend_count} |",
        "| live_pricing_ready | no |",
        "| raw_payload_replay_ready | no |",
    ]
    if data is not None and validation.ok:
        lines.extend(
            [
                "",
                "| Backend | API mode | Calls | Successes | Failures |",
                "|---|---|---|---|---|",
            ]
        )
        for record in data["backends"]:
            name = _table_text(record["backend_name"])
            mode = _table_text(record["api_mode"])
            lines.append(
                f"| {name} | {mode} | {record['calls']} | "
                f"{record['successes']} | {record['failures']} |"
            )
    if validation.issues:
        lines.extend(["", "Issues:"])
        lines.extend(f"- {item.code}: {item.message}" for item in validation.issues)
    return "\n".join(lines)


def _table_text(value: object) -> str:
    return redact_text(str(value)).replace("|", "\\|")


def _load_summary(
    summary: object | str | Path,
) -> tuple[dict[str, Any] | None, list[LLMProviderDiagnosticsIssue]]:
    if isinstance(summary, Mapping):
        return dict(summary), []
    if isinstance(summary, (str, Path)):
        try:
            loaded = json.loads(
                Path(summary).read_text(encoding="utf-8"),
                parse_constant=_reject_constant,
            )
        except OSError as exc:
            return None, [
                LLMProviderDiagnosticsIssue(
                    "read_error",
                    f"failed to read provider diagnostics summary ({exc.__class__.__name__})",
                )
            ]
        except (json.JSONDecodeError, ValueError):
            return None, [
                LLMProviderDiagnosticsIssue(
                    "invalid_json", "provider diagnostics summary is not strict JSON"
                )
            ]
        if isinstance(loaded, dict):
            return loaded, []
    return None, [
        LLMProviderDiagnosticsIssue(
            "invalid_shape", "provider diagnostics summary must be a JSON object"
        )
    ]


def _reject_constant(token: str) -> float:
    raise ValueError(f"non-finite JSON constant {token}")


def _unknown_fields(
    data: Mapping[str, Any],
    allowed: frozenset[str],
    scope: str,
    issues: list[LLMProviderDiagnosticsIssue],
) -> None:
    unknown = [key for key in data if key not in allowed]
    if unknown:
        issues.append(
            LLMProviderDiagnosticsIssue(
                f"unknown_{scope}_fields",
                f"{scope} has {len(unknown)} unsupported field(s)",
            )
        )
    missing = sorted(allowed - set(data))
    if missing:
        issues.append(
            LLMProviderDiagnosticsIssue(
                f"missing_{scope}_fields",
                f"{scope} is missing required fields: {missing}",
            )
        )


def _expect(
    data: Mapping[str, Any],
    field: str,
    expected: str,
    issues: list[LLMProviderDiagnosticsIssue],
) -> None:
    if data.get(field) != expected:
        issues.append(
            LLMProviderDiagnosticsIssue(f"invalid_{field}", f"{field} must be {expected!r}")
        )


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _validate_retention(value: object, issues: list[LLMProviderDiagnosticsIssue]) -> None:
    if not isinstance(value, Mapping):
        issues.append(
            LLMProviderDiagnosticsIssue(
                "invalid_call_history_retention", "call_history_retention must be an object"
            )
        )
        return
    _unknown_fields(value, _RETENTION_FIELDS, "call_history_retention", issues)
    if value.get("policy") != "bounded_in_memory_window":
        issues.append(
            LLMProviderDiagnosticsIssue(
                "invalid_call_history_retention_policy",
                "call_history_retention.policy must be 'bounded_in_memory_window'",
            )
        )
    counts = {}
    for field in ("max_records", "retained_records", "total_records", "dropped_records"):
        item = value.get(field)
        if not _is_count(item):
            issues.append(
                LLMProviderDiagnosticsIssue(
                    f"invalid_call_history_retention_{field}",
                    f"call_history_retention.{field} must be a non-negative integer",
                )
            )
        else:
            counts[field] = item
    if len(counts) == 4:
        if counts["retained_records"] > counts["max_records"]:
            issues.append(
                LLMProviderDiagnosticsIssue(
                    "call_history_retention_exceeds_max",
                    "retained_records cannot exceed max_records",
                )
            )
        if counts["retained_records"] + counts["dropped_records"] != counts["total_records"]:
            issues.append(
                LLMProviderDiagnosticsIssue(
                    "call_history_retention_count_mismatch",
                    "retained_records plus dropped_records must equal total_records",
                )
            )


def _validate_counts(
    data: Mapping[str, Any],
    fields: tuple[str, ...],
    scope: str,
    issues: list[LLMProviderDiagnosticsIssue],
) -> None:
    for field in fields:
        if not _is_count(data.get(field)):
            issues.append(
                LLMProviderDiagnosticsIssue(
                    f"invalid_{scope}_{field}",
                    f"{scope}.{field} must be a non-negative integer",
                )
            )


def _validate_counters(
    data: Mapping[str, Any],
    fields: tuple[str, ...],
    scope: str,
    issues: list[LLMProviderDiagnosticsIssue],
) -> None:
    for field in fields:
        value = data.get(field)
        if not isinstance(value, Mapping):
            issues.append(
                LLMProviderDiagnosticsIssue(
                    f"invalid_{scope}_{field}", f"{scope}.{field} must be an object counter"
                )
            )
            continue
        for key, count in value.items():
            if not isinstance(key, str) or not key:
                issues.append(
                    LLMProviderDiagnosticsIssue(
                        f"invalid_{scope}_{field}_key",
                        f"{scope}.{field} keys must be non-empty strings",
                    )
                )
            if not _is_count(count) or count == 0:
                issues.append(
                    LLMProviderDiagnosticsIssue(
                        f"invalid_{scope}_{field}_count",
                        f"{scope}.{field} values must be positive integers",
                    )
                )


def _validate_totals(
    value: object, issues: list[LLMProviderDiagnosticsIssue]
) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        issues.append(LLMProviderDiagnosticsIssue("invalid_totals", "totals must be an object"))
        return None
    _unknown_fields(value, _TOTAL_FIELDS, "totals", issues)
    _validate_counts(value, _TOTAL_COUNT_FIELDS, "totals", issues)
    _validate_counters(value, _RETENTION_COUNTER_FIELDS, "totals", issues)
    return dict(value)


def _validate_backends(
    value: object, issues: list[LLMProviderDiagnosticsIssue]
) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        issues.append(LLMProviderDiagnosticsIssue("invalid_backends", "backends must be a list"))
        return []
    records: list[dict[str, Any]] = []
    seen: set[tuple[object, object, object]] = set()
    for index, item in enumerate(value):
        scope = f"backends[{index}]"
        if not isinstance(item, Mapping):
            issues.append(
                LLMProviderDiagnosticsIssue("invalid_backend", f"{scope} must be an object")
            )
            continue
        records.append(dict(item))
        _unknown_fields(item, _BACKEND_FIELDS, "backend", issues)
        backend_idx = item.get("backend_idx")
        if backend_idx is not None and not _is_count(backend_idx):
            issues.append(
                LLMProviderDiagnosticsIssue(
                    "invalid_backend_idx",
                    f"{scope}.backend_idx must be null or a non-negative integer",
                )
            )
        for field in ("backend_name", "api_mode"):
            if not isinstance(item.get(field), str) or not item[field]:
                issues.append(
                    LLMProviderDiagnosticsIssue(
                        f"invalid_backend_{field}", f"{scope}.{field} must be a non-empty string"
                    )
                )
        key = (backend_idx, item.get("backend_name"), item.get("api_mode"))
        if all(isinstance(part, (int, str, type(None))) for part in key):
            if key in seen:
                issues.append(
                    LLMProviderDiagnosticsIssue(
                        "duplicate_backend_group",
                        f"{scope} repeats a backend_idx/backend_name/api_mode group",
                    )
                )
            seen.add(key)
        _validate_counts(item, _BACKEND_COUNT_FIELDS, "backend", issues)
        _validate_counters(
            item, (*_RETENTION_COUNTER_FIELDS, *_BACKEND_ONLY_COUNTER_FIELDS), "backend", issues
        )
        calls, successes, failures = (item.get(f) for f in ("calls", "successes", "failures"))
        if _is_count(calls) and _is_count(successes) and _is_count(failures):
            if successes + failures > calls:
                issues.append(
                    LLMProviderDiagnosticsIssue(
                        "backend_outcome_count_mismatch",
                        f"{scope}: successes plus failures cannot exceed calls",
                    )
                )
    return records


def _validate_backend_count(
    value: object,
    backends: list[dict[str, Any]],
    raw_backends: object,
    issues: list[LLMProviderDiagnosticsIssue],
) -> None:
    if not _is_count(value):
        issues.append(
            LLMProviderDiagnosticsIssue(
                "invalid_backend_count", "backend_count must be a non-negative integer"
            )
        )
    elif isinstance(raw_backends, list) and value != len(raw_backends):
        issues.append(
            LLMProviderDiagnosticsIssue(
                "backend_count_mismatch", "backend_count must match the backend record count"
            )
        )


def _validate_records_hash(
    value: object, raw_backends: object, issues: list[LLMProviderDiagnosticsIssue]
) -> None:
    if not isinstance(value, str) or _HEX_64.fullmatch(value) is None:
        issues.append(
            LLMProviderDiagnosticsIssue(
                "invalid_records_sha256", "records_sha256 must be a lowercase SHA-256 hex digest"
            )
        )
        return
    if not isinstance(raw_backends, list):
        return
    try:
        payload = json.dumps(raw_backends, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        issues.append(
            LLMProviderDiagnosticsIssue("backends_not_json", "backends must be strict JSON values")
        )
        return
    if value != hashlib.sha256(payload.encode("utf-8")).hexdigest():
        issues.append(
            LLMProviderDiagnosticsIssue(
                "records_sha256_mismatch", "records_sha256 must match the backend record payload"
            )
        )


def _validate_limitations(value: object, issues: list[LLMProviderDiagnosticsIssue]) -> None:
    if not isinstance(value, list) or not value or not all(
        isinstance(item, str) and item for item in value
    ):
        issues.append(
            LLMProviderDiagnosticsIssue(
                "invalid_limitations", "limitations must be a non-empty string list"
            )
        )
        return
    missing = sorted(_REQUIRED_LIMITATIONS - set(value))
    if missing:
        issues.append(
            LLMProviderDiagnosticsIssue(
                "missing_required_limitations",
                f"limitations must state retention limits: missing {missing}",
            )
        )
    if len(set(value)) != len(value):
        issues.append(
            LLMProviderDiagnosticsIssue("duplicate_limitations", "limitations must be unique")
        )


def _validate_pricing_readiness(value: object, issues: list[LLMProviderDiagnosticsIssue]) -> None:
    if not isinstance(value, Mapping):
        issues.append(
            LLMProviderDiagnosticsIssue(
                "invalid_pricing_readiness", "pricing_readiness must be an object"
            )
        )
        return
    _unknown_fields(value, _PRICING_READINESS_FIELDS, "pricing_readiness", issues)
    if value.get("schema") != LLM_PROVIDER_PRICING_READINESS_SCHEMA:
        issues.append(
            LLMProviderDiagnosticsIssue(
                "invalid_pricing_readiness_schema", "pricing_readiness schema is unsupported"
            )
        )
    for field in _PRICING_READINESS_FALSE_FIELDS:
        if value.get(field) is not False:
            issues.append(
                LLMProviderDiagnosticsIssue(
                    f"{field}_overclaim",
                    f"pricing_readiness.{field} must remain false until implemented",
                )
            )
    gap = value.get("remaining_gap")
    if not isinstance(gap, list) or not all(isinstance(item, str) and item for item in gap):
        issues.append(
            LLMProviderDiagnosticsIssue(
                "invalid_pricing_readiness_remaining_gap",
                "pricing_readiness.remaining_gap must list incomplete pricing surfaces",
            )
        )
    elif not set(_PRICING_READINESS_FALSE_FIELDS) <= set(gap):
        issues.append(
            LLMProviderDiagnosticsIssue(
                "incomplete_pricing_readiness_remaining_gap",
                "pricing_readiness.remaining_gap must name every unimplemented surface",
            )
        )


def _count_scopes(
    totals: dict[str, Any] | None, backends: list[dict[str, Any]]
) -> list[tuple[str, dict[str, Any]]]:
    scopes = [(f"backends[{index}]", record) for index, record in enumerate(backends)]
    if totals is not None:
        scopes.append(("totals", totals))
    return scopes


def _validate_record_consistency(
    record: dict[str, Any], scope: str, issues: list[LLMProviderDiagnosticsIssue]
) -> None:
    calls = record.get("call_count" if scope == "totals" else "calls")

    def count(field: str) -> int | None:
        value = record.get(field)
        return value if _is_count(value) else None

    live = count("live_pricing_record_count")
    if live is not None and live > 0:
        issues.append(
            LLMProviderDiagnosticsIssue(
                "live_pricing_not_supported",
                f"{scope} must not claim live provider pricing records",
            )
        )
    for field in ("backend_defaults_record_count", "usage_record_count", "cost_estimate_count"):
        value = count(field)
        if value is not None and _is_count(calls) and value > calls:
            issues.append(
                LLMProviderDiagnosticsIssue(
                    f"{field}_exceeds_calls", f"{scope}.{field} cannot exceed calls"
                )
            )
    estimates, configured = count("cost_estimate_count"), count("configured_pricing_estimate_count")
    if estimates is not None and configured is not None and configured > estimates:
        issues.append(
            LLMProviderDiagnosticsIssue(
                "configured_pricing_count_exceeds_cost_estimates",
                f"{scope}.configured_pricing_estimate_count cannot exceed cost_estimate_count",
            )
        )
    for prefix in ("provider_response", "provider_error"):
        records = count(f"{prefix}_retention_record_count")
        for suffix in ("hash_count", "text_retained_count", "redacted_count", "truncated_count"):
            value = count(f"{prefix}_{suffix}")
            if records is not None and value is not None and value > records:
                issues.append(
                    LLMProviderDiagnosticsIssue(
                        f"{prefix}_{suffix}_exceeds_records",
                        f"{scope}.{prefix}_{suffix} cannot exceed retention records",
                    )
                )
        retained, chars = count(f"{prefix}_text_retained_count"), count(f"{prefix}_stored_chars")
        if retained == 0 and chars not in (None, 0):
            issues.append(
                LLMProviderDiagnosticsIssue(
                    f"{prefix}_stored_chars_without_text",
                    f"{scope}.{prefix}_stored_chars must be zero when no text is retained",
                )
            )
        for kind in ("modes", "policies"):
            counter = record.get(f"{prefix}_retention_{kind}")
            if isinstance(counter, Mapping) and records is not None:
                values = [item for item in counter.values() if _is_count(item)]
                if len(values) == len(counter) and sum(values) != records:
                    issues.append(
                        LLMProviderDiagnosticsIssue(
                            f"{prefix}_retention_{kind}_count_mismatch",
                            f"{scope}.{prefix}_retention_{kind} must sum to retention records",
                        )
                    )
    if scope == "totals":
        return
    reasons = record.get("cost_status_reasons")
    not_estimated = count("cost_not_estimated_count")
    if isinstance(reasons, Mapping) and all(_is_count(item) for item in reasons.values()):
        estimated_reason = reasons.get(_CONFIGURED_ESTIMATE_REASON, 0)
        if configured is not None and estimated_reason != configured:
            issues.append(
                LLMProviderDiagnosticsIssue(
                    "configured_pricing_reason_count_mismatch",
                    f"{scope}.cost_status_reasons estimated count must match configured estimates",
                )
            )
        other = sum(v for k, v in reasons.items() if k != _CONFIGURED_ESTIMATE_REASON)
        if not_estimated is not None and other != not_estimated:
            issues.append(
                LLMProviderDiagnosticsIssue(
                    "not_estimated_reason_count_mismatch",
                    f"{scope}.cost_status_reasons must account for cost_not_estimated_count",
                )
            )
    keys = record.get("diagnostic_keys")
    items = count("provider_diagnostic_item_count")
    if isinstance(keys, Mapping) and items is not None:
        values = [item for item in keys.values() if _is_count(item)]
        if len(values) == len(keys) and sum(values) > items:
            issues.append(
                LLMProviderDiagnosticsIssue(
                    "diagnostic_keys_exceed_items",
                    f"{scope}.diagnostic_keys cannot count more than provider_diagnostic_item_count",
                )
            )
    modes = record.get("backend_default_api_modes")
    defaults = count("backend_defaults_record_count")
    if isinstance(modes, Mapping) and defaults is not None:
        values = [item for item in modes.values() if _is_count(item)]
        if len(values) == len(modes) and sum(values) > defaults:
            issues.append(
                LLMProviderDiagnosticsIssue(
                    "backend_default_api_modes_exceed_records",
                    f"{scope}.backend_default_api_modes cannot exceed backend_defaults_record_count",
                )
            )
    tokens = [count(f) for f in ("input_tokens", "output_tokens", "total_tokens")]
    if count("usage_record_count") == 0 and any(item not in (None, 0) for item in tokens):
        issues.append(
            LLMProviderDiagnosticsIssue(
                "token_counts_without_usage",
                f"{scope} token counts must be zero without usage records",
            )
        )


def _validate_totals_match_backends(
    totals: dict[str, Any],
    backends: list[dict[str, Any]],
    retention: object,
    issues: list[LLMProviderDiagnosticsIssue],
) -> None:
    pairs = [("call_count", "calls"), *((field, field) for field in _SHARED_COUNT_FIELDS)]
    for total_field, backend_field in pairs:
        total = totals.get(total_field)
        values = [record.get(backend_field) for record in backends]
        if _is_count(total) and all(_is_count(item) for item in values):
            if total != sum(values):
                issues.append(
                    LLMProviderDiagnosticsIssue(
                        f"{total_field}_mismatch",
                        f"totals.{total_field} must equal summed backend {backend_field}",
                    )
                )
    for field in _RETENTION_COUNTER_FIELDS:
        counter = totals.get(field)
        if not isinstance(counter, Mapping):
            continue
        merged: dict[str, int] = {}
        comparable = True
        for record in backends:
            item = record.get(field)
            if not isinstance(item, Mapping):
                comparable = False
                break
            for key, value in item.items():
                if not isinstance(key, str) or not _is_count(value):
                    comparable = False
                    break
                merged[key] = merged.get(key, 0) + value
        if comparable and dict(counter) != merged:
            issues.append(
                LLMProviderDiagnosticsIssue(
                    f"{field}_mismatch", f"totals.{field} must equal summed backend {field}"
                )
            )
    if isinstance(retention, Mapping):
        retained = retention.get("retained_records")
        if _is_count(retained) and _is_count(totals.get("call_count")):
            if totals["call_count"] != retained:
                issues.append(
                    LLMProviderDiagnosticsIssue(
                        "call_count_retention_mismatch",
                        "totals.call_count must equal call_history_retention.retained_records",
                    )
                )


__all__ = [
    "FORBIDDEN_EXACT_KEYS",
    "FORBIDDEN_KEY_MARKERS",
    "LLM_PROVIDER_DIAGNOSTICS_POLICY",
    "LLM_PROVIDER_DIAGNOSTICS_VALIDATION_SCHEMA",
    "LLMProviderDiagnosticsIssue",
    "LLMProviderDiagnosticsValidation",
    "REDACTED_HOST_PLACEHOLDER",
    "REDACTED_PLACEHOLDER",
    "SENSITIVE_MATERIAL_POLICY",
    "SensitiveFinding",
    "contains_internal_host",
    "contains_secret_pattern",
    "find_sensitive_material",
    "is_forbidden_key",
    "redact_sensitive_value",
    "redact_text",
    "render_llm_provider_diagnostics_summary",
    "sensitive_material_policy_record",
    "validate_llm_provider_diagnostics_summary",
]
