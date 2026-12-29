"""Offline authenticated HTTP transport tests with fictional data."""
from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import threading
import time

import pytest

from libreevolve.core.async_coordinator import EvaluationReceipt, EvaluationTicket, workspace_digest
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import EvaluationResult
from libreevolve.core.remote_worker import (
    MAX_MESSAGE_BYTES, EvaluationHTTPServer, encode_request, encode_result, evaluate_over_http,
)

CREDENTIAL_ENV = "LIBREEVOLVE_TEST_WORKER_TOKEN"


def sample():
    workspace = CandidateWorkspace.from_code("value = 7\n")
    ticket = EvaluationTicket(3, "http-fixture", workspace_digest(workspace), "c" * 32)
    return workspace, ticket


@pytest.mark.parametrize("host", ["", "0.0.0.0", "::", "192.0.2.1", "example.invalid"])
def test_server_rejects_non_loopback_before_bind(host, monkeypatch):
    def unexpected_bind(*args):
        pytest.fail("invalid address reached bind")

    monkeypatch.setattr(socket.socket, "bind", unexpected_bind)
    with pytest.raises(ValueError, match="loopback"):
        EvaluationHTTPServer(
            (host, 0), lambda *_: None, worker_id="worker", credential_env_var=CREDENTIAL_ENV,
        )


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_authenticated_round_trip_and_clean_shutdown(monkeypatch, host):
    workspace, ticket = sample()
    monkeypatch.setenv(CREDENTIAL_ENV, "fixture-secret-value")
    called = []

    def evaluate(received_workspace, diff_error):
        called.append((received_workspace, diff_error))
        return EvaluationResult(0.75, {"score": 0.75}, True)

    server = EvaluationHTTPServer(
        (host, 0), evaluate, worker_id="offline-worker",
        credential_env_var=CREDENTIAL_ENV,
    )
    with server:
        assert server.server_address[0] == "127.0.0.1"
        receipt = evaluate_over_http(
            server.url, ticket, workspace, credential_env_var=CREDENTIAL_ENV,
        )
        assert receipt.sequence == ticket.sequence
        assert receipt.candidate_id == ticket.candidate_id
        assert receipt.workspace_sha256 == ticket.workspace_sha256
        assert receipt.attempt_token == ticket.attempt_token
        assert receipt.result.fitness == 0.75
    assert len(called) == 1 and called[0][1] is None
    assert not server.is_alive


def test_unauthorized_and_missing_credentials_do_not_dispatch(monkeypatch):
    workspace, ticket = sample()
    monkeypatch.delenv(CREDENTIAL_ENV, raising=False)
    calls = []
    server = EvaluationHTTPServer(
        ("127.0.0.1", 0), lambda *args: calls.append(args), worker_id="worker",
        credential_env_var=CREDENTIAL_ENV,
    )
    with server:
        with pytest.raises(RuntimeError, match="credential is unavailable"):
            evaluate_over_http(server.url, ticket, workspace, credential_env_var=CREDENTIAL_ENV)
        monkeypatch.setenv(CREDENTIAL_ENV, "fixture-secret-value")
        connection = http.client.HTTPConnection(*server.server_address, timeout=2)
        try:
            connection.request("POST", "/evaluate", body=b"{}", headers={
                "Authorization": "Bearer wrong-secret", "Content-Length": "2",
            })
            response = connection.getresponse()
            assert response.status == 401
            assert b"wrong-secret" not in response.read()
        finally:
            connection.close()
    assert calls == []


@pytest.mark.parametrize("value", ["fixture\n", "fixture extra", "fixtureé", "fixture=x"])
def test_invalid_credentials_are_never_sent_or_echoed(monkeypatch, value):
    workspace, ticket = sample()
    monkeypatch.setenv(CREDENTIAL_ENV, value)
    calls = []
    with EvaluationHTTPServer(
        ("127.0.0.1", 0), lambda *args: calls.append(args), worker_id="worker",
        credential_env_var=CREDENTIAL_ENV,
    ) as server:
        with pytest.raises(RuntimeError, match="^credential is unavailable$"):
            evaluate_over_http(server.url, ticket, workspace, credential_env_var=CREDENTIAL_ENV)
        connection = http.client.HTTPConnection(*server.server_address, timeout=2)
        try:
            connection.request("POST", "/evaluate", encode_request(ticket, workspace),
                               {"Authorization": "Bearer fixture"})
            with connection.getresponse() as response:
                assert response.status == 503
                assert b"fixture" not in response.read()
        finally:
            connection.close()
    assert calls == []


