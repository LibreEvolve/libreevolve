"""OpenAI and OpenAI-compatible request policy, independent of the SDK.

This module never imports the ``openai`` SDK. It owns the pure validation
rules that the OpenAI backend applies before any client is constructed:

* ``api_mode`` selection between Chat Completions and Responses,
* model-aware ``reasoning_effort`` validation,
* sampling-parameter validation per API mode, and
* environment-only credential and endpoint resolution.

Keeping these rules SDK-free means configuration errors surface without
network access and without the optional ``libreevolve[providers]`` extra.
"""

from __future__ import annotations

import ipaddress
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from libreevolve.llm.client_context import (
    validate_client_context_label,
    validate_endpoint_url,
)

OPENAI_REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh"})
OPENAI_API_MODES = frozenset({"auto", "chat_completions", "responses"})
OPENAI_API_MODE_ALIASES = {"chat": "chat_completions"}

DEFAULT_OPENAI_API_KEY_ENV = "OPENAI_API_KEY"  # pragma: allowlist secret
OPENAI_BASE_URL_ENV = "OPENAI_BASE_URL"
OPENAI_ORGANIZATION_ENV = "OPENAI_ORG_ID"
OPENAI_PROJECT_ENV = "OPENAI_PROJECT_ID"
PROVIDERS_INSTALL_HINT = "pip install 'libreevolve[providers]'"

MAX_STOP_SEQUENCES = 4
_ENV_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]{0,127}")
_GPT_5_VERSION_RE = re.compile(r"^gpt-5(?:[.-](\d+))?(?:[-.:/].*)?$")
OPENAI_COMPAT_FLAVORS = frozenset({"generic", "vllm", "sglang", "llamacpp"})
_DNS_LABEL_RE = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")


class OpenAIConfigurationError(ValueError):
    """Raised when OpenAI backend configuration is unusable before any request.

    Messages never contain credential values: they name environment
    variables, not their contents.
    """


# ---------------------------------------------------------------------------
# API mode and reasoning effort


def normalize_openai_api_mode(api_mode: object, *, field: str = "api_mode") -> str:
    """Return the canonical API mode name, accepting ``chat`` as an alias."""
    if api_mode is None:
        return "auto"
    if isinstance(api_mode, str):
        api_mode = OPENAI_API_MODE_ALIASES.get(api_mode, api_mode)
    if not isinstance(api_mode, str) or api_mode not in OPENAI_API_MODES:
        allowed = sorted(OPENAI_API_MODES | set(OPENAI_API_MODE_ALIASES))
        raise ValueError(f"{field} must be one of {allowed}")
    return api_mode


def validate_openai_api_mode(
    api_mode: object,
    *,
    reasoning_effort: object | None = None,
    field: str = "api_mode",
) -> str:
    """Validate an API mode policy (``auto`` stays ``auto``)."""
    normalized = normalize_openai_api_mode(api_mode, field=field)
    if normalized == "chat_completions" and reasoning_effort is not None:
        raise ValueError(
            f"{field}=chat_completions cannot be used with reasoning_effort; "
            "use api_mode='responses' or 'auto'"
        )
    return normalized


def resolve_openai_api_mode(
    api_mode: object,
    *,
    reasoning_effort: object | None = None,
    field: str = "api_mode",
) -> str:
    """Resolve a policy to the concrete API used for requests.

    ``auto`` selects Responses when a reasoning effort is configured (Chat
    Completions cannot carry it here) and Chat Completions otherwise, which is
    the endpoint most OpenAI-compatible servers implement.
    """
    validated = validate_openai_api_mode(
        api_mode, reasoning_effort=reasoning_effort, field=field
    )
    if validated == "auto":
        return "responses" if reasoning_effort is not None else "chat_completions"
    return validated


def validate_openai_reasoning_effort(
    reasoning_effort: object,
    *,
    model: object | None = None,
    field: str = "reasoning_effort",
) -> str | None:
    """Validate ``reasoning_effort`` with documented model-family limits.

    Unknown model names (for example models served by OpenAI-compatible
    servers) are only checked against the generic effort vocabulary.
    """
    if reasoning_effort is None:
        return None
    if not isinstance(reasoning_effort, str) or reasoning_effort not in OPENAI_REASONING_EFFORTS:
        raise ValueError(f"{field} must be one of {sorted(OPENAI_REASONING_EFFORTS)}")
    if not isinstance(model, str):
        return reasoning_effort

    normalized = model.lower()
    if _is_gpt_5_pro(normalized) and reasoning_effort != "high":
        raise ValueError(f"{field} for gpt-5-pro models must be high")
    if _is_gpt_5_1_family(normalized):
        allowed = {"none", "low", "medium", "high"}
        if _supports_xhigh_reasoning(normalized):
            allowed.add("xhigh")
        if reasoning_effort not in allowed:
            raise ValueError(f"{field} for gpt-5.1 models must be one of {sorted(allowed)}")
    if reasoning_effort == "none" and _is_before_gpt_5_1_reasoning_model(normalized):
        raise ValueError(f"{field}=none requires gpt-5.1 or newer")
    if reasoning_effort == "xhigh" and not _supports_xhigh_reasoning(normalized):
        raise ValueError(f"{field}=xhigh is supported only for eligible OpenAI models")
    return reasoning_effort


