"""Gemini Developer API text backend built on the optional ``google-genai`` SDK.

The SDK is part of the ``libreevolve[providers]`` extra and is imported lazily
when a client is first needed, so ``import libreevolve`` never loads it.

Engineering-preview boundary: this module is exercised only by offline tests
with a mocked SDK client.  Nothing here claims live access to any Gemini model,
dollar caps, or stopped remote billing.

Private helpers in this module (``_lazy_import_genai``, ``_resolve_api_key``,
``_redact_secret``, ``_classify_exception``, ``_backoff_delay``) are candidates
for consolidation into a shared provider helper by issue #235.
"""

from __future__ import annotations

import enum
import math
import os
import threading
import time
from collections.abc import Callable, Mapping
from copy import deepcopy
from types import ModuleType

from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.llm.ensemble import (
    ProviderResponseError,
    validate_backend_max_tokens,
    validate_backend_model_id,
    validate_llm_prompt,
    validate_llm_response_text,
)
from libreevolve.llm.live_cancellation import (
    ProviderAttemptAccounting,
    ProviderCallCancelled,
    ProviderFailureReason,
    run_provider_attempt,
    wait_backoff_or_cancel,
)
from libreevolve.llm.prompt_roles import (
    prompt_role_policy_record,
    prompt_role_spec_for_role,
    validate_prompt_role_policy,
)
from libreevolve.llm.provider_metadata import (
    copy_provider_response_metadata,
    safe_provider_response_metadata,
)
from libreevolve.llm.provider_retry import (
    DEFAULT_PROVIDER_MAX_RETRIES,
    provider_retry_failure,
    validate_provider_max_retries,
    with_provider_retry_metadata,
)

GEMINI_BACKEND_TYPE = "gemini"
GEMINI_PROVIDER_SERVICE = "gemini_developer_api"
GEMINI_API_MODE = "generate_content"
GEMINI_SOURCE = "Gemini GenerateContent"
GEMINI_INSTALL_HINT = "pip install 'libreevolve[providers]'"

# Environment variables consulted for the API key, highest precedence first.
GEMINI_API_KEY_ENV_VARS = ("GEMINI_API_KEY", "GOOGLE_API_KEY")

DEFAULT_GEMINI_API_VERSION = "v1beta"
SUPPORTED_GEMINI_API_VERSIONS = ("v1", "v1alpha", "v1beta")

GEMINI_MODEL_LANES = ("flash", "pro", "general")
# Substrings of model ids that name non-text GenerateContent families.  These
# are rejected so a misconfigured lane fails at construction, not mid-run.
_NON_TEXT_MODEL_MARKERS = ("embedding", "imagen", "veo", "aqa", "-tts", "lyria")

DEFAULT_RETRY_BACKOFF_SEC = 1.0
MAX_RETRY_BACKOFF_SEC = 30.0
MAX_TIMEOUT_SEC = 3600.0
_RETRYABLE_HTTP_STATUS = frozenset({408, 429, 500, 502, 503, 504})

_BLOCKED_FINISH_REASONS = frozenset(
    {
        "BLOCKLIST",
        "IMAGE_PROHIBITED_CONTENT",
        "IMAGE_RECITATION",
        "IMAGE_SAFETY",
        "PROHIBITED_CONTENT",
        "RECITATION",
        "SAFETY",
        "SPII",
    }
)
_INCOMPLETE_FINISH_REASONS = frozenset(
    {
        "FINISH_REASON_UNSPECIFIED",
        "LANGUAGE",
        "MALFORMED_FUNCTION_CALL",
        "MAX_TOKENS",
        "NO_IMAGE",
        "OTHER",
        "UNEXPECTED_TOOL_CALL",
    }
)


# --------------------------------------------------------------------------
# Typed errors
# --------------------------------------------------------------------------


class GeminiBackendError(RuntimeError):
    """Base class for Gemini backend failures that are not response-shape errors."""


class GeminiSDKMissingError(GeminiBackendError, ImportError):
    """Raised when the optional ``google-genai`` SDK cannot be imported."""

    def __init__(self, detail: str | None = None) -> None:
        message = (
            "The Gemini backend needs the optional google-genai SDK. "
            f"Install it with: {GEMINI_INSTALL_HINT}"
        )
        if detail:
            message = f"{message} ({detail})"
        super().__init__(message)


class GeminiConfigurationError(GeminiBackendError, ValueError):
    """Raised for invalid constructor settings or a missing API key."""


