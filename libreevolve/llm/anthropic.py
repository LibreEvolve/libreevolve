"""Anthropic Messages API backend for the LibreEvolve ``LLMBackend`` protocol.

The ``anthropic`` SDK is an optional dependency (``libreevolve[providers]``).
It is imported lazily when a backend is constructed, never at module import, so
``import libreevolve`` stays free of provider SDKs.

Credentials come only from the environment (``ANTHROPIC_API_KEY`` by default).
The key is never stored in telemetry, never included in ``repr()``, and is
redacted from every error message this module raises.  SDK-internal retries are
disabled; this backend owns a bounded retry loop with exponential backoff and
full jitter drawn from a run-local random state.
"""

from __future__ import annotations

import importlib
import math
import os
import random
import re
import threading
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from types import ModuleType

from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.llm.abortable_transport import abortable_sdk_http_client
from libreevolve.llm.ensemble import (
    ProviderResponseError,
    validate_backend_max_tokens,
    validate_backend_model_id,
    validate_llm_prompt,
    validate_llm_response_text,
)
from libreevolve.llm.live_cancellation import (
    AttemptAborter,
    CancellableCallOutcome,
    ProviderAttemptAccounting,
    ProviderCallCancelled,
    ProviderFailureReason,
    run_provider_attempt,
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

__all__ = [
    "ANTHROPIC_API_KEY_ENV",
    "ANTHROPIC_SDK_INSTALL_HINT",
    "AnthropicAPIStatusError",
    "AnthropicBackend",
    "AnthropicBackendError",
    "AnthropicCancelledError",
    "AnthropicConfigurationError",
    "AnthropicConnectionError",
    "AnthropicDependencyError",
    "AnthropicRateLimitError",
    "AnthropicTimeoutError",
    "AnthropicUsage",
]

ANTHROPIC_API_KEY_ENV = "ANTHROPIC_API_KEY"  # pragma: allowlist secret
ANTHROPIC_SDK_INSTALL_HINT = "pip install 'libreevolve[providers]'"
DEFAULT_TIMEOUT_SEC = 600.0
DEFAULT_RETRY_BASE_DELAY_SEC = 1.0
DEFAULT_RETRY_MAX_DELAY_SEC = 30.0

_SOURCE = "Anthropic Messages"
_API_MODE = "messages"
_COMPLETE_STOP_REASONS = frozenset({"end_turn", "stop_sequence"})
_INCOMPLETE_STOP_REASONS = frozenset(
    {"max_tokens", "pause_turn", "model_context_window_exceeded"}
)
_AUXILIARY_STOP_REASONS = frozenset({"tool_use", "refusal"})
_THINKING_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking"})
_TOOL_BLOCK_TYPES = frozenset({"tool_use", "server_tool_use", "mcp_tool_use"})
_RETRYABLE_STATUS_CODES = frozenset({408, 409, 429})
_ENV_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]{0,127}")
_MAX_STOP_SEQUENCES = 8
_MAX_STOP_SEQUENCE_CHARS = 200
_MAX_ERROR_MESSAGE_CHARS = 500
_MISSING = object()


# ---------------------------------------------------------------------------
# Typed errors
# ---------------------------------------------------------------------------


class AnthropicBackendError(RuntimeError):
    """Base class for errors raised by :class:`AnthropicBackend`.

    ``status_code`` mirrors the HTTP status when one is known, so the
    ensemble's failure classifier can tell client from server errors.
    ``retryable`` records whether this backend treats the failure as transient.
    """

    retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        provider_error_type: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.provider_error_type = provider_error_type


class AnthropicDependencyError(AnthropicBackendError, ImportError):
    """The optional ``anthropic`` SDK is not installed."""


class AnthropicConfigurationError(AnthropicBackendError, ValueError):
    """The backend is misconfigured (for example, the API key is missing)."""


class AnthropicTimeoutError(AnthropicBackendError, TimeoutError):
    """The Messages request timed out."""

    retryable = True


