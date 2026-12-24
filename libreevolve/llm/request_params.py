"""Provider-aware validation of per-backend sampling request parameters.

Backend specs may carry ``temperature``, ``top_p``, ``stop`` and ``seed``.
Which of them a provider accepts, and within which bounds, differs by
provider, so validation is keyed by the spec's ``type``.  A spec without a
``type`` is treated as Codex so the engineering-preview config keeps its
existing behaviour: the Codex CLI accepts none of these parameters.

Validated values are returned under their config names so the backend
registry can forward them unchanged to the provider constructor, which
applies its own (identical or stricter, e.g. mode-dependent) checks.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass

from libreevolve.core.redaction import redact_sensitive_text

REQUEST_PARAMETER_FIELDS = {"temperature", "top_p", "stop", "seed"}
# Provider backends report stop sequences under the provider's own field name
# (``stop_sequences`` for the Anthropic Messages and Gemini APIs).
REQUEST_PARAMETER_TELEMETRY_FIELDS = REQUEST_PARAMETER_FIELDS | {"stop_sequences"}
MAX_STOP_SEQUENCE_CHARS = 200
MAX_TELEMETRY_STOP_SEQUENCES = 16
MAX_REQUEST_SEED = 2**63 - 1


@dataclass(frozen=True)
class ProviderRequestParameterProfile:
    """Which sampling parameters a provider accepts, and their bounds."""

    provider: str
    label: str
    fields: frozenset[str]
    temperature_max: float | None = None
    max_stop_sequences: int = 0


PROVIDER_REQUEST_PARAMETER_PROFILES: dict[str, ProviderRequestParameterProfile] = {
    "codex": ProviderRequestParameterProfile("codex", "Codex", frozenset()),
    # The Messages API has no seed; the Anthropic backend's ``seed`` argument
    # only seeds local retry jitter and is not a request parameter.
    "anthropic": ProviderRequestParameterProfile(
        "anthropic",
        "Anthropic",
        frozenset({"temperature", "top_p", "stop"}),
        temperature_max=1.0,
        max_stop_sequences=8,
    ),
    "gemini": ProviderRequestParameterProfile(
        "gemini",
        "Gemini",
        frozenset(REQUEST_PARAMETER_FIELDS),
        temperature_max=2.0,
        max_stop_sequences=5,
    ),
    # ``stop``/``seed`` are further rejected by OpenAIBackend when the resolved
    # api_mode is ``responses``; that depends on reasoning_effort and model.
    "openai": ProviderRequestParameterProfile(
        "openai",
        "OpenAI",
        frozenset(REQUEST_PARAMETER_FIELDS),
        temperature_max=2.0,
        max_stop_sequences=4,
    ),
    "ollama": ProviderRequestParameterProfile(
        "ollama",
        "Ollama",
        frozenset(REQUEST_PARAMETER_FIELDS),
        temperature_max=None,
        max_stop_sequences=16,
    ),
}


def provider_request_parameter_fields(backend_type: str) -> frozenset[str]:
    """Return the request parameters ``backend_type`` accepts (empty if none)."""

    profile = PROVIDER_REQUEST_PARAMETER_PROFILES.get(backend_type)
    return profile.fields if profile is not None else frozenset()


def validate_backend_request_parameters(
    spec: Mapping[str, object],
    *,
    field_prefix: str = "backend",
) -> dict[str, object]:
    """Validate the request parameters in ``spec`` for its backend type.

    Returns the parameters that were set, normalized (``stop`` is always a
    list).  Raises ``ValueError`` naming the provider for a parameter the
    provider does not accept, and for out-of-range or ill-typed values.
    """

    backend_type = spec.get("type", "codex")
    present = sorted(REQUEST_PARAMETER_FIELDS.intersection(spec))
    profile = (
        PROVIDER_REQUEST_PARAMETER_PROFILES.get(backend_type)
        if isinstance(backend_type, str)
        else None
    )
    if profile is None:
        if present:
            raise ValueError(
                f"{field_prefix} request parameters {present} are not supported for "
                f"backend type {backend_type!r}; pass custom backend arguments in kwargs"
            )
        return {}
    unsupported = [name for name in present if name not in profile.fields]
    if unsupported:
        raise ValueError(
            f"{field_prefix} request parameters {unsupported} are not supported by {profile.label}"
        )
    params: dict[str, object] = {}
    if "temperature" in spec:
        params["temperature"] = _validate_temperature(
            spec["temperature"],
            maximum=profile.temperature_max,
            field=f"{field_prefix}.temperature",
        )
    if "top_p" in spec:
        params["top_p"] = _validate_top_p(spec["top_p"], field=f"{field_prefix}.top_p")
    if "stop" in spec:
        params["stop"] = _validate_stop(
            spec["stop"],
            max_items=profile.max_stop_sequences,
            field=f"{field_prefix}.stop",
        )
    if "seed" in spec:
        params["seed"] = _validate_seed(spec["seed"], field=f"{field_prefix}.seed")
    return params


def validate_request_parameters_telemetry(value: object, path: str) -> dict:
    """Validate request parameters a backend reports for ``llm_calls.jsonl``.

    Telemetry is provider-agnostic: it accepts the union of provider fields at
    the widest provider bounds and checks values are manifest-safe.  The
    provider constructor has already enforced its own tighter bounds.
    """

    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"{path} must be a mapping")
    unsupported = sorted(set(value) - REQUEST_PARAMETER_TELEMETRY_FIELDS)
    if unsupported:
        raise ValueError(f"{path} has unsupported fields: {unsupported}")
    normalized: dict[str, object] = {}
    if "temperature" in value:
        normalized["temperature"] = _validate_temperature(
            value["temperature"], maximum=None, field=f"{path}.temperature"
        )
    if "top_p" in value:
        normalized["top_p"] = _validate_top_p(value["top_p"], field=f"{path}.top_p")
    for name in ("stop", "stop_sequences"):
        if name in value:
            normalized[name] = _validate_stop(
                value[name],
                max_items=MAX_TELEMETRY_STOP_SEQUENCES,
                field=f"{path}.{name}",
            )
    if "seed" in value:
        normalized["seed"] = _validate_seed(value["seed"], field=f"{path}.seed")
    return normalized


def _finite_number(value: object, *, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field} must be a finite number")
    return number


def _validate_temperature(value: object, *, maximum: float | None, field: str) -> float:
    number = _finite_number(value, field=field)
    if number < 0:
        raise ValueError(f"{field} must be >= 0")
    if maximum is not None and number > maximum:
        raise ValueError(f"{field} must be between 0 and {maximum:g}")
    return number


def _validate_top_p(value: object, *, field: str) -> float:
    number = _finite_number(value, field=field)
    if not 0 < number <= 1:
        raise ValueError(f"{field} must be in (0, 1]")
    return number


def _validate_stop(value: object, *, max_items: int, field: str) -> list[str]:
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, (list, tuple)) or not items:
        raise ValueError(f"{field} must be a non-empty string or list of strings")
    if len(items) > max_items:
        raise ValueError(f"{field} accepts at most {max_items} sequences")
    normalized: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item:
            raise ValueError(f"{field} sequences must be non-empty strings")
        if len(item) > MAX_STOP_SEQUENCE_CHARS:
            raise ValueError(
                f"{field} sequences must be at most {MAX_STOP_SEQUENCE_CHARS} characters"
            )
        if redact_sensitive_text(item) != item:
            raise ValueError(f"{field} sequences must be manifest-safe")
        normalized.append(item)
    return normalized


def _validate_seed(value: object, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be an integer")
    if not -MAX_REQUEST_SEED - 1 <= value <= MAX_REQUEST_SEED:
        raise ValueError(f"{field} must fit in a signed 64-bit integer")
    return value