class GeminiAPIError(GeminiBackendError):
    """Raised when the Gemini API returns an error after bounded retries.

    ``message`` is redacted.  The SDK exception is not chained, because its
    request/response details could carry credentials.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None,
        retryable: bool,
        error_type: str,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable
        self.error_type = error_type


class GeminiTransportError(GeminiAPIError, ConnectionError):
    """Raised when the HTTP transport failed (connection reset, DNS, protocol)."""


class GeminiTimeoutError(GeminiBackendError, TimeoutError):
    """Raised when every bounded attempt timed out at the HTTP layer."""

    def __init__(self, message: str, *, timeout_sec: float | None) -> None:
        super().__init__(message)
        self.timeout_sec = timeout_sec


# --------------------------------------------------------------------------
# Public validators
# --------------------------------------------------------------------------


def validate_gemini_api_version(value: object, *, field: str = "api_version") -> str:
    if not isinstance(value, str) or value not in SUPPORTED_GEMINI_API_VERSIONS:
        raise GeminiConfigurationError(
            f"{field} must be one of {list(SUPPORTED_GEMINI_API_VERSIONS)}"
        )
    return value


def gemini_model_lane(model: object) -> str:
    """Classify a model id into a coarse lane: ``flash``, ``pro`` or ``general``."""
    text = model.lower() if isinstance(model, str) else ""
    leaf = text.rsplit("/", 1)[-1]
    tokens = set(leaf.replace("_", "-").replace(".", "-").split("-"))
    if "flash" in tokens:
        return "flash"
    if "pro" in tokens:
        return "pro"
    return "general"


def validate_gemini_model(model: object, *, model_lane: object = None) -> tuple[str, str]:
    """Validate a Gemini model id and optional expected lane.

    Returns ``(model, lane)``.  The id must be manifest-safe, must not name a
    non-text model family, and must match ``model_lane`` when one is given.
    """
    try:
        model = validate_backend_model_id(model)
    except ValueError as exc:
        raise GeminiConfigurationError(str(exc)) from None
    lowered = model.lower()
    for marker in _NON_TEXT_MODEL_MARKERS:
        if marker in lowered:
            raise GeminiConfigurationError(
                f"model {model!r} is not a text GenerateContent lane"
            )
    lane = gemini_model_lane(model)
    if model_lane is not None:
        if not isinstance(model_lane, str) or model_lane not in GEMINI_MODEL_LANES:
            raise GeminiConfigurationError(
                f"model_lane must be one of {list(GEMINI_MODEL_LANES)}"
            )
        if model_lane != lane:
            raise GeminiConfigurationError(
                f"model {model!r} is in lane {lane!r}, not the configured "
                f"model_lane {model_lane!r}"
            )
    return model, lane


# --------------------------------------------------------------------------
# Backend
# --------------------------------------------------------------------------


class GeminiBackend:
    """``LLMBackend`` implementation over ``client.models.generate_content``.

    ``generate(prompt, role=...)`` returns raw text.  Per-call usage, finish
    reason and retry accounting are exposed through
    ``provider_response_metadata`` for the ensemble's telemetry records.

    The API key comes from ``api_key`` if given, else ``GEMINI_API_KEY``, else
    ``GOOGLE_API_KEY``.  It is never stored in metadata, ``repr`` or errors.
    """

    def __init__(
        self,
        model: str,
        max_tokens: int = 4096,
        *,
        model_lane: str | None = None,
        api_version: str = DEFAULT_GEMINI_API_VERSION,
        timeout_sec: float | None = None,
        temperature: float | None = None,
        top_p: float | None = None,
        stop: str | list[str] | None = None,
        seed: int | None = None,
        provider_max_retries: int = DEFAULT_PROVIDER_MAX_RETRIES,
        retry_backoff_sec: float = DEFAULT_RETRY_BACKOFF_SEC,
        prompt_roles: dict | None = None,
        api_key: str | None = None,
        environ: Mapping[str, str] | None = None,
        client: object | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._model, self._model_lane = validate_gemini_model(model, model_lane=model_lane)
        try:
            self._max_tokens = validate_backend_max_tokens(max_tokens)
            self._provider_max_retries = validate_provider_max_retries(
                provider_max_retries
            )
            self._prompt_roles = validate_prompt_role_policy(
                prompt_roles, field="prompt_roles"
            )
        except ValueError as exc:
            raise GeminiConfigurationError(str(exc)) from None
        self._api_version = validate_gemini_api_version(api_version)
        self._timeout_sec = _validate_timeout_sec(timeout_sec)
        self._retry_backoff_sec = _validate_backoff_sec(retry_backoff_sec)
        self._request_parameters = _validate_request_parameters(
            temperature=temperature, top_p=top_p, stop=stop, seed=seed
        )
        if not callable(sleep):
            raise GeminiConfigurationError("sleep must be callable")
        self._sleep = sleep
        self._redaction_secrets: tuple[str, ...] = ()
        if client is not None:
            self._client = client
            self._credential_source = "injected_client"
        else:
            key, source = _resolve_api_key(api_key, os.environ if environ is None else environ)
            self._credential_source = source
            self._redaction_secrets = (key,)
            self._client = _build_client(
                key,
                api_version=self._api_version,
                timeout_sec=self._timeout_sec,
            )
        self._provider_response_metadata: dict = {}
        self._attempt_accounting = ProviderAttemptAccounting()

    # -- LLMBackend protocol ------------------------------------------------

    @property
    def name(self) -> str:
        return f"{GEMINI_BACKEND_TYPE}/{self._model}"

    def generate(self, prompt: str, **kwargs: object) -> str:
        return self._generate(prompt, kwargs, cancel_event=None)

    def generate_cancellable(
        self,
        prompt: str,
        *,
        cancel_event: threading.Event,
        role: str = "mutation",
        **kwargs: object,
    ) -> str:
        """Like ``generate``, but ``cancel_event`` cancels before, during or between attempts.

        The google-genai client is not given an abortable transport, so a
        cancelled in-flight request is abandoned locally: the attempt raises a
        typed ``ProviderCallCancelled`` after a bounded join, and its
        ``call_outcome.worker_joined`` says whether the SDK call had exited.
        """
        return self._generate(prompt, {**kwargs, "role": role}, cancel_event=cancel_event)

    @property
    def attempt_accounting(self) -> dict:
        """Record-once totals of this adapter's provider attempts."""
        return self._attempt_accounting.summary()

    def _generate(
        self,
        prompt: str,
        kwargs: Mapping[str, object],
        *,
        cancel_event: threading.Event | None,
    ) -> str:
        prompt = validate_llm_prompt(prompt)
        role = kwargs.get("role", "mutation")
        if not isinstance(role, str):
            role = "mutation"
        config = self._generate_config(role)
        self._provider_response_metadata = {}
        failures: list[dict] = []
        attempts_allowed = self._provider_max_retries + 1
        accounting = self._attempt_accounting.call(self._provider_max_retries)
        for attempt in range(attempts_allowed):
            if cancel_event is not None and cancel_event.is_set():
                raise ProviderCallCancelled(
                    f"{GEMINI_SOURCE} call cancelled before attempt {attempt + 1}",
                    reason=ProviderFailureReason.CANCELLED_CONTROLLER,
                )
            accounting.begin()
            try:
                response = run_provider_attempt(
                    lambda: self._client.models.generate_content(
                        model=self._model,
                        contents=prompt,
                        config=deepcopy(config),
                    ),
                    cancel_event=cancel_event,
                    provider="gemini",
                )
            except ProviderCallCancelled as exc:
                accounting.failed(exc)
                failures.append(provider_retry_failure(attempt, exc))
                self._record_retry(attempt, failures)
                raise
            except Exception as exc:  # noqa: BLE001 - classified below
                accounting.failed(exc)
                failures.append(provider_retry_failure(attempt, exc))
                self._record_retry(attempt, failures)
                typed, retryable = _classify_exception(
                    exc,
                    timeout_sec=self._timeout_sec,
                    secrets=self._redaction_secrets,
                )
                if not retryable or attempt + 1 >= attempts_allowed:
                    raise typed from None
                try:
                    wait_backoff_or_cancel(
                        _backoff_delay(self._retry_backoff_sec, attempt),
                        cancel_event,
                        sleep=self._sleep,
                        provider=GEMINI_SOURCE,
                    )
                except ProviderCallCancelled as cancelled:
                    raise cancelled from None
                continue
            accounting.succeeded()
            self._provider_response_metadata = _gemini_metadata(response)
            self._record_retry(attempt, failures)
            # Response-shape failures (blocked, truncated, tool-only) are
            # deterministic for the same request and are not retried.
            return _gemini_response_text(response)
        raise AssertionError("unreachable: retry loop exits by return or raise")

    # -- Introspection ------------------------------------------------------

    @property
    def model(self) -> str:
        return self._model

    @property
    def model_lane(self) -> str:
        return self._model_lane

    @property
    def api_version(self) -> str:
        return self._api_version

    @property
    def api_mode(self) -> str:
        return GEMINI_API_MODE

    @property
    def credential_source(self) -> str:
        """Name of the key source (env var name or ``api_key``), never the key."""
        return self._credential_source

    @property
    def request_parameters(self) -> dict:
        return deepcopy(self._request_parameters)

    @property
    def backend_defaults(self) -> dict:
        # Only fields LLMEnsemble's backend_defaults telemetry accepts; Gemini
        # specifics live in ``provider_profile`` until #235 widens that schema.
        return {
            "policy": "effective_backend_generation_defaults_v1",
            "max_tokens": self._max_tokens,
            "provider_max_retries": self._provider_max_retries,
            "timeout_sec": self._timeout_sec,
            "api_mode": GEMINI_API_MODE,
        }

    @property
    def provider_profile(self) -> dict:
        return {
            "type": GEMINI_BACKEND_TYPE,
            "provider_service": GEMINI_PROVIDER_SERVICE,
            "model": self._model,
            "model_lane": self._model_lane,
            "api_version": self._api_version,
            "credential_source": self._credential_source,
        }

    @property
    def client_context(self) -> dict:
        return {"api_version": self._api_version}

    @property
    def provider_response_metadata(self) -> dict:
        return copy_provider_response_metadata(self._provider_response_metadata)

    def prompt_role_policy_for_role(self, role: str) -> dict:
        return prompt_role_policy_record(self._prompt_roles, role)

    def __repr__(self) -> str:
        return (
            f"GeminiBackend(model={self._model!r}, model_lane={self._model_lane!r}, "
            f"api_version={self._api_version!r}, credential_source={self._credential_source!r})"
        )

    # -- Internals ----------------------------------------------------------

    def _generate_config(self, role: str) -> dict:
        config: dict[str, object] = {"max_output_tokens": self._max_tokens}
        config.update(self._request_parameters)
        system = _system_instruction(self._prompt_roles, role)
        if system is not None:
            config["system_instruction"] = system
        return config

    def _record_retry(self, attempt: int, failures: list[dict]) -> None:
        self._provider_response_metadata = with_provider_retry_metadata(
            self._provider_response_metadata,
            max_retries=self._provider_max_retries,
            attempts=attempt + 1,
            failures=failures,
        )