class AnthropicConnectionError(AnthropicBackendError, ConnectionError):
    """The Messages request failed in transport before a response arrived."""

    retryable = True


class AnthropicRateLimitError(AnthropicBackendError):
    """The provider rejected the request with HTTP 429."""

    retryable = True


class AnthropicAPIStatusError(AnthropicBackendError):
    """The provider returned a non-success HTTP status other than 429."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        provider_error_type: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            provider_error_type=provider_error_type,
        )
        self.retryable = _status_is_retryable(status_code)


class AnthropicCancelledError(AnthropicBackendError, ProviderCallCancelled):
    """A cooperative cancellation event was set before or between attempts."""

    #: Typed cancellation reason; the ensemble counts it as neither a backend
    #: failure nor a success.
    #: It is also a :class:`ProviderCallCancelled`, so a cancellation has
    #: one type whether it is seen between attempts or during one.
    reason = ProviderFailureReason.CANCELLED_CONTROLLER

    def __init__(
        self,
        message: str,
        *,
        reason: ProviderFailureReason = ProviderFailureReason.CANCELLED_CONTROLLER,
        call_outcome: CancellableCallOutcome | None = None,
    ) -> None:
        AnthropicBackendError.__init__(self, message)
        self.reason = reason
        self.source_type = None
        self.call_outcome = call_outcome

    @classmethod
    def from_cancelled(cls, exc: ProviderCallCancelled) -> "AnthropicCancelledError":
        if isinstance(exc, cls):
            return exc
        return cls(str(exc), reason=exc.reason, call_outcome=exc.call_outcome)


# ---------------------------------------------------------------------------
# Usage telemetry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AnthropicUsage:
    """Token accounting reported by one Messages response.

    Fields are ``None`` when the provider omitted them or reported a value
    that is not a non-negative integer.
    """

    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_creation_input_tokens: int | None = None
    cache_read_input_tokens: int | None = None

    @property
    def total_tokens(self) -> int | None:
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return self.input_tokens + self.output_tokens

    def as_record(self) -> dict:
        record = {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "cache_creation_input_tokens": self.cache_creation_input_tokens,
            "cache_read_input_tokens": self.cache_read_input_tokens,
        }
        return {key: value for key, value in record.items() if value is not None}


@dataclass(frozen=True)
class _MessageExtraction:
    """Bounded classification of one non-streaming Messages response.

    Text blocks are concatenated in provider order.  Thinking blocks are
    auxiliary and omitted from mutation text.  Tool, refusal and unknown
    blocks make a response ineligible, because they may be an unfinished tool
    turn or response-shape drift.
    """

    text: str | None
    content_block_count: int
    text_block_count: int
    thinking_block_count: int
    rejected_block_count: int
    stop_reason: str | None
    outcome: str
    error_category: str | None
    error_message: str | None


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------


class AnthropicBackend:
    """``LLMBackend`` implementation over the Anthropic Messages API.

    ``model`` is required: LibreEvolve does not pick a default model id, since
    that would imply account access the operator may not have.  Configured
    prompt roles become the top-level ``system`` parameter; the mutation prompt
    is always the single ``user`` message, so system and user text never mix.
    """

    def __init__(
        self,
        model: str,
        max_tokens: int = 4096,
        *,
        temperature: float | None = None,
        top_p: float | None = None,
        stop: str | list[str] | None = None,
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
        provider_max_retries: int = DEFAULT_PROVIDER_MAX_RETRIES,
        retry_base_delay_sec: float = DEFAULT_RETRY_BASE_DELAY_SEC,
        retry_max_delay_sec: float = DEFAULT_RETRY_MAX_DELAY_SEC,
        api_key_env: str = ANTHROPIC_API_KEY_ENV,
        prompt_roles: dict | None = None,
        prompt_prefix_caching: bool = False,
        seed: int | None = None,
        client: object | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self._model = validate_backend_model_id(model)
        if not isinstance(prompt_prefix_caching, bool):
            raise ValueError("prompt_prefix_caching must be a bool")
        self._prompt_prefix_caching = prompt_prefix_caching
        self._max_tokens = validate_backend_max_tokens(max_tokens)
        self._request_parameters = _validate_request_parameters(
            temperature=temperature,
            top_p=top_p,
            stop=stop,
        )
        self._timeout_sec = _validate_positive_finite(timeout_sec, field="timeout_sec")
        self._provider_max_retries = validate_provider_max_retries(provider_max_retries)
        self._retry_base_delay_sec = _validate_non_negative_finite(
            retry_base_delay_sec, field="retry_base_delay_sec"
        )
        self._retry_max_delay_sec = _validate_non_negative_finite(
            retry_max_delay_sec, field="retry_max_delay_sec"
        )
        if self._retry_max_delay_sec < self._retry_base_delay_sec:
            raise ValueError("retry_max_delay_sec must be >= retry_base_delay_sec")
        self._api_key_env = _validate_env_name(api_key_env)
        self._prompt_roles = validate_prompt_role_policy(prompt_roles or {})
        if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int)):
            raise ValueError("seed must be an integer or None")
        # Run-local jitter state: never reseed the process-global ``random``.
        self._rng = random.Random(seed)
        self._sleep_override = sleep
        self._sdk = _load_anthropic_sdk()
        api_key = os.environ.get(self._api_key_env, "")
        if not api_key.strip():
            raise AnthropicConfigurationError(
                f"{self._api_key_env} is not set; export an Anthropic API key "
                "in the environment to use the anthropic backend"
            )
        # Held only for redaction; never logged, copied to telemetry or repr'd.
        self._secrets = (api_key,)
        # Aborts in-flight requests on cancellation; only for clients this
        # adapter builds (an injected client keeps local cancellation only).
        self._aborter: AttemptAborter | None = None
        self._attempt_accounting = ProviderAttemptAccounting()
        if client is None:
            client_kwargs: dict[str, object] = {
                "api_key": api_key,
                "timeout": self._timeout_sec,
                # LibreEvolve owns retries so attempts are bounded and recorded.
                "max_retries": 0,
            }
            abortable = abortable_sdk_http_client(self._sdk)
            if abortable is not None:
                client_kwargs["http_client"], self._aborter = abortable
            client = self._sdk.Anthropic(**client_kwargs)
        self._client = client
        self._provider_response_metadata: dict = {}
        self._last_usage: AnthropicUsage | None = None

    def __repr__(self) -> str:
        return f"AnthropicBackend(model={self._model!r}, api_key_env={self._api_key_env!r})"

    # -- protocol ------------------------------------------------------------

    @property
    def name(self) -> str:
        return f"anthropic/{self._model}"

    def generate(self, prompt: str, **kwargs) -> str:
        return self._generate(
            prompt,
            role=kwargs.get("role"),
            prefix_text=kwargs.get("prefix_text"),
            cancel_event=None,
        )

    def generate_cancellable(
        self,
        prompt: str,
        *,
        cancel_event: threading.Event,
        role: str | None = None,
        prefix_text: str | None = None,
        **_kwargs,
    ) -> str:
        """Generate with cancellation before, during and between attempts.

        A set event before an attempt raises ``AnthropicCancelledError``. During
        an attempt it aborts the in-flight request (adapter-built clients) and
        raises a typed ``ProviderCallCancelled`` once the worker is joined.
        """

        return self._generate(
            prompt, role=role, prefix_text=prefix_text, cancel_event=cancel_event
        )

    @property
    def attempt_accounting(self) -> dict:
        """Record-once totals of this adapter's provider attempts."""
        return self._attempt_accounting.summary()

    # -- introspection ---------------------------------------------------------

    @property
    def model(self) -> str:
        return self._model

    @property
    def api_mode(self) -> str:
        return _API_MODE

    @property
    def request_parameters(self) -> dict:
        return deepcopy(self._request_parameters)

    @property
    def backend_defaults(self) -> dict:
        return {
            "policy": "effective_backend_generation_defaults_v1",
            "max_tokens": self._max_tokens,
            "provider_max_retries": self._provider_max_retries,
            "timeout_sec": self._timeout_sec,
            "api_mode": _API_MODE,
        }

    @property
    def provider_response_metadata(self) -> dict:
        return copy_provider_response_metadata(self._provider_response_metadata)

    @property
    def last_usage(self) -> AnthropicUsage | None:
        return self._last_usage

    def prompt_role_policy_for_role(self, role: str) -> dict:
        return prompt_role_policy_record(self._prompt_roles, role)

    def build_request(
        self, prompt: str, *, role: str | None = None, prefix_text: str | None = None
    ) -> dict:
        """Build a request, optionally marking an exact caller-supplied prefix for caching."""

        prompt = validate_llm_prompt(prompt)
        content: object = prompt
        if self._prompt_prefix_caching and prefix_text is not None:
            if (
                not isinstance(prefix_text, str)
                or not prefix_text
                or not prompt.startswith(prefix_text)
            ):
                raise ValueError("prefix_text must be a nonempty exact prefix of the prompt")
            blocks = [
                {
                    "type": "text",
                    "text": prefix_text,
                    "cache_control": {"type": "ephemeral"},
                }
            ]
            suffix = prompt[len(prefix_text) :]
            if suffix:
                blocks.append({"type": "text", "text": suffix})
            content = blocks
        payload: dict[str, object] = {
            "model": self._model,
            "max_tokens": self._max_tokens,
            "messages": [{"role": "user", "content": content}],
        }
        system = _system_text(self._prompt_roles, role or "mutation")
        if system is not None:
            payload["system"] = system
        payload.update(deepcopy(self._request_parameters))
        return payload

    # -- internals -------------------------------------------------------------

    def _generate(
        self,
        prompt: str,
        *,
        role: str | None,
        prefix_text: str | None,
        cancel_event: threading.Event | None,
    ) -> str:
        payload = self.build_request(prompt, role=role, prefix_text=prefix_text)
        self._provider_response_metadata = {}
        self._last_usage = None
        failures: list[dict] = []
        attempts = self._provider_max_retries + 1
        accounting = self._attempt_accounting.call(self._provider_max_retries)
        for attempt in range(attempts):
            if cancel_event is not None and cancel_event.is_set():
                self._record_retry(attempt, failures)
                raise AnthropicCancelledError(
                    "Anthropic request cancelled before attempt "
                    f"{attempt + 1} of {attempts}"
                )
            accounting.begin()
            try:
                message = run_provider_attempt(
                    lambda: self._client.messages.create(**payload),
                    cancel_event=cancel_event,
                    aborter=self._aborter,
                    provider="anthropic",
                )
            except ProviderCallCancelled as exc:
                accounting.failed(exc)
                failures.append(provider_retry_failure(attempt, exc))
                self._record_retry(attempt + 1, failures)
                cancelled = AnthropicCancelledError.from_cancelled(exc)
                if cancelled is exc:
                    raise
                raise cancelled from None
            except Exception as exc:
                accounting.failed(exc)
                error = self._map_sdk_exception(exc)
                failures.append(provider_retry_failure(attempt, error))
                self._record_retry(attempt + 1, failures)
                if not error.retryable or attempt + 1 >= attempts:
                    raise error from None
                self._backoff(attempt, exc, cancel_event)
                continue
            extraction = _extract_message(message)
            usage = _usage_from_message(message)
            self._last_usage = usage
            # Record telemetry before validating so rejected responses stay
            # auditable in call history.
            self._provider_response_metadata = _response_metadata(
                message, extraction=extraction, usage=usage
            )
            self._record_retry(attempt + 1, failures)
            if extraction.error_category is not None:
                response_error = ProviderResponseError(
                    extraction.error_message or f"{_SOURCE} returned an invalid response",
                    category=extraction.error_category,
                    source=_SOURCE,
                )
                accounting.failed(response_error)
                raise response_error
            accounting.succeeded()
            return validate_llm_response_text(extraction.text, source=_SOURCE, max_chars=None)
        raise AssertionError("unreachable")  # pragma: no cover

    def _record_retry(self, attempts: int, failures: list[dict]) -> None:
        self._provider_response_metadata = with_provider_retry_metadata(
            self._provider_response_metadata,
            max_retries=self._provider_max_retries,
            attempts=attempts,
            failures=failures,
        )

    def _backoff(
        self,
        attempt: int,
        exc: BaseException,
        cancel_event: threading.Event | None,
    ) -> None:
        delay = self._retry_delay(attempt, exc)
        if self._sleep_override is not None:
            self._sleep_override(delay)
        elif cancel_event is not None:
            cancel_event.wait(delay)
        elif delay > 0:
            threading.Event().wait(delay)

    def _retry_delay(self, attempt: int, exc: BaseException) -> float:
        """Full-jitter exponential backoff, capped; honours a bounded Retry-After."""

        ceiling = min(
            self._retry_max_delay_sec,
            self._retry_base_delay_sec * (2 ** attempt),
        )
        delay = self._rng.uniform(0.0, ceiling)
        retry_after = _retry_after_seconds(exc)
        if retry_after is not None:
            delay = max(delay, min(retry_after, self._retry_max_delay_sec))
        return delay

    def _redact(self, text: str) -> str:
        for secret in self._secrets:
            if secret:
                text = text.replace(secret, "[REDACTED]")
        text = redact_sensitive_text(text)
        if len(text) > _MAX_ERROR_MESSAGE_CHARS:
            text = text[:_MAX_ERROR_MESSAGE_CHARS] + "..."
        return text

    def _map_sdk_exception(self, exc: Exception) -> AnthropicBackendError:
        """Translate SDK exceptions into typed, key-redacted backend errors.

        The SDK exception is not chained (``raise ... from None``) because its
        request/response objects carry authentication headers.
        """

        if isinstance(exc, AnthropicBackendError):
            return exc
        sdk = self._sdk
        provider_type = type(exc).__name__
        detail = self._redact(str(exc)) or provider_type
        status_code = _status_code(exc)
        if _is_sdk_error(exc, sdk, "APITimeoutError") or isinstance(exc, TimeoutError):
            return AnthropicTimeoutError(
                f"{_SOURCE} request timed out after {self._timeout_sec:g}s: {detail}",
                provider_error_type=provider_type,
            )
        if _is_sdk_error(exc, sdk, "RateLimitError") or status_code == 429:
            return AnthropicRateLimitError(
                f"{_SOURCE} rate limited the request (HTTP 429): {detail}",
                status_code=429,
                provider_error_type=provider_type,
            )
        if _is_sdk_error(exc, sdk, "APIConnectionError") or isinstance(exc, ConnectionError):
            return AnthropicConnectionError(
                f"{_SOURCE} connection failed: {detail}",
                provider_error_type=provider_type,
            )
        if _is_sdk_error(exc, sdk, "APIStatusError") or status_code is not None:
            return AnthropicAPIStatusError(
                f"{_SOURCE} returned HTTP {status_code}: {detail}",
                status_code=status_code,
                provider_error_type=provider_type,
            )
        return AnthropicBackendError(
            f"{_SOURCE} request failed ({provider_type}): {detail}",
            provider_error_type=provider_type,
        )


