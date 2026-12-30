"""Offline bounded worker messages and a local authenticated HTTP transport.

Digests do not authenticate senders. Credentials stay outside message envelopes;
callers must also avoid placing secrets in candidate files or evaluator output.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import re
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock, Thread
from time import monotonic
from urllib.parse import urlsplit

from libreevolve.core.async_coordinator import (
    EvaluationReceipt, EvaluationTicket, workspace_digest,
)
from libreevolve.core.candidate import CandidateWorkspace, normalize_candidate_path
from libreevolve.core.evaluator import EvaluationResult, EvaluationStageResult
from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.population.program import validate_program_identity

MAX_MESSAGE_BYTES = 16 * 1024 * 1024
REQUEST_SCHEMA = "libreevolve.remote_evaluation_request.v1"
RESULT_SCHEMA = "libreevolve.remote_evaluation_result.v1"
_TICKET_FIELDS = {"sequence", "candidate_id", "workspace_sha256", "attempt_token"}
_RESULT_FIELDS = {"fitness", "metrics", "is_valid", "stages", "stdout", "stderr",
                  "error", "elapsed_sec", "metadata"}
_STAGE_FIELDS = {"name", "passed", "score", "metrics", "stdout", "stderr", "error",
                 "elapsed_sec", "metadata"}


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def _pairs(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _load(data: bytes) -> dict:
    if not isinstance(data, bytes) or len(data) > MAX_MESSAGE_BYTES:
        raise ValueError("invalid message")
    value = json.loads(data.decode("utf-8"), object_pairs_hook=_pairs,
                       parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    if not isinstance(value, dict):
        raise ValueError("invalid message")
    # Also rejects overflows such as 1e999, including in nested metadata.
    _canonical(value)
    return value


def _dump(value: dict) -> bytes:
    data = _canonical(value)
    if len(data) > MAX_MESSAGE_BYTES:
        raise ValueError("invalid message")
    return data


def _ticket(value: object) -> EvaluationTicket:
    if not isinstance(value, dict) or set(value) != _TICKET_FIELDS:
        raise ValueError("invalid ticket")
    seq = value["sequence"]
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
        raise ValueError("invalid ticket")
    validate_program_identity(value["candidate_id"])
    if not isinstance(value["workspace_sha256"], str) or not re.fullmatch(
        r"[0-9a-f]{64}", value["workspace_sha256"]
    ):
        raise ValueError("invalid ticket")
    if not isinstance(value["attempt_token"], str) or not re.fullmatch(
        r"[0-9a-f]{32}", value["attempt_token"]
    ):
        raise ValueError("invalid ticket")
    return EvaluationTicket(**value)


def _remote_ticket_record(ticket: EvaluationTicket) -> dict:
    # The v1 wire format has no mutation error input. Only the coordinator's
    # own worker has the original error needed to evaluate a local-only job.
    if not isinstance(ticket, EvaluationTicket) or ticket.local_only is not False:
        raise ValueError("invalid ticket")
    record = {key: getattr(ticket, key) for key in _TICKET_FIELDS}
    _ticket(record)
    return record


def _result_record(result: EvaluationResult) -> dict:
    if not isinstance(result, EvaluationResult):
        raise ValueError("invalid result")
    record = result.to_dict()
    del record["accounting"]
    return record


def _parse_result(value: object) -> EvaluationResult:
    if not isinstance(value, dict) or set(value) != _RESULT_FIELDS:
        raise ValueError("invalid result")
    stages = value["stages"]
    if not isinstance(stages, list) or any(
        not isinstance(stage, dict) or set(stage) != _STAGE_FIELDS for stage in stages
    ):
        raise ValueError("invalid result")
    fields = dict(value)
    fields["stages"] = [EvaluationStageResult(**stage) for stage in stages]
    result = EvaluationResult(**fields)
    # Reject coercions and noncanonical result representations.
    if _canonical(_result_record(result)) != _canonical(value):
        raise ValueError("invalid result")
    return result


def _request_workspace_record(workspace: CandidateWorkspace) -> dict:
    record = workspace.to_dict()
    for item in record.get("static_files", ()):
        if "source_copy_path" in item:
            raise ValueError("source-backed static files are not portable")
        source = item.get("source_path")
        # The ticket covers the original label, so reject rather than rewrite it.
        if source is not None and (
            source.startswith("~") or normalize_candidate_path(source) != source
        ):
            raise ValueError("nonportable static file source path")
    return record


def encode_request(ticket: EvaluationTicket, workspace: CandidateWorkspace) -> bytes:
    try:
        identity = _remote_ticket_record(ticket)
        record = _request_workspace_record(workspace)
        if workspace_digest(workspace) != ticket.workspace_sha256:
            raise ValueError()
        return _dump({"schema": REQUEST_SCHEMA, "ticket": identity,
                      "workspace": record})
    except (ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        raise ValueError("invalid request") from None


def decode_request(data: bytes) -> tuple[EvaluationTicket, CandidateWorkspace]:
    try:
        obj = _load(data)
        if set(obj) != {"schema", "ticket", "workspace"} or obj["schema"] != REQUEST_SCHEMA:
            raise ValueError()
        ticket = _ticket(obj["ticket"])
        workspace = CandidateWorkspace.from_dict(obj["workspace"])
        if _request_workspace_record(workspace) != obj["workspace"] or workspace_digest(workspace) != ticket.workspace_sha256:
            raise ValueError()
        return ticket, workspace
    except (ValueError, TypeError, KeyError, UnicodeError, OverflowError, RecursionError):
        raise ValueError("invalid request") from None


def encode_result(receipt: EvaluationReceipt) -> bytes:
    try:
        if not isinstance(receipt, EvaluationReceipt):
            raise ValueError()
        ticket = {key: getattr(receipt, key) for key in _TICKET_FIELDS}
        _ticket(ticket)
        if (not isinstance(receipt.worker_id, str) or
                not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,191}", receipt.worker_id) or
                redact_sensitive_text(receipt.worker_id) != receipt.worker_id):
            raise ValueError()
        if receipt.status == "evaluated" and receipt.error_type is None:
            result = _result_record(receipt.result)
            _parse_result(result)
        elif (receipt.status == "failed" and receipt.result is None and
              (receipt.error_type is None or (isinstance(receipt.error_type, str) and
               re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,191}", receipt.error_type) and
               redact_sensitive_text(receipt.error_type) == receipt.error_type))):
            result = None
        else:
            raise ValueError()
        return _dump({"schema": RESULT_SCHEMA, "ticket": ticket,
                      "status": receipt.status, "worker_id": receipt.worker_id,
                      "error_type": receipt.error_type, "result": result,
                      "result_sha256": hashlib.sha256(_canonical(result)).hexdigest()})
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError, OverflowError, RecursionError):
        raise ValueError("invalid result message") from None


def decode_result(data: bytes, expected_ticket: EvaluationTicket) -> EvaluationReceipt:
    try:
        expected = _remote_ticket_record(expected_ticket)
        obj = _load(data)
        if (set(obj) != {"schema", "ticket", "status", "worker_id", "error_type", "result", "result_sha256"}
                or obj["schema"] != RESULT_SCHEMA or _ticket(obj["ticket"]) != expected_ticket
                or obj["result_sha256"] != hashlib.sha256(_canonical(obj["result"])).hexdigest()):
            raise ValueError()
        result = _parse_result(obj["result"]) if obj["result"] is not None else None
        receipt = EvaluationReceipt(**expected, status=obj["status"],
                                    worker_id=obj["worker_id"], result=result,
                                    error_type=obj["error_type"])
        # Validate all status/field combinations with the same encoder contract.
        encode_result(receipt)
        return receipt
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError, OverflowError, RecursionError):
        raise ValueError("invalid result message") from None


def _credential_env_name(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", value):
        raise ValueError("credential environment variable name is invalid")
    return value


def _is_bearer_token(value: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", value) is not None


class _DeadlineSocket(socket.socket):
    """Apply one deadline even when a buffered HTTP read needs several receives."""

    deadline: float | None = None

    def remaining(self) -> float:
        assert self.deadline is not None
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError()
        return remaining

    def recv_into(self, *args, **kwargs):
        # SocketIO (used by socket.makefile) calls recv_into for each refill.
        if self.deadline is not None:
            self.settimeout(self.remaining())
        return super().recv_into(*args, **kwargs)

    def sendall(self, *args, **kwargs):
        if self.deadline is not None:
            self.settimeout(self.remaining())
        return super().sendall(*args, **kwargs)


class _LoopbackConnection(http.client.HTTPConnection):
    def connect(self) -> None:
        deadline = monotonic() + self.timeout
        # Avoid a resolver wait or a non-loopback mapping for localhost.
        hosts = ("127.0.0.1", "::1") if self.host == "localhost" else (self.host,)
        for host in hosts:
            family = socket.AF_INET6 if host == "::1" else socket.AF_INET
            sock = _DeadlineSocket(family)
            sock.deadline = deadline
            try:
                sock.settimeout(sock.remaining())
                sock.connect((host, self.port))
            except OSError:
                sock.close()
                if host == hosts[-1]:
                    raise
            else:
                self.sock = sock
                return


class _EvaluationHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    request_timeout: float

    def get_request(self):
        sock, address = super().get_request()
        connection = _DeadlineSocket(fileno=sock.detach())
        connection.deadline = monotonic() + self.request_timeout
        return connection, address


class EvaluationHTTPServer:
    """Context-managed authenticated HTTP endpoint for offline worker tests."""

    def __init__(self, address, evaluate, *, worker_id: str, credential_env_var: str,
                 timeout_sec: float = 5.0):
        host, port = address
        if host not in ("127.0.0.1", "localhost"):
            raise ValueError("server requires an IPv4 loopback address")
        if not callable(evaluate):
            raise ValueError("evaluate must be callable")
        if (not isinstance(worker_id, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,191}", worker_id
        ) or redact_sensitive_text(worker_id) != worker_id):
            raise ValueError("worker_id is invalid")
        if (not isinstance(timeout_sec, (int, float)) or isinstance(timeout_sec, bool)
                or not 0 < timeout_sec <= 300):
            raise ValueError("timeout_sec must be between 0 and 300")
        self.credential_env_var = _credential_env_name(credential_env_var)
        self.evaluate = evaluate
        self.worker_id = worker_id
        self.timeout_sec = float(timeout_sec)
        self._dispatch_lock = Lock()
        self._closed = False
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _format, *_args):
                # Default HTTP logging can include request targets and headers.
                return

            def _reply(self, status: int, body: bytes):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                if self.path != "/evaluate":
                    self._reply(404, b'{"error":"not found"}')
                    return
                credential = os.environ.get(owner.credential_env_var, "")
                credentials = self.headers.get_all("Authorization", [])
                authorization = credentials[0] if len(credentials) == 1 else ""
                supplied = authorization[7:] if authorization.startswith("Bearer ") else ""
                if not _is_bearer_token(credential):
                    self._reply(503, b'{"error":"service unavailable"}')
                    return
                if not _is_bearer_token(supplied) or not hmac.compare_digest(supplied, credential):
                    self._reply(401, b'{"error":"unauthorized"}')
                    return
                lengths = self.headers.get_all("Content-Length", [])
                length = lengths[0] if len(lengths) == 1 else None
                if ("Transfer-Encoding" in self.headers or length is None
                        or len(length) > 8 or not length.isascii()
                        or not length.isdecimal() or int(length) > MAX_MESSAGE_BYTES):
                    self._reply(413, b'{"error":"invalid request"}')
                    return
                try:
                    payload = self.rfile.read(int(length))
                    self.connection.remaining()
                    self.connection.deadline = None
                    self.connection.settimeout(owner.timeout_sec)
                    if len(payload) != int(length):
                        raise ValueError()
                    ticket, workspace = decode_request(payload)
                    # Admit only fully decoded requests. Already admitted callbacks
                    # can finish without blocking shutdown or other evaluations.
                    with owner._dispatch_lock:
                        closed = owner._closed
                    if closed:
                        self._reply(503, b'{"error":"service unavailable"}')
                        return
                    try:
                        result = owner.evaluate(workspace, None)
                        if not isinstance(result, EvaluationResult):
                            raise TypeError()
                        receipt = EvaluationReceipt(
                            ticket.sequence, ticket.candidate_id, ticket.workspace_sha256,
                            ticket.attempt_token, "evaluated", owner.worker_id, result,
                        )
                    except Exception as exc:
                        receipt = EvaluationReceipt(
                            ticket.sequence, ticket.candidate_id, ticket.workspace_sha256,
                            ticket.attempt_token, "failed", owner.worker_id, None,
                            type(exc).__name__,
                        )
                    self._reply(200, encode_result(receipt))
                except (ValueError, TypeError, OSError, socket.timeout, OverflowError, RecursionError):
                    try:
                        self._reply(400, b'{"error":"invalid request"}')
                    except OSError:
                        pass

        self._server = _EvaluationHTTPServer(("127.0.0.1", port), Handler)
        self._server.request_timeout = self.timeout_sec
        self._thread: Thread | None = None

    @property
    def server_address(self):
        return self._server.server_address

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}/evaluate"

    @property
    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def __enter__(self):
        if self._closed:
            raise RuntimeError("server already closed")
        if self._thread is not None:
            raise RuntimeError("server already started")
        self._thread = Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        with self._dispatch_lock:
            self._closed = True
        if self._thread is not None:
            self._server.shutdown()
            self._server.server_close()
            self._thread.join(timeout=self.timeout_sec + 1)
            self._thread = None
        else:
            self._server.server_close()

    def __exit__(self, *_exc) -> None:
        self.close()


def evaluate_over_http(url: str, ticket: EvaluationTicket, workspace: CandidateWorkspace, *,
                       credential_env_var: str, timeout_sec: float = 5.0) -> EvaluationReceipt:
    """Send one authenticated local evaluation and validate its receipt."""
    name = _credential_env_name(credential_env_var)
    credential = os.environ.get(name, "")
    if not _is_bearer_token(credential):
        raise RuntimeError("credential is unavailable")
    if (not isinstance(timeout_sec, (int, float)) or isinstance(timeout_sec, bool)
            or not 0 < timeout_sec <= 300):
        raise ValueError("timeout_sec must be between 0 and 300")
    try:
        parsed = urlsplit(url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError()
        if parsed.username is not None or parsed.password is not None or parsed.port is None:
            raise ValueError()
        payload = encode_request(ticket, workspace)
        connection = _LoopbackConnection(parsed.hostname, parsed.port, timeout=timeout_sec)
        try:
            connection.request("POST", parsed.path or "/evaluate", body=payload, headers={
                "Authorization": f"Bearer {credential}",
                "Content-Type": "application/json",
                "Content-Length": str(len(payload)),
                "Connection": "close",
            })
            # HTTPConnection can detach its socket on a Connection: close reply.
            sock = connection.sock
            with connection.getresponse() as response:
                lengths = response.headers.get_all("Content-Length", [])
                if lengths:
                    length = lengths[0].strip()
                    if (len(lengths) != 1 or "Transfer-Encoding" in response.headers
                            or not length.isascii() or not length.isdecimal()
                            or response.length is None or response.length > MAX_MESSAGE_BYTES):
                        raise ValueError("invalid result message")
                    # With a bounded Content-Length, read() raises IncompleteRead
                    # at premature EOF. read(n) would return a short body instead.
                    body = response.read()
                else:
                    body = response.read(MAX_MESSAGE_BYTES + 1)
                sock.remaining()
            if len(body) > MAX_MESSAGE_BYTES:
                raise ValueError("invalid result message")
            if response.status != 200:
                raise RuntimeError("remote evaluation request failed")
            return decode_result(body, ticket)
        finally:
            connection.close()
    except (OSError, http.client.HTTPException, socket.timeout):
        raise RuntimeError("remote evaluation transport failed") from None
