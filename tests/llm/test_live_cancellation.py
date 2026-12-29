"""Offline tests for live provider cancellation and typed failure handling.

Every network test talks to a loopback server owned by the test. The server
synchronises with ``threading.Event`` objects (no sleeps), and SDK behaviour
is simulated by stub clients. No provider is contacted and no real key is used.
"""

from __future__ import annotations

import _thread
import http.client
import json
import signal
import socket
import struct
import sys
import threading
from collections.abc import Callable, Iterator

import pytest

from libreevolve.llm.ensemble import ProviderResponseError, _provider_failure_category
from libreevolve.llm.live_cancellation import (
    CancellableCallOutcome,
    ProviderAttemptLedger,
    ProviderAttemptLimitError,
    ProviderCallCancelled,
    ProviderCallFailure,
    ProviderCallHTTPError,
    ProviderCallResponseError,
    ProviderCallTimeout,
    ProviderCallTransportError,
    ProviderCancelToken,
    ProviderFailureReason,
    call_with_bounded_retries,
    classify_provider_exception,
    consume_sse_text_stream,
    force_close_socket,
    http_connection_closer,
    object_closer,
    redact_provider_text,
    run_cancellable_call,
)
from libreevolve.llm.ollama import OllamaBackend, OllamaRequestError

FAKE_KEY = "fake-live-cancel-key-0123456789"  # pragma: allowlist secret
AUTH_HEADERS = {"Authorization": f"Bearer {FAKE_KEY}", "x-api-key": FAKE_KEY}
WAIT = 10.0  # upper bound for event waits; never a sleep


# ---------------------------------------------------------------------------
# Loopback server