# ---------------------------------------------------------------------------
# SDK loading and validation helpers (private; #235 consolidation candidates)
# ---------------------------------------------------------------------------


def _load_anthropic_sdk() -> ModuleType:
    try:
        return importlib.import_module("anthropic")
    except ImportError as exc:
        raise AnthropicDependencyError(
            "The anthropic backend needs the optional Anthropic SDK; install it "
            f"with: {ANTHROPIC_SDK_INSTALL_HINT}"
        ) from exc


def _is_sdk_error(exc: BaseException, sdk: ModuleType, name: str) -> bool:
    cls = getattr(sdk, name, None)
    return isinstance(cls, type) and isinstance(exc, cls)


def _status_code(exc: BaseException) -> int | None:
    value = getattr(exc, "status_code", None)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 100 <= value <= 599 else None


def _status_is_retryable(status_code: int | None) -> bool:
    if status_code is None:
        return False
    return status_code in _RETRYABLE_STATUS_CODES or 500 <= status_code <= 599


def _retry_after_seconds(exc: BaseException) -> float | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if not isinstance(headers, Mapping) and not hasattr(headers, "get"):
        return None
    try:
        raw = headers.get("retry-after")
    except Exception:
        return None
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def _validate_positive_finite(value: object, *, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number > 0")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{field} must be a finite number > 0")
    return number


