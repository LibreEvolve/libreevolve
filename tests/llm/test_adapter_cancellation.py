"""Offline tests for in-flight cancellation in the provider adapters (#361 part 2).

The OpenAI, Anthropic and Ollama tests use the real installed SDKs, pointed at
a loopback server that this test owns, with a fake key. Nothing leaves
127.0.0.1. Each test checks that the request reached the loopback server
before cancelling it, and skips if the SDK would resolve a different host.
Synchronisation uses events and barriers only, with no sleeps.
"""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Callable, Iterator

import pytest

from libreevolve.llm.abortable_transport import (
    abortable_sdk_http_client,
    build_abortable_transport,
    environment_proxies_configured,
)
from libreevolve.llm.ensemble import LLMEnsemble, ProviderCallTimeoutError
from libreevolve.llm.live_cancellation import (
    ProviderCallCancelled,
    force_close_socket,
    ProviderFailureReason,
    run_provider_attempt,
)

FAKE_KEY = "fake-adapter-cancel-key-0123456789"  # pragma: allowlist secret
WAIT = 10.0
_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")

OPENAI_OK = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 0,
    "model": "gpt-4o-mini",
    "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "def f():\n    return 1\n"}, "finish_reason": "stop"}
    ],
    "usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8},
}


class LoopbackHTTPServer:
    """Serves one scripted action per accepted connection on 127.0.0.1."""

    def __init__(self, actions: list[str | dict]) -> None:
        self.actions = list(actions)
        self.requests: list[bytes] = []
        self.request_received = threading.Event()
        self.client_closed = threading.Event()
        self.release = threading.Event()
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(8)
        self.port = self._listener.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._threads: list[threading.Thread] = []
        self._conns: list[socket.socket] = []
        self._closing = False
        self._lock = threading.Lock()
        accept = threading.Thread(target=self._accept, daemon=True)
        accept.start()
        self._threads.append(accept)

    def close(self) -> None:
        # Closing a socket from another thread does not wake a blocked
        # accept()/recv() on every OS: wake accept with a dummy connection and
        # force-close (shutdown + real close) every handler connection.
        self.release.set()
        self._closing = True
        try:
            socket.create_connection(("127.0.0.1", self.port), timeout=WAIT).close()
        except OSError:
            pass
        for conn in list(self._conns):
            force_close_socket(conn)
        for thread in self._threads:
            thread.join(WAIT)
            assert not thread.is_alive()
        self._listener.close()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            if self._closing:
                conn.close()
                return
            with self._lock:
                action = self.actions.pop(0) if self.actions else "hang"
            self._conns.append(conn)
            handler = threading.Thread(target=self._handle, args=(conn, action), daemon=True)
            self._threads.append(handler)
            handler.start()

    def _read_request(self, conn: socket.socket) -> bool:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(65536)
            if not chunk:
                return False
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n")[1:]:
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value.strip())
        while len(body) < length:
            chunk = conn.recv(65536)
            if not chunk:
                break
            body += chunk
        self.requests.append(head)
        return True

    def _handle(self, conn: socket.socket, action: str | dict) -> None:
        try:
            while self._read_request(conn):
                self.request_received.set()
                if action == "hang":
                    conn.settimeout(WAIT)
                    try:
                        while conn.recv(65536):
                            pass
                        self.client_closed.set()
                    except socket.timeout:
                        return
                    except OSError:
                        self.client_closed.set()
                    return
                body = json.dumps(action).encode()
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode()
                    + body
                )
                with self._lock:
                    action = self.actions.pop(0) if self.actions else "hang"
        except OSError:
            self.client_closed.set()


@pytest.fixture
def server_factory() -> Iterator[Callable[[list], LoopbackHTTPServer]]:
    servers: list[LoopbackHTTPServer] = []

    def make(actions: list) -> LoopbackHTTPServer:
        server = LoopbackHTTPServer(actions)
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.close()


@pytest.fixture
def no_proxies(monkeypatch):
    for name in _PROXY_VARS:
        monkeypatch.delenv(name, raising=False)
    if environment_proxies_configured():  # e.g. a system-level proxy on the CI host
        pytest.skip("a system proxy is configured; the abortable transport is disabled by design")


