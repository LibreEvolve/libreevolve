"""Ollama backend for local open-weight model inference.

``OllamaBackend`` implements the :class:`libreevolve.llm.base.LLMBackend`
protocol on top of the optional ``ollama`` Python SDK.  It sends one
non-streaming ``/api/chat`` request per attempt and returns the assistant
message text.

Pointing it at a local server
-----------------------------

1. Install the optional provider SDKs::

       pip install 'libreevolve[providers]'

2. Install Ollama, start the server (``ollama serve`` or the desktop app) and
   pull a model, for example ``ollama pull llama3.1``.

3. Construct the backend.  The host is resolved in this order: the ``host``
   argument, then the ``OLLAMA_HOST`` environment variable (see
   ``.env.example``), then ``http://localhost:11434``::

       from libreevolve.llm.ollama import OllamaBackend

       backend = OllamaBackend(model="llama3.1", num_ctx=8192)
       text = backend.generate("Rewrite this function ...")

   ``OLLAMA_HOST`` follows the Ollama client convention: a value without a
   scheme such as ``127.0.0.1`` or ``myhost:11500`` means ``http`` and port
   11434 unless a port is given.  A value with a scheme but no port uses the
   scheme's default port (80 or 443), exactly as the ``ollama`` SDK does.

Ollama silently truncates prompts longer than the model's context window
(``num_ctx``, often 2048-8192 tokens by default).  Evolution prompts are
long, so set ``num_ctx`` explicitly for real runs.

Remote servers behind an authenticating proxy can be reached with
``headers={"Authorization": "Bearer ..."}``.  Header values are kept private:
they never appear in ``repr``, telemetry or raised error messages.  Hosts
whose URL embeds a user name or password are rejected; use
headers instead.

Honesty boundaries
------------------

* Constructing the backend never contacts the server.  The first request is
  the first network call.
* ``generate_cancellable`` stops further attempts and interrupts the retry
  back-off, but the synchronous SDK request already in flight cannot be
  aborted; the local server may finish generating that response.
* Token usage comes from the server's ``prompt_eval_count`` / ``eval_count``
  fields.  No dollar cost is implied for local inference.

Private helpers here (host normalisation, request-parameter validation, error
translation, message building) are candidates for consolidation with the
other provider clients in #235.
"""

from __future__ import annotations

import importlib
import math
import os
import re
import threading
import time
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from types import ModuleType
from typing import Any
from urllib.parse import urlparse

from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.llm.client_context import validate_endpoint_url
from libreevolve.llm.abortable_transport import abortable_httpx_transport
from libreevolve.llm.live_cancellation import (
    AttemptAborter,
    CancellableCallOutcome,
    ProviderAttemptAccounting,
    ProviderCallCancelled,
    ProviderFailureReason,
    redact_provider_text,
    run_provider_attempt,
)
from libreevolve.llm.ensemble import (
    ProviderResponseError,
    validate_backend_max_tokens,
    validate_backend_model_id,
    validate_llm_prompt,
    validate_llm_response_text,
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
    "DEFAULT_OLLAMA_HOST",
    "DEFAULT_OLLAMA_MODEL",
    "DEFAULT_OLLAMA_PORT",
    "DEFAULT_OLLAMA_TIMEOUT_SEC",
    "OLLAMA_HOST_ENV",
    "OLLAMA_INSTALL_HINT",
    "OLLAMA_RESPONSE_CONTRACT",
    "OllamaBackend",
    "OllamaBackendError",
    "OllamaCallCancelledError",
    "OllamaConfigurationError",
    "OllamaModelNotFoundError",
    "OllamaRequestError",
    "OllamaSDKUnavailableError",
    "OllamaServerUnreachableError",
    "OllamaTimeoutError",
    "resolve_ollama_host",
]

