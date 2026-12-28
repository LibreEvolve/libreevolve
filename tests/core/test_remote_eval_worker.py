"""Offline worker-message contract tests with fictional data."""
import base64
import hashlib
import json
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from libreevolve.core.async_coordinator import (
    BoundedEvaluationCoordinator, EvaluationJob, EvaluationReceipt, EvaluationTicket,
    workspace_digest,
)
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import CascadeEvaluator, EvaluationResult, EvaluationStageResult
from libreevolve.problems.loader import load_problem
from libreevolve.core.remote_worker import (
    MAX_MESSAGE_BYTES, decode_request, decode_result, encode_request, encode_result,
)


def fixture():
    ws = CandidateWorkspace.from_code('x = 1\n')
    ticket = EvaluationTicket(0, 'fictional-1', workspace_digest(ws), 'a' * 32)
    result = EvaluationResult(0.7, {'score': 0.7}, True,
                              stages=[EvaluationStageResult('check', True, score=0.7)])
    receipt = EvaluationReceipt(0, ticket.candidate_id, ticket.workspace_sha256,
                                ticket.attempt_token, 'evaluated', 'worker-1', result)
    return ws, ticket, receipt


def wire_ticket_record(ticket):
    return dict(sequence=ticket.sequence, candidate_id=ticket.candidate_id,
                workspace_sha256=ticket.workspace_sha256, attempt_token=ticket.attempt_token)