def _cancel_when_received(server: LoopbackHTTPServer, event: threading.Event) -> threading.Thread:
    def run() -> None:
        assert server.request_received.wait(WAIT)
        event.set()

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def _assert_typed_joined_cancel(exc: ProviderCallCancelled) -> None:
    assert exc.reason is ProviderFailureReason.CANCELLED_CONTROLLER
    assert exc.call_outcome is not None
    assert exc.call_outcome.worker_joined is True
    assert exc.call_outcome.completed is False
    assert exc.to_record()["worker_joined"] is True


# ---------------------------------------------------------------------------
# Real SDKs over loopback


def _openai_backend(server: LoopbackHTTPServer, **kwargs):
    pytest.importorskip("openai")
    from libreevolve.llm.openai import OpenAIBackend

    backend = OpenAIBackend(
        model="gpt-4o-mini",
        api_mode="chat_completions",
        base_url=f"{server.url}/v1",
        environ={"OPENAI_API_KEY": FAKE_KEY},
        provider_max_retries=0,
        **kwargs,
    )
    assert "127.0.0.1" in str(backend._client.base_url)
    return backend


def test_openai_cancel_aborts_in_flight_request_and_client_stays_usable(server_factory, no_proxies):
    server = server_factory(["hang", OPENAI_OK])
    backend = _openai_backend(server)
    assert backend._aborter is not None
    cancel = threading.Event()
    helper = _cancel_when_received(server, cancel)
    with pytest.raises(ProviderCallCancelled) as info:
        backend.generate_cancellable("prompt", cancel_event=cancel)
    helper.join(WAIT)
    _assert_typed_joined_cancel(info.value)
    assert server.client_closed.wait(WAIT)
    assert FAKE_KEY not in str(info.value)
    # The same client serves the next request on a fresh connection.
    assert backend.generate("prompt") == "def f():\n    return 1\n"
    accounting = backend.attempt_accounting
    assert (accounting["calls"], accounting["attempts"], accounting["uncertain"], accounting["succeeded"]) == (2, 2, 1, 1)
    assert accounting["failure_reasons"] == {"cancelled_controller": 1}


def test_ensemble_timeout_cancels_openai_request_cooperatively(server_factory, no_proxies):
    server = server_factory(["hang"])
    backend = _openai_backend(server)
    ensemble = LLMEnsemble([backend], call_timeout_sec=0.3, max_retries=0, fallback=False)
    with pytest.raises(ProviderCallTimeoutError) as info:
        ensemble.generate("prompt")
    assert info.value.in_flight_cancellation == "cooperative_backend_worker_finished"
    record = ensemble.last_call["cancellation_record"]
    assert record["in_flight_cancellation"] == "cooperative_backend_worker_finished"
    assert record["remaining_gap"] == "remote_provider_cancellation_unverified"
    assert server.client_closed.wait(WAIT)


def test_anthropic_cancel_aborts_in_flight_request(server_factory, no_proxies, monkeypatch):
    pytest.importorskip("anthropic")
    from libreevolve.llm.anthropic import AnthropicBackend

    server = server_factory(["hang"])
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", server.url)
    backend = AnthropicBackend(model="claude-test-model", provider_max_retries=0)
    if "127.0.0.1" not in str(backend._client.base_url):
        pytest.skip("this anthropic SDK ignores ANTHROPIC_BASE_URL; refusing to risk a network call")
    assert backend._aborter is not None
    cancel = threading.Event()
    helper = _cancel_when_received(server, cancel)
    with pytest.raises(ProviderCallCancelled) as info:
        backend.generate_cancellable("prompt", cancel_event=cancel)
    helper.join(WAIT)
    _assert_typed_joined_cancel(info.value)
    assert server.client_closed.wait(WAIT)
    assert backend.attempt_accounting["uncertain"] == 1


def test_ollama_cancel_aborts_in_flight_request(server_factory, no_proxies):
    ollama = pytest.importorskip("ollama")
    from libreevolve.llm.ollama import OllamaBackend

    server = server_factory(["hang"])
    backend = OllamaBackend(model="llama3", host=server.url, environ={}, provider_max_retries=0)
    assert backend._aborter is not None
    assert isinstance(backend._client, ollama.Client)
    cancel = threading.Event()
    helper = _cancel_when_received(server, cancel)
    with pytest.raises(ProviderCallCancelled) as info:
        backend.generate_cancellable("prompt", cancel_event=cancel)
    helper.join(WAIT)
    _assert_typed_joined_cancel(info.value)
    assert server.client_closed.wait(WAIT)


