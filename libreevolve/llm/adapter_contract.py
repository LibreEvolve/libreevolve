"""Provider-neutral generation and usage adapter contract.

Every LLM backend speaks one contract regardless of provider:

* :class:`GenerationRequest` holds the prompt and request parameters. It is
  frozen and its parameters are deep-frozen, so an adapter cannot change what
  the caller asked for.
* :class:`TokenUsage` holds token counts. A count the provider did not report
  stays ``None`` (unknown) and never becomes ``0``. A reported ``0`` stays
  ``0``.
* :class:`FinishReason` maps provider stop labels to one vocabulary. A missing
  or unrecognised label maps to ``UNKNOWN``, never to ``STOP``.
* :class:`ProviderAdapterError` is the one error type with a
  :class:`ProviderErrorKind`. :func:`map_provider_error` maps provider and
  transport exceptions to it, keeping the original exception as ``__cause__``.
* :class:`GenerationResponse` holds the text with the normalized metadata and
  renders the shared ``provider_response_metadata`` record.

:class:`TextBackendAdapter` wraps an existing text backend (for example
``CodexCLIBackend``) without changing it, so the validated Codex lane keeps
working as before. This module imports no provider SDK and makes no network
request.
"""
from __future__ import annotations

import enum
import hashlib
import json
import math
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.llm.provider_metadata import (
    validate_provider_response_metadata,
)

ADAPTER_CONTRACT_SCHEMA = "libreevolve.llm_adapter_contract.v1"
GENERATION_REQUEST_SCHEMA = "libreevolve.generation_request.v1"

_PARAMETER_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_RESERVED_PARAMETER_NAMES = frozenset(
    {"prompt", "model", "max_output_tokens", "max_tokens", "role"}
)
_MAX_PARAMETER_DEPTH = 4
_MAX_ERROR_MESSAGE_CHARS = 500


# ---------------------------------------------------------------------------
# Request
# ---------------------------------------------------------------------------


def freeze_request_parameters(parameters: Mapping[str, object] | None) -> Mapping[str, object]:
    """Return a deep-frozen, validated copy of request parameters.

    Mappings become read-only ``MappingProxyType`` views over private copies
    and lists become tuples, so neither the caller nor an adapter can change
    the request after it is built.
    """
    if parameters is None:
        return MappingProxyType({})
    if not isinstance(parameters, Mapping):
        raise TypeError("request parameters must be a mapping")
    frozen: dict[str, object] = {}
    for name in sorted(parameters):
        if not isinstance(name, str) or _PARAMETER_NAME_RE.fullmatch(name) is None:
            raise ValueError(
                f"request parameter name {name!r} must be lower_snake_case"
            )
        if name in _RESERVED_PARAMETER_NAMES:
            raise ValueError(
                f"request parameter {name!r} is a GenerationRequest field, not a parameter"
            )
        frozen[name] = _freeze_value(parameters[name], f"parameters.{name}", 1)
    return MappingProxyType(frozen)


def _freeze_value(value: object, path: str, depth: int) -> object:
    if depth > _MAX_PARAMETER_DEPTH:
        raise ValueError(f"{path} nests deeper than {_MAX_PARAMETER_DEPTH} levels")
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path} must be a finite number")
        return value
    if isinstance(value, (list, tuple)):
        return tuple(
            _freeze_value(item, f"{path}[{index}]", depth + 1)
            for index, item in enumerate(value)
        )
    if isinstance(value, Mapping):
        items: dict[str, object] = {}
        for key in sorted(value, key=str):
            if not isinstance(key, str):
                raise ValueError(f"{path} keys must be strings")
            items[key] = _freeze_value(value[key], f"{path}.{key}", depth + 1)
        return MappingProxyType(items)
    raise TypeError(
        f"{path} has unsupported type {type(value).__name__}; use JSON-like scalars, "
        "lists or mappings"
    )


def _thaw_value(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _thaw_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_value(item) for item in value]
    return value