class LoopbackServer:
    """Single-purpose HTTP-ish server on 127.0.0.1 driven by a mode string."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.request_received = threading.Event()
        self.client_closed = threading.Event()
        self.release = threading.Event()
        self.request_headers = b""
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(4)
        self.port = self._listener.getsockname()[1]
        self._conns: list[socket.socket] = []
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.release.set()
        self._listener.close()
        for conn in self._conns:
            try:
                conn.close()
            except OSError:
                pass
        self._thread.join(WAIT)
        assert not self._thread.is_alive()

    def _serve(self) -> None:
        try:
            conn, _ = self._listener.accept()
        except OSError:
            return
        self._conns.append(conn)
        try:
            self._handle(conn)
        except OSError:
            self.client_closed.set()

    def _read_request(self, conn: socket.socket) -> None:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n")[1:]:
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value.strip())
        # Read the whole body: closing with unread input would send RST and
        # turn every graceful close into a connection reset.
        while len(body) < length:
            chunk = conn.recv(4096)
            if not chunk:
                break
            body += chunk
        self.request_headers = head
        self.request_received.set()

    def _wait_for_client_close(self, conn: socket.socket) -> None:
        # Blocks until the client shuts down or the test releases the server.
        conn.settimeout(WAIT)
        try:
            while True:
                if conn.recv(4096) == b"":
                    self.client_closed.set()
                    return
        except socket.timeout:
            return  # the client never closed: leave client_closed unset
        except OSError:
            self.client_closed.set()

    def _send(self, conn: socket.socket, status: int, body: bytes, extra: str = "") -> None:
        head = f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\n{extra}"
        if "Content-Length" not in extra and "Transfer-Encoding" not in extra:
            head += f"Content-Length: {len(body)}\r\n"
        conn.sendall(head.encode() + b"\r\n" + body)

    def _handle(self, conn: socket.socket) -> None:
        self._read_request(conn)
        mode = self.mode
        if mode == "hang":
            self._wait_for_client_close(conn)
        elif mode == "reset":
            # l_onoff=1, l_linger=0: close() sends RST instead of FIN.
            linger = struct.pack("HH", 1, 0) if sys.platform == "win32" else struct.pack("ii", 1, 0)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
            conn.close()
        elif mode.startswith("status:"):
            status = int(mode.split(":", 1)[1])
            # Echo the request headers back, as a careless proxy might.
            body = json.dumps({"error": self.request_headers.decode("latin-1")}).encode()
            self._send(conn, status, body)
            self._wait_for_client_close(conn)
        elif mode == "truncated_body":
            self._send(conn, 200, b'{"partial', "Content-Length: 200\r\n")
            conn.close()
        elif mode.startswith("sse:"):
            kind = mode.split(":", 1)[1]
            # No Content-Length and Connection: close, so the body runs to EOF.
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
            chunks = [
                b'data: {"choices":[{"delta":{"content":"hel"}}]}\n\n',
                b'data: {"choices":[{"delta":{"content":"lo"}}]}\n\n',
            ]
            for chunk in chunks:
                conn.sendall(chunk)
            if kind == "complete":
                conn.sendall(b"data: [DONE]\n\n")
                conn.close()
            elif kind == "truncated":
                conn.close()
            elif kind == "malformed":
                conn.sendall(b"data: {not json\n\n")
                conn.close()
            elif kind == "stall":
                self._wait_for_client_close(conn)
        else:  # pragma: no cover - test bug
            raise AssertionError(mode)


@pytest.fixture
def server_factory() -> Iterator[Callable[[str], LoopbackServer]]:
    servers: list[LoopbackServer] = []

    def make(mode: str) -> LoopbackServer:
        server = LoopbackServer(mode)
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.close()


class FakeHTTPStatusError(Exception):
    """Stands in for an SDK status exception that echoes the response body."""

    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"HTTP {status_code}: {body}")
        self.status_code = status_code


def http_call(port: int, *, timeout: float | None = None, stream: bool = False):
    def call(token: ProviderCancelToken) -> str:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        conn.connect()
        unregister = token.register_closer(http_connection_closer(conn))
        try:
            conn.request("POST", "/v1/chat/completions", body=b"{}", headers=AUTH_HEADERS)
            response = conn.getresponse()
            if response.status >= 400:
                raise FakeHTTPStatusError(response.status, response.read().decode("latin-1"))
            if stream:
                return consume_sse_text_stream(response, token=token, secrets=[FAKE_KEY], provider="loopback")
            return response.read().decode()
        finally:
            unregister()
            conn.close()

    return call


def provider_threads_alive() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("libreevolve-provider-") and t.is_alive()]


def assert_redacted(text: str) -> None:
    assert FAKE_KEY not in text
    assert "Bearer fake" not in text


# ---------------------------------------------------------------------------
# Cancellation of in-flight HTTP requests


def test_deadline_aborts_hung_http_request_and_closes_socket(server_factory):
    server = server_factory("hang")
    outcomes: list[CancellableCallOutcome] = []
    token = ProviderCancelToken()
    with pytest.raises(ProviderCallCancelled) as info:
        run_cancellable_call(
            http_call(server.port), token=token, deadline_sec=0.2, provider="loopback", on_outcome=outcomes.append
        )
    assert info.value.reason is ProviderFailureReason.CANCELLED_DEADLINE
    assert info.value.outcome == "uncertain"
    assert not info.value.retryable
    assert server.request_received.wait(WAIT)
    assert server.client_closed.wait(WAIT)
    assert outcomes[0].worker_joined and not outcomes[0].completed
    assert outcomes[0].reason is ProviderFailureReason.CANCELLED_DEADLINE
    assert provider_threads_alive() == []


def test_controller_cancel_aborts_in_flight_request(server_factory):
    server = server_factory("hang")
    token = ProviderCancelToken()

    def controller() -> None:
        assert server.request_received.wait(WAIT)
        token.cancel(ProviderFailureReason.CANCELLED_CONTROLLER)

    helper = threading.Thread(target=controller)
    helper.start()
    with pytest.raises(ProviderCallCancelled) as info:
        run_cancellable_call(http_call(server.port), token=token, provider="loopback")
    helper.join(WAIT)
    assert info.value.reason is ProviderFailureReason.CANCELLED_CONTROLLER
    assert server.client_closed.wait(WAIT)
    assert provider_threads_alive() == []


def test_keyboard_interrupt_aborts_request_and_reraises_original(server_factory):
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("KeyboardInterrupt is delivered to the main thread only")
    if signal.getsignal(signal.SIGINT) is not signal.default_int_handler:
        pytest.skip("SIGINT does not raise KeyboardInterrupt in this process")
    server = server_factory("hang")
    token = ProviderCancelToken()
    outcomes: list[CancellableCallOutcome] = []

    def interrupter() -> None:
        assert server.request_received.wait(WAIT)
        _thread.interrupt_main()  # what SIGINT does, on every platform

    helper = threading.Thread(target=interrupter)
    helper.start()
    with pytest.raises(KeyboardInterrupt):
        # The deadline is only a backstop so a lost interrupt fails, not hangs.
        run_cancellable_call(http_call(server.port), token=token, deadline_sec=WAIT, on_outcome=outcomes.append)
    helper.join(WAIT)
    assert token.reason is ProviderFailureReason.CANCELLED_INTERRUPT
    assert server.client_closed.wait(WAIT)
    assert outcomes[0].worker_joined
    assert provider_threads_alive() == []


def test_deadline_aborts_stalled_stream_mid_response(server_factory):
    server = server_factory("sse:stall")
    token = ProviderCancelToken()
    with pytest.raises(ProviderCallCancelled) as info:
        run_cancellable_call(http_call(server.port, stream=True), token=token, deadline_sec=0.3)
    assert info.value.reason is ProviderFailureReason.CANCELLED_DEADLINE
    assert server.client_closed.wait(WAIT)
    assert provider_threads_alive() == []


def test_complete_stream_returns_concatenated_text(server_factory):
    server = server_factory("sse:complete")
    text = run_cancellable_call(http_call(server.port, stream=True), token=ProviderCancelToken(), deadline_sec=WAIT)
    assert text == "hello"


def test_worker_that_ignores_abort_is_reported_not_hidden():
    release = threading.Event()
    outcomes: list[CancellableCallOutcome] = []
    started = threading.Event()

    def stubborn(_token: ProviderCancelToken) -> str:
        started.set()
        release.wait(WAIT)
        return "late"

    token = ProviderCancelToken()
    helper = threading.Thread(target=lambda: (started.wait(WAIT), token.cancel()))
    helper.start()
    try:
        with pytest.raises(ProviderCallCancelled, match="did not exit"):
            run_cancellable_call(stubborn, token=token, join_timeout_sec=0.05, on_outcome=outcomes.append)
        assert outcomes[0].worker_joined is False
    finally:
        release.set()
        helper.join(WAIT)
    for thread in provider_threads_alive():
        thread.join(WAIT)
    assert provider_threads_alive() == []


def test_already_cancelled_token_never_starts_a_request():
    token = ProviderCancelToken()
    token.cancel(ProviderFailureReason.CANCELLED_CONTROLLER)
    calls: list[int] = []
    with pytest.raises(ProviderCallCancelled):
        run_cancellable_call(lambda _t: calls.append(1), token=token)
    assert calls == []


# ---------------------------------------------------------------------------
# Typed transport and HTTP failures


def test_connection_reset_is_typed_retryable_and_uncertain(server_factory):
    server = server_factory("reset")
    with pytest.raises(ProviderCallTransportError) as info:
        run_cancellable_call(http_call(server.port), token=ProviderCancelToken(), deadline_sec=WAIT)
    assert info.value.reason is ProviderFailureReason.CONNECTION_RESET
    assert info.value.retryable and info.value.outcome == "uncertain"
    assert info.value.__cause__ is None


def test_connection_refused_is_definite_failure():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.close()
    with pytest.raises(ProviderCallTransportError) as info:
        run_cancellable_call(http_call(port), token=ProviderCancelToken(), deadline_sec=WAIT)
    assert info.value.reason is ProviderFailureReason.CONNECTION_FAILED
    assert info.value.outcome == "failed"


def test_socket_timeout_is_typed_timeout(server_factory):
    server = server_factory("hang")
    with pytest.raises(ProviderCallTimeout) as info:
        run_cancellable_call(http_call(server.port, timeout=0.2), token=ProviderCancelToken(), deadline_sec=WAIT)
    assert info.value.reason is ProviderFailureReason.TIMEOUT
    assert isinstance(info.value, TimeoutError)


@pytest.mark.parametrize(
    ("status", "reason", "retryable", "outcome"),
    [
        (500, ProviderFailureReason.SERVER_ERROR, True, "uncertain"),
        (503, ProviderFailureReason.SERVER_ERROR, True, "uncertain"),
        (429, ProviderFailureReason.RATE_LIMITED, True, "failed"),
        (401, ProviderFailureReason.AUTH_ERROR, False, "failed"),
        (400, ProviderFailureReason.CLIENT_ERROR, False, "failed"),
    ],
)
def test_http_error_statuses_are_typed_and_redacted(server_factory, status, reason, retryable, outcome):
    server = server_factory(f"status:{status}")
    with pytest.raises(ProviderCallHTTPError) as info:
        run_cancellable_call(
            http_call(server.port), token=ProviderCancelToken(), deadline_sec=WAIT, secrets=[FAKE_KEY]
        )
    error = info.value
    assert FAKE_KEY.encode() in server.request_headers  # the echo really carried it
    assert (error.reason, error.retryable, error.outcome, error.status_code) == (reason, retryable, outcome, status)
    assert_redacted(str(error))
    assert_redacted(json.dumps(error.to_record()))
    assert error.__cause__ is None and error.__context__ is None


def test_status_error_redacts_without_explicit_secret_list(server_factory):
    server = server_factory("status:502")
    with pytest.raises(ProviderCallHTTPError) as info:
        run_cancellable_call(http_call(server.port), token=ProviderCancelToken(), deadline_sec=WAIT)
    assert_redacted(str(info.value))


def test_truncated_body_is_typed_truncated_stream(server_factory):
    server = server_factory("truncated_body")
    with pytest.raises(ProviderCallResponseError) as info:
        run_cancellable_call(http_call(server.port), token=ProviderCancelToken(), deadline_sec=WAIT)
    assert info.value.reason is ProviderFailureReason.TRUNCATED_STREAM
    assert isinstance(info.value, ProviderResponseError)


def test_truncated_sse_stream_is_typed(server_factory):
    server = server_factory("sse:truncated")
    with pytest.raises(ProviderCallResponseError) as info:
        run_cancellable_call(http_call(server.port, stream=True), token=ProviderCancelToken(), deadline_sec=WAIT)
    assert info.value.reason is ProviderFailureReason.TRUNCATED_STREAM
    assert info.value.retryable


def test_malformed_sse_stream_is_typed(server_factory):
    server = server_factory("sse:malformed")
    with pytest.raises(ProviderCallResponseError) as info:
        run_cancellable_call(http_call(server.port, stream=True), token=ProviderCancelToken(), deadline_sec=WAIT)
    assert info.value.reason is ProviderFailureReason.MALFORMED_RESPONSE
    assert not info.value.retryable


@pytest.mark.parametrize(
    "chunk",
    [b"data: []\n", b'data: {"choices": 1}\n', b'data: {"choices":[{"delta":{"content":5}}]}\n', b"data: \xff\n"],
)
def test_malformed_chunk_shapes_are_rejected(chunk):
    with pytest.raises(ProviderCallResponseError) as info:
        consume_sse_text_stream([chunk, b"data: [DONE]\n"], token=ProviderCancelToken())
    assert info.value.reason is ProviderFailureReason.MALFORMED_RESPONSE


def test_stream_iterator_is_closed_on_cancel_between_chunks():
    token = ProviderCancelToken()
    closed: list[bool] = []

    def chunks():
        try:
            yield b'data: {"choices":[{"delta":{"content":"a"}}]}\n'
            token.cancel(ProviderFailureReason.CANCELLED_CONTROLLER)
            yield b'data: {"choices":[{"delta":{"content":"b"}}]}\n'
            yield b"data: [DONE]\n"
        finally:
            closed.append(True)

    gen = chunks()
    with pytest.raises(ProviderCallCancelled):
        consume_sse_text_stream(gen, token=token)
    assert closed == [True]


# ---------------------------------------------------------------------------
# Stubbed SDK clients


class FakeAPIConnectionError(Exception):
    pass


class BlockingSDKClient:
    """Mimics an SDK client whose request blocks until ``close()``."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self._closed = threading.Event()
        self.close_calls = 0

    def create(self) -> str:
        self.entered.set()
        if self._closed.wait(WAIT):
            raise FakeAPIConnectionError(f"stream closed; headers={AUTH_HEADERS}")
        return "unreachable"

    def close(self) -> None:
        self.close_calls += 1
        self._closed.set()