# --------------------------------------------------------------------------
# Private helpers (#235 consolidation candidates)
# --------------------------------------------------------------------------


def _lazy_import_genai() -> ModuleType:
    try:
        from google import genai  # noqa: PLC0415 - optional dependency
    except ImportError as exc:
        raise GeminiSDKMissingError(type(exc).__name__) from None
    return genai


def _resolve_api_key(explicit: object, environ: Mapping[str, str]) -> tuple[str, str]:
    if explicit is not None:
        if not isinstance(explicit, str) or not explicit.strip():
            raise GeminiConfigurationError("api_key must be a non-empty string")
        return explicit.strip(), "api_key"
    for name in GEMINI_API_KEY_ENV_VARS:
        value = environ.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip(), name
    raise GeminiConfigurationError(
        "gemini backend requires an API key: set "
        + " or ".join(GEMINI_API_KEY_ENV_VARS)
        + f" ({GEMINI_API_KEY_ENV_VARS[0]} takes precedence)"
    )


def _build_client(api_key: str, *, api_version: str, timeout_sec: float | None) -> object:
    genai = _lazy_import_genai()
    http_options: dict[str, object] = {"api_version": api_version}
    if timeout_sec is not None:
        # The SDK takes milliseconds.  retry_options stays unset so the SDK
        # makes exactly one HTTP attempt; this backend owns the retry bound.
        http_options["timeout"] = int(math.ceil(timeout_sec * 1000.0))
    try:
        return genai.Client(api_key=api_key, http_options=http_options)
    except Exception as exc:  # noqa: BLE001 - re-raised redacted
        raise GeminiConfigurationError(
            "could not construct Gemini client: "
            + _redact_secret(f"{type(exc).__name__}: {exc}", (api_key,))
        ) from None