OLLAMA_HOST_ENV = "OLLAMA_HOST"
DEFAULT_OLLAMA_PORT = 11434
DEFAULT_OLLAMA_HOST = f"http://localhost:{DEFAULT_OLLAMA_PORT}"
DEFAULT_OLLAMA_MODEL = "llama3.1"
DEFAULT_OLLAMA_TIMEOUT_SEC = 600.0
DEFAULT_OLLAMA_RETRY_BACKOFF_SEC = 1.0
MAX_OLLAMA_RETRY_BACKOFF_SEC = 30.0
MAX_OLLAMA_STOP_SEQUENCES = 16
OLLAMA_INSTALL_HINT = "pip install 'libreevolve[providers]'"
OLLAMA_RESPONSE_CONTRACT = "ollama_chat_response_contract_v1"
OLLAMA_SOURCE = "Ollama chat"

_REDACTED = "[REDACTED]"
_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,191}")
_HEADER_NAME_RE = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,128}")
_KEEP_ALIVE_RE = re.compile(r"-?\d+(?:\.\d+)?(?:ms|s|m|h)?")
_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
_TRUNCATION_REASONS = frozenset({"length", "max_tokens", "context", "context_length"})
_TIMEOUT_TYPE_NAMES = frozenset({"TimeoutException", "ReadTimeout", "WriteTimeout", "PoolTimeout"})
_TRANSPORT_TYPE_NAMES = frozenset(
    {"ConnectError", "ConnectTimeout", "NetworkError", "ReadError", "WriteError",
     "RemoteProtocolError", "TransportError"}
)


# --------------------------------------------------------------------------
# Typed errors
# --------------------------------------------------------------------------


class OllamaBackendError(RuntimeError):
    """Base class for Ollama backend failures.

    ``retryable`` tells the backend's bounded retry loop whether another
    attempt may succeed.  ``status_code`` mirrors the HTTP status when the
    server answered, so ensemble telemetry can classify the failure.
    """

    retryable: bool = False

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class OllamaSDKUnavailableError(OllamaBackendError, ImportError):
    """The optional ``ollama`` SDK is not installed."""

    def __init__(self) -> None:
        super().__init__(
            "The Ollama backend needs the optional 'ollama' SDK. "
            f"Install it with: {OLLAMA_INSTALL_HINT}"
        )


class OllamaConfigurationError(OllamaBackendError, ValueError):
    """Backend arguments or ``OLLAMA_HOST`` are invalid."""


class OllamaServerUnreachableError(OllamaBackendError, ConnectionError):
    """No Ollama server accepted a connection at the configured host."""

    retryable = True


class OllamaTimeoutError(OllamaBackendError, TimeoutError):
    """The request exceeded the configured client timeout."""

    retryable = True