@pytest.mark.parametrize(("header", "value", "status"), [
    ("Authorization", "Bearer café", 401),
    ("Authorization", "Bearer fixture", 401),
    ("Content-Length", "1", 413),
    ("Transfer-Encoding", "chunked", 413),
])
def test_invalid_request_headers_are_rejected(monkeypatch, header, value, status):
    monkeypatch.setenv(CREDENTIAL_ENV, "fixture")
    with EvaluationHTTPServer(
        ("127.0.0.1", 0), lambda *_: pytest.fail("unexpected evaluation"),
        worker_id="worker", credential_env_var=CREDENTIAL_ENV,
    ) as server:
        connection = http.client.HTTPConnection(*server.server_address, timeout=2)
        try:
            connection.putrequest("POST", "/evaluate")
            if value.isascii():
                connection.putheader("Authorization", "Bearer fixture")
            connection.putheader("Content-Length", "2")
            connection.putheader(header, value)
            connection.endheaders(b"{}")
            with connection.getresponse() as response:
                assert response.status == status
        finally:
            connection.close()


@pytest.mark.parametrize("body", [b"{", b"[]"])
def test_malformed_payloads_are_rejected(body, monkeypatch):
    monkeypatch.setenv(CREDENTIAL_ENV, "fixture-secret-value")
    calls = []
    server = EvaluationHTTPServer(
        ("127.0.0.1", 0), lambda *args: calls.append(args), worker_id="worker",
        credential_env_var=CREDENTIAL_ENV,
    )
    with server:
        connection = http.client.HTTPConnection(*server.server_address, timeout=2)
        try:
            connection.request("POST", "/evaluate", body=body, headers={
                "Authorization": "Bearer fixture-secret-value",
                "Content-Length": str(len(body)),
            })
            response = connection.getresponse()
            assert response.status == 400
            assert b"fixture-secret-value" not in response.read()
        finally:
            connection.close()
    assert calls == []


def test_oversized_payload_is_rejected_before_reading(monkeypatch):
    monkeypatch.setenv(CREDENTIAL_ENV, "fixture-secret-value")
    calls = []
    server = EvaluationHTTPServer(
        ("127.0.0.1", 0), lambda *args: calls.append(args), worker_id="worker",
        credential_env_var=CREDENTIAL_ENV,
    )
    with server:
        connection = http.client.HTTPConnection(*server.server_address, timeout=2)
        try:
            connection.putrequest("POST", "/evaluate")
            connection.putheader("Authorization", "Bearer fixture-secret-value")
            connection.putheader("Content-Length", str(16 * 1024 * 1024 + 1))
            connection.endheaders()
            response = connection.getresponse()
            assert response.status == 413
            assert b"fixture-secret-value" not in response.read()
        finally:
            connection.close()
    assert calls == []