def _is_gpt_5_pro(model: str) -> bool:
    return model == "gpt-5-pro" or model.startswith("gpt-5-pro-")


def _is_gpt_5_1_family(model: str) -> bool:
    return model == "gpt-5.1" or model.startswith("gpt-5.1-")


def _gpt_5_minor(model: str) -> int | None:
    match = _GPT_5_VERSION_RE.match(model)
    if match is None:
        return None
    minor = match.group(1)
    return 0 if minor is None else int(minor)


def _is_before_gpt_5_1_reasoning_model(model: str) -> bool:
    if model.startswith(("gpt-4", "o1", "o3", "o4")):
        return True
    minor = _gpt_5_minor(model)
    return minor is not None and minor < 1


def _supports_xhigh_reasoning(model: str) -> bool:
    if "gpt-5.1-codex-max" in model:
        return True
    minor = _gpt_5_minor(model)
    return minor is not None and minor > 1


# ---------------------------------------------------------------------------
# Sampling parameters


def validate_openai_sampling_parameters(
    *,
    api_mode: str,
    temperature: object = None,
    top_p: object = None,
    stop: object = None,
    seed: object = None,
) -> dict[str, object]:
    """Validate optional sampling parameters for the resolved ``api_mode``.

    Returns only the parameters that were set. The Responses API has no
    ``stop`` or ``seed`` field, so those are rejected there instead of being
    silently dropped.
    """
    if api_mode not in {"chat_completions", "responses"}:
        raise ValueError("api_mode must be resolved before validating sampling parameters")
    params: dict[str, object] = {}
    if temperature is not None:
        params["temperature"] = _bounded_number(temperature, "temperature", 0.0, 2.0)
    if top_p is not None:
        value = _bounded_number(top_p, "top_p", 0.0, 1.0)
        if value == 0.0:
            raise ValueError("top_p must be > 0 and <= 1")
        params["top_p"] = value
    if stop is not None:
        if api_mode == "responses":
            raise ValueError("stop is not supported with api_mode=responses")
        params["stop"] = _validate_stop(stop)
    if seed is not None:
        if api_mode == "responses":
            raise ValueError("seed is not supported with api_mode=responses")
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise ValueError("seed must be an integer")
        params["seed"] = seed
    return params