class OllamaRequestError(OllamaBackendError):
    """The server answered with an error status, or the SDK rejected the request."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message, status_code=status_code)
        self.retryable = retryable


class OllamaModelNotFoundError(OllamaRequestError):
    """The requested model is not available on the server (HTTP 404)."""


class OllamaCallCancelledError(OllamaBackendError, ProviderCallCancelled):
    """``generate_cancellable`` observed its cancel event before finishing."""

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
        OllamaBackendError.__init__(self, message)
        self.reason = reason
        self.source_type = None
        self.call_outcome = call_outcome

    @classmethod
    def from_cancelled(cls, exc: ProviderCallCancelled) -> "OllamaCallCancelledError":
        if isinstance(exc, cls):
            return exc
        return cls(str(exc), reason=exc.reason, call_outcome=exc.call_outcome)


# --------------------------------------------------------------------------
# SDK loading and host resolution
# --------------------------------------------------------------------------


def _load_ollama_sdk() -> ModuleType:
    """Import the optional SDK on first use, never at ``import libreevolve``."""
    try:
        return importlib.import_module("ollama")
    except ImportError as exc:
        raise OllamaSDKUnavailableError() from exc


def resolve_ollama_host(
    host: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Return the normalised server URL for ``host`` / ``OLLAMA_HOST``.

    The result always carries an explicit scheme and port so that telemetry
    records exactly where requests go.
    """
    env = os.environ if environ is None else environ
    if host is not None:
        raw, origin = host, "host"
    elif env.get(OLLAMA_HOST_ENV, "").strip():
        raw, origin = env[OLLAMA_HOST_ENV], OLLAMA_HOST_ENV
    else:
        raw, origin = DEFAULT_OLLAMA_HOST, "default"
    if not isinstance(raw, str) or not raw.strip():
        raise OllamaConfigurationError(f"{origin} must be a non-empty URL string")
    raw = raw.strip()
    scheme, sep, rest = raw.partition("://")
    if not sep:
        scheme, rest, default_port = "http", raw, DEFAULT_OLLAMA_PORT
    else:
        scheme = scheme.lower()
        default_port = {"http": 80, "https": 443}.get(scheme)
        if default_port is None:
            raise OllamaConfigurationError(f"{origin} must use http or https")
    parsed = urlparse(f"{scheme}://{rest}")
    if parsed.username is not None or parsed.password is not None:
        # Never echo the value: it contains credentials.
        raise OllamaConfigurationError(
            f"{origin} must not embed credentials; pass headers= instead"
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise OllamaConfigurationError(f"{origin} has an invalid port") from exc
    hostname = parsed.hostname
    if not hostname:
        raise OllamaConfigurationError(f"{origin} must include a host name")
    netloc = f"[{hostname}]" if ":" in hostname else hostname
    path = parsed.path.rstrip("/")
    if parsed.query or parsed.fragment or parsed.params:
        raise OllamaConfigurationError(f"{origin} must not include a query or fragment")
    url = f"{scheme}://{netloc}:{port or default_port}{path}"
    try:
        return validate_endpoint_url(url, field=origin)
    except ValueError as exc:
        raise OllamaConfigurationError(str(exc)) from exc


# --------------------------------------------------------------------------
# Argument validation (private; #235 consolidation candidates)
# --------------------------------------------------------------------------


def _finite_number(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OllamaConfigurationError(f"{field} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise OllamaConfigurationError(f"{field} must be a finite number")
    return number


def _validate_timeout_sec(value: object) -> float | None:
    if value is None:
        return None
    timeout = _finite_number(value, "timeout_sec")
    if timeout <= 0:
        raise OllamaConfigurationError("timeout_sec must be > 0")
    return timeout


def _validate_request_parameters(
    *,
    temperature: object,
    top_p: object,
    stop: object,
    seed: object,
) -> dict[str, object]:
    params: dict[str, object] = {}
    if temperature is not None:
        value = _finite_number(temperature, "temperature")
        if value < 0:
            raise OllamaConfigurationError("temperature must be >= 0")
        params["temperature"] = value
    if top_p is not None:
        value = _finite_number(top_p, "top_p")
        if not 0 < value <= 1:
            raise OllamaConfigurationError("top_p must be in (0, 1]")
        params["top_p"] = value
    if stop is not None:
        stops = [stop] if isinstance(stop, str) else stop
        if (
            not isinstance(stops, (list, tuple))
            or not stops
            or len(stops) > MAX_OLLAMA_STOP_SEQUENCES
            or not all(isinstance(item, str) and item for item in stops)
        ):
            raise OllamaConfigurationError(
                "stop must be a non-empty string or a list of 1-"
                f"{MAX_OLLAMA_STOP_SEQUENCES} non-empty strings"
            )
        params["stop"] = list(stops)
    if seed is not None:
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise OllamaConfigurationError("seed must be an integer")
        params["seed"] = seed
    return params


def _validate_optional_positive_int(value: object, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise OllamaConfigurationError(f"{field} must be a positive integer")
    return value


def _validate_keep_alive(value: object) -> float | str | None:
    if value is None:
        return None
    if isinstance(value, str):
        if _KEEP_ALIVE_RE.fullmatch(value) is None:
            raise OllamaConfigurationError(
                "keep_alive must be a number of seconds or a duration like '5m'"
            )
        return value
    return _finite_number(value, "keep_alive")


def _validate_headers(headers: object) -> dict[str, str]:
    if headers is None:
        return {}
    if not isinstance(headers, Mapping):
        raise OllamaConfigurationError("headers must be a mapping of strings")
    validated: dict[str, str] = {}
    for name, value in headers.items():
        if not isinstance(name, str) or _HEADER_NAME_RE.fullmatch(name) is None:
            raise OllamaConfigurationError("headers must have token header names")
        if not isinstance(value, str) or not value or any(c in value for c in "\r\n"):
            # Do not echo the value: it is probably a credential.
            raise OllamaConfigurationError(
                f"header {name!r} must be a non-empty single-line string"
            )
        validated[name] = value
    return validated


def _validate_backoff(value: object) -> float:
    backoff = _finite_number(value, "retry_backoff_sec")
    if backoff < 0 or backoff > MAX_OLLAMA_RETRY_BACKOFF_SEC:
        raise OllamaConfigurationError(
            f"retry_backoff_sec must be between 0 and {MAX_OLLAMA_RETRY_BACKOFF_SEC}"
        )
    return backoff


# --------------------------------------------------------------------------
# Backend
# --------------------------------------------------------------------------


class OllamaBackend:
    """``LLMBackend`` for an Ollama server (local by default)."""

    def __init__(
        self,
        model: str = DEFAULT_OLLAMA_MODEL,
        max_tokens: int = 4096,
        *,
        host: str | None = None,
        temperature: float | None = None,
        top_p: float | None = None,
        stop: str | list[str] | None = None,
        seed: int | None = None,
        num_ctx: int | None = None,
        keep_alive: float | str | None = None,
        timeout_sec: float | None = DEFAULT_OLLAMA_TIMEOUT_SEC,
        provider_max_retries: int = DEFAULT_PROVIDER_MAX_RETRIES,
        retry_backoff_sec: float = DEFAULT_OLLAMA_RETRY_BACKOFF_SEC,
        headers: Mapping[str, str] | None = None,
        prompt_roles: dict | None = None,
        client: Any | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._model = validate_backend_model_id(model)
        self._max_tokens = validate_backend_max_tokens(max_tokens)
        self._host = resolve_ollama_host(host, environ=environ)
        self._request_parameters = _validate_request_parameters(
            temperature=temperature, top_p=top_p, stop=stop, seed=seed
        )
        self._num_ctx = _validate_optional_positive_int(num_ctx, "num_ctx")
        self._keep_alive = _validate_keep_alive(keep_alive)
        self._timeout_sec = _validate_timeout_sec(timeout_sec)
        self._provider_max_retries = validate_provider_max_retries(provider_max_retries)
        self._retry_backoff_sec = _validate_backoff(retry_backoff_sec)
        self._headers = _validate_headers(headers)
        self._prompt_roles = validate_prompt_role_policy(prompt_roles or {})
        self._provider_response_metadata: dict = {}
        self._sdk: ModuleType | None
        # Aborts in-flight requests on cancellation; only for clients this
        # adapter builds with the real SDK (fakes and injected clients keep
        # local cancellation only).
        self._aborter: AttemptAborter | None = None
        self._attempt_accounting = ProviderAttemptAccounting()
        if client is None:
            self._sdk = _load_ollama_sdk()
            client_kwargs: dict[str, object] = {"host": self._host, "timeout": self._timeout_sec}
            if self._headers:
                client_kwargs["headers"] = dict(self._headers)
            sdk_client = getattr(self._sdk, "Client", None)
            if isinstance(sdk_client, type) and sdk_client.__module__.split(".")[0] == "ollama":
                abortable = abortable_httpx_transport()
                if abortable is not None:
                    client_kwargs["transport"], self._aborter = abortable
            self._client = self._sdk.Client(**client_kwargs)
        else:
            self._sdk = None
            self._client = client

    # -- LLMBackend protocol and ensemble telemetry ------------------------

    @property
    def name(self) -> str:
        return f"ollama/{self._model}"

    @property
    def model(self) -> str:
        return self._model

    @property
    def host(self) -> str:
        return self._host

    @property
    def api_mode(self) -> str:
        return "chat"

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
            "api_mode": self.api_mode,
        }

    @property
    def client_context(self) -> dict:
        return {"host": self._host}

    @property
    def provider_response_metadata(self) -> dict:
        return copy_provider_response_metadata(self._provider_response_metadata)

    @property
    def ollama_options(self) -> dict:
        """The ``options`` mapping sent with every chat request."""
        options: dict[str, object] = {"num_predict": self._max_tokens}
        options.update(deepcopy(self._request_parameters))
        if self._num_ctx is not None:
            options["num_ctx"] = self._num_ctx
        return options

    def prompt_role_policy_for_role(self, role: str) -> dict:
        return prompt_role_policy_record(self._prompt_roles, role)

    def __repr__(self) -> str:
        header_names = sorted(self._headers)
        return (
            f"OllamaBackend(model={self._model!r}, host={self._host!r}, "
            f"max_tokens={self._max_tokens}, header_names={header_names!r})"
        )

    # -- generation --------------------------------------------------------

    def generate(self, prompt: str, **kwargs: object) -> str:
        role = kwargs.get("role", "mutation")
        return self._generate(prompt, role=role, cancel_event=None)

    def generate_cancellable(
        self,
        prompt: str,
        *,
        cancel_event: threading.Event,
        role: str = "mutation",
        **_kwargs: object,
    ) -> str:
        """Like ``generate``, but ``cancel_event`` stops it before, during or between attempts.

        During an attempt the in-flight request is aborted (adapter-built
        clients) and a typed ``ProviderCallCancelled`` is raised once the
        worker is joined.
        """
        return self._generate(prompt, role=role, cancel_event=cancel_event)

    @property
    def attempt_accounting(self) -> dict:
        """Record-once totals of this adapter's provider attempts."""
        return self._attempt_accounting.summary()

    def _generate(
        self,
        prompt: str,
        *,
        role: object,
        cancel_event: threading.Event | None,
    ) -> str:
        prompt = validate_llm_prompt(prompt)
        messages = self._messages(prompt, role)
        request: dict[str, object] = {
            "model": self._model,
            "messages": messages,
            "options": self.ollama_options,
            "stream": False,
        }
        if self._keep_alive is not None:
            request["keep_alive"] = self._keep_alive
        self._provider_response_metadata = {}
        failures: list[dict] = []
        accounting = self._attempt_accounting.call(self._provider_max_retries)
        for attempt in range(self._provider_max_retries + 1):
            if cancel_event is not None and cancel_event.is_set():
                raise OllamaCallCancelledError(
                    f"Ollama call cancelled before attempt {attempt + 1}"
                )
            accounting.begin()
            try:
                raw = run_provider_attempt(
                    lambda: self._client.chat(**request),
                    cancel_event=cancel_event,
                    aborter=self._aborter,
                    provider="ollama",
                )
            except ProviderCallCancelled as exc:
                accounting.failed(exc)
                failures.append(provider_retry_failure(attempt, exc))
                self._set_metadata({}, attempts=attempt + 1, failures=failures)
                cancelled = OllamaCallCancelledError.from_cancelled(exc)
                if cancelled is exc:
                    raise
                raise cancelled from None
            except Exception as exc:
                accounting.failed(exc)
                error = self._translate_error(exc)
                failures.append(provider_retry_failure(attempt, error))
                self._set_metadata({}, attempts=attempt + 1, failures=failures)
                if not getattr(error, "retryable", False) or attempt >= self._provider_max_retries:
                    if error is exc:
                        raise
                    raise error from None
                self._backoff(attempt, cancel_event)
                continue
            parsed = _parse_chat_response(raw)
            if parsed.error is not None:
                accounting.failed(parsed.error)
                failures.append(provider_retry_failure(attempt, parsed.error))
            else:
                accounting.succeeded()
            self._set_metadata(parsed.metadata, attempts=attempt + 1, failures=failures)
            if parsed.error is not None:
                raise parsed.error
            assert parsed.text is not None
            return parsed.text
        raise AssertionError("unreachable: retry loop always returns or raises")

    def _set_metadata(self, metadata: dict, *, attempts: int, failures: list[dict]) -> None:
        self._provider_response_metadata = safe_provider_response_metadata(
            with_provider_retry_metadata(
                metadata,
                max_retries=self._provider_max_retries,
                attempts=attempts,
                failures=failures,
            )
        )

    def _backoff(self, attempt: int, cancel_event: threading.Event | None) -> None:
        delay = min(self._retry_backoff_sec * (2 ** attempt), MAX_OLLAMA_RETRY_BACKOFF_SEC)
        if cancel_event is None:
            if delay > 0:
                time.sleep(delay)
            return
        if cancel_event.wait(delay):
            raise OllamaCallCancelledError(
                f"Ollama call cancelled during retry back-off after attempt {attempt + 1}"
            )

    def _messages(self, prompt: str, role: object) -> list[dict[str, str]]:
        # Ollama has no "developer" role; both instruction kinds become system
        # messages, in the order the prompt-role policy declares.
        spec = prompt_role_spec_for_role(self._prompt_roles, role if isinstance(role, str) else None)
        messages = [
            {"role": "system", "content": spec[field]}
            for field in ("system", "developer")
            if field in spec
        ]
        messages.append({"role": "user", "content": prompt})
        return messages

    def _scrub(self, text: str) -> str:
        """Redact header values and secret-like substrings from error text."""
        for value in self._headers.values():
            text = text.replace(value, _REDACTED)
        return redact_provider_text(text)

    def _translate_error(self, exc: Exception) -> Exception:
        """Map SDK / transport exceptions onto typed backend errors.

        Unknown exceptions are never retried; one whose message would change
        under redaction is replaced by a redacted ``OllamaRequestError``.
        """
        if isinstance(exc, OllamaBackendError):
            return exc
        type_names = {cls.__name__ for cls in type(exc).__mro__}
        if self._is_sdk_error(exc, "ResponseError"):
            status = getattr(exc, "status_code", None)
            status = status if isinstance(status, int) and not isinstance(status, bool) else None
            detail = self._scrub(str(getattr(exc, "error", exc)))[:500]
            if status == 404:
                return OllamaModelNotFoundError(
                    f"Ollama model {self._model!r} is not available at {self._host} "
                    f"({detail}). Pull it with: ollama pull {self._model}",
                    status_code=404,
                )
            return OllamaRequestError(
                f"Ollama server at {self._host} returned HTTP {status}: {detail}",
                status_code=status if status is not None and 100 <= status <= 599 else None,
                retryable=status in _RETRYABLE_STATUS_CODES,
            )
        if self._is_sdk_error(exc, "RequestError"):
            detail = self._scrub(str(getattr(exc, "error", exc)))[:500]
            return OllamaRequestError(f"Ollama SDK rejected the request: {detail}")
        if isinstance(exc, TimeoutError) or type_names & _TIMEOUT_TYPE_NAMES:
            return OllamaTimeoutError(
                f"Ollama request to {self._host} timed out"
                + (f" after {self._timeout_sec:g}s" if self._timeout_sec is not None else "")
            )
        if isinstance(exc, ConnectionError) or type_names & _TRANSPORT_TYPE_NAMES:
            return OllamaServerUnreachableError(
                f"Ollama server not reachable at {self._host}. Start it with "
                "'ollama serve' (or the Ollama app), or set OLLAMA_HOST to the "
                "server URL."
            )
        # An unclassified exception may echo request headers or a key in its
        # message. Raise a redacted, unchained, non-retryable error instead.
        original = f"{type(exc).__name__}: {exc}"
        scrubbed = self._scrub(original)
        if scrubbed != original:
            return OllamaRequestError(f"Ollama SDK error: {scrubbed[:500]}")
        return exc

    def _is_sdk_error(self, exc: Exception, class_name: str) -> bool:
        sdk_class = getattr(self._sdk, class_name, None) if self._sdk is not None else None
        if isinstance(sdk_class, type) and isinstance(exc, sdk_class):
            return True
        # Injected clients may run without the SDK object at hand.
        return type(exc).__name__ == class_name and type(exc).__module__.split(".")[0] == "ollama"


# --------------------------------------------------------------------------
# Response contract
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _ParsedChat:
    text: str | None
    metadata: dict
    error: ProviderResponseError | None


def _fields(value: object) -> dict[str, object] | None:
    """Field mapping for dict, pydantic (ollama>=0.4) and plain-object responses."""
    if isinstance(value, Mapping):
        return {str(key): item for key, item in value.items()}
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            dumped = dump()
        except Exception:
            return None
        return dict(dumped) if isinstance(dumped, Mapping) else None
    attributes = getattr(value, "__dict__", None)
    if isinstance(attributes, Mapping):
        return {str(key): item for key, item in attributes.items() if not str(key).startswith("_")}
    return None


_KNOWN_RESPONSE_FIELDS = frozenset(
    {"model", "created_at", "message", "done", "done_reason", "total_duration",
     "load_duration", "prompt_eval_count", "prompt_eval_duration", "eval_count",
     "eval_duration", "logprobs", "context"}
)


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _label(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if _LABEL_RE.fullmatch(value) is None or redact_sensitive_text(value) != value:
        return None
    return value


def _signal(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)
    return True


def _parse_chat_response(raw: object) -> _ParsedChat:
    values = _fields(raw)

    def fail(message: str, category: str, metadata: dict, value_type: str | None = None) -> _ParsedChat:
        return _ParsedChat(
            None,
            metadata,
            ProviderResponseError(
                f"{OLLAMA_SOURCE} {message}",
                category=category,
                source=OLLAMA_SOURCE,
                value_type=value_type,
            ),
        )

    if values is None:
        return fail(
            f"returned an unsupported response object ({type(raw).__name__})",
            "unsupported_completion_state",
            {},
            value_type=type(raw).__name__,
        )
    message = _fields(values.get("message"))
    done = values.get("done")
    done_reason_raw = values.get("done_reason")
    done_reason = done_reason_raw.strip().lower() if isinstance(done_reason_raw, str) else None
    thinking = message.get("thinking") if message else None

    if done is not True:
        state = "partial" if done is False else "unsupported"
    elif done_reason in _TRUNCATION_REASONS:
        state = "truncated"
    elif done_reason in (None, "stop"):
        state = "final"
    else:
        state = "unsupported"

    input_tokens = _count(values.get("prompt_eval_count"))
    output_tokens = _count(values.get("eval_count"))
    usage: dict[str, int] = {}
    if input_tokens is not None:
        usage["input_tokens"] = input_tokens
    if output_tokens is not None:
        usage["output_tokens"] = output_tokens
    if input_tokens is not None and output_tokens is not None:
        usage["total_tokens"] = input_tokens + output_tokens
    diagnostics = {
        "completion_state": state,
        "done_reason": _label(done_reason) or ("missing" if done_reason_raw is None else "invalid"),
        "eval_duration_ns": _count(values.get("eval_duration")),
        "load_duration_ns": _count(values.get("load_duration")),
        "prompt_eval_duration_ns": _count(values.get("prompt_eval_duration")),
        "thinking_chars": len(thinking) if isinstance(thinking, str) else 0,
        "total_duration_ns": _count(values.get("total_duration")),
        "unknown_response_fields": len(set(values) - _KNOWN_RESPONSE_FIELDS),
    }
    metadata = {
        "usage": usage or None,
        "finish_reason": _label(done_reason_raw),
        "provider_diagnostics": diagnostics,
    }

    if state == "partial":
        return fail("response was not final (done=false)", "incomplete", metadata)
    if state == "truncated":
        return fail(
            f"response was truncated (done_reason={done_reason}); raise max_tokens or num_ctx",
            "incomplete",
            metadata,
        )
    if state == "unsupported":
        return fail(
            f"returned an unsupported completion state (done={done!r}, "
            f"done_reason={_label(done_reason_raw) or type(done_reason_raw).__name__})",
            "unsupported_completion_state",
            metadata,
        )
    if message is None:
        return fail("response has no message mapping", "unsupported_completion_state", metadata)
    role = message.get("role")
    content = message.get("content")
    if _signal(message.get("tool_calls")) or role == "tool":
        category = "mixed_content" if _signal(content) else "tool_call_only"
        return fail("returned tool calls instead of plain text", category, metadata)
    if role != "assistant":
        return fail(
            f"returned a non-assistant message role ({_label(role) or type(role).__name__})",
            "unsupported_completion_state",
            metadata,
        )
    if _signal(message.get("images")):
        return fail("returned image output alongside text", "mixed_content", metadata)
    try:
        text = validate_llm_response_text(content, source=OLLAMA_SOURCE, max_chars=None)
    except ProviderResponseError as exc:
        return _ParsedChat(None, metadata, exc)
    return _ParsedChat(text, metadata, None)