def _validate_non_negative_finite(value: object, *, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number >= 0")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{field} must be a finite number >= 0")
    return number


def _validate_env_name(value: object) -> str:
    if not isinstance(value, str) or _ENV_NAME_RE.fullmatch(value) is None:
        raise ValueError("api_key_env must be an upper-case environment variable name")
    return value


def _validate_request_parameters(
    *,
    temperature: object,
    top_p: object,
    stop: object,
) -> dict[str, object]:
    params: dict[str, object] = {}
    if temperature is not None:
        value = _validate_non_negative_finite(temperature, field="temperature")
        if value > 1.0:
            raise ValueError("temperature must be between 0 and 1 for Anthropic")
        params["temperature"] = value
    if top_p is not None:
        value = _validate_non_negative_finite(top_p, field="top_p")
        if value <= 0.0 or value > 1.0:
            raise ValueError("top_p must be in (0, 1]")
        params["top_p"] = value
    if stop is not None:
        sequences = [stop] if isinstance(stop, str) else stop
        if not isinstance(sequences, list) or not sequences:
            raise ValueError("stop must be a non-empty string or list of strings")
        if len(sequences) > _MAX_STOP_SEQUENCES:
            raise ValueError(f"stop must have at most {_MAX_STOP_SEQUENCES} sequences")
        for item in sequences:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("stop sequences must be non-empty strings")
            if len(item) > _MAX_STOP_SEQUENCE_CHARS:
                raise ValueError(
                    f"stop sequences must be at most {_MAX_STOP_SEQUENCE_CHARS} characters"
                )
        params["stop_sequences"] = list(sequences)
    return params