def test_proxy_environment_disables_abortable_transport(monkeypatch):
    openai = pytest.importorskip("openai")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    assert environment_proxies_configured()
    assert abortable_sdk_http_client(openai) is None


def test_sdk_without_default_httpx_client_keeps_default_client():
    class FakeSDK:
        pass

    assert abortable_sdk_http_client(FakeSDK()) is None


# ---------------------------------------------------------------------------
# Transport isolation between threads


def test_abort_affects_only_the_target_thread(server_factory, no_proxies):
    httpx = pytest.importorskip("httpx")
    hang_server = server_factory(["hang"])
    ok_server = server_factory([{"ok": True}])
    built = build_abortable_transport()
    assert built is not None
    transport, aborter = built
    client = httpx.Client(transport=transport, timeout=WAIT)
    barrier = threading.Barrier(2)
    results: dict[str, object] = {}
    idents: dict[str, int] = {}

    def hanging() -> None:
        idents["hang"] = threading.get_ident()
        barrier.wait(WAIT)
        try:
            client.post(f"{hang_server.url}/x", json={})
        except httpx.HTTPError as exc:
            results["hang"] = type(exc).__name__
        finally:
            aborter.release_thread(threading.get_ident())

    def healthy() -> None:
        barrier.wait(WAIT)
        assert hang_server.request_received.wait(WAIT)
        response = client.post(f"{ok_server.url}/y", json={})
        results["ok"] = response.json()

    threads = [threading.Thread(target=hanging), threading.Thread(target=healthy)]
    for thread in threads:
        thread.start()
    assert hang_server.request_received.wait(WAIT)
    aborter.abort_thread(idents["hang"])
    for thread in threads:
        thread.join(WAIT)
        assert not thread.is_alive()
    assert results["ok"] == {"ok": True}
    assert results["hang"] in {"ReadError", "RemoteProtocolError", "ConnectError"}
    assert aborter.aborted_sockets == 1
    assert hang_server.client_closed.wait(WAIT)
    client.close()


def test_aborted_thread_cannot_start_new_requests_until_released(server_factory, no_proxies):
    httpx = pytest.importorskip("httpx")
    server = server_factory([{"ok": 1}])
    built = build_abortable_transport()
    assert built is not None
    transport, aborter = built
    client = httpx.Client(transport=transport, timeout=WAIT)
    me = threading.get_ident()
    aborter.abort_thread(me)
    with pytest.raises(httpx.ConnectError):
        client.get(f"{server.url}/z")
    aborter.release_thread(me)
    assert client.get(f"{server.url}/z").json() == {"ok": 1}
    client.close()


# ---------------------------------------------------------------------------
# Stubbed clients: before, between and without in-flight aborts


class BlockingStubModels:
    """A Gemini-like stub whose call returns once it sees the cancel event."""

    def __init__(self, cancel: threading.Event) -> None:
        self.cancel = cancel
        self.entered = threading.Event()

    def generate_content(self, **_kwargs):
        self.entered.set()
        self.cancel.wait(WAIT)
        raise RuntimeError("stub transport closed")


def test_gemini_cancel_is_typed_with_bounded_join():
    from libreevolve.llm.gemini import GeminiBackend

    cancel = threading.Event()
    models = BlockingStubModels(cancel)
    client = type("Client", (), {"models": models})()
    backend = GeminiBackend(model="gemini-2.5-pro", client=client, provider_max_retries=2)
    helper = threading.Thread(target=lambda: (models.entered.wait(WAIT), cancel.set()))
    helper.start()
    with pytest.raises(ProviderCallCancelled) as info:
        backend.generate_cancellable("prompt", cancel_event=cancel)
    helper.join(WAIT)
    _assert_typed_joined_cancel(info.value)
    assert backend.attempt_accounting["attempts"] == 1  # never retried after a cancel


class RetryableStatusError(Exception):
    def __init__(self) -> None:
        super().__init__("service unavailable")
        self.status_code = 503
        self.headers: dict[str, str] = {}


