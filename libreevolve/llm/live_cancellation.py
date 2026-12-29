"""Cancellable, bounded, typed execution of live provider HTTP/SDK calls.

Provider adapters (OpenAI, Anthropic, Gemini, Ollama, OpenAI-compatible HTTP)
issue blocking network calls. This module is the shared, SDK-free boundary
that makes such a call:

* **cancellable** - a :class:`ProviderCancelToken` is set by a deadline, a
  ``KeyboardInterrupt`` (SIGINT) or a controller. Setting it runs the closers
  registered for the in-flight request (socket shutdown, stream close, client
  close), which aborts a blocked read in the worker thread. The worker is then
  joined within a bounded time and the outcome records whether it exited, so
  orphaned threads are observable rather than silent;
* **typed** - :func:`classify_provider_exception` maps connection resets,
  timeouts, HTTP 5xx/429/4xx responses, malformed or truncated streams and
  unclassified SDK exceptions onto :class:`ProviderFailureReason` values and
  typed :class:`ProviderCallFailure` subclasses that the ensemble's existing
  failure categorisation already understands (``TimeoutError``,
  ``ConnectionError``, ``status_code`` and ``ProviderResponseError``);
* **redacted** - every message this module raises passes through
  :func:`redact_provider_text`, which removes caller-supplied secrets, any
  ``Authorization``/``Proxy-Authorization`` header value (any scheme) and the
  shared :func:`~libreevolve.core.redaction.redact_sensitive_text` patterns.
  Original exceptions are never chained, because SDK exceptions can carry the
  request headers;
* **accounted once** - :class:`ProviderAttemptLedger` records each provider
  attempt exactly once as ``succeeded``, ``failed`` or ``uncertain`` and
  refuses attempts beyond the configured limits.

Honesty boundary: aborting the local socket or stream stops local work. It
does not prove that the remote provider stopped work or did not bill it, so an
attempt cancelled after its request may have been sent is recorded as
``uncertain``, never as ``failed``.
"""

from __future__ import annotations

import enum
import http.client
import json
import re
import socket
import sys
import threading
import time
import urllib.error
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar, runtime_checkable

from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.llm.ensemble import ProviderResponseError
from libreevolve.llm.provider_retry import validate_provider_max_retries

T = TypeVar("T")

PROVIDER_ATTEMPT_LEDGER_SCHEMA = "libreevolve.provider_attempt_ledger.v1"
MAX_ERROR_DETAIL_CHARS = 500
DEFAULT_JOIN_TIMEOUT_SEC = 5.0
_POLL_SLICE_SEC = 0.05
_REDACTED = "[REDACTED]"
_MIN_SECRET_CHARS = 4

# No leading ``\b``: header dumps are often JSON-escaped, so a header name can
# directly follow a literal ``\r\n`` ("...\\r\\nAuthorization: ...").
_HEADER_VALUE = r"""(?:'[^'\r\n]*'|"[^"\r\n]*"|(?:[A-Za-z][\w.-]*[ \t]+)?[^\s\\'",;}]+)"""
_AUTH_HEADER_RE = re.compile(
    r"(?i)((?:proxy-)?authorization['\"]?\s*[:=]\s*)" + _HEADER_VALUE
)
_KEY_HEADER_RE = re.compile(r"(?i)((?:x-(?:goog-)?)?api-key['\"]?\s*[:=]\s*)" + _HEADER_VALUE)

_TIMEOUT_NAMES = frozenset(
    {
        "TimeoutError",
        "timeout",
        "ReadTimeout",
        "ConnectTimeout",
        "WriteTimeout",
        "PoolTimeout",
        "TimeoutException",
        "APITimeoutError",
        "DeadlineExceeded",
    }
)
_RESET_NAMES = frozenset(
    {
        "ConnectionResetError",
        "ConnectionAbortedError",
        "BrokenPipeError",
        "RemoteDisconnected",
        "RemoteProtocolError",
    }
)
_TRANSPORT_NAMES = frozenset(
    {
        "ConnectionError",
        "ConnectionRefusedError",
        "ConnectError",
        "NetworkError",
        "TransportError",
        "ReadError",
        "WriteError",
        "APIConnectionError",
        "ServiceUnavailable",
        "gaierror",
    }
)
_TRUNCATED_NAMES = frozenset({"IncompleteRead", "ChunkedEncodingError", "IncompleteReadError"})
_MALFORMED_NAMES = frozenset({"JSONDecodeError", "DecodingError", "InvalidChunkLength"})
_RATE_LIMIT_NAMES = frozenset({"RateLimitError", "ResourceExhausted", "TooManyRequests"})