def sdk_call(client: BlockingSDKClient):
    def call(token: ProviderCancelToken) -> str:
        unregister = token.register_closer(object_closer(client))
        try:
            return client.create()
        finally:
            unregister()

    return call


def test_controller_cancel_closes_stubbed_sdk_client_once():
    client = BlockingSDKClient()
    token = ProviderCancelToken()
    helper = threading.Thread(target=lambda: (client.entered.wait(WAIT), token.cancel(), token.cancel()))
    helper.start()
    with pytest.raises(ProviderCallCancelled) as info:
        run_cancellable_call(sdk_call(client), token=token)
    helper.join(WAIT)
    assert info.value.reason is ProviderFailureReason.CANCELLED_CONTROLLER
    assert client.close_calls == 1
    assert_redacted(str(info.value))


@pytest.mark.parametrize(
    ("exc", "reason", "cls"),
    [
        (type("APITimeoutError", (Exception,), {})("slow"), ProviderFailureReason.TIMEOUT, ProviderCallTimeout),
        (type("RemoteProtocolError", (Exception,), {})("peer closed"), ProviderFailureReason.CONNECTION_RESET, ProviderCallTransportError),
        (type("APIConnectionError", (Exception,), {})("refused"), ProviderFailureReason.CONNECTION_FAILED, ProviderCallTransportError),
        (type("RateLimitError", (Exception,), {})("slow down"), ProviderFailureReason.RATE_LIMITED, ProviderCallHTTPError),
        (http.client.IncompleteRead(b"x", 10), ProviderFailureReason.TRUNCATED_STREAM, ProviderCallResponseError),
        (json.JSONDecodeError("bad", "{", 0), ProviderFailureReason.MALFORMED_RESPONSE, ProviderCallResponseError),
        (RuntimeError(f"boom api_key={FAKE_KEY}"), ProviderFailureReason.UNCLASSIFIED_SDK_ERROR, ProviderCallFailure),
    ],
)
def test_sdk_exceptions_map_to_typed_reasons(exc, reason, cls):
    failure = classify_provider_exception(exc, secrets=[FAKE_KEY])
    assert type(failure) is cls
    assert failure.reason is reason
    assert_redacted(str(failure))