def _system_text(policy: dict, role: str) -> str | None:
    """Fold configured system and developer instructions into ``system``.

    The Messages API has no developer role, so developer text follows system
    text in the top-level ``system`` parameter.  The user prompt never enters it.
    """

    spec = prompt_role_spec_for_role(policy, role)
    parts = [spec[name] for name in ("system", "developer") if name in spec]
    return "\n\n".join(parts) if parts else None


# ---------------------------------------------------------------------------
# Response extraction
# ---------------------------------------------------------------------------


def _extract_message(message: object) -> _MessageExtraction:
    content = getattr(message, "content", None)
    blocks = list(content) if isinstance(content, (list, tuple)) else []
    invalid_envelope = (
        _str_field(message, "type") != "message"
        or _str_field(message, "role") != "assistant"
    )
    text_parts: list[str] = []
    text_count = thinking_count = tool_count = refusal_count = unknown_count = 0
    malformed_text = False
    for block in blocks:
        block_type = _str_field(block, "type")
        if block_type == "text":
            text_count += 1
            block_text = getattr(block, "text", _MISSING)
            if isinstance(block_text, str):
                text_parts.append(block_text)
            else:
                malformed_text = True
        elif block_type in _THINKING_BLOCK_TYPES:
            thinking_count += 1
        elif block_type == "refusal":
            refusal_count += 1
        elif block_type in _TOOL_BLOCK_TYPES or (
            block_type is not None
            and (block_type.endswith("_tool_use") or block_type.startswith("tool_"))
        ):
            tool_count += 1
        else:
            unknown_count += 1

    raw_stop = getattr(message, "stop_reason", None)
    stop_reason = raw_stop if isinstance(raw_stop, str) and raw_stop else None
    has_text = bool(text_parts)
    rejected = tool_count + refusal_count + unknown_count
    category: str | None = None
    detail: str | None = None
    if invalid_envelope:
        category = "non_text"
        detail = "malformed message envelope (expected type='message', role='assistant')"
    elif refusal_count or stop_reason == "refusal":
        category = "mixed_content" if has_text else "refusal"
        detail = "refusal" if category == "refusal" else "mixed text and refusal output"
    elif tool_count or stop_reason == "tool_use":
        category = "mixed_content" if has_text else "tool_call_only"
        detail = "tool use without output text" if not has_text else "mixed text and tool use"
    elif unknown_count:
        category = "mixed_content" if has_text else "non_text"
        detail = "unrecognised content blocks"
    elif malformed_text:
        category = "non_text"
        detail = "a text block without string text"
    elif stop_reason is None or stop_reason in _INCOMPLETE_STOP_REASONS:
        category = "incomplete"
        detail = f"an incomplete response (stop_reason={stop_reason!r})"
    elif stop_reason not in _COMPLETE_STOP_REASONS:
        category = "unsupported_completion_state"
        detail = f"an unsupported completion state (stop_reason={stop_reason!r})"
    elif not text_count:
        category = "non_text"
        detail = "no text content blocks"
    joined = "".join(text_parts) if text_parts else None
    if category is None:
        outcome = "accepted" if joined and joined.strip() else "empty_text"
    else:
        outcome = category
    return _MessageExtraction(
        text=joined,
        content_block_count=len(blocks),
        text_block_count=text_count,
        thinking_block_count=thinking_count,
        rejected_block_count=rejected,
        stop_reason=stop_reason,
        outcome=outcome,
        error_category=category,
        error_message=f"{_SOURCE} returned {detail}" if detail else None,
    )