class ProviderFailureReason(str, enum.Enum):
    """Typed reason for a failed or cancelled provider attempt."""

    CANCELLED_DEADLINE = "cancelled_deadline"
    CANCELLED_INTERRUPT = "cancelled_interrupt"
    CANCELLED_CONTROLLER = "cancelled_controller"
    TIMEOUT = "timeout"
    CONNECTION_RESET = "connection_reset"
    CONNECTION_FAILED = "connection_failed"
    RATE_LIMITED = "rate_limited"
    SERVER_ERROR = "server_error"
    AUTH_ERROR = "auth_error"
    CLIENT_ERROR = "client_error"
    MALFORMED_RESPONSE = "malformed_response"
    TRUNCATED_STREAM = "truncated_stream"
    UNCLASSIFIED_SDK_ERROR = "unclassified_sdk_error"

    @property
    def is_cancellation(self) -> bool:
        return self in _CANCELLATION_REASONS

    @property
    def retryable(self) -> bool:
        """Whether a bounded retry may help. Cancellations never retry."""
        return self in _RETRYABLE_REASONS

    @property
    def outcome(self) -> str:
        """Accounting outcome: ``failed`` only when no remote work could be billed."""
        return "failed" if self in _DEFINITE_FAILURE_REASONS else "uncertain"


_CANCELLATION_REASONS = frozenset(
    {
        ProviderFailureReason.CANCELLED_DEADLINE,
        ProviderFailureReason.CANCELLED_INTERRUPT,
        ProviderFailureReason.CANCELLED_CONTROLLER,
    }
)
_RETRYABLE_REASONS = frozenset(
    {
        ProviderFailureReason.TIMEOUT,
        ProviderFailureReason.CONNECTION_RESET,
        ProviderFailureReason.CONNECTION_FAILED,
        ProviderFailureReason.RATE_LIMITED,
        ProviderFailureReason.SERVER_ERROR,
        ProviderFailureReason.TRUNCATED_STREAM,
    }
)
# The provider rejected or never received the request, so it cannot have
# produced billed output. Everything else may have consumed remote capacity.
_DEFINITE_FAILURE_REASONS = frozenset(
    {
        ProviderFailureReason.CONNECTION_FAILED,
        ProviderFailureReason.RATE_LIMITED,
        ProviderFailureReason.AUTH_ERROR,
        ProviderFailureReason.CLIENT_ERROR,
    }
)


# ---------------------------------------------------------------------------
# Typed, redacted failures