def test_unclassified_sdk_error_in_worker_is_redacted_and_unchained():
    def call(_token: ProviderCancelToken) -> str:
        raise RuntimeError(f"Authorization: Bearer {FAKE_KEY}")

    with pytest.raises(ProviderCallFailure) as info:
        run_cancellable_call(call, token=ProviderCancelToken())
    assert info.value.reason is ProviderFailureReason.UNCLASSIFIED_SDK_ERROR
    assert not info.value.retryable
    assert_redacted(str(info.value))
    assert info.value.__cause__ is None and info.value.__context__ is None


def test_typed_failures_match_ensemble_failure_categories():
    expected = {
        ProviderFailureReason.TIMEOUT: "timeout",
        ProviderFailureReason.CONNECTION_RESET: "transport",
        ProviderFailureReason.CONNECTION_FAILED: "transport",
        ProviderFailureReason.RATE_LIMITED: "rate_limit",
        ProviderFailureReason.SERVER_ERROR: "provider_server_error",
        ProviderFailureReason.AUTH_ERROR: "provider_client_error",
        ProviderFailureReason.TRUNCATED_STREAM: "provider_response",
        ProviderFailureReason.MALFORMED_RESPONSE: "provider_response",
    }
    samples = {
        ProviderFailureReason.TIMEOUT: TimeoutError("t"),
        ProviderFailureReason.CONNECTION_RESET: ConnectionResetError("r"),
        ProviderFailureReason.CONNECTION_FAILED: ConnectionRefusedError("c"),
        ProviderFailureReason.RATE_LIMITED: FakeHTTPStatusError(429, ""),
        ProviderFailureReason.SERVER_ERROR: FakeHTTPStatusError(503, ""),
        ProviderFailureReason.AUTH_ERROR: FakeHTTPStatusError(401, ""),
        ProviderFailureReason.TRUNCATED_STREAM: http.client.IncompleteRead(b""),
        ProviderFailureReason.MALFORMED_RESPONSE: json.JSONDecodeError("bad", "", 0),
    }
    for reason, exc in samples.items():
        failure = classify_provider_exception(exc)
        assert failure.reason is reason
        assert _provider_failure_category(failure) == expected[reason], reason