def _bounded_number(value: object, name: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number between {low:g} and {high:g}")
    number = float(value)
    if not math.isfinite(number) or not low <= number <= high:
        raise ValueError(f"{name} must be a number between {low:g} and {high:g}")
    return number


def _validate_stop(stop: object) -> list[str]:
    items = [stop] if isinstance(stop, str) else stop
    if not isinstance(items, (list, tuple)) or not items:
        raise ValueError("stop must be a non-empty string or list of strings")
    if len(items) > MAX_STOP_SEQUENCES:
        raise ValueError(f"stop accepts at most {MAX_STOP_SEQUENCES} sequences")
    if not all(isinstance(item, str) and item for item in items):
        raise ValueError("stop sequences must be non-empty strings")
    return list(items)


def validate_timeout_sec(value: object, *, field: str = "timeout_sec") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number > 0")
    timeout = float(value)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError(f"{field} must be a finite number > 0")
    return timeout


# ---------------------------------------------------------------------------
# Environment-only credentials and endpoint


@dataclass(frozen=True)
class OpenAIClientSettings:
    """Resolved client settings. The API key is excluded from ``repr``."""

    api_key: str = field(repr=False)
    api_key_env: str
    base_url: str | None = None
    organization: str | None = None
    project: str | None = None

    def client_context(self) -> dict[str, str]:
        """Manifest-safe client context (never includes the API key)."""
        context: dict[str, str] = {}
        if self.base_url is not None:
            context["base_url"] = self.base_url
        if self.organization is not None:
            context["organization"] = self.organization
        if self.project is not None:
            context["project"] = self.project
        return context


def validate_api_key_env_name(value: object) -> str:
    if not isinstance(value, str) or _ENV_NAME_RE.fullmatch(value) is None:
        raise ValueError(
            "api_key_env must be an upper-case environment variable name such as "
            f"{DEFAULT_OPENAI_API_KEY_ENV!r}"
        )
    return value


def validate_openai_compat_endpoint(base_url: object) -> tuple[str, bool]:
    """Validate an explicit compatible-server URL and identify literal loopback."""
    try:
        url = validate_endpoint_url(base_url, field="base_url")
        parsed = urlsplit(url)
        authority = parsed.netloc
        host = parsed.hostname
        if not host or "@" in authority or "\\" in authority or "%" in host:
            raise ValueError
        if authority.startswith("["):
            match = re.fullmatch(r"\[([^\]]+)\](?::([0-9]+))?", authority)
            if match is None:
                raise ValueError
            address = ipaddress.IPv6Address(host)
            loopback = address == ipaddress.IPv6Address("::1")
        else:
            match = re.fullmatch(r"([^:]+)(?::([0-9]+))?", authority)
            if match is None:
                raise ValueError
            try:
                address = ipaddress.IPv4Address(host)
            except ValueError:
                labels = host.split(".")
                if (
                    len(host) > 253
                    or any(_DNS_LABEL_RE.fullmatch(label) is None for label in labels)
                    or all(label.isdigit() or label.lower().startswith("0x") for label in labels)
                ):
                    raise ValueError from None
                loopback = host.lower() == "localhost"
            else:
                loopback = address.is_loopback
        if parsed.scheme == "http" and not loopback:
            raise ValueError
    except (ValueError, TypeError):
        raise OpenAIConfigurationError(
            "base_url must be a complete, credential-free HTTPS URL or a loopback HTTP URL"
        ) from None
    return url, loopback


def resolve_openai_compat_client_settings(
    *,
    base_url: str,
    provider_flavor: str = "generic",
    allow_empty_local_api_key: bool = False,
    api_key_env: str = DEFAULT_OPENAI_API_KEY_ENV,
    organization: str | None = None,
    project: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> OpenAIClientSettings:
    """Resolve an explicit compatible endpoint without constructing an SDK client.

    Opting in to local no-key mode always supplies a placeholder, and never
    reads the configured credential from the environment.
    """
    if not isinstance(provider_flavor, str) or provider_flavor not in OPENAI_COMPAT_FLAVORS:
        raise OpenAIConfigurationError("provider_flavor must be generic, vllm, sglang, or llamacpp")
    if not isinstance(allow_empty_local_api_key, bool):
        raise OpenAIConfigurationError("allow_empty_local_api_key must be a boolean")
    url, loopback = validate_openai_compat_endpoint(base_url)
    if allow_empty_local_api_key and not loopback:
        raise OpenAIConfigurationError("allow_empty_local_api_key requires a loopback endpoint")
    api_key_env = validate_api_key_env_name(api_key_env)
    env = os.environ if environ is None else environ
    if allow_empty_local_api_key:
        local_env = {api_key_env: "local-placeholder"}  # pragma: allowlist secret
        for name in (OPENAI_ORGANIZATION_ENV, OPENAI_PROJECT_ENV):
            if name != api_key_env:
                value = env.get(name)
                if value is not None:
                    local_env[name] = value
        env = local_env
    return resolve_openai_client_settings(
        api_key_env=api_key_env,
        base_url=url,
        organization=organization,
        project=project,
        environ=env,
    )


def resolve_openai_client_settings(
    *,
    api_key_env: str = DEFAULT_OPENAI_API_KEY_ENV,
    base_url: str | None = None,
    organization: str | None = None,
    project: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> OpenAIClientSettings:
    """Resolve credentials from the environment and endpoint settings.

    The API key is read only from ``environ[api_key_env]``; it is never
    accepted as an argument. ``base_url`` falls back to ``OPENAI_BASE_URL``
    so OpenAI-compatible servers can be selected without code changes.
    Explicit arguments win over environment values for the endpoint,
    organization and project. A credential variable that shares a public
    setting name requires an explicit value for that setting, preventing
    the SDK from reading the credential as a fallback.
    """
    env = os.environ if environ is None else environ
    api_key_env = validate_api_key_env_name(api_key_env)
    api_key = env.get(api_key_env, "")
    if not isinstance(api_key, str) or not api_key.strip():
        raise OpenAIConfigurationError(
            f"OpenAI backend requires the {api_key_env} environment variable; "
            f"set {api_key_env} to an API key for the configured endpoint "
            "(any placeholder value works for local OpenAI-compatible servers "
            "that do not check keys)"
        )
    if api_key != api_key.strip() or any(ch in api_key for ch in "\r\n"):
        raise OpenAIConfigurationError(
            f"{api_key_env} contains surrounding whitespace or line breaks"
        )

    def public_setting(explicit: str | None, name: str) -> str | None:
        if explicit is not None:
            return explicit
        if name == api_key_env:
            raise OpenAIConfigurationError(
                f"{name} is also the credential variable; set the corresponding "
                "client setting explicitly or choose a different api_key_env"
            )
        value = env.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    resolved_base_url = public_setting(base_url, OPENAI_BASE_URL_ENV)
    resolved_org = public_setting(organization, OPENAI_ORGANIZATION_ENV)
    resolved_project = public_setting(project, OPENAI_PROJECT_ENV)
    try:
        if resolved_base_url is not None:
            resolved_base_url = validate_endpoint_url(resolved_base_url, field="base_url")
        if resolved_org is not None:
            resolved_org = validate_client_context_label(resolved_org, field="organization")
        if resolved_project is not None:
            resolved_project = validate_client_context_label(resolved_project, field="project")
    except ValueError as exc:
        raise OpenAIConfigurationError(str(exc)) from None
    return OpenAIClientSettings(
        api_key=api_key,
        api_key_env=api_key_env,
        base_url=resolved_base_url,
        organization=resolved_org,
        project=resolved_project,
    )