def pack(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


def test_round_trip_and_coordinator_owns_duplicates():
    ws, _, _ = fixture()
    started, release = threading.Event(), threading.Event()
    def evaluate(workspace, diff_error):
        started.set()
        assert release.wait(5)
        return EvaluationResult(0.1, {}, True)
    coord = BoundedEvaluationCoordinator(evaluate, worker_count=1, queue_capacity=1)
    try:
        ticket = coord.submit(EvaluationJob('fictional-1', ws))
        assert started.wait(5)
        received_ticket, received_ws = decode_request(encode_request(ticket, ws))
        assert received_ticket == ticket and received_ws.to_dict() == ws.to_dict()
        result = EvaluationResult(0.7, {'score': 0.7}, True)
        receipt = EvaluationReceipt(ticket.sequence, ticket.candidate_id, ticket.workspace_sha256,
                                    ticket.attempt_token, 'evaluated', 'worker-1', result)
        wire = encode_result(receipt)
        decoded = decode_result(wire, ticket)
        assert decoded.result.to_dict() == result.to_dict()
        assert coord.deliver(decoded).accepted
        assert coord.deliver(decode_result(wire, ticket)).reason == 'duplicate_receipt'
    finally:
        release.set()
        coord.close()
    assert coord.collect()[0].result.fitness == 0.7


@pytest.mark.parametrize('diff_error', ['SEARCH block did not match', False])
def test_failed_mutation_stays_local(diff_error):
    ws, _, receipt = fixture()
    examples = Path(__file__).resolve().parents[2] / 'libreevolve/problems/examples'
    cascade = CascadeEvaluator(load_problem(examples / 'hello_world'))
    expected = cascade.evaluate(ws, diff_error)
    started, release = threading.Event(), threading.Event()

    def evaluate(workspace, error):
        started.set()
        assert release.wait(5)
        return cascade.evaluate(workspace, error)

    coord = BoundedEvaluationCoordinator(evaluate, worker_count=1, queue_capacity=1)
    try:
        ticket = coord.submit(EvaluationJob(receipt.candidate_id, ws, diff_error))
        assert started.wait(5)
        with pytest.raises(ValueError, match='^invalid request$'):
            encode_request(ticket, ws)

        # Even a peer that reconstructs the four wire fields cannot win the race.
        wire_ticket = EvaluationTicket(**wire_ticket_record(ticket))
        wire = encode_result(replace(receipt, attempt_token=ticket.attempt_token))
        with pytest.raises(ValueError, match='^invalid result message$'):
            decode_result(wire, ticket)
        decoded = decode_result(wire, wire_ticket)
        assert coord.deliver(decoded).reason == 'local_only'
    finally:
        release.set()
        coord.close()
    completed, = coord.collect()
    assert completed.status == 'evaluated'
    assert not completed.result.is_valid
    assert completed.result.error == expected.error
    assert completed.result.fitness == expected.fitness
    assert completed.result.stages[0].name == 'diff'


def test_failed_round_trip():
    _, ticket, receipt = fixture()
    receipt = replace(receipt, status='failed', result=None, error_type='ValueError')
    assert decode_result(encode_result(receipt), ticket) == receipt


def test_request_rejects_corruption_and_duplicates():
    ws, ticket, _ = fixture()
    data = json.loads(encode_request(ticket, ws))
    assert data['ticket'] == wire_ticket_record(ticket)
    data['workspace']['files']['main.py'] = 'altered'
    with pytest.raises(ValueError): decode_request(pack(data))
    with pytest.raises(ValueError): encode_request(ticket, CandidateWorkspace.from_code('different'))
    with pytest.raises(ValueError): decode_request(b'{"schema":1,"schema":1}')
    with pytest.raises(ValueError): decode_request(b' ' * (MAX_MESSAGE_BYTES + 1))
    with pytest.raises(ValueError): decode_request(b'\xff')


@pytest.mark.parametrize('embedded', [False, True])
@pytest.mark.parametrize('operation', ['encode', 'decode'])
def test_request_rejects_source_copy_without_leaking_path(tmp_path, embedded, operation):
    payload = b'\xff\x00external fixture'
    source = tmp_path / 'private-fixture.bin'
    source.write_bytes(payload)
    record = {'path': 'fixtures/input.bin', 'kind': 'binary',
              'sha256': hashlib.sha256(payload).hexdigest(), 'bytes': len(payload),
              'source_copy_path': str(source)}
    if embedded:
        record['content_b64'] = base64.b64encode(payload).decode('ascii')
    ws = CandidateWorkspace(files={'main.py': 'x = 1\n'}, static_files=[record])
    ws.materialize(tmp_path / 'local')
    assert (tmp_path / 'local/fixtures/input.bin').read_bytes() == payload
    ticket = EvaluationTicket(0, 'fictional-1', workspace_digest(ws), 'a' * 32)
    wire = pack({'schema': 'libreevolve.remote_evaluation_request.v1',
                 'ticket': wire_ticket_record(ticket), 'workspace': ws.to_dict()})
    source.unlink()
    with pytest.raises(ValueError, match='^invalid request$') as exc:
        if operation == 'encode':
            encode_request(ticket, ws)
        else:
            decode_request(wire)
    assert str(source) not in str(exc.value)


def static_workspace(source_path, embedded):
    payload = b'fixture'
    record = {'path': 'fixtures/input.bin', 'kind': 'binary',
              'sha256': hashlib.sha256(payload).hexdigest(), 'bytes': len(payload),
              'source_path': source_path}
    if embedded:
        record['content_b64'] = base64.b64encode(payload).decode('ascii')
    ws = CandidateWorkspace(files={'main.py': 'x = 1\n'}, static_files=[record])
    return ws, EvaluationTicket(0, 'fictional-1', workspace_digest(ws), 'a' * 32)


@pytest.mark.parametrize('embedded', [False, True])
@pytest.mark.parametrize('operation', ['encode', 'decode'])
@pytest.mark.parametrize('source_path', [
    '/private-fixture/input.bin', r'C:\private-fixture\input.bin',
    r'\\example.invalid\private-fixture\input.bin', '../private-fixture/input.bin',
    '~/private-fixture/input.bin', 'file:///private-fixture/input.bin',
])
def test_request_rejects_local_source_path(source_path, embedded, operation):
    ws, ticket = static_workspace(source_path, embedded)
    wire = pack({'schema': 'libreevolve.remote_evaluation_request.v1',
                 'ticket': wire_ticket_record(ticket), 'workspace': ws.to_dict()})
    with pytest.raises(ValueError, match='^invalid request$'):
        if operation == 'encode':
            encode_request(ticket, ws)
        else:
            decode_request(wire)


@pytest.mark.parametrize('embedded', [False, True])
def test_request_preserves_relative_source_path(embedded):
    ws, ticket = static_workspace('assets/input.bin', embedded)
    received_ticket, received = decode_request(encode_request(ticket, ws))
    assert received_ticket == ticket
    assert received.to_dict() == ws.to_dict()


def test_request_round_trip_embedded_binary_materializes(tmp_path):
    payload = b'\xff\x00portable fixture'
    ws = CandidateWorkspace(files={'main.py': 'x = 1\n', 'fixtures/input.bin': payload})
    ticket = EvaluationTicket(0, 'fictional-1', workspace_digest(ws), 'a' * 32)
    received_ticket, received = decode_request(encode_request(ticket, ws))
    assert received_ticket == ticket
    received.materialize(tmp_path / 'worker')
    assert (tmp_path / 'worker/fixtures/input.bin').read_bytes() == payload


@pytest.mark.parametrize('field,value', [('sequence', 1), ('candidate_id', 'other'),
    ('workspace_sha256', 'f' * 64), ('attempt_token', 'b' * 32)])
def test_result_rejects_every_ticket_mismatch(field, value):
    _, ticket, receipt = fixture()
    with pytest.raises(ValueError): decode_result(encode_result(receipt), replace(ticket, **{field: value}))


def test_result_rejects_tampering_shape_and_nonfinite():
    _, ticket, receipt = fixture()
    obj = json.loads(encode_result(receipt))
    obj['result']['fitness'] = 0.9
    with pytest.raises(ValueError): decode_result(pack(obj), ticket)
    obj['result_sha256'] = hashlib.sha256(pack(obj['result'])).hexdigest()
    obj['result']['fitness'] = float('nan')
    with pytest.raises(ValueError): decode_result(pack(obj), ticket)
    obj = json.loads(encode_result(receipt))
    obj['result']['extra'] = 1
    obj['result_sha256'] = hashlib.sha256(pack(obj['result'])).hexdigest()
    with pytest.raises(ValueError): decode_result(pack(obj), ticket)
    with pytest.raises(ValueError): decode_result(b'{"x":1,"x":2}', ticket)
    with pytest.raises(ValueError): decode_result(b' ' * (MAX_MESSAGE_BYTES + 1), ticket)


def test_no_credentials_field_or_diagnostic_leak():
    ws, ticket, receipt = fixture()
    obj = json.loads(encode_request(ticket, ws))
    obj['authorization'] = 'Bearer fictional-credential'
    with pytest.raises(ValueError) as exc: decode_request(pack(obj))
    assert 'fictional-credential' not in str(exc.value)
    assert b'authorization' not in encode_request(ticket, ws)
    assert b'authorization' not in encode_result(receipt)


def test_rejects_bad_status_shapes_and_nested_duplicate_keys():
    _, ticket, receipt = fixture()
    for bad in (replace(receipt, status='failed'), replace(receipt, result=None),
                replace(receipt, error_type='Oops'), replace(receipt, worker_id='Bearer fictional')):
        with pytest.raises(ValueError):
            encode_result(bad)
    request = b'{"schema":"x","ticket":{"sequence":0,"sequence":1},"workspace":{}}'
    with pytest.raises(ValueError):
        decode_request(request)
    obj = json.loads(encode_result(receipt))
    obj['status'] = 'failed'
    with pytest.raises(ValueError):
        decode_result(pack(obj), ticket)
    obj = json.loads(encode_result(receipt))
    obj['result']['metrics']['score'] = 1e999
    with pytest.raises(ValueError):
        decode_result(pack(obj), ticket)


@pytest.mark.parametrize('operation', ['encode', 'decode'])
@pytest.mark.parametrize('field', ['worker_id', 'error_type'])
@pytest.mark.parametrize('label', [
    'ghp_' + 'a' * 20,
    'prefix.gho_' + 'b' * 20,
    'AKIA' + 'A' * 16,
])
def test_result_rejects_redactable_labels_on_encode_and_decode(operation, field, label):
    _, ticket, receipt = fixture()
    if field == 'error_type':
        receipt = replace(receipt, status='failed', result=None, error_type='ValueError')
        # Periods are not valid in error types; use an underscore separator.
        label = label.replace('.', '_')
    wire = json.loads(encode_result(receipt))
    wire[field] = label
    with pytest.raises(ValueError, match='^invalid result message$'):
        if operation == 'encode':
            encode_result(replace(receipt, **{field: label}))
        else:
            decode_result(pack(wire), ticket)