# ---------------------------------------------------------------------------
# Redaction


@pytest.mark.parametrize(
    "text",
    [
        f"Authorization: Bearer {FAKE_KEY}",
        f"authorization: Basic {FAKE_KEY}",
        f"Proxy-Authorization: Token {FAKE_KEY}",
        f"{{'x-api-key': '{FAKE_KEY}'}}",
        f"api-key: {FAKE_KEY}",
        f"x-goog-api-key={FAKE_KEY}",
    ],
)
def test_redaction_removes_auth_headers_and_keys(text):
    assert FAKE_KEY not in redact_provider_text(text)


def test_redaction_removes_caller_secret_anywhere():
    assert redact_provider_text("opaque9secret in text", ["opaque9secret"]) == "[REDACTED] in text"


class _RaisingOllamaClient:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc
        self.calls = 0

    def chat(self, **_kwargs):
        self.calls += 1
        raise self.exc


@pytest.mark.parametrize(
    "message",
    [f"httpx boom headers={{'Authorization': 'Bearer {FAKE_KEY}'}}", "boom X-Custom: custom-header-value"],
)
def test_ollama_unclassified_error_is_redacted_unchained_and_not_retried(message):
    client = _RaisingOllamaClient(RuntimeError(message))
    backend = OllamaBackend(
        model="llama3",
        client=client,
        environ={},
        headers={"X-Custom": "custom-header-value"},
        retry_backoff_sec=0.0,
        provider_max_retries=2,
    )
    with pytest.raises(OllamaRequestError) as info:
        backend.generate("hi")
    assert FAKE_KEY not in str(info.value) and "custom-header-value" not in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__
    assert client.calls == 1


def test_ollama_clean_programming_error_still_propagates_unchanged():
    client = _RaisingOllamaClient(ValueError("plain bug"))
    backend = OllamaBackend(model="llama3", client=client, environ={}, retry_backoff_sec=0.0)
    with pytest.raises(ValueError, match="plain bug"):
        backend.generate("hi")