class ProviderCallFailure(Exception):
    """A redacted, typed provider failure. Never chained to the SDK exception."""

    def __init__(
        self,
        message: str,
        *,
        reason: ProviderFailureReason,
        status_code: int | None = None,
        source_type: str | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.status_code = status_code
        self.source_type = source_type

    @property
    def retryable(self) -> bool:
        return self.reason.retryable

    @property
    def outcome(self) -> str:
        return self.reason.outcome

    def to_record(self) -> dict[str, Any]:
        return {
            "reason": self.reason.value,
            "outcome": self.outcome,
            "retryable": self.retryable,
            "status_code": self.status_code,
            "error_type": type(self).__name__,
            "source_type": self.source_type,
            "message": str(self),
        }


class ProviderCallCancelled(ProviderCallFailure):
    """The call was aborted by a deadline, an interrupt or a controller."""

    #: Set by :func:`run_cancellable_call`: whether the worker was joined.
    call_outcome: "CancellableCallOutcome | None" = None

    def to_record(self) -> dict[str, Any]:
        record = super().to_record()
        if self.call_outcome is not None:
            record["worker_joined"] = self.call_outcome.worker_joined
        return record


class ProviderCallTimeout(ProviderCallFailure, TimeoutError):
    """The provider or transport timed out."""


class ProviderCallTransportError(ProviderCallFailure, ConnectionError):
    """The connection failed, was reset or was closed mid-response."""


class ProviderCallHTTPError(ProviderCallFailure):
    """The provider answered with an HTTP error status (429, 4xx, 5xx)."""


class ProviderCallResponseError(ProviderCallFailure, ProviderResponseError):
    """The response body or stream was malformed or truncated."""

    def __init__(
        self,
        message: str,
        *,
        reason: ProviderFailureReason,
        status_code: int | None = None,
        source_type: str | None = None,
        source: str = "live_provider_call",
    ) -> None:
        category = "incomplete" if reason is ProviderFailureReason.TRUNCATED_STREAM else "unsupported_completion_state"
        ProviderResponseError.__init__(self, message, category=category, source=source)
        self.reason = reason
        self.status_code = status_code
        self.source_type = source_type


class ProviderAttemptLimitError(ProviderCallFailure):
    """A new attempt would exceed the configured retry or attempt limits."""


def redact_provider_text(text: object, secrets: Iterable[str] = ()) -> str:
    """Return ``text`` with secrets, auth headers and token-like values removed."""
    result = str(text)
    for secret in sorted({s for s in secrets if isinstance(s, str)}, key=len, reverse=True):
        if len(secret) >= _MIN_SECRET_CHARS:
            result = result.replace(secret, _REDACTED)
    result = _AUTH_HEADER_RE.sub(lambda m: m.group(1) + _REDACTED, result)
    result = _KEY_HEADER_RE.sub(lambda m: m.group(1) + _REDACTED, result)
    return redact_sensitive_text(result)


def _status_code_of(exc: BaseException) -> int | None:
    candidates: list[object] = [getattr(exc, "status_code", None), getattr(exc, "status", None)]
    if isinstance(exc, urllib.error.HTTPError):
        candidates.append(exc.code)
    response = getattr(exc, "response", None)
    if response is not None:
        candidates.append(getattr(response, "status_code", None))
        candidates.append(getattr(response, "status", None))
    for value in candidates:
        if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
            return value
    return None


def _mro_names(exc: BaseException) -> set[str]:
    return {cls.__name__ for cls in type(exc).__mro__}


def classify_provider_exception(
    exc: BaseException,
    *,
    secrets: Iterable[str] = (),
    provider: str = "provider",
) -> ProviderCallFailure:
    """Map any SDK/transport exception onto a typed, redacted failure.

    An existing :class:`ProviderCallFailure` is returned unchanged. Callers in
    this module raise the result ``from None``, so the SDK exception (which may
    hold request headers) is neither its cause nor a displayed context.
    """
    if isinstance(exc, ProviderCallFailure):
        return exc
    secret_list = tuple(secrets)
    names = _mro_names(exc)
    source_type = type(exc).__name__
    detail = redact_provider_text(f"{source_type}: {exc}", secret_list)[:MAX_ERROR_DETAIL_CHARS]
    status = _status_code_of(exc)
    label = redact_provider_text(provider, secret_list)[:64]

    def build(cls: type[ProviderCallFailure], reason: ProviderFailureReason, text: str) -> ProviderCallFailure:
        return cls(f"{label} {text}: {detail}", reason=reason, status_code=status, source_type=source_type)

    if isinstance(exc, KeyboardInterrupt):
        return build(ProviderCallCancelled, ProviderFailureReason.CANCELLED_INTERRUPT, "call interrupted")
    if status == 429 or names & _RATE_LIMIT_NAMES:
        return build(ProviderCallHTTPError, ProviderFailureReason.RATE_LIMITED, "rate limited (HTTP 429)")
    if status is not None and status >= 500:
        return build(ProviderCallHTTPError, ProviderFailureReason.SERVER_ERROR, f"server error (HTTP {status})")
    if status in (401, 403):
        return build(ProviderCallHTTPError, ProviderFailureReason.AUTH_ERROR, f"authentication rejected (HTTP {status})")
    if status is not None and 400 <= status < 500:
        return build(ProviderCallHTTPError, ProviderFailureReason.CLIENT_ERROR, f"request rejected (HTTP {status})")
    if names & _TRUNCATED_NAMES:
        return build(ProviderCallResponseError, ProviderFailureReason.TRUNCATED_STREAM, "response truncated")
    if names & _MALFORMED_NAMES or isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        return build(ProviderCallResponseError, ProviderFailureReason.MALFORMED_RESPONSE, "response malformed")
    if isinstance(exc, (TimeoutError, socket.timeout)) or names & _TIMEOUT_NAMES:
        return build(ProviderCallTimeout, ProviderFailureReason.TIMEOUT, "request timed out")
    if names & _RESET_NAMES:
        return build(ProviderCallTransportError, ProviderFailureReason.CONNECTION_RESET, "connection reset")
    if isinstance(exc, ConnectionError) or names & _TRANSPORT_NAMES:
        return build(ProviderCallTransportError, ProviderFailureReason.CONNECTION_FAILED, "connection failed")
    if isinstance(exc, http.client.HTTPException):
        return build(ProviderCallResponseError, ProviderFailureReason.MALFORMED_RESPONSE, "response malformed")
    return build(ProviderCallFailure, ProviderFailureReason.UNCLASSIFIED_SDK_ERROR, "unclassified error")


# ---------------------------------------------------------------------------
# Cancellation token and closers


Closer = Callable[[], None]


class ProviderCancelToken:
    """Thread-safe cancellation signal that aborts registered in-flight I/O.

    ``cancel()`` is idempotent: the first reason wins and every registered
    closer runs exactly once. A closer registered after cancellation runs
    immediately, so a request that starts late cannot escape the abort.
    """

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._reason: ProviderFailureReason | None = None
        self._closers: dict[int, Closer] = {}
        self._next_id = 0
        self.closer_errors: list[str] = []

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> ProviderFailureReason | None:
        return self._reason

    def wait(self, timeout: float | None) -> bool:
        return self._event.wait(timeout)

    def cancel(self, reason: ProviderFailureReason = ProviderFailureReason.CANCELLED_CONTROLLER) -> bool:
        """Cancel and run closers. Returns ``True`` only for the first call."""
        if not isinstance(reason, ProviderFailureReason) or not reason.is_cancellation:
            raise ValueError("cancel reason must be a cancellation ProviderFailureReason")
        with self._lock:
            if self._event.is_set():
                return False
            self._reason = reason
            self._event.set()
            closers = list(self._closers.values())
            self._closers.clear()
        for closer in closers:
            self._run_closer(closer)
        return True

    def register_closer(self, closer: Closer) -> Callable[[], None]:
        """Register ``closer`` for abort; returns a function that unregisters it."""
        with self._lock:
            if not self._event.is_set():
                key = self._next_id
                self._next_id += 1
                self._closers[key] = closer

                def unregister() -> None:
                    with self._lock:
                        self._closers.pop(key, None)

                return unregister
        self._run_closer(closer)
        return lambda: None

    def raise_if_cancelled(self, provider: str = "provider") -> None:
        reason = self._reason
        if self._event.is_set() and reason is not None:
            raise ProviderCallCancelled(f"{provider} call cancelled ({reason.value})", reason=reason)

    def _run_closer(self, closer: Closer) -> None:
        try:
            closer()
        except Exception as exc:  # noqa: BLE001 - abort must not raise
            self.closer_errors.append(redact_provider_text(type(exc).__name__))


# Only Winsock needs the real close: there ``shutdown()`` does not wake a
# thread blocked in ``recv()``.
REAL_CLOSE_ON_ABORT = sys.platform == "win32"


def force_close_socket(sock: socket.socket, *, real_close: bool | None = None) -> bool:
    """Abort every read blocked on ``sock``, now and later. Returns ``True`` if aborted.

    **POSIX** (``real_close=False``, the default off Windows): ``shutdown()``
    wakes a thread blocked in ``recv()``, and every later read returns EOF at
    once. The descriptor stays owned by the socket object until its own
    thread closes it. This is deliberate. Closing it here would let the OS
    hand the same descriptor number to a new connection, possibly another
    thread's, while the reader is between fetching the number and calling
    ``poll``/``recv``. The reader would then wait on someone else's socket.
    The #361 part 2 thread-isolation test reproduced exactly that.

    **Windows** (``real_close=True``): ``shutdown()`` does not wake a blocked
    ``recv()``. While a ``sock.makefile()`` reader is alive (``http.client``
    responses hold one), ``_io_refs > 0`` and ``close()`` only defers the
    real ``closesocket``. So the socket is shut down, then ``detach()``
    takes the handle from the object whatever ``_io_refs`` is, and
    ``socket.close(handle)`` performs the real ``closesocket``. That aborts
    the pending ``recv()``. The stale object no longer owns a handle, so its
    later reads fail with ``OSError``.
    """
    real = REAL_CLOSE_ON_ABORT if real_close is None else real_close
    try:
        sock.shutdown(socket.SHUT_RDWR)
        shut = True
    except OSError:
        shut = False
    if not real:
        return shut
    try:
        handle = sock.detach()
    except OSError:
        return False
    if handle is None or handle < 0:
        return False
    try:
        socket.close(handle)
    except OSError:
        return False
    return True


def socket_closer(sock: socket.socket) -> Closer:
    """Closer that aborts reads blocked on ``sock`` and closes its handle."""

    def close() -> None:
        force_close_socket(sock)

    return close


def http_connection_closer(conn: http.client.HTTPConnection) -> Closer:
    """Closer for a stdlib ``HTTPConnection``.

    Register it after ``conn.connect()``: registration on an already
    cancelled token runs the closer at once, so there is no window in which a
    freshly opened socket escapes the abort.
    """

    # Captured now: ``HTTPConnection`` drops ``conn.sock`` once a
    # ``Connection: close`` response starts, while the response still reads
    # from the same file descriptor.
    sock = conn.sock

    def close() -> None:
        if sock is not None:
            # Only the handle: ``conn.close()`` may close a live response,
            # which takes the buffered reader's lock and so could block this
            # aborting thread behind the very read it is trying to abort. The
            # worker closes ``conn`` itself once its read fails.
            force_close_socket(sock)
        else:
            conn.close()

    return close


def object_closer(obj: object) -> Closer:
    """Closer that calls ``obj.close()`` (SDK clients, streams, responses)."""

    def close() -> None:
        method = getattr(obj, "close", None)
        if callable(method):
            method()

    return close


# ---------------------------------------------------------------------------
# Running one attempt


@dataclass(frozen=True)
class CancellableCallOutcome:
    """Diagnostics for one attempt run by :func:`run_cancellable_call`.

    ``reason`` is the typed cancellation or failure reason; it is ``None``
    exactly when ``completed`` is true.
    """

    completed: bool
    reason: ProviderFailureReason | None
    worker_joined: bool
    elapsed_sec: float
    closer_errors: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # Every attempt that did not complete carries a typed reason, and a
        # completed attempt carries none.
        if self.completed and self.reason is not None:
            raise ValueError("a completed call outcome cannot carry a failure reason")
        if not self.completed and not isinstance(self.reason, ProviderFailureReason):
            raise ValueError("a call outcome that did not complete must carry a ProviderFailureReason")

    def to_record(self) -> dict[str, Any]:
        return {
            "completed": self.completed,
            "reason": self.reason.value if self.reason is not None else None,
            "worker_joined": self.worker_joined,
            "elapsed_sec": self.elapsed_sec,
            "closer_errors": list(self.closer_errors),
        }


@dataclass
class _WorkerResult:
    value: Any = None
    error: BaseException | None = None
    finished: threading.Event = field(default_factory=threading.Event)


def _validate_positive(value: float | None, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0 or value != value:
        raise ValueError(f"{name} must be a positive finite number")
    if value == float("inf"):
        raise ValueError(f"{name} must be a positive finite number")
    return float(value)


def run_cancellable_call(
    call: Callable[[ProviderCancelToken], T],
    *,
    token: ProviderCancelToken,
    deadline_sec: float | None = None,
    join_timeout_sec: float = DEFAULT_JOIN_TIMEOUT_SEC,
    secrets: Sequence[str] = (),
    provider: str = "provider",
    on_outcome: Callable[[CancellableCallOutcome], None] | None = None,
    cancel_event: threading.Event | None = None,
    classify_errors: bool = True,
) -> T:
    """Run ``call(token)`` in a worker thread, aborting it on cancellation.

    ``call`` should register closers on ``token`` for the socket, stream or
    client it uses. On deadline, controller cancel or ``KeyboardInterrupt``
    the token is cancelled (running those closers) and the worker is joined
    for at most ``join_timeout_sec``.

    A ``KeyboardInterrupt`` received while waiting is re-raised unchanged
    after the abort, so callers keep the original cancellation exception.
    Other failures raise a redacted :class:`ProviderCallFailure`, or, with
    ``classify_errors=False``, the worker's original exception unchanged (for
    adapters that translate SDK errors themselves).

    ``cancel_event`` is the plain ``threading.Event`` the ensemble passes to
    ``generate_cancellable``: once set, the call is cancelled with reason
    ``cancelled_controller``. A raised :class:`ProviderCallCancelled` carries
    the attempt's :class:`CancellableCallOutcome` as ``call_outcome``.
    """
    deadline = _validate_positive(deadline_sec, "deadline_sec")
    join_timeout = _validate_positive(join_timeout_sec, "join_timeout_sec")
    assert join_timeout is not None
    started = time.monotonic()
    if cancel_event is not None and cancel_event.is_set():
        token.cancel(ProviderFailureReason.CANCELLED_CONTROLLER)
    token.raise_if_cancelled(provider)
    result = _WorkerResult()

    def worker() -> None:
        try:
            result.value = call(token)
        except BaseException as exc:  # noqa: BLE001 - reported to the caller
            result.error = exc
        finally:
            result.finished.set()

    thread = threading.Thread(target=worker, name=f"libreevolve-provider-{provider}", daemon=True)
    interrupt: KeyboardInterrupt | None = None
    try:
        # Started inside the ``try`` so an interrupt that lands right after the
        # start still cancels the worker instead of orphaning it.
        thread.start()
        while not result.finished.is_set() and not token.cancelled:
            if deadline is not None and time.monotonic() - started >= deadline:
                token.cancel(ProviderFailureReason.CANCELLED_DEADLINE)
                break
            if cancel_event is not None and cancel_event.is_set():
                token.cancel(ProviderFailureReason.CANCELLED_CONTROLLER)
                break
            # Short slices keep the waiting thread responsive to SIGINT on
            # platforms where a long Event.wait is not interruptible.
            result.finished.wait(_POLL_SLICE_SEC)
    except KeyboardInterrupt as exc:
        interrupt = exc
        token.cancel(ProviderFailureReason.CANCELLED_INTERRUPT)
    if thread.ident is not None:
        thread.join(join_timeout)
    joined = not thread.is_alive()
    if (
        cancel_event is not None
        and cancel_event.is_set()
        and not token.cancelled
        and (result.error is not None or not result.finished.is_set())
    ):
        # The worker failed (typically because the abort closed its transport)
        # before the poll loop saw the event: report the cancellation.
        token.cancel(ProviderFailureReason.CANCELLED_CONTROLLER)
    # Decide the outcome once, after the join. ``token.cancel()`` runs the
    # closers synchronously, so the aborted worker may already have failed and
    # set ``finished`` by the time the cancel returns; checking ``finished``
    # before deciding would misreport that abort as an uncancelled failure.
    finished = result.finished.is_set()
    error = result.error
    result.error = None
    cancel_reason = token.reason if token.cancelled else None
    failure: ProviderCallFailure | None = None
    passthrough: BaseException | None = None
    if interrupt is None:
        if cancel_reason is not None and (not finished or error is not None):
            suffix = "" if joined else "; worker did not exit within join timeout"
            failure = ProviderCallCancelled(
                f"{provider} call cancelled ({cancel_reason.value}){suffix}", reason=cancel_reason
            )
        elif error is not None:
            failure = classify_provider_exception(error, secrets=secrets, provider=provider)
            if not classify_errors:
                passthrough = error
        elif not finished:  # pragma: no cover - the wait loop only exits finished or cancelled
            failure = ProviderCallCancelled(
                f"{provider} call cancelled ({ProviderFailureReason.CANCELLED_CONTROLLER.value})",
                reason=ProviderFailureReason.CANCELLED_CONTROLLER,
            )
    if interrupt is not None:
        reason: ProviderFailureReason | None = ProviderFailureReason.CANCELLED_INTERRUPT
    else:
        reason = failure.reason if failure is not None else None
    outcome = CancellableCallOutcome(
        completed=reason is None,
        reason=reason,
        worker_joined=joined,
        elapsed_sec=time.monotonic() - started,
        closer_errors=tuple(token.closer_errors),
    )
    if on_outcome is not None:
        on_outcome(outcome)
    if interrupt is not None:
        raise interrupt
    if passthrough is not None:
        raise passthrough
    if failure is not None:
        if isinstance(failure, ProviderCallCancelled):
            failure.call_outcome = outcome
        raise failure from None
    return result.value  # type: ignore[no-any-return]


# ---------------------------------------------------------------------------
# Provider adapter attempts


@runtime_checkable
class AttemptAborter(Protocol):
    """Aborts the network I/O a given worker thread is doing, and only that.

    :class:`~libreevolve.llm.abortable_transport.AbortableNetworkBackend`
    implements it for httpx-based SDK clients. ``abort_thread`` must make
    the thread's current and later reads fail until ``release_thread`` runs.
    """

    def abort_thread(self, thread_ident: int) -> None: ...

    def release_thread(self, thread_ident: int) -> None: ...


def run_provider_attempt(
    call: Callable[[], T],
    *,
    cancel_event: threading.Event | None,
    aborter: AttemptAborter | None = None,
    provider: str = "provider",
    join_timeout_sec: float = DEFAULT_JOIN_TIMEOUT_SEC,
    on_outcome: Callable[[CancellableCallOutcome], None] | None = None,
) -> T:
    """Run one provider SDK attempt so that ``cancel_event`` aborts it in flight.

    Without a ``cancel_event`` this is exactly ``call()``: the plain
    ``generate`` path keeps its behaviour and its records. With one, the call
    runs in a worker thread. Once the event is set, ``aborter`` (if any)
    aborts that thread's sockets and the worker is joined within
    ``join_timeout_sec``. The attempt then raises a typed
    :class:`ProviderCallCancelled` (``cancelled_controller``) whose
    ``call_outcome`` records whether the worker exited.

    SDK exceptions are re-raised unchanged so each adapter keeps its own
    translation and redaction.
    """
    if cancel_event is None:
        return call()

    def attempt(token: ProviderCancelToken) -> T:
        ident = threading.get_ident()
        unregister: Callable[[], None] = lambda: None
        if aborter is not None:
            unregister = token.register_closer(lambda: aborter.abort_thread(ident))
        try:
            return call()
        finally:
            unregister()
            if aborter is not None:
                aborter.release_thread(ident)

    return run_cancellable_call(
        attempt,
        token=ProviderCancelToken(),
        cancel_event=cancel_event,
        classify_errors=False,
        join_timeout_sec=join_timeout_sec,
        provider=provider,
        on_outcome=on_outcome,
    )


def wait_backoff_or_cancel(
    delay: float,
    cancel_event: threading.Event | None,
    *,
    sleep: Callable[[float], None],
    provider: str = "provider",
) -> None:
    """Back off between attempts; with ``cancel_event``, stop as soon as it is set."""
    if cancel_event is None:
        sleep(delay)
        return
    if cancel_event.wait(max(delay, 0.0)) or cancel_event.is_set():
        raise ProviderCallCancelled(
            f"{provider} call cancelled during retry back-off",
            reason=ProviderFailureReason.CANCELLED_CONTROLLER,
        )


# ---------------------------------------------------------------------------
# Streams


def consume_sse_text_stream(
    lines: Iterable[bytes | str],
    *,
    token: ProviderCancelToken,
    secrets: Sequence[str] = (),
    provider: str = "provider",
    done_marker: str = "[DONE]",
) -> str:
    """Concatenate OpenAI-compatible ``data:`` chunk deltas from an SSE stream.

    The stream must end with ``data: [DONE]``; ending earlier raises a
    ``truncated_stream`` failure and undecodable chunks raise
    ``malformed_response``. The token is checked between chunks and the
    iterator is closed on every exit path, from the reading thread.

    A read blocked inside the iterator is aborted by the transport closer the
    caller registered (for example :func:`http_connection_closer`). The
    iterator itself is not registered as a closer: closing a buffered
    response from another thread while it is mid-read can block on the
    reader's lock.
    """
    iterator: Iterator[bytes | str] = iter(lines)
    parts: list[str] = []
    try:
        for raw in iterator:
            token.raise_if_cancelled(provider)
            try:
                line = raw.decode("utf-8") if isinstance(raw, bytes) else raw
            except UnicodeDecodeError as exc:
                raise classify_provider_exception(exc, secrets=secrets, provider=provider) from None
            line = line.strip()
            if not line or line.startswith(":") or not line.startswith("data:"):
                continue
            payload = line[len("data:"):].strip()
            if payload == done_marker:
                return "".join(parts)
            try:
                chunk = json.loads(payload)
            except json.JSONDecodeError as exc:
                raise classify_provider_exception(exc, secrets=secrets, provider=provider) from None
            parts.append(_delta_text(chunk, secrets=secrets, provider=provider))
        token.raise_if_cancelled(provider)
        raise ProviderCallResponseError(
            f"{provider} response truncated: stream ended before {done_marker}",
            reason=ProviderFailureReason.TRUNCATED_STREAM,
        )
    except ProviderCallFailure:
        raise
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:  # noqa: BLE001 - transport failure mid-stream
        if token.cancelled and token.reason is not None:
            raise ProviderCallCancelled(
                f"{provider} call cancelled ({token.reason.value})", reason=token.reason
            ) from None
        raise classify_provider_exception(exc, secrets=secrets, provider=provider) from None
    finally:
        try:
            object_closer(iterator)()
        except Exception:  # noqa: BLE001 - a broken transport may fail to close
            pass


def _delta_text(chunk: object, *, secrets: Sequence[str], provider: str) -> str:
    def malformed(what: str) -> ProviderCallResponseError:
        return ProviderCallResponseError(
            redact_provider_text(f"{provider} response malformed: {what}", secrets),
            reason=ProviderFailureReason.MALFORMED_RESPONSE,
        )

    if not isinstance(chunk, dict):
        raise malformed("chunk is not an object")
    choices = chunk.get("choices")
    if not isinstance(choices, list):
        raise malformed("chunk has no choices list")
    if not choices:
        return ""
    first = choices[0]
    delta = first.get("delta") if isinstance(first, dict) else None
    if not isinstance(delta, dict):
        raise malformed("choice has no delta object")
    content = delta.get("content")
    if content is None:
        return ""
    if not isinstance(content, str):
        raise malformed("delta content is not text")
    return content


# ---------------------------------------------------------------------------
# Attempt accounting and bounded retries


ATTEMPT_OUTCOMES = frozenset({"succeeded", "failed", "uncertain"})


@dataclass
class _AttemptRecord:
    call_id: str
    attempt: int
    outcome: str | None = None
    reason: str | None = None
    status_code: int | None = None


class ProviderAttemptLedger:
    """Thread-safe, record-once provider attempt accounting with limits.

    ``begin()`` reserves an attempt and refuses one that would exceed
    ``max_retries`` for the call or ``max_total_attempts`` for the ledger.
    ``finish()`` records the outcome; a second ``finish()`` for the same
    attempt is ignored and returns ``False``, so a failure reported both by a
    closer and by the worker is never double-counted.
    """

    def __init__(self, *, max_retries: int, max_total_attempts: int | None = None) -> None:
        self.max_retries = validate_provider_max_retries(max_retries, field="max_retries")
        if max_total_attempts is not None and (
            isinstance(max_total_attempts, bool)
            or not isinstance(max_total_attempts, int)
            or max_total_attempts < 1
        ):
            raise ValueError("max_total_attempts must be a positive integer")
        self.max_total_attempts = max_total_attempts
        self._lock = threading.Lock()
        self._records: list[_AttemptRecord] = []
        self._by_key: dict[tuple[str, int], _AttemptRecord] = {}
        self._per_call: dict[str, int] = {}

    def begin(self, call_id: str) -> int:
        if not isinstance(call_id, str) or not call_id:
            raise ValueError("call_id must be a non-empty string")
        with self._lock:
            used = self._per_call.get(call_id, 0)
            if used > self.max_retries:
                raise ProviderAttemptLimitError(
                    f"call {call_id!r} exhausted {self.max_retries} retries",
                    reason=ProviderFailureReason.CLIENT_ERROR,
                )
            if self.max_total_attempts is not None and len(self._records) >= self.max_total_attempts:
                raise ProviderAttemptLimitError(
                    f"provider attempt limit {self.max_total_attempts} reached",
                    reason=ProviderFailureReason.CLIENT_ERROR,
                )
            record = _AttemptRecord(call_id=call_id, attempt=used)
            self._per_call[call_id] = used + 1
            self._records.append(record)
            self._by_key[(call_id, used)] = record
            return used

    def finish(
        self,
        call_id: str,
        attempt: int,
        outcome: str,
        *,
        reason: ProviderFailureReason | None = None,
        status_code: int | None = None,
    ) -> bool:
        if outcome not in ATTEMPT_OUTCOMES:
            raise ValueError(f"outcome must be one of {sorted(ATTEMPT_OUTCOMES)}")
        with self._lock:
            record = self._by_key.get((call_id, attempt))
            if record is None:
                raise KeyError(f"attempt {attempt} of call {call_id!r} was never begun")
            if record.outcome is not None:
                return False
            record.outcome = outcome
            record.reason = reason.value if reason is not None else None
            record.status_code = status_code
            return True

    def attempts_for(self, call_id: str) -> int:
        with self._lock:
            return self._per_call.get(call_id, 0)

    def summary(self) -> dict[str, Any]:
        with self._lock:
            counts = {name: 0 for name in sorted(ATTEMPT_OUTCOMES)}
            open_attempts = 0
            for record in self._records:
                if record.outcome is None:
                    open_attempts += 1
                else:
                    counts[record.outcome] += 1
            return {
                "schema": PROVIDER_ATTEMPT_LEDGER_SCHEMA,
                "max_retries": self.max_retries,
                "max_total_attempts": self.max_total_attempts,
                "attempts": len(self._records),
                "open": open_attempts,
                **counts,
                "records": [
                    {
                        "call_id": r.call_id,
                        "attempt": r.attempt,
                        "outcome": r.outcome,
                        "reason": r.reason,
                        "status_code": r.status_code,
                    }
                    for r in self._records
                ],
            }


def call_with_bounded_retries(
    call: Callable[[ProviderCancelToken], T],
    *,
    ledger: ProviderAttemptLedger,
    call_id: str,
    token: ProviderCancelToken,
    attempt_timeout_sec: float | None = None,
    backoff_sec: float = 0.0,
    max_backoff_sec: float = 30.0,
    join_timeout_sec: float = DEFAULT_JOIN_TIMEOUT_SEC,
    secrets: Sequence[str] = (),
    provider: str = "provider",
) -> T:
    """Run ``call`` with per-attempt deadlines and ledger-bounded retries.

    Each attempt gets a fresh child token linked to ``token``, so a deadline
    on one attempt does not cancel the whole call, while a controller cancel
    or interrupt on ``token`` aborts the attempt in flight. Cancellations and
    non-retryable failures are never retried. Back-off waits on ``token``.
    """
    if isinstance(backoff_sec, bool) or not isinstance(backoff_sec, (int, float)) or backoff_sec < 0:
        raise ValueError("backoff_sec must be a non-negative number")
    while True:
        token.raise_if_cancelled(provider)
        attempt = ledger.begin(call_id)
        attempt_token = ProviderCancelToken()
        unlink = token.register_closer(
            lambda: attempt_token.cancel(token.reason or ProviderFailureReason.CANCELLED_CONTROLLER)
        )
        try:
            value = run_cancellable_call(
                call,
                token=attempt_token,
                deadline_sec=attempt_timeout_sec,
                join_timeout_sec=join_timeout_sec,
                secrets=secrets,
                provider=provider,
            )
        except KeyboardInterrupt:
            ledger.finish(call_id, attempt, "uncertain", reason=ProviderFailureReason.CANCELLED_INTERRUPT)
            token.cancel(ProviderFailureReason.CANCELLED_INTERRUPT)
            raise
        except ProviderCallFailure as failure:
            ledger.finish(call_id, attempt, failure.outcome, reason=failure.reason, status_code=failure.status_code)
            if failure.reason is ProviderFailureReason.CANCELLED_DEADLINE and not token.cancelled:
                # A per-attempt deadline is a timeout for retry purposes.
                failure = ProviderCallTimeout(
                    f"{provider} attempt {attempt + 1} exceeded {attempt_timeout_sec}s",
                    reason=ProviderFailureReason.TIMEOUT,
                )
            if token.cancelled or not failure.retryable or attempt >= ledger.max_retries:
                raise failure from None
            delay = min(backoff_sec * (2 ** attempt), max_backoff_sec)
            if delay > 0 and token.wait(delay):
                token.raise_if_cancelled(provider)
            continue
        else:
            ledger.finish(call_id, attempt, "succeeded")
            return value
        finally:
            unlink()


# ---------------------------------------------------------------------------
# Adapter-level attempt accounting


PROVIDER_ATTEMPT_ACCOUNTING_SCHEMA = "libreevolve.provider_attempt_accounting.v1"


class ProviderAttemptAccounting:
    """Cumulative, record-once attempt outcomes for one provider adapter.

    Each ``generate`` call opens an :class:`AdapterCallAttempts` scope with
    its own :class:`ProviderAttemptLedger`. That ledger enforces the adapter's
    ``provider_max_retries`` and counts every attempt exactly once. Only
    totals are kept here, so memory stays bounded over long runs.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._calls = 0
        self._outcomes = {name: 0 for name in sorted(ATTEMPT_OUTCOMES)}
        self._reasons: dict[str, int] = {}

    def call(self, max_retries: int) -> "AdapterCallAttempts":
        with self._lock:
            self._calls += 1
        return AdapterCallAttempts(self, max_retries)

    def _add(self, outcome: str, reason: ProviderFailureReason | None) -> None:
        with self._lock:
            self._outcomes[outcome] += 1
            if reason is not None:
                self._reasons[reason.value] = self._reasons.get(reason.value, 0) + 1

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "schema": PROVIDER_ATTEMPT_ACCOUNTING_SCHEMA,
                "calls": self._calls,
                "attempts": sum(self._outcomes.values()),
                **self._outcomes,
                "failure_reasons": dict(sorted(self._reasons.items())),
                "billing_evidence": "uncertain_attempts_may_have_been_billed",
            }


class AdapterCallAttempts:
    """Attempt scope for one adapter ``generate`` call."""

    _CALL_ID = "call"

    def __init__(self, accounting: ProviderAttemptAccounting, max_retries: int) -> None:
        self._accounting = accounting
        self._ledger = ProviderAttemptLedger(max_retries=max_retries)
        self._current: int | None = None

    def begin(self) -> int:
        self._current = self._ledger.begin(self._CALL_ID)
        return self._current

    def succeeded(self) -> None:
        self._finish("succeeded", None)

    def failed(self, exc: BaseException) -> None:
        failure = classify_provider_exception(exc)
        self._finish(failure.outcome, failure.reason)

    def _finish(self, outcome: str, reason: ProviderFailureReason | None) -> None:
        if self._current is None:
            return
        if self._ledger.finish(self._CALL_ID, self._current, outcome, reason=reason):
            self._accounting._add(outcome, reason)
