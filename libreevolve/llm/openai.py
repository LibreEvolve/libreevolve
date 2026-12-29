"""OpenAI and OpenAI-compatible ``LLMBackend`` implementation.

The ``openai`` SDK is an optional dependency (``libreevolve[providers]``) and
is imported lazily when a backend is constructed, never at module import.
Credentials come only from the environment (see
:func:`libreevolve.llm.openai_compat.resolve_openai_client_settings`) and are
redacted from every error message this module raises.

Retries are owned here and bounded by ``provider_max_retries``; the SDK's own
retry loop is disabled (``max_retries=0``) so attempts and backoff are visible
in ``provider_response_metadata``. Only transient failures (timeouts,
connection errors, rate limits, 408/409 and 5xx statuses) are retried.
"""

from __future__ import annotations

import importlib
import random
import threading
import time
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import asdict, dataclass
from types import ModuleType
from typing import Any

from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.llm.abortable_transport import abortable_sdk_http_client
from libreevolve.llm.client_context import copy_client_context
from libreevolve.llm.ensemble import (
    ProviderResponseError,
    validate_backend_max_tokens,
    validate_backend_model_id,
    validate_llm_prompt,
    validate_llm_response_text,
)
from libreevolve.llm.live_cancellation import (
    AttemptAborter,
    ProviderAttemptAccounting,
    ProviderCallCancelled,
    run_provider_attempt,
    wait_backoff_or_cancel,
)
from libreevolve.llm.openai_compat import (
    DEFAULT_OPENAI_API_KEY_ENV,
    PROVIDERS_INSTALL_HINT,
    OpenAIClientSettings,
    OpenAIConfigurationError,
    resolve_openai_api_mode,
    resolve_openai_client_settings,
    validate_openai_api_mode,
    validate_openai_reasoning_effort,
    validate_openai_sampling_parameters,
    validate_timeout_sec,
)
from libreevolve.llm.prompt_roles import (
    prompt_role_policy_record,
    prompt_role_spec_for_role,
    validate_prompt_role_policy,
    validate_prompt_role_text,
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
from libreevolve.llm.rate_limiter import retry_after_from_exception

__all__ = [
    "DEFAULT_OPENAI_TIMEOUT_SEC",
    "OpenAIBackend",
    "OpenAIBackendError",
    "OpenAIConfigurationError",
    "OpenAIConnectionError",
    "OpenAIProviderError",
    "OpenAIRateLimitError",
    "OpenAISDKUnavailableError",
    "OpenAIStatusError",
    "OpenAITimeoutError",
    "OpenAITokenUsage",
]

DEFAULT_OPENAI_MODEL = "gpt-4o"
DEFAULT_OPENAI_TIMEOUT_SEC = 120.0
DEFAULT_RETRY_BASE_DELAY_SEC = 1.0
DEFAULT_RETRY_MAX_DELAY_SEC = 30.0
_RETRYABLE_STATUS_CODES = frozenset({408, 409})
_CHAT_SOURCE = "OpenAI Chat Completions"
_RESPONSES_SOURCE = "OpenAI Responses"


# ---------------------------------------------------------------------------
# Typed errors


class OpenAIBackendError(RuntimeError):
    """Base class for errors raised by :class:`OpenAIBackend`."""


class OpenAISDKUnavailableError(OpenAIBackendError, ImportError):
    """Raised when the optional ``openai`` SDK is not installed."""


class OpenAIProviderError(OpenAIBackendError):
    """A redacted provider failure raised after bounded retries.

    ``sdk_error_type`` names the original SDK exception class; the original
    exception is not chained so its message cannot leak credentials.
    """

    retryable = False

    def __init__(
        self,
        message: str,
        *,
        sdk_error_type: str,
        status_code: int | None = None,
        attempts: int = 1,
    ) -> None:
        super().__init__(message)
        self.sdk_error_type = sdk_error_type
        self.status_code = status_code
        self.attempts = attempts


class OpenAITimeoutError(OpenAIProviderError, TimeoutError):
    """The request exceeded ``timeout_sec``."""

    retryable = True


class OpenAIConnectionError(OpenAIProviderError, ConnectionError):
    """The endpoint could not be reached."""

    retryable = True


class OpenAIRateLimitError(OpenAIProviderError):
    """The endpoint returned HTTP 429."""

    retryable = True


class OpenAIStatusError(OpenAIProviderError):
    """The endpoint returned a non-success HTTP status."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        code = self.status_code
        self.retryable = code is not None and (code >= 500 or code in _RETRYABLE_STATUS_CODES)


# ---------------------------------------------------------------------------
# Usage telemetry


@dataclass(frozen=True)
class OpenAITokenUsage:
    """Token usage reported by the provider for one successful attempt."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_input_tokens: int | None = None
    reasoning_tokens: int | None = None

    def as_dict(self) -> dict[str, int]:
        return {key: value for key, value in asdict(self).items() if value is not None}


# ---------------------------------------------------------------------------
# Backend


def _load_openai_sdk() -> ModuleType:
    try:
        return importlib.import_module("openai")
    except ImportError as exc:
        raise OpenAISDKUnavailableError(
            "The OpenAI backend requires the optional 'openai' package; "
            f"install it with: {PROVIDERS_INSTALL_HINT}"
        ) from exc


class OpenAIBackend:
    """``LLMBackend`` for OpenAI Chat Completions / Responses endpoints.

    ``client`` may be injected (tests, custom transports); it must expose
    ``chat.completions.create`` and/or ``responses.create``. When omitted the
    SDK is imported lazily and a client is built from environment settings.
    The API key is still required from the environment either way, so a
    missing key fails the same way in tests and in production.
    """

    def __init__(
        self,
        model: str = DEFAULT_OPENAI_MODEL,
        max_tokens: int = 4096,
        *,
        reasoning_effort: str | None = None,
        api_mode: str | None = None,
        temperature: float | None = None,
        top_p: float | None = None,
        stop: str | list[str] | None = None,
        seed: int | None = None,
        timeout_sec: float = DEFAULT_OPENAI_TIMEOUT_SEC,
        base_url: str | None = None,
        organization: str | None = None,
        project: str | None = None,
        api_key_env: str = DEFAULT_OPENAI_API_KEY_ENV,
        provider_max_retries: int = DEFAULT_PROVIDER_MAX_RETRIES,
        retry_base_delay_sec: float = DEFAULT_RETRY_BASE_DELAY_SEC,
        retry_max_delay_sec: float = DEFAULT_RETRY_MAX_DELAY_SEC,
        system_prompt: str | None = None,
        prompt_roles: dict | None = None,
        environ: Mapping[str, str] | None = None,
        client: Any = None,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self._model = validate_backend_model_id(model)
        self._max_tokens = validate_backend_max_tokens(max_tokens)
        self._reasoning_effort = validate_openai_reasoning_effort(
            reasoning_effort, model=self._model
        )
        self._api_mode_policy = validate_openai_api_mode(
            api_mode, reasoning_effort=self._reasoning_effort
        )
        self._api_mode = resolve_openai_api_mode(
            self._api_mode_policy, reasoning_effort=self._reasoning_effort
        )
        self._sampling = validate_openai_sampling_parameters(
            api_mode=self._api_mode,
            temperature=temperature,
            top_p=top_p,
            stop=stop,
            seed=seed,
        )
        self._timeout_sec = validate_timeout_sec(timeout_sec)
        self._provider_max_retries = validate_provider_max_retries(provider_max_retries)
        self._retry_base_delay_sec = validate_timeout_sec(
            retry_base_delay_sec, field="retry_base_delay_sec"
        )
        self._retry_max_delay_sec = validate_timeout_sec(
            retry_max_delay_sec, field="retry_max_delay_sec"
        )
        if self._retry_max_delay_sec < self._retry_base_delay_sec:
            raise ValueError("retry_max_delay_sec must be >= retry_base_delay_sec")
        self._system_prompt = (
            None
            if system_prompt is None
            else validate_prompt_role_text(system_prompt, field="system_prompt")
        )
        self._prompt_roles = validate_prompt_role_policy(prompt_roles)
        self._sleep = sleep
        self._rng = rng if rng is not None else random.Random()

        settings = resolve_openai_client_settings(
            api_key_env=api_key_env,
            base_url=base_url,
            organization=organization,
            project=project,
            environ=environ,
        )
        self._settings = settings
        self._client_context = settings.client_context()
        self._secrets = (settings.api_key,)
        # Aborts in-flight requests on cancellation; only for clients this
        # adapter builds (an injected client keeps local cancellation only).
        self._aborter: AttemptAborter | None = None
        self._attempt_accounting = ProviderAttemptAccounting()
        self._client = client if client is not None else self._build_client(settings)
        self._provider_response_metadata: dict = {}
        self._last_usage: OpenAITokenUsage | None = None

    def _build_client(self, settings: OpenAIClientSettings) -> Any:
        sdk = _load_openai_sdk()
        kwargs: dict[str, Any] = {
            "api_key": settings.api_key,
            "timeout": self._timeout_sec,
            "max_retries": 0,
        }
        kwargs.update(settings.client_context())
        abortable = abortable_sdk_http_client(sdk)
        if abortable is not None:
            kwargs["http_client"], self._aborter = abortable
        try:
            return sdk.OpenAI(**kwargs)
        except Exception as exc:
            raise OpenAIConfigurationError(
                f"failed to construct OpenAI client ({type(exc).__name__}): "
                f"{self._redact(str(exc))}"
            ) from None

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(model={self._model!r}, api_mode={self._api_mode!r}, "
            f"api_key_env={self._settings.api_key_env!r})"
        )

    # -- LLMBackend protocol -------------------------------------------------

    @property
    def name(self) -> str:
        return f"openai/{self._model}"

    def generate(self, prompt: str, **kwargs: Any) -> str:
        return self._generate(prompt, kwargs, cancel_event=None)

    def generate_cancellable(
        self,
        prompt: str,
        *,
        cancel_event: threading.Event,
        role: str = "mutation",
        **kwargs: Any,
    ) -> str:
        """Like ``generate``, but ``cancel_event`` aborts the request in flight.

        A set event raises a typed ``ProviderCallCancelled``
        (``cancelled_controller``) instead of starting or retrying an attempt.
        """
        return self._generate(prompt, {**kwargs, "role": role}, cancel_event=cancel_event)

    @property
    def attempt_accounting(self) -> dict:
        """Record-once totals of this adapter's provider attempts."""
        return self._attempt_accounting.summary()

    def _generate(
        self,
        prompt: str,
        kwargs: Mapping[str, Any],
        *,
        cancel_event: threading.Event | None,
    ) -> str:
        prompt = validate_llm_prompt(prompt)
        role = kwargs.get("role") or "mutation"
        system = kwargs.get("system")
        if system is not None:
            system = validate_prompt_role_text(system, field="system")
        self._provider_response_metadata = {}
        self._last_usage = None
        failures: list[dict] = []
        attempts = self._attempt_accounting.call(self._provider_max_retries)
        generate_once = (
            self._generate_responses if self._api_mode == "responses" else self._generate_chat
        )
        for attempt in range(self._provider_max_retries + 1):
            attempts.begin()
            try:
                text = run_provider_attempt(
                    lambda: generate_once(prompt, role=role, system=system),
                    cancel_event=cancel_event,
                    aborter=self._aborter,
                    provider="openai",
                )
            except ProviderCallCancelled as exc:
                attempts.failed(exc)
                failures.append(provider_retry_failure(attempt, exc))
                self._record_retry(attempt, failures)
                raise
            except ProviderResponseError as exc:
                attempts.failed(exc)
                failures.append(provider_retry_failure(attempt, exc))
                self._record_retry(attempt, failures)
                raise
            except Exception as exc:
                attempts.failed(exc)
                failure = self._translate_error(exc, attempts=attempt + 1)
                if failure is None:
                    leak_guard = self._unclassified_redaction_error(exc, attempts=attempt + 1)
                    if leak_guard is None:
                        raise
                    failures.append(provider_retry_failure(attempt, leak_guard))
                    self._record_retry(attempt, failures)
                    raise leak_guard from None
                failures.append(provider_retry_failure(attempt, failure))
                self._record_retry(attempt, failures)
                if not failure.retryable or attempt >= self._provider_max_retries:
                    raise failure from None
                try:
                    wait_backoff_or_cancel(
                        self._backoff_delay(attempt, exc),
                        cancel_event,
                        sleep=self._sleep,
                        provider="openai",
                    )
                except ProviderCallCancelled as cancelled:
                    # Unchained: the SDK exception being handled may echo headers.
                    raise cancelled from None
                continue
            attempts.succeeded()
            self._record_retry(attempt, failures)
            return text
        raise AssertionError("unreachable: retry loop always returns or raises")

    # -- Telemetry seams read by LLMEnsemble ----------------------------------

    @property
    def api_mode(self) -> str:
        return self._api_mode

    @property
    def sampling_parameters(self) -> dict[str, object]:
        """Validated sampling parameters sent with each request."""
        return deepcopy(self._sampling)

    @property
    def backend_defaults(self) -> dict:
        return {
            "policy": "effective_backend_generation_defaults_v1",
            "max_tokens": self._max_tokens,
            "provider_max_retries": self._provider_max_retries,
            "timeout_sec": self._timeout_sec,
            "api_mode": self._api_mode,
            "api_mode_policy": self._api_mode_policy,
            "reasoning_effort": self._reasoning_effort,
        }

    @property
    def client_context(self) -> dict:
        return copy_client_context(self._client_context)

    @property
    def provider_response_metadata(self) -> dict:
        return copy_provider_response_metadata(self._provider_response_metadata)

    @property
    def last_usage(self) -> OpenAITokenUsage | None:
        """Token usage of the last successful response, if reported."""
        return self._last_usage

    def prompt_role_policy_for_role(self, role: str) -> dict:
        return prompt_role_policy_record(self._prompt_roles, role)

    # -- Request building ----------------------------------------------------

    def _instruction_messages(self, role: str, system: str | None) -> list[tuple[str, str]]:
        spec = prompt_role_spec_for_role(self._prompt_roles, role)
        system_text = system if system is not None else spec.get("system", self._system_prompt)
        messages: list[tuple[str, str]] = []
        if system_text is not None:
            messages.append(("system", system_text))
        if "developer" in spec:
            messages.append(("developer", spec["developer"]))
        return messages

    def _generate_chat(self, prompt: str, *, role: str, system: str | None) -> str:
        # OpenAI-compatible servers commonly reject the "developer" role, so
        # Chat Completions sends developer instructions as a system message.
        messages = [
            {"role": "system", "content": text}
            for _, text in self._instruction_messages(role, system)
        ]
        messages.append({"role": "user", "content": prompt})
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "max_completion_tokens": self._max_tokens,
            **deepcopy(self._sampling),
        }
        response = self._client.chat.completions.create(**payload)
        return self._extract_chat(response)

    def _generate_responses(self, prompt: str, *, role: str, system: str | None) -> str:
        items = [
            {"role": message_role, "content": text}
            for message_role, text in self._instruction_messages(role, system)
        ]
        items.append({"role": "user", "content": prompt})
        payload: dict[str, Any] = {
            "model": self._model,
            "input": items,
            "max_output_tokens": self._max_tokens,
            **deepcopy(self._sampling),
        }
        if self._reasoning_effort is not None:
            payload["reasoning"] = {"effort": self._reasoning_effort}
        response = self._client.responses.create(**payload)
        return self._extract_responses(response)

    # -- Response extraction -------------------------------------------------

    def _extract_chat(self, response: Any) -> str:
        choices = getattr(response, "choices", None)
        choice = choices[0] if isinstance(choices, (list, tuple)) and choices else None
        finish_reason = _safe_label(getattr(choice, "finish_reason", None))
        usage = _usage_from(
            getattr(response, "usage", None),
            input_attr="prompt_tokens",
            output_attr="completion_tokens",
            input_details_attr="prompt_tokens_details",
            output_details_attr="completion_tokens_details",
        )
        self._store_metadata(
            response,
            usage=usage,
            finish_reason=finish_reason,
            diagnostics={
                "system_fingerprint": getattr(response, "system_fingerprint", None),
                "service_tier": getattr(response, "service_tier", None),
            },
        )
        if choice is None:
            raise ProviderResponseError(
                f"{_CHAT_SOURCE} returned no choices",
                category="empty_response",
                source=_CHAT_SOURCE,
            )
        message = getattr(choice, "message", None)
        content = getattr(message, "content", None)
        if _has_signal(getattr(message, "refusal", None)) or finish_reason == "content_filter":
            raise ProviderResponseError(
                f"{_CHAT_SOURCE} returned a refusal without output text",
                category="refusal",
                source=_CHAT_SOURCE,
            )
        if _has_signal(getattr(message, "tool_calls", None)) and not content:
            raise ProviderResponseError(
                f"{_CHAT_SOURCE} returned only tool calls without output text",
                category="tool_call_only",
                source=_CHAT_SOURCE,
            )
        if finish_reason == "length":
            raise ProviderResponseError(
                f"{_CHAT_SOURCE} output was truncated at max_tokens={self._max_tokens}",
                category="incomplete",
                source=_CHAT_SOURCE,
            )
        return validate_llm_response_text(content, source=_CHAT_SOURCE, max_chars=None)

    def _extract_responses(self, response: Any) -> str:
        status = _safe_label(getattr(response, "status", None))
        usage = _usage_from(
            getattr(response, "usage", None),
            input_attr="input_tokens",
            output_attr="output_tokens",
            input_details_attr="input_tokens_details",
            output_details_attr="output_tokens_details",
        )
        contract = _inventory_responses_output(response)
        self._store_metadata(
            response,
            usage=usage,
            finish_reason=status,
            diagnostics={
                "completion_status": status or "missing",
                "incomplete_reason": _incomplete_reason(response),
                "output_item_count": contract.output_items,
                "output_text_part_count": contract.text_parts,
                "reasoning_item_count": contract.reasoning_items,
            },
        )
        if status != "completed":
            reason = _incomplete_reason(response)
            detail = f" ({reason})" if reason else ""
            raise ProviderResponseError(
                f"{_RESPONSES_SOURCE} did not complete: {status or 'missing'}{detail}",
                category="incomplete" if status in _RESPONSES_PENDING_STATES else "unsupported_completion_state",
                source=_RESPONSES_SOURCE,
            )
        if contract.malformed:
            raise ProviderResponseError(
                f"{_RESPONSES_SOURCE} returned a malformed output shape",
                category="non_text",
                source=_RESPONSES_SOURCE,
            )
        if contract.incomplete_messages:
            raise ProviderResponseError(
                f"{_RESPONSES_SOURCE} returned a message that was not completed",
                category="incomplete",
                source=_RESPONSES_SOURCE,
            )
        if contract.refusals and not contract.text:
            raise ProviderResponseError(
                f"{_RESPONSES_SOURCE} returned a refusal without output text",
                category="refusal",
                source=_RESPONSES_SOURCE,
            )
        if contract.tool_calls and not contract.text:
            raise ProviderResponseError(
                f"{_RESPONSES_SOURCE} returned only tool calls without output text",
                category="tool_call_only",
                source=_RESPONSES_SOURCE,
            )
        if contract.text and (contract.refusals or contract.tool_calls or contract.other_parts):
            raise ProviderResponseError(
                f"{_RESPONSES_SOURCE} returned mixed text and auxiliary output",
                category="mixed_content",
                source=_RESPONSES_SOURCE,
            )
        return validate_llm_response_text(contract.text, source=_RESPONSES_SOURCE, max_chars=None)

    def _store_metadata(
        self,
        response: Any,
        *,
        usage: OpenAITokenUsage | None,
        finish_reason: str | None,
        diagnostics: dict[str, object],
    ) -> None:
        self._last_usage = usage
        if usage is not None:
            diagnostics = {
                **diagnostics,
                "cached_input_tokens": usage.cached_input_tokens,
                "reasoning_tokens": usage.reasoning_tokens,
            }
        record: dict[str, object] = {
            "finish_reason": finish_reason,
            "request_id": _safe_label(getattr(response, "_request_id", None)),
            "response_id": _safe_label(getattr(response, "id", None)),
            "provider_diagnostics": _scalar_diagnostics(diagnostics),
        }
        if usage is not None:
            core = {
                key: value
                for key, value in usage.as_dict().items()
                if key in {"input_tokens", "output_tokens", "total_tokens"}
            }
            record["usage"] = core or None
        self._provider_response_metadata = safe_provider_response_metadata(record)

    def _record_retry(self, attempt: int, failures: list[dict]) -> None:
        self._provider_response_metadata = with_provider_retry_metadata(
            self._provider_response_metadata,
            max_retries=self._provider_max_retries,
            attempts=attempt + 1,
            failures=failures,
        )

    # -- Errors and retry ----------------------------------------------------

    def _redact(self, text: str) -> str:
        for secret in self._secrets:
            if secret:
                text = text.replace(secret, "[REDACTED]")
        return redact_sensitive_text(text)

    def _translate_error(self, exc: BaseException, *, attempts: int) -> OpenAIProviderError | None:
        """Map an SDK/transport exception to a redacted typed error.

        Returns ``None`` for exceptions that are not provider failures (for
        example programming errors), which then propagate unchanged.
        """
        if isinstance(exc, OpenAIProviderError):
            return exc
        mro_names = [cls.__name__.lower() for cls in type(exc).__mro__]
        status = getattr(exc, "status_code", None)
        status = status if isinstance(status, int) and not isinstance(status, bool) else None
        sdk_type = type(exc).__name__
        detail = self._redact(str(exc))[:500]
        common = {"sdk_error_type": sdk_type, "status_code": status, "attempts": attempts}

        if isinstance(exc, TimeoutError) or any("timeout" in name for name in mro_names):
            return OpenAITimeoutError(
                f"OpenAI request timed out after {self._timeout_sec:g}s ({sdk_type}): {detail}",
                **common,
            )
        if status == 429 or any("ratelimit" in name for name in mro_names):
            return OpenAIRateLimitError(
                f"OpenAI rate limit reached ({sdk_type}): {detail}", **common
            )
        if isinstance(exc, ConnectionError) or any("connection" in name for name in mro_names):
            return OpenAIConnectionError(
                f"OpenAI endpoint unreachable ({sdk_type}): {detail}", **common
            )
        if status is not None:
            return OpenAIStatusError(
                f"OpenAI request failed with HTTP {status} ({sdk_type}): {detail}", **common
            )
        if any(name in {"openaierror", "apierror"} for name in mro_names):
            return OpenAIProviderError(f"OpenAI request failed ({sdk_type}): {detail}", **common)
        return None

    def _unclassified_redaction_error(
        self, exc: BaseException, *, attempts: int
    ) -> OpenAIProviderError | None:
        """Guard unclassified exceptions whose message carries a secret.

        Programming errors still propagate unchanged (and unretried) when
        their message is clean. If the message would be altered by redaction
        (for example an SDK ``RuntimeError`` echoing the API key), a
        non-retryable redacted ``OpenAIProviderError`` is raised instead and
        the original is not chained, so the secret cannot reach call records.
        """
        raw = str(exc)
        detail = self._redact(raw)
        if detail == raw:
            return None
        sdk_type = type(exc).__name__
        return OpenAIProviderError(
            f"OpenAI adapter raised unclassified {sdk_type} (message redacted): "
            f"{detail[:500]}",
            sdk_error_type=sdk_type,
            status_code=None,
            attempts=attempts,
        )

    def _backoff_delay(self, attempt: int, exc: BaseException) -> float:
        """Full-jitter exponential backoff, raised to honour ``Retry-After``."""
        ceiling = min(self._retry_max_delay_sec, self._retry_base_delay_sec * (2 ** attempt))
        delay = self._rng.uniform(0.0, ceiling)
        retry_after = retry_after_from_exception(exc)
        if retry_after is not None:
            delay = max(delay, min(retry_after, self._retry_max_delay_sec))
        return delay


# ---------------------------------------------------------------------------
# Helpers

_RESPONSES_PENDING_STATES = frozenset({"incomplete", "in_progress", "queued", "failed", "cancelled"})
_RESPONSES_TOOL_PART_TYPES = frozenset({"tool_call", "function_call"})


@dataclass(frozen=True)
class _ResponsesInventory:
    text: str
    output_items: int
    text_parts: int
    reasoning_items: int
    refusals: int
    tool_calls: int
    other_parts: int
    incomplete_messages: int
    malformed: bool


def _inventory_responses_output(response: Any) -> _ResponsesInventory:
    """Aggregate assistant ``output_text`` parts and count everything else.

    Mirrors the SDK ``Response.output_text`` helper (concatenate every
    output-text part in order) while keeping enough inventory to reject
    refusals, tool-only output and partially completed messages.
    """
    raw = getattr(response, "output", None)
    malformed = not isinstance(raw, (list, tuple))
    items = list(raw) if not malformed else []
    texts: list[str] = []
    counts = {"reasoning": 0, "refusal": 0, "tool": 0, "other": 0, "incomplete": 0}
    for item in items:
        item_type = _safe_label(getattr(item, "type", None))
        if item_type == "message":
            if _safe_label(getattr(item, "role", None)) != "assistant":
                malformed = True
            if _safe_label(getattr(item, "status", None)) != "completed":
                counts["incomplete"] += 1
            content = getattr(item, "content", None)
            if not isinstance(content, (list, tuple)):
                malformed = True
                continue
            for part in content:
                part_type = _safe_label(getattr(part, "type", None))
                if part_type == "output_text":
                    text = getattr(part, "text", None)
                    if isinstance(text, str):
                        texts.append(text)
                    else:
                        malformed = True
                elif part_type == "refusal":
                    counts["refusal"] += 1
                elif part_type in _RESPONSES_TOOL_PART_TYPES:
                    counts["tool"] += 1
                elif part_type is None:
                    malformed = True
                else:
                    counts["other"] += 1
        elif item_type == "reasoning":
            counts["reasoning"] += 1
        elif item_type is not None and (
            item_type in _RESPONSES_TOOL_PART_TYPES or item_type.endswith("_call")
        ):
            counts["tool"] += 1
        elif item_type is None:
            malformed = True
        else:
            counts["other"] += 1
    return _ResponsesInventory(
        text="".join(texts),
        output_items=len(items),
        text_parts=len(texts),
        reasoning_items=counts["reasoning"],
        refusals=counts["refusal"],
        tool_calls=counts["tool"],
        other_parts=counts["other"],
        incomplete_messages=counts["incomplete"],
        malformed=malformed,
    )


def _incomplete_reason(response: Any) -> str | None:
    details = getattr(response, "incomplete_details", None)
    if isinstance(details, str):
        return _safe_label(details)
    return _safe_label(getattr(details, "reason", None))


def _usage_from(
    usage: Any,
    *,
    input_attr: str,
    output_attr: str,
    input_details_attr: str,
    output_details_attr: str,
) -> OpenAITokenUsage | None:
    if usage is None:
        return None
    input_tokens = _safe_count(getattr(usage, input_attr, None))
    output_tokens = _safe_count(getattr(usage, output_attr, None))
    total_tokens = _safe_count(getattr(usage, "total_tokens", None))
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens
    cached = _safe_count(getattr(getattr(usage, input_details_attr, None), "cached_tokens", None))
    reasoning = _safe_count(
        getattr(getattr(usage, output_details_attr, None), "reasoning_tokens", None)
    )
    result = OpenAITokenUsage(input_tokens, output_tokens, total_tokens, cached, reasoning)
    return result if result.as_dict() else None


def _safe_count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _safe_label(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _has_signal(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)
    return value.__class__.__module__ != "unittest.mock"


def _scalar_diagnostics(values: dict[str, object]) -> dict[str, object] | None:
    diagnostics = {
        key: value
        for key, value in values.items()
        if isinstance(value, (str, bool, int, float)) and value != ""
    }
    return diagnostics or None