# ---------------------------------------------------------------------------
# Token semantics


def test_token_runs_late_closer_immediately_and_records_closer_errors():
    token = ProviderCancelToken()

    def bad() -> None:
        raise OSError(f"close failed {FAKE_KEY}")

    token.register_closer(bad)
    assert token.cancel() is True
    assert token.cancel(ProviderFailureReason.CANCELLED_DEADLINE) is False
    assert token.reason is ProviderFailureReason.CANCELLED_CONTROLLER
    assert token.closer_errors == ["OSError"]
    ran: list[int] = []
    token.register_closer(lambda: ran.append(1))
    assert ran == [1]


def test_token_rejects_non_cancellation_reason():
    with pytest.raises(ValueError):
        ProviderCancelToken().cancel(ProviderFailureReason.TIMEOUT)


def test_unregistered_closer_does_not_run():
    token = ProviderCancelToken()
    ran: list[int] = []
    unregister = token.register_closer(lambda: ran.append(1))
    unregister()
    token.cancel()
    assert ran == []


# ---------------------------------------------------------------------------
# Attempt accounting and bounded retries


def test_ledger_records_each_attempt_once_and_enforces_limits():
    ledger = ProviderAttemptLedger(max_retries=1, max_total_attempts=3)
    first = ledger.begin("c1")
    assert ledger.finish("c1", first, "uncertain", reason=ProviderFailureReason.CANCELLED_DEADLINE)
    assert not ledger.finish("c1", first, "failed")  # duplicate report ignored
    second = ledger.begin("c1")
    ledger.finish("c1", second, "succeeded")
    with pytest.raises(ProviderAttemptLimitError):
        ledger.begin("c1")
    third = ledger.begin("c2")
    ledger.finish("c2", third, "failed")
    with pytest.raises(ProviderAttemptLimitError):
        ledger.begin("c3")
    summary = ledger.summary()
    assert (summary["attempts"], summary["succeeded"], summary["failed"], summary["uncertain"], summary["open"]) == (
        3, 1, 1, 1, 0,
    )
    assert summary["records"][0]["reason"] == "cancelled_deadline"
    with pytest.raises(KeyError):
        ledger.finish("nope", 0, "failed")
    with pytest.raises(ValueError):
        ledger.finish("c1", 0, "maybe")


def test_ledger_is_thread_safe_under_concurrent_begin():
    ledger = ProviderAttemptLedger(max_retries=0, max_total_attempts=50)
    barrier = threading.Barrier(8)
    errors: list[BaseException] = []

    def worker(n: int) -> None:
        barrier.wait(WAIT)
        for i in range(10):
            try:
                attempt = ledger.begin(f"w{n}-{i}")
                ledger.finish(f"w{n}-{i}", attempt, "succeeded")
            except ProviderAttemptLimitError as exc:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(WAIT)
    assert ledger.summary()["attempts"] == 50
    assert len(errors) == 30


def _scripted(outcomes: list[object]):
    calls: list[int] = []

    def call(_token: ProviderCancelToken) -> str:
        calls.append(1)
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return str(outcome)

    return call, calls


def test_bounded_retries_retry_retryable_failures_then_succeed():
    call, calls = _scripted([FakeHTTPStatusError(503, ""), FakeHTTPStatusError(429, ""), "ok"])
    ledger = ProviderAttemptLedger(max_retries=2)
    assert call_with_bounded_retries(call, ledger=ledger, call_id="c", token=ProviderCancelToken()) == "ok"
    summary = ledger.summary()
    assert len(calls) == 3
    assert [r["outcome"] for r in summary["records"]] == ["uncertain", "failed", "succeeded"]


def test_bounded_retries_never_exceed_configured_limit():
    call, calls = _scripted([FakeHTTPStatusError(503, "")] * 5)
    ledger = ProviderAttemptLedger(max_retries=1)
    with pytest.raises(ProviderCallHTTPError):
        call_with_bounded_retries(call, ledger=ledger, call_id="c", token=ProviderCancelToken())
    assert len(calls) == 2
    assert ledger.summary()["uncertain"] == 2


def test_bounded_retries_do_not_retry_non_retryable():
    call, calls = _scripted([FakeHTTPStatusError(401, ""), "ok"])
    ledger = ProviderAttemptLedger(max_retries=3)
    with pytest.raises(ProviderCallHTTPError):
        call_with_bounded_retries(call, ledger=ledger, call_id="c", token=ProviderCancelToken())
    assert len(calls) == 1
    assert ledger.summary()["failed"] == 1