@pytest.mark.parametrize("case", ["mismatch", "short", "oversized", "duplicate"])
def test_client_rejects_invalid_receipt_response(monkeypatch, case):
    workspace, ticket = sample()
    monkeypatch.setenv(CREDENTIAL_ENV, "fixture-secret-value")
    receipt = EvaluationReceipt(
        ticket.sequence + int(case == "mismatch"), ticket.candidate_id, ticket.workspace_sha256,
        ticket.attempt_token, "evaluated", "worker", EvaluationResult(1.0, {}, True),
    )
    wire = encode_result(receipt)
    length = {"short": len(wire) + 1, "oversized": MAX_MESSAGE_BYTES + 1}.get(case, len(wire))

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(200)
            self.send_header("Content-Length", str(length))
            if case == "duplicate":
                self.send_header("Content-Length", str(length))
            self.end_headers()
            if case == "oversized":
                self.connection.settimeout(2)
                self.connection.recv(1)  # No body until the client rejects the headers.
            else:
                self.wfile.write(wire)

        def log_message(self, *_args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        error = RuntimeError if case == "short" else ValueError
        message = "remote evaluation transport failed" if case == "short" else "invalid result message"
        with pytest.raises(error, match=f"^{message}$"):
            evaluate_over_http(
                f"http://127.0.0.1:{httpd.server_port}/evaluate", ticket, workspace,
                credential_env_var=CREDENTIAL_ENV, timeout_sec=1,
            )
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
    assert not thread.is_alive()


def test_disconnect_returns_sanitized_error(monkeypatch):
    workspace, ticket = sample()
    monkeypatch.setenv(CREDENTIAL_ENV, "fixture-secret-value")

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.connection.shutdown(1)
            self.connection.close()

        def log_message(self, *_args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(RuntimeError) as error:
            evaluate_over_http(
                f"http://127.0.0.1:{httpd.server_port}/evaluate", ticket, workspace,
                credential_env_var=CREDENTIAL_ENV, timeout_sec=0.5,
            )
        assert "fixture-secret-value" not in str(error.value)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
    assert not thread.is_alive()


def test_client_wait_is_bounded(monkeypatch):
    workspace, ticket = sample()
    monkeypatch.setenv(CREDENTIAL_ENV, "fixture-secret-value")
    entered, release = threading.Event(), threading.Event()

    def evaluate(_workspace, _diff_error):
        entered.set()
        release.wait(1)
        return EvaluationResult(0.2, {}, True)

    server = EvaluationHTTPServer(
        ("127.0.0.1", 0), evaluate, worker_id="worker",
        credential_env_var=CREDENTIAL_ENV, timeout_sec=1,
    )
    with server:
        started = time.monotonic()
        with pytest.raises(RuntimeError, match="^remote evaluation transport failed$"):
            evaluate_over_http(
                server.url, ticket, workspace, credential_env_var=CREDENTIAL_ENV,
                timeout_sec=0.05,
            )
        assert time.monotonic() - started < 0.5
        assert entered.wait(0.5)
        release.set()


@pytest.mark.parametrize("split_headers", [False, True])
def test_client_deadline_spans_buffered_reads(monkeypatch, split_headers):
    workspace, ticket = sample()
    monkeypatch.setenv(CREDENTIAL_ENV, "fixture-secret-value")
    body = encode_result(EvaluationReceipt(
        ticket.sequence, ticket.candidate_id, ticket.workspace_sha256,
        ticket.attempt_token, "evaluated", "worker", EvaluationResult(1.0, {}, True),
    ))
    headers = f"HTTP/1.0 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode()
    parts = ([headers[:5], headers[5:10], headers[10:] + body] if split_headers
             else [headers, body[:1], body[1:2], body[2:]])

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            for part in parts:
                time.sleep(0.12)
                try:
                    self.wfile.write(part)
                except OSError:
                    return

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        thread = threading.Thread(target=httpd.handle_request, daemon=True)
        thread.start()
        with pytest.raises(RuntimeError, match="^remote evaluation transport failed$"):
            evaluate_over_http(
                f"http://127.0.0.1:{httpd.server_port}/evaluate", ticket, workspace,
                credential_env_var=CREDENTIAL_ENV, timeout_sec=0.28,
            )
        thread.join(timeout=1)
        assert not thread.is_alive()


@pytest.mark.parametrize("split_headers", [False, True])
def test_server_deadline_spans_buffered_reads(monkeypatch, split_headers):
    workspace, ticket = sample()
    monkeypatch.setenv(CREDENTIAL_ENV, "fixture-secret-value")
    body = encode_request(ticket, workspace)
    headers = (b"POST /evaluate HTTP/1.0\r\nAuthorization: Bearer fixture-secret-value\r\n"
               + f"Content-Length: {len(body)}\r\n\r\n".encode())
    parts = ([headers[:4], headers[4:8], headers[8:12], headers[12:] + body]
             if split_headers else [headers, body[:1], body[1:2], body[2:]])
    calls = []
    with EvaluationHTTPServer(
        ("127.0.0.1", 0), lambda *args: calls.append(args), worker_id="worker",
        credential_env_var=CREDENTIAL_ENV, timeout_sec=0.28,
    ) as server:
        with socket.create_connection(server.server_address, timeout=1) as client:
            try:
                for index, part in enumerate(parts):
                    if index:
                        time.sleep(0.12)
                    client.sendall(part)
                assert b"200 OK" not in client.recv(1024)
            except (BrokenPipeError, ConnectionResetError):
                pass
    assert calls == []


def test_shutdown_refuses_unfinished_request(monkeypatch):
    workspace, ticket = sample()
    monkeypatch.setenv(CREDENTIAL_ENV, "fixture")
    body = encode_request(ticket, workspace)
    calls = []
    accepted = threading.Event()
    server = EvaluationHTTPServer(
        ("127.0.0.1", 0), lambda *args: calls.append(args), worker_id="worker",
        credential_env_var=CREDENTIAL_ENV,
    )
    get_request = server._server.get_request

    def accept():
        request = get_request()
        accepted.set()
        return request

    monkeypatch.setattr(server._server, "get_request", accept)
    connection = http.client.HTTPConnection(*server.server_address, timeout=2)
    try:
        with server:
            connection.putrequest("POST", "/evaluate")
            connection.putheader("Authorization", "Bearer fixture")
            connection.putheader("Content-Length", str(len(body)))
            connection.endheaders(body[:-1])
            assert accepted.wait(1)
        connection.send(body[-1:])
        with connection.getresponse() as response:
            assert response.status == 503
        assert calls == []
        with pytest.raises(RuntimeError, match="already closed"):
            with server:
                pytest.fail("closed server restarted")
    finally:
        connection.close()


def test_shutdown_allows_running_evaluation_to_finish(monkeypatch):
    workspace, ticket = sample()
    monkeypatch.setenv(CREDENTIAL_ENV, "fixture")
    running, release = threading.Event(), threading.Event()

    def evaluate(*_args):
        running.set()
        if not release.wait(3):
            raise TimeoutError()
        return EvaluationResult(1.0, {}, True)

    server = EvaluationHTTPServer(
        ("127.0.0.1", 0), evaluate, worker_id="worker", credential_env_var=CREDENTIAL_ENV,
    )
    connection = http.client.HTTPConnection(*server.server_address, timeout=4)
    try:
        with server:
            connection.request("POST", "/evaluate", encode_request(ticket, workspace),
                               {"Authorization": "Bearer fixture"})
            assert running.wait(1)
        release.set()
        with connection.getresponse() as response:
            assert response.status == 200
            assert b'"evaluated"' in response.read()
    finally:
        release.set()
        connection.close()