def _usage_from_message(message: object) -> AnthropicUsage:
    usage = getattr(message, "usage", None)
    return AnthropicUsage(
        input_tokens=_safe_int(getattr(usage, "input_tokens", None)),
        output_tokens=_safe_int(getattr(usage, "output_tokens", None)),
        cache_creation_input_tokens=_safe_int(
            getattr(usage, "cache_creation_input_tokens", None)
        ),
        cache_read_input_tokens=_safe_int(getattr(usage, "cache_read_input_tokens", None)),
    )


def _response_metadata(
    message: object,
    *,
    extraction: _MessageExtraction,
    usage: AnthropicUsage,
) -> dict:
    usage_record = {
        key: value
        for key, value in usage.as_record().items()
        if key in {"input_tokens", "output_tokens", "total_tokens"}
    }
    diagnostics: dict[str, object] = {
        "extraction_outcome": extraction.outcome,
        "content_block_count": extraction.content_block_count,
        "text_block_count": extraction.text_block_count,
        "thinking_block_count": extraction.thinking_block_count,
        "rejected_block_count": extraction.rejected_block_count,
        "model": _str_field(message, "model"),
        "cache_creation_input_tokens": usage.cache_creation_input_tokens,
        "cache_read_input_tokens": usage.cache_read_input_tokens,
    }
    diagnostics = {key: value for key, value in diagnostics.items() if value is not None}
    return safe_provider_response_metadata(
        {
            "usage": usage_record or None,
            "finish_reason": extraction.stop_reason,
            "request_id": _str_field(message, "_request_id"),
            "response_id": _str_field(message, "id"),
            "provider_diagnostics": diagnostics or None,
        }
    )


def _str_field(obj: object, field: str) -> str | None:
    value = getattr(obj, field, None)
    return value if isinstance(value, str) and value else None


def _safe_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None