def test_controller_cancel_mid_attempt_is_recorded_once_and_not_retried():
    client = BlockingSDKClient()
    token = ProviderCancelToken()
    ledger = ProviderAttemptLedger(max_retries=3)
    helper = threading.Thread(target=lambda: (client.entered.wait(WAIT), token.cancel()))
    helper.start()
    with pytest.raises(ProviderCallCancelled):
        call_with_bounded_retries(sdk_call(client), ledger=ledger, call_id="c", token=token)
    helper.join(WAIT)
    summary = ledger.summary()
    assert summary["attempts"] == 1 and summary["uncertain"] == 1 and summary["open"] == 0
    assert summary["records"][0]["reason"] == "cancelled_controller"
    assert client.close_calls == 1


def test_per_attempt_deadline_retries_as_timeout_within_limit(server_factory):
    servers = [server_factory("hang"), server_factory("hang")]
    ports = iter(s.port for s in servers)

    def call(token: ProviderCancelToken) -> str:
        return http_call(next(ports))(token)

    ledger = ProviderAttemptLedger(max_retries=1)
    with pytest.raises(ProviderCallTimeout) as info:
        call_with_bounded_retries(call, ledger=ledger, call_id="c", token=ProviderCancelToken(), attempt_timeout_sec=0.2)
    assert info.value.reason is ProviderFailureReason.TIMEOUT
    assert ledger.summary()["uncertain"] == 2
    for server in servers:
        assert server.client_closed.wait(WAIT)
    assert provider_threads_alive() == []


def test_cancel_during_backoff_stops_without_another_attempt():
    token = ProviderCancelToken()
    ledger = ProviderAttemptLedger(max_retries=3)
    failed_once = threading.Event()

    def call(_token: ProviderCancelToken) -> str:
        failed_once.set()
        raise FakeHTTPStatusError(503, "")

    helper = threading.Thread(target=lambda: (failed_once.wait(WAIT), token.cancel()))
    helper.start()
    with pytest.raises(ProviderCallCancelled):
        call_with_bounded_retries(call, ledger=ledger, call_id="c", token=token, backoff_sec=WAIT)
    helper.join(WAIT)
    assert ledger.summary()["attempts"] == 1


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [({"deadline_sec": 0}, "deadline_sec"), ({"deadline_sec": float("nan")}, "deadline_sec"), ({"join_timeout_sec": -1}, "join_timeout_sec")],
)
def test_run_cancellable_call_validates_timeouts(kwargs, error):
    with pytest.raises(ValueError, match=error):
        run_cancellable_call(lambda _t: "x", token=ProviderCancelToken(), **kwargs)


def test_ledger_validates_limits():
    with pytest.raises(ValueError):
        ProviderAttemptLedger(max_retries=-1)
    with pytest.raises(ValueError):
        ProviderAttemptLedger(max_retries=1, max_total_attempts=0)


# ---------------------------------------------------------------------------
# Outcome invariant (regression: CI saw completed=False, reason=None)


def test_deadline_abort_that_finishes_worker_inside_cancel_keeps_typed_reason():
    """The closer joins the worker, so ``finished`` is set before cancel returns.

    This forces, without sleeps, the interleaving that made the outcome report
    ``completed=False, reason=None``: the abort wakes the worker, the worker
    fails and finishes, and only then does the waiting thread decide.
    """
    outcomes: list[CancellableCallOutcome] = []
    aborted = threading.Event()

    def call(token: ProviderCancelToken) -> str:
        worker = threading.current_thread()

        def closer() -> None:
            aborted.set()
            worker.join(WAIT)

        token.register_closer(closer)
        aborted.wait(WAIT)
        raise ConnectionResetError("socket shut down by abort")

    with pytest.raises(ProviderCallCancelled) as info:
        run_cancellable_call(call, token=ProviderCancelToken(), deadline_sec=0.05, on_outcome=outcomes.append)
    assert info.value.reason is ProviderFailureReason.CANCELLED_DEADLINE
    assert outcomes[0].completed is False
    assert outcomes[0].reason is ProviderFailureReason.CANCELLED_DEADLINE
    assert outcomes[0].worker_joined


def test_failed_call_outcome_carries_failure_reason():
    outcomes: list[CancellableCallOutcome] = []

    def call(_token: ProviderCancelToken) -> str:
        raise FakeHTTPStatusError(503, "")

    with pytest.raises(ProviderCallHTTPError):
        run_cancellable_call(call, token=ProviderCancelToken(), on_outcome=outcomes.append)
    assert (outcomes[0].completed, outcomes[0].reason) == (False, ProviderFailureReason.SERVER_ERROR)


