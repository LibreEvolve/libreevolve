"""Offline authenticated HTTP transport tests with fictional data."""
from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time

import pytest

from libreevolve.core.async_coordinator import EvaluationReceipt, EvaluationTicket, workspace_digest
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import EvaluationResult
from libreevolve.core.remote_worker import (
    EvaluationHTTPServer, encode_result, evaluate_over_http,
)

CREDENTIAL_ENV = "LIBREEVOLVE_TEST_WORKER_TOKEN"


def sample():
    workspace = CandidateWorkspace.from_code("value = 7\n")
    ticket = EvaluationTicket(3, "http-fixture", workspace_digest(workspace), "c" * 32)
    return workspace, ticket


def test_authenticated_round_trip_and_clean_shutdown(monkeypatch):
    workspace, ticket = sample()
    monkeypatch.setenv(CREDENTIAL_ENV, "fixture-secret-value")
    called = []

    def evaluate(received_workspace, diff_error):
        called.append((received_workspace, diff_error))
        return EvaluationResult(0.75, {"score": 0.75}, True)

    server = EvaluationHTTPServer(
        ("127.0.0.1", 0), evaluate, worker_id="offline-worker",
        credential_env_var=CREDENTIAL_ENV,
    )
    with server:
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


def test_client_rejects_mismatched_receipt(monkeypatch):
    workspace, ticket = sample()
    monkeypatch.setenv(CREDENTIAL_ENV, "fixture-secret-value")
    wrong = EvaluationReceipt(
        ticket.sequence + 1, ticket.candidate_id, ticket.workspace_sha256,
        ticket.attempt_token, "evaluated", "worker", EvaluationResult(1.0, {}, True),
    )
    wire = encode_result(wrong)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(200)
            self.send_header("Content-Length", str(len(wire)))
            self.end_headers()
            self.wfile.write(wire)

        def log_message(self, *_args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(ValueError, match="^invalid result message$"):
            evaluate_over_http(
                f"http://127.0.0.1:{httpd.server_port}/evaluate", ticket, workspace,
                credential_env_var=CREDENTIAL_ENV,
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