def test_openai_cancel_during_backoff_stops_retries():
    from libreevolve.llm.openai import OpenAIBackend

    cancel = threading.Event()
    calls: list[int] = []

    class Completions:
        def create(self, **_kwargs):
            calls.append(1)
            cancel.set()  # a controller cancels while the attempt is failing
            raise RetryableStatusError()

    client = type("Client", (), {"chat": type("Chat", (), {"completions": Completions()})()})()
    backend = OpenAIBackend(
        model="gpt-4o-mini",
        api_mode="chat_completions",
        client=client,
        environ={"OPENAI_API_KEY": FAKE_KEY},
        provider_max_retries=3,
        retry_base_delay_sec=WAIT,
        retry_max_delay_sec=WAIT,
    )
    with pytest.raises(ProviderCallCancelled) as info:
        backend.generate_cancellable("prompt", cancel_event=cancel)
    assert info.value.__cause__ is None and info.value.__suppress_context__
    assert len(calls) == 1
    accounting = backend.attempt_accounting
    assert (accounting["attempts"], accounting["uncertain"]) == (1, 1)


def test_cancel_before_attempt_never_calls_the_sdk():
    from libreevolve.llm.gemini import GeminiBackend

    calls: list[int] = []
    models = type("Models", (), {"generate_content": lambda self, **_k: calls.append(1)})()
    backend = GeminiBackend(model="gemini-2.5-pro", client=type("C", (), {"models": models})())
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(ProviderCallCancelled):
        backend.generate_cancellable("prompt", cancel_event=cancel)
    assert calls == []
    assert backend.attempt_accounting["attempts"] == 0


def test_run_provider_attempt_without_event_is_a_direct_call():
    caller = threading.get_ident()
    assert run_provider_attempt(lambda: threading.get_ident(), cancel_event=None) == caller


def test_run_provider_attempt_passes_sdk_errors_through_unchanged():
    error = KeyError("sdk-specific")
    with pytest.raises(KeyError) as info:
        run_provider_attempt(lambda: (_ for _ in ()).throw(error), cancel_event=threading.Event())
    assert info.value is error


def test_adapter_success_is_accounted_once():
    from libreevolve.llm.ollama import OllamaBackend

    response = {
        "model": "llama3",
        "created_at": "2026-01-01T00:00:00Z",
        "message": {"role": "assistant", "content": "def f():\n    return 1\n"},
        "done": True,
        "done_reason": "stop",
    }
    client = type("Client", (), {"chat": lambda self, **_k: response})()
    backend = OllamaBackend(model="llama3", client=client, environ={})
    backend.generate("prompt")
    backend.generate_cancellable("prompt", cancel_event=threading.Event())
    accounting = backend.attempt_accounting
    assert (accounting["calls"], accounting["attempts"], accounting["succeeded"]) == (2, 2, 2)


def test_in_attempt_cancel_has_the_same_adapter_type_as_between_attempts():
    """A cancel seen during an attempt or between attempts raises one type."""
    from libreevolve.llm.anthropic import AnthropicCancelledError
    from libreevolve.llm.ollama import OllamaBackend, OllamaCallCancelledError

    cancel = threading.Event()

    class CancellingClient:
        calls = 0

        def chat(self, **_kwargs):
            self.calls += 1
            cancel.set()
            raise ConnectionError("down")

    client = CancellingClient()
    backend = OllamaBackend(
        model="llama3", client=client, environ={}, retry_backoff_sec=30.0, provider_max_retries=2
    )
    with pytest.raises(OllamaCallCancelledError) as info:
        backend.generate_cancellable("prompt", cancel_event=cancel)
    exc = info.value
    assert isinstance(exc, ProviderCallCancelled)
    assert exc.reason is ProviderFailureReason.CANCELLED_CONTROLLER
    assert exc.retryable is False
    assert exc.call_outcome is not None and exc.call_outcome.worker_joined is True
    assert exc.to_record()["worker_joined"] is True
    assert exc.__cause__ is None
    assert client.calls == 1
    assert backend.attempt_accounting["uncertain"] == 1

    generic = ProviderCallCancelled("x", reason=ProviderFailureReason.CANCELLED_CONTROLLER)
    converted = AnthropicCancelledError.from_cancelled(generic)
    assert isinstance(converted, ProviderCallCancelled)
    assert converted.reason is ProviderFailureReason.CANCELLED_CONTROLLER
    assert AnthropicCancelledError.from_cancelled(converted) is converted
