"""Offline, bounded worker messages. Digests do not authenticate senders.

This module does not transport, execute, or deliver messages. Credentials belong
in a separately authenticated transport, never in these envelopes. Callers must
also avoid placing secrets in candidate files or evaluator output.
"""
from __future__ import annotations

import hashlib
import json
import re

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