def _redact_secret(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return redact_sensitive_text(text)


def _exception_status_code(exc: BaseException) -> int | None:
    for attr in ("code", "status_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
            return value
    return None


def _mro_names(exc: BaseException) -> set[str]:
    return {cls.__name__ for cls in type(exc).__mro__}


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    return any("Timeout" in name for name in _mro_names(exc))


def _is_transport_error(exc: BaseException) -> bool:
    if isinstance(exc, ConnectionError):
        return True
    names = _mro_names(exc)
    # httpx / httpx2 transport failures, google-auth TransportError.
    return bool(names & {"TransportError", "NetworkError", "ConnectError", "RemoteProtocolError"})


def _classify_exception(
    exc: BaseException,
    *,
    timeout_sec: float | None,
    secrets: tuple[str, ...],
) -> tuple[BaseException, bool]:
    """Map an SDK/transport exception to ``(typed_error, retryable)``."""
    error_type = type(exc).__name__
    if _is_timeout(exc):
        return (
            GeminiTimeoutError(
                f"{GEMINI_SOURCE} timed out ({error_type})",
                timeout_sec=timeout_sec,
            ),
            True,
        )
    status = _exception_status_code(exc)
    if status is not None:
        retryable = status in _RETRYABLE_HTTP_STATUS
        detail = getattr(exc, "message", None)
        if not isinstance(detail, str) or not detail:
            detail = getattr(exc, "status", None) or ""
        message = _redact_secret(
            f"{GEMINI_SOURCE} failed with HTTP {status} ({error_type}): {detail}".rstrip(": "),
            secrets,
        )
        return (
            GeminiAPIError(
                message,
                status_code=status,
                retryable=retryable,
                error_type=error_type,
            ),
            retryable,
        )
    if _is_transport_error(exc):
        return (
            GeminiTransportError(
                _redact_secret(f"{GEMINI_SOURCE} transport error ({error_type}): {exc}", secrets),
                status_code=None,
                retryable=True,
                error_type=error_type,
            ),
            True,
        )
    return (
        GeminiAPIError(
            _redact_secret(f"{GEMINI_SOURCE} failed ({error_type}): {exc}", secrets),
            status_code=None,
            retryable=False,
            error_type=error_type,
        ),
        False,
    )


def _backoff_delay(base: float, attempt: int) -> float:
    if base <= 0:
        return 0.0
    return min(MAX_RETRY_BACKOFF_SEC, base * (2**attempt))


def _system_instruction(prompt_roles: dict, role: str) -> str | None:
    spec = prompt_role_spec_for_role(prompt_roles, role)
    parts = [spec[name] for name in ("system", "developer") if name in spec]
    return "\n\n".join(parts) if parts else None


def _validate_timeout_sec(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GeminiConfigurationError("timeout_sec must be a finite number > 0")
    timeout = float(value)
    if not math.isfinite(timeout) or timeout <= 0 or timeout > MAX_TIMEOUT_SEC:
        raise GeminiConfigurationError(
            f"timeout_sec must be a finite number > 0 and <= {MAX_TIMEOUT_SEC:g}"
        )
    return timeout


def _validate_backoff_sec(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GeminiConfigurationError("retry_backoff_sec must be a finite number >= 0")
    backoff = float(value)
    if not math.isfinite(backoff) or backoff < 0 or backoff > MAX_RETRY_BACKOFF_SEC:
        raise GeminiConfigurationError(
            f"retry_backoff_sec must be >= 0 and <= {MAX_RETRY_BACKOFF_SEC:g}"
        )
    return backoff


def _validate_request_parameters(
    *,
    temperature: object,
    top_p: object,
    stop: object,
    seed: object,
) -> dict[str, object]:
    params: dict[str, object] = {}
    if temperature is not None:
        params["temperature"] = _bounded_float(temperature, "temperature", 0.0, 2.0)
    if top_p is not None:
        params["top_p"] = _bounded_float(top_p, "top_p", 0.0, 1.0)
    if stop is not None:
        sequences = [stop] if isinstance(stop, str) else stop
        if (
            not isinstance(sequences, list)
            or not sequences
            or len(sequences) > 5
            or not all(isinstance(item, str) and item for item in sequences)
        ):
            raise GeminiConfigurationError(
                "stop must be a non-empty string or a list of 1-5 non-empty strings"
            )
        params["stop_sequences"] = list(sequences)
    if seed is not None:
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise GeminiConfigurationError("seed must be an integer")
        params["seed"] = seed
    return params


def _bounded_float(value: object, field: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GeminiConfigurationError(f"{field} must be a number in [{low:g}, {high:g}]")
    number = float(value)
    if not math.isfinite(number) or not low <= number <= high:
        raise GeminiConfigurationError(f"{field} must be a number in [{low:g}, {high:g}]")
    return number


def _gemini_response_text(response: object) -> str:
    candidates = getattr(response, "candidates", None)
    if not isinstance(candidates, (list, tuple)) or not candidates:
        block_reason = _enum_label(
            getattr(getattr(response, "prompt_feedback", None), "block_reason", None)
        )
        if block_reason:
            raise ProviderResponseError(
                f"{GEMINI_SOURCE} blocked the prompt ({block_reason})",
                category="refusal",
                source=GEMINI_SOURCE,
            )
        raise ProviderResponseError(
            f"{GEMINI_SOURCE} returned no candidates",
            category="empty_response",
            source=GEMINI_SOURCE,
        )
    candidate = candidates[0]
    finish_reason = _enum_label(getattr(candidate, "finish_reason", None))
    if finish_reason in _BLOCKED_FINISH_REASONS:
        raise ProviderResponseError(
            f"{GEMINI_SOURCE} blocked candidate output ({finish_reason})",
            category="refusal",
            source=GEMINI_SOURCE,
        )
    if finish_reason != "STOP":
        category = (
            "incomplete"
            if finish_reason is None or finish_reason in _INCOMPLETE_FINISH_REASONS
            else "unsupported_completion_state"
        )
        raise ProviderResponseError(
            f"{GEMINI_SOURCE} did not return a complete STOP candidate ({finish_reason})",
            category=category,
            source=GEMINI_SOURCE,
        )
    parts = getattr(getattr(candidate, "content", None), "parts", None)
    if not isinstance(parts, (list, tuple)):
        parts = []
    text_parts: list[str] = []
    saw_tool = False
    for part in parts:
        if getattr(part, "thought", None) is True:
            continue  # thinking summaries are not program output
        text = getattr(part, "text", None)
        if isinstance(text, str) and text:
            text_parts.append(text)
        if _has_signal(getattr(part, "function_call", None)) or _has_signal(
            getattr(part, "tool_call", None)
        ):
            saw_tool = True
    if saw_tool and text_parts:
        raise ProviderResponseError(
            f"{GEMINI_SOURCE} returned mixed text and tool-call output",
            category="mixed_content",
            source=GEMINI_SOURCE,
        )
    if saw_tool:
        raise ProviderResponseError(
            f"{GEMINI_SOURCE} returned only tool calls without output text",
            category="tool_call_only",
            source=GEMINI_SOURCE,
        )
    return validate_llm_response_text(
        "".join(text_parts),
        source=GEMINI_SOURCE,
        max_chars=None,
    )


def _gemini_metadata(response: object) -> dict:
    candidates = getattr(response, "candidates", None)
    rows = list(candidates) if isinstance(candidates, (list, tuple)) else []
    first = rows[0] if rows else None
    parts = getattr(getattr(first, "content", None), "parts", None)
    part_rows = list(parts) if isinstance(parts, (list, tuple)) else []
    usage = getattr(response, "usage_metadata", None)
    diagnostics = {
        "model_version": _safe_text(getattr(response, "model_version", None)),
        "candidate_count": len(rows),
        "content_part_count": len(part_rows),
        "prompt_block_reason": _enum_label(
            getattr(getattr(response, "prompt_feedback", None), "block_reason", None)
        ),
        "thoughts_token_count": _safe_int(getattr(usage, "thoughts_token_count", None)),
        "cached_content_token_count": _safe_int(
            getattr(usage, "cached_content_token_count", None)
        ),
    }
    return safe_provider_response_metadata(
        {
            "usage": _gemini_usage(usage),
            "finish_reason": _enum_label(getattr(first, "finish_reason", None)),
            "response_id": _safe_text(getattr(response, "response_id", None)),
            "provider_diagnostics": {
                key: value for key, value in diagnostics.items() if value is not None
            },
        }
    )


def _gemini_usage(usage: object) -> dict | None:
    input_tokens = _safe_int(getattr(usage, "prompt_token_count", None))
    output_tokens = _safe_int(getattr(usage, "candidates_token_count", None))
    total_tokens = _safe_int(getattr(usage, "total_token_count", None))
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens
    result: dict[str, int] = {}
    if input_tokens is not None:
        result["input_tokens"] = input_tokens
    if output_tokens is not None:
        result["output_tokens"] = output_tokens
    if total_tokens is not None:
        result["total_tokens"] = total_tokens
    return result or None


def _enum_label(value: object) -> str | None:
    if isinstance(value, enum.Enum):
        value = value.value
    if not isinstance(value, str) or not value:
        return None
    return value.rsplit(".", 1)[-1] or None


def _safe_text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _safe_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _has_signal(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)
    return True