def test_successful_call_outcome_has_no_reason():
    outcomes: list[CancellableCallOutcome] = []
    assert run_cancellable_call(lambda _t: "ok", token=ProviderCancelToken(), on_outcome=outcomes.append) == "ok"
    assert (outcomes[0].completed, outcomes[0].reason) == (True, None)


@pytest.mark.parametrize(
    ("completed", "reason"),
    [(False, None), (True, ProviderFailureReason.TIMEOUT), (False, "timeout")],
)
def test_outcome_rejects_inconsistent_completion_and_reason(completed, reason):
    with pytest.raises(ValueError):
        CancellableCallOutcome(completed=completed, reason=reason, worker_joined=True, elapsed_sec=0.0)


# ---------------------------------------------------------------------------
# Real handle close while a makefile() reader holds _io_refs (Windows regression)


class FakeSocket:
    def __init__(self, *, handle: int = 123, detach_error: bool = False, shutdown_error: bool = False) -> None:
        self.calls: list[str] = []
        self.handle = handle
        self.detach_error = detach_error
        self.shutdown_error = shutdown_error

    def shutdown(self, _how: int) -> None:
        self.calls.append("shutdown")
        if self.shutdown_error:
            raise OSError("not connected")

    def detach(self) -> int:
        self.calls.append("detach")
        if self.detach_error:
            raise OSError("bad handle")
        return self.handle

    def close(self) -> None:  # pragma: no cover - must never be relied on
        self.calls.append("close")


def test_force_close_windows_branch_detaches_and_closes_raw_handle(monkeypatch):
    closed: list[int] = []
    monkeypatch.setattr(socket, "close", closed.append)
    fake = FakeSocket(shutdown_error=True)
    assert force_close_socket(fake, real_close=True) is True  # type: ignore[arg-type]
    # shutdown first (wakes POSIX readers), then the real close of the handle,
    # never the deferred socket.close().
    assert fake.calls == ["shutdown", "detach"]
    assert closed == [123]


@pytest.mark.parametrize("fake", [FakeSocket(detach_error=True), FakeSocket(handle=-1)])
def test_force_close_skips_already_released_handle(monkeypatch, fake):
    closed: list[int] = []
    monkeypatch.setattr(socket, "close", closed.append)
    assert force_close_socket(fake, real_close=True) is False  # type: ignore[arg-type]
    assert closed == []


@pytest.mark.parametrize(("shutdown_error", "expected"), [(False, True), (True, False)])
def test_force_close_posix_branch_only_shuts_down(monkeypatch, shutdown_error, expected):
    """POSIX never closes the descriptor here, so its number cannot be reused under a reader."""
    closed: list[int] = []
    monkeypatch.setattr(socket, "close", closed.append)
    fake = FakeSocket(shutdown_error=shutdown_error)
    assert force_close_socket(fake, real_close=False) is expected  # type: ignore[arg-type]
    assert fake.calls == ["shutdown"]
    assert closed == []


def test_plain_close_is_deferred_while_makefile_reader_is_alive():
    """Root cause of the Windows hang: ``close()`` keeps the handle open."""
    a, b = socket.socketpair()
    reader = a.makefile("rb")
    try:
        a.close()
        assert a.fileno() != -1  # the OS handle is still open
    finally:
        reader.close()  # drops the last _io_ref, which performs the real close
        b.close()
    assert a.fileno() == -1


@pytest.mark.parametrize("real_close", [None, True, False])
def test_force_close_wakes_reader_blocked_in_makefile(real_close):
    if real_close is False and sys.platform == "win32":
        pytest.skip("Winsock shutdown() does not wake recv(); that is why Windows real-closes")
    a, b = socket.socketpair()
    reader = a.makefile("rb")
    entered = threading.Event()
    results: list[object] = []

    def read() -> None:
        entered.set()
        try:
            results.append(reader.readline())
        except OSError as exc:
            results.append(exc)

    thread = threading.Thread(target=read)
    thread.start()
    try:
        assert entered.wait(WAIT)
        assert force_close_socket(a, real_close=real_close) is True
        thread.join(WAIT)
        assert not thread.is_alive()
        assert results and (results[0] == b"" or isinstance(results[0], OSError))
        really_closed = real_close if real_close is not None else sys.platform == "win32"
        if really_closed:
            assert a.fileno() == -1  # really closed despite the live reader
            # Reads through the stale reader fail instead of touching a reused handle.
            with pytest.raises((OSError, ValueError)):
                reader.read(1)
        else:
            assert a.fileno() != -1  # still owned: its number cannot be reused yet
            assert reader.read(1) == b""  # every later read sees EOF at once
    finally:
        b.close()
        a.close()
        try:
            reader.close()
        except OSError:
            pass