@dataclass(frozen=True)
class GenerationRequest:
    """One immutable, provider-neutral generation request."""

    prompt: str
    model: str | None = None
    max_output_tokens: int | None = None
    role: str = "mutation"
    parameters: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.prompt, str) or not self.prompt.strip():
            raise ValueError("prompt must be non-empty text")
        if self.model is not None and (
            not isinstance(self.model, str) or not self.model.strip()
        ):
            raise ValueError("model must be non-empty text or None")
        if self.max_output_tokens is not None and (
            isinstance(self.max_output_tokens, bool)
            or not isinstance(self.max_output_tokens, int)
            or self.max_output_tokens <= 0
        ):
            raise ValueError("max_output_tokens must be a positive integer or None")
        if not isinstance(self.role, str) or not self.role.strip():
            raise ValueError("role must be non-empty text")
        object.__setattr__(
            self, "parameters", freeze_request_parameters(self.parameters)
        )

    __hash__ = None  # type: ignore[assignment]  # parameters are a mapping

    def with_parameters(self, **updates: object) -> GenerationRequest:
        """Return a new request with merged parameters; ``self`` is unchanged."""
        merged = dict(_thaw_value(self.parameters))  # type: ignore[arg-type]
        merged.update(updates)
        return GenerationRequest(
            prompt=self.prompt,
            model=self.model,
            max_output_tokens=self.max_output_tokens,
            role=self.role,
            parameters=merged,
        )

    def parameters_dict(self) -> dict[str, object]:
        """Return a mutable deep copy of the parameters for an SDK call."""
        return _thaw_value(self.parameters)  # type: ignore[return-value]

    def to_record(self) -> dict[str, object]:
        """Return a manifest-safe record that identifies but omits the prompt."""
        encoded = self.prompt.encode("utf-8")
        return {
            "schema": GENERATION_REQUEST_SCHEMA,
            "prompt_sha256": hashlib.sha256(encoded).hexdigest(),
            "prompt_chars": len(self.prompt),
            "model": self.model,
            "max_output_tokens": self.max_output_tokens,
            "role": self.role,
            "parameters": self.parameters_dict(),
        }

    def fingerprint(self) -> str:
        """Return a stable SHA-256 over the request record."""
        canonical = json.dumps(
            self.to_record(), sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Token usage
# ---------------------------------------------------------------------------

# Provider field names for each normalized counter, in lookup order. Covers
# OpenAI Chat Completions, OpenAI Responses / Anthropic Messages / Codex,
# Gemini (snake and camel case) and Ollama.
INPUT_TOKEN_ALIASES = (
    "input_tokens",
    "prompt_tokens",
    "prompt_token_count",
    "promptTokenCount",
    "prompt_eval_count",
)
OUTPUT_TOKEN_ALIASES = (
    "output_tokens",
    "completion_tokens",
    "candidates_token_count",
    "candidatesTokenCount",
    "eval_count",
)
TOTAL_TOKEN_ALIASES = (
    "total_tokens",
    "total_token_count",
    "totalTokenCount",
)


@dataclass(frozen=True)
class TokenUsage:
    """Normalized token counts; ``None`` means the provider did not report it."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None

    def __post_init__(self) -> None:
        for name in ("input_tokens", "output_tokens", "total_tokens"):
            value = getattr(self, name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer or None")

    @classmethod
    def unknown(cls) -> TokenUsage:
        return cls()

    @property
    def observed(self) -> bool:
        """True when at least one counter was reported by the provider."""
        return any(
            value is not None
            for value in (self.input_tokens, self.output_tokens, self.total_tokens)
        )

    def to_provider_usage(self) -> dict[str, int] | None:
        """Render the shared ``provider_response_metadata.usage`` value.

        Only reported counters are included; with nothing reported the value
        is ``None``, never a record of zeros.
        """
        usage = {
            name: value
            for name, value in (
                ("input_tokens", self.input_tokens),
                ("output_tokens", self.output_tokens),
                ("total_tokens", self.total_tokens),
            )
            if value is not None
        }
        return usage or None


def normalize_token_usage(raw: object) -> TokenUsage:
    """Normalize a provider usage payload (mapping or SDK object).

    A counter is ``None`` when it is absent, not a non-negative integer, or
    reported under two aliases with different values. ``total_tokens`` is
    derived only when input and output are both reported and no total was
    given. A reported total smaller than input plus output is inconsistent,
    so it becomes ``None``.
    """
    if raw is None:
        return TokenUsage.unknown()
    input_tokens = _usage_counter(raw, INPUT_TOKEN_ALIASES)
    output_tokens = _usage_counter(raw, OUTPUT_TOKEN_ALIASES)
    total_tokens = _usage_counter(raw, TOTAL_TOKEN_ALIASES)
    if input_tokens is not None and output_tokens is not None:
        if total_tokens is None:
            total_tokens = input_tokens + output_tokens
        elif total_tokens < input_tokens + output_tokens:
            total_tokens = None
    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
    )


_ABSENT = object()


def _usage_counter(raw: object, aliases: tuple[str, ...]) -> int | None:
    found: set[int] = set()
    for alias in aliases:
        if isinstance(raw, Mapping):
            value = raw.get(alias, _ABSENT)
        else:
            value = getattr(raw, alias, _ABSENT)
        if value is _ABSENT or value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        found.add(value)
    if len(found) != 1:
        return None
    return found.pop()


# ---------------------------------------------------------------------------
# Finish reason
# ---------------------------------------------------------------------------


class FinishReason(str, enum.Enum):
    """Provider-neutral reason a generation ended."""

    STOP = "stop"
    LENGTH = "length"
    CONTENT_FILTER = "content_filter"
    TOOL_CALL = "tool_call"
    REFUSAL = "refusal"
    ERROR = "error"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"

    @property
    def complete(self) -> bool:
        """True only when the provider says the output ended naturally."""
        return self is FinishReason.STOP


_FINISH_REASON_MAP: dict[str, FinishReason] = {
    # Natural completion.
    "stop": FinishReason.STOP,
    "end_turn": FinishReason.STOP,
    "stop_sequence": FinishReason.STOP,
    "completed": FinishReason.STOP,
    "finish_reason_stop": FinishReason.STOP,
    # Output token limit.
    "length": FinishReason.LENGTH,
    "max_tokens": FinishReason.LENGTH,
    "max_output_tokens": FinishReason.LENGTH,
    "incomplete": FinishReason.LENGTH,
    "model_context_window_exceeded": FinishReason.LENGTH,
    # Safety filtering.
    "content_filter": FinishReason.CONTENT_FILTER,
    "safety": FinishReason.CONTENT_FILTER,
    "recitation": FinishReason.CONTENT_FILTER,
    "blocklist": FinishReason.CONTENT_FILTER,
    "prohibited_content": FinishReason.CONTENT_FILTER,
    "spii": FinishReason.CONTENT_FILTER,
    "image_safety": FinishReason.CONTENT_FILTER,
    # Tool use.
    "tool_calls": FinishReason.TOOL_CALL,
    "tool_use": FinishReason.TOOL_CALL,
    "function_call": FinishReason.TOOL_CALL,
    "malformed_function_call": FinishReason.ERROR,
    # Refusal.
    "refusal": FinishReason.REFUSAL,
    # Failure and cancellation.
    "error": FinishReason.ERROR,
    "failed": FinishReason.ERROR,
    "cancelled": FinishReason.CANCELLED,
    "canceled": FinishReason.CANCELLED,
}


def normalize_finish_reason(raw: object) -> FinishReason:
    """Map a provider finish/stop label to :class:`FinishReason`.

    Labels are matched case-insensitively. A missing or unrecognised label
    is ``UNKNOWN``: the contract never assumes a natural stop.
    """
    if isinstance(raw, FinishReason):
        return raw
    if isinstance(raw, enum.Enum):
        raw = raw.value
    if not isinstance(raw, str):
        return FinishReason.UNKNOWN
    return _FINISH_REASON_MAP.get(raw.strip().lower(), FinishReason.UNKNOWN)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class ProviderErrorKind(str, enum.Enum):
    """Provider-neutral error category."""

    AUTHENTICATION = "authentication"
    PERMISSION = "permission"
    RATE_LIMIT = "rate_limit"
    TIMEOUT = "timeout"
    CONNECTION = "connection"
    INVALID_REQUEST = "invalid_request"
    CONTEXT_LENGTH = "context_length"
    CONTENT_FILTER = "content_filter"
    NOT_FOUND = "not_found"
    SERVER = "server"
    CANCELLED = "cancelled"
    MALFORMED_RESPONSE = "malformed_response"
    UNKNOWN = "unknown"

    @property
    def retryable(self) -> bool:
        """True when the same request may succeed if sent again later."""
        return self in _RETRYABLE_ERROR_KINDS


_RETRYABLE_ERROR_KINDS = frozenset(
    {
        ProviderErrorKind.RATE_LIMIT,
        ProviderErrorKind.TIMEOUT,
        ProviderErrorKind.CONNECTION,
        ProviderErrorKind.SERVER,
    }
)


class ProviderAdapterError(RuntimeError):
    """The single error type that adapters raise for a failed generation."""

    def __init__(
        self,
        kind: ProviderErrorKind,
        message: str,
        *,
        provider: str | None = None,
        status_code: int | None = None,
        error_type: str | None = None,
    ) -> None:
        if not isinstance(kind, ProviderErrorKind):
            raise TypeError("kind must be a ProviderErrorKind")
        safe_message = _safe_error_message(message)
        super().__init__(safe_message)
        self.kind = kind
        self.message = safe_message
        self.provider = provider
        self.status_code = status_code
        self.error_type = error_type or type(self).__name__

    @property
    def retryable(self) -> bool:
        return self.kind.retryable

    def to_record(self) -> dict[str, object]:
        """Return a manifest-safe error record (message already redacted)."""
        return {
            "kind": self.kind.value,
            "retryable": self.retryable,
            "provider": self.provider,
            "status_code": self.status_code,
            "error_type": self.error_type,
            "message": self.message,
        }


def _safe_error_message(message: object) -> str:
    text = redact_sensitive_text(str(message))
    if len(text) > _MAX_ERROR_MESSAGE_CHARS:
        text = text[:_MAX_ERROR_MESSAGE_CHARS] + "...[truncated]"
    return text


_STATUS_KIND = {
    400: ProviderErrorKind.INVALID_REQUEST,
    401: ProviderErrorKind.AUTHENTICATION,
    403: ProviderErrorKind.PERMISSION,
    404: ProviderErrorKind.NOT_FOUND,
    408: ProviderErrorKind.TIMEOUT,
    409: ProviderErrorKind.SERVER,
    413: ProviderErrorKind.CONTEXT_LENGTH,
    422: ProviderErrorKind.INVALID_REQUEST,
    429: ProviderErrorKind.RATE_LIMIT,
}

# Exception class-name fragments used by common provider SDKs, checked in
# order across the exception's MRO so that no SDK has to be imported.
_CLASS_NAME_KIND: tuple[tuple[str, ProviderErrorKind], ...] = (
    ("ratelimit", ProviderErrorKind.RATE_LIMIT),
    ("resourceexhausted", ProviderErrorKind.RATE_LIMIT),
    ("timeout", ProviderErrorKind.TIMEOUT),
    ("deadlineexceeded", ProviderErrorKind.TIMEOUT),
    ("authentication", ProviderErrorKind.AUTHENTICATION),
    ("unauthenticated", ProviderErrorKind.AUTHENTICATION),
    ("permissiondenied", ProviderErrorKind.PERMISSION),
    ("notfound", ProviderErrorKind.NOT_FOUND),
    ("contentfilter", ProviderErrorKind.CONTENT_FILTER),
    ("contextlength", ProviderErrorKind.CONTEXT_LENGTH),
    ("connection", ProviderErrorKind.CONNECTION),
    ("serviceunavailable", ProviderErrorKind.SERVER),
    ("internalserver", ProviderErrorKind.SERVER),
    ("overloaded", ProviderErrorKind.SERVER),
    ("badrequest", ProviderErrorKind.INVALID_REQUEST),
    ("invalidargument", ProviderErrorKind.INVALID_REQUEST),
    ("unprocessableentity", ProviderErrorKind.INVALID_REQUEST),
    ("cancelled", ProviderErrorKind.CANCELLED),
)

_CONTEXT_LENGTH_MARKERS = (
    "context_length_exceeded",
    "context length",
    "context window",
    "maximum context",
    "prompt is too long",
    "too many tokens",
)


def map_provider_error(
    exc: BaseException,
    *,
    provider: str | None = None,
) -> ProviderAdapterError:
    """Map any provider or transport exception to :class:`ProviderAdapterError`.

    Classification uses, in order: an existing ``ProviderAdapterError``; the
    Python built-in type (``TimeoutError``, ``ConnectionError``); an HTTP
    status code found on the exception or its ``response``; SDK class-name
    fragments; and context-length wording in the message. The caller should
    raise the result ``from exc`` to keep the original as ``__cause__``.
    """
    if isinstance(exc, ProviderAdapterError):
        if provider is not None and exc.provider is None:
            exc.provider = provider
        return exc
    status_code = _status_code(exc)
    message = str(exc) or type(exc).__name__
    kind = _classify(exc, status_code, message)
    return ProviderAdapterError(
        kind,
        message,
        provider=provider,
        status_code=status_code,
        error_type=type(exc).__name__,
    )


def _classify(
    exc: BaseException,
    status_code: int | None,
    message: str,
) -> ProviderErrorKind:
    lowered = message.lower()
    context_overflow = any(marker in lowered for marker in _CONTEXT_LENGTH_MARKERS)
    if isinstance(exc, TimeoutError):
        return ProviderErrorKind.TIMEOUT
    if isinstance(exc, ConnectionError):
        return ProviderErrorKind.CONNECTION
    if status_code is not None:
        if context_overflow and status_code in {400, 413, 422}:
            return ProviderErrorKind.CONTEXT_LENGTH
        if status_code in _STATUS_KIND:
            return _STATUS_KIND[status_code]
        if 500 <= status_code <= 599:
            return ProviderErrorKind.SERVER
    for klass in type(exc).__mro__:
        name = klass.__name__.lower()
        for fragment, kind in _CLASS_NAME_KIND:
            if fragment in name:
                if kind is ProviderErrorKind.INVALID_REQUEST and context_overflow:
                    return ProviderErrorKind.CONTEXT_LENGTH
                return kind
    if context_overflow:
        return ProviderErrorKind.CONTEXT_LENGTH
    return ProviderErrorKind.UNKNOWN


def _status_code(exc: BaseException) -> int | None:
    candidates = [
        getattr(exc, "status_code", None),
        getattr(exc, "http_status", None),
        getattr(exc, "status", None),
        getattr(exc, "code", None),
    ]
    response = getattr(exc, "response", None)
    if response is not None:
        candidates.append(getattr(response, "status_code", None))
        candidates.append(getattr(response, "status", None))
    for value in candidates:
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        if 100 <= value <= 599:
            return value
    return None


# ---------------------------------------------------------------------------
# Response
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GenerationResponse:
    """One provider-neutral generation result."""

    text: str
    finish_reason: FinishReason = FinishReason.UNKNOWN
    usage: TokenUsage = field(default_factory=TokenUsage.unknown)
    provider: str | None = None
    model: str | None = None
    raw_finish_reason: str | None = None
    request_id: str | None = None
    response_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.text, str):
            raise TypeError("text must be a string")
        if not isinstance(self.finish_reason, FinishReason):
            raise TypeError("finish_reason must be a FinishReason")
        if not isinstance(self.usage, TokenUsage):
            raise TypeError("usage must be a TokenUsage")

    def to_provider_response_metadata(self) -> dict[str, object]:
        """Render the shared ``provider_response_metadata`` record.

        The result passes ``validate_provider_response_metadata``. Unreported
        usage is ``None`` and an unknown finish reason is ``None``.
        """
        record: dict[str, object] = {
            "usage": self.usage.to_provider_usage(),
            "finish_reason": (
                None
                if self.finish_reason is FinishReason.UNKNOWN
                else self.finish_reason.value
            ),
            "request_id": self.request_id,
            "response_id": self.response_id,
        }
        return validate_provider_response_metadata(record)


# ---------------------------------------------------------------------------
# Adapter protocol and runner
# ---------------------------------------------------------------------------


@runtime_checkable
class GenerationAdapter(Protocol):
    """A backend that implements the provider-neutral contract."""

    @property
    def name(self) -> str: ...

    @property
    def supported_parameters(self) -> frozenset[str]: ...

    def generate_response(
        self,
        request: GenerationRequest,
        *,
        cancel_event: threading.Event | None = None,
    ) -> GenerationResponse: ...


def run_generation(
    adapter: GenerationAdapter,
    request: GenerationRequest,
    *,
    cancel_event: threading.Event | None = None,
) -> GenerationResponse:
    """Run one request through an adapter and enforce the contract.

    * Parameters the adapter does not support are refused with an
      ``INVALID_REQUEST`` error before the adapter runs; they are never
      dropped without notice.
    * Any ``Exception`` from the adapter becomes a ``ProviderAdapterError``
      with the original as ``__cause__``. A ``BaseException`` that is not an
      ``Exception`` (``KeyboardInterrupt``, ``SystemExit``) propagates as is.
    * An error raised after ``cancel_event`` is set is ``CANCELLED``.
    * The adapter must return a :class:`GenerationResponse`.
    """
    if not isinstance(request, GenerationRequest):
        raise TypeError("request must be a GenerationRequest")
    provider = _adapter_name(adapter)
    unsupported = sorted(set(request.parameters) - set(adapter.supported_parameters))
    if unsupported:
        raise ProviderAdapterError(
            ProviderErrorKind.INVALID_REQUEST,
            f"{provider} does not support request parameters {unsupported}",
            provider=provider,
            error_type="UnsupportedRequestParameters",
        )
    if cancel_event is not None and cancel_event.is_set():
        raise ProviderAdapterError(
            ProviderErrorKind.CANCELLED,
            "generation cancelled before the request was sent",
            provider=provider,
            error_type="CancelledBeforeSend",
        )
    try:
        response = adapter.generate_response(request, cancel_event=cancel_event)
    except Exception as exc:
        mapped = map_provider_error(exc, provider=provider)
        if cancel_event is not None and cancel_event.is_set():
            mapped.kind = ProviderErrorKind.CANCELLED
        if mapped is exc:
            raise
        raise mapped from exc
    if not isinstance(response, GenerationResponse):
        raise ProviderAdapterError(
            ProviderErrorKind.MALFORMED_RESPONSE,
            f"{provider} returned {type(response).__name__}, not GenerationResponse",
            provider=provider,
            error_type="MalformedAdapterResponse",
        )
    return response


def _adapter_name(adapter: object) -> str:
    name = getattr(adapter, "name", None)
    return name if isinstance(name, str) and name else type(adapter).__name__


class TextBackendAdapter:
    """Expose an existing text backend through the provider-neutral contract.

    The wrapped backend (for example ``CodexCLIBackend``) is called exactly
    as before: ``generate_cancellable`` when a cancel event is given and the
    backend has it, otherwise ``generate``. Usage, finish reason and request
    ids come from the backend's ``provider_response_metadata`` when it
    reports them; anything it does not report stays unknown.

    The wrapped backends take model and token limits in their constructor,
    so a request that sets ``max_output_tokens``, or sets ``model`` to
    something other than the ``model`` given here, is refused rather than
    silently ignored.
    """

    def __init__(
        self,
        backend: object,
        *,
        supported_parameters: frozenset[str] = frozenset(),
        model: str | None = None,
    ) -> None:
        if not callable(getattr(backend, "generate", None)):
            raise TypeError("backend must have a generate(prompt) method")
        self._backend = backend
        self._supported_parameters = frozenset(supported_parameters)
        self._model = model

    @property
    def name(self) -> str:
        return _adapter_name(self._backend)

    @property
    def supported_parameters(self) -> frozenset[str]:
        return self._supported_parameters

    @property
    def backend(self) -> object:
        return self._backend

    def generate_response(
        self,
        request: GenerationRequest,
        *,
        cancel_event: threading.Event | None = None,
    ) -> GenerationResponse:
        if request.max_output_tokens is not None:
            raise ProviderAdapterError(
                ProviderErrorKind.INVALID_REQUEST,
                f"{self.name} sets its output limit in the backend constructor; "
                "max_output_tokens per request is not supported",
                provider=self.name,
                error_type="UnsupportedRequestField",
            )
        if (
            request.model is not None
            and self._model is not None
            and request.model != self._model
        ):
            raise ProviderAdapterError(
                ProviderErrorKind.INVALID_REQUEST,
                f"{self.name} is configured for model {self._model!r}, "
                f"not {request.model!r}",
                provider=self.name,
                error_type="UnsupportedRequestField",
            )
        kwargs = request.parameters_dict()
        generate_cancellable: Callable[..., Any] | None = getattr(
            self._backend, "generate_cancellable", None
        )
        if cancel_event is not None and callable(generate_cancellable):
            text = generate_cancellable(
                request.prompt, cancel_event=cancel_event, **kwargs
            )
        else:
            text = self._backend.generate(request.prompt, **kwargs)  # type: ignore[attr-defined]
        if not isinstance(text, str):
            raise ProviderAdapterError(
                ProviderErrorKind.MALFORMED_RESPONSE,
                f"{self.name} returned {type(text).__name__}, not text",
                provider=self.name,
                error_type="MalformedBackendResponse",
            )
        metadata = self._backend_metadata()
        raw_finish = metadata.get("finish_reason")
        return GenerationResponse(
            text=text,
            finish_reason=normalize_finish_reason(raw_finish),
            usage=normalize_token_usage(metadata.get("usage")),
            provider=self.name,
            model=self._model,
            raw_finish_reason=raw_finish if isinstance(raw_finish, str) else None,
            request_id=_optional_label(metadata.get("request_id")),
            response_id=_optional_label(metadata.get("response_id")),
        )

    def _backend_metadata(self) -> Mapping[str, object]:
        raw = getattr(self._backend, "provider_response_metadata", None)
        if not isinstance(raw, Mapping):
            return {}
        try:
            return validate_provider_response_metadata(raw)
        except ValueError:
            return {}


def _optional_label(value: object) -> str | None:
    return value if isinstance(value, str) and value else None
