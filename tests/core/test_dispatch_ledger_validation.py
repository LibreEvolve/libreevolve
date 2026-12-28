"""Restore validates the ledger against the dispatcher's own accounting rules."""

from copy import deepcopy
import threading

import pytest

from libreevolve.core.async_coordinator import EvaluationJob
from libreevolve.core.async_evaluation_dispatch import (
    ControllerEvaluationDispatcher,
    DispatchStateError,
    validate_dispatch_ledger,
)
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import EvaluationResult


def evaluate(workspace, diff_error):
    return EvaluationResult(fitness=1.0, metrics={}, is_valid=True)


def dispatcher(restore_state=None, evaluate_fn=evaluate):
    return ControllerEvaluationDispatcher(
        evaluate_fn, worker_count=1, queue_capacity=2, restore_state=restore_state
    )


def submit(instance, name):
    return instance.submit(EvaluationJob(name, CandidateWorkspace.from_code('x = 1\n')))


def success_state():
    instance = dispatcher()
    submit(instance, 'success')
    assert len(instance.collect(wait=True)) == 1
    instance.close()
    return instance.dispatch_state()


def cancellation_state():
    started = threading.Event()
    release = threading.Event()

    def blocked(workspace, diff_error):
        started.set()
        assert release.wait(10)
        return evaluate(workspace, diff_error)

    instance = dispatcher(evaluate_fn=blocked)
    try:
        first = submit(instance, 'running')
        assert started.wait(10)
        second = submit(instance, 'queued')
        assert instance.cancel(first.sequence)
        assert instance.cancel(second.sequence)
        assert len(instance.collect(wait=True)) == 2
    finally:
        release.set()
        instance.close()
    return instance.dispatch_state()


@pytest.fixture
def states():
    return success_state(), cancellation_state()


@pytest.mark.parametrize(('source', 'field', 'value'), [
    (0, 'accounted', 2),
    (0, 'accounted', True),
    (0, 'exactly_once', False),
    (0, 'exactly_once', 1),
    (0, 'segments', True),
    (0, 'segments', 0),
    (0, 'started', 2),
    (0, 'started', True),
    (0, 'uncertain_evaluations_charged', 1),
    (1, 'started', 0),
    (1, 'started', 2),
    (1, 'uncertain_evaluations_charged', 2),
    (1, 'not_started', 0),
])
def test_changed_ledger_field_is_rejected(states, source, field, value):
    state = deepcopy(states[source])
    state['ledger'][field] = value
    assert not validate_dispatch_ledger(state['ledger'])['ok']
    with pytest.raises(DispatchStateError):
        dispatcher(restore_state=state)


def test_forged_success_and_boolean_disposition_are_rejected(states):
    state = deepcopy(states[0])
    state['ledger']['dispositions']['released:evaluated'] = 2
    assert state['ledger']['exactly_once'] is True
    assert not validate_dispatch_ledger(state['ledger'])['ok']
    with pytest.raises(DispatchStateError):
        dispatcher(restore_state=state)
    state = deepcopy(states[0])
    state['ledger']['dispositions']['released:evaluated'] = True
    assert not validate_dispatch_ledger(state['ledger'])['ok']
    with pytest.raises(DispatchStateError):
        dispatcher(restore_state=state)


def test_charged_timeout_does_not_require_started(states):
    # A status-charged attempt can be recorded without a started flag by _record.
    state = deepcopy(states[0])
    state['ledger']['started'] = 0
    dispositions = state['ledger']['dispositions']
    dispositions['released:evaluated'] = 0
    dispositions['released:timed_out'] = 1
    assert validate_dispatch_ledger(state['ledger'])['ok']
    restored = dispatcher(restore_state=state)
    restored.close()
    assert validate_dispatch_ledger(restored.ledger())['ok']


@pytest.mark.parametrize('disposition', ['released', 'settled_at_close'])
@pytest.mark.parametrize('status', ['evaluated', 'failed'])
def test_completed_receipt_requires_a_start(states, disposition, status):
    state = deepcopy(states[0])
    dispositions = state['ledger']['dispositions']
    dispositions['released:evaluated'] = 0
    dispositions[f'{disposition}:{status}'] = 1
    assert validate_dispatch_ledger(state['ledger'])['ok']
    state['ledger']['started'] = 0
    assert 'started_does_not_reconcile' in validate_dispatch_ledger(state['ledger'])['issues']
    with pytest.raises(DispatchStateError, match='started_does_not_reconcile'):
        dispatcher(restore_state=state)


@pytest.mark.parametrize('value', [True, 0, -1, 1.0])
def test_invalid_state_segment_is_rejected(states, value):
    state = deepcopy(states[0])
    state['segments'] = value
    with pytest.raises(DispatchStateError):
        dispatcher(restore_state=state)


def test_clean_close_cancellation_and_multi_segment_restore(states):
    empty = dispatcher()
    empty.close()
    for state in (empty.dispatch_state(), *states):
        assert validate_dispatch_ledger(state['ledger'])['ok']
        restored = dispatcher(restore_state=state)
        restored.close()
        assert restored.dispatch_state()['segments'] == 2
        assert validate_dispatch_ledger(restored.ledger())['ok']

    second = dispatcher(restore_state=states[0])
    submit(second, 'second')
    assert len(second.collect(wait=True)) == 1
    second.close()
    state = second.dispatch_state()
    assert state['segments'] == state['ledger']['segments'] == 2
    assert state['ledger']['dispatched'] == 2
    third = dispatcher(restore_state=state)
    third.close()
    assert third.dispatch_state()['segments'] == 3
    broken = deepcopy(state)
    broken['ledger']['segments'] = 1
    with pytest.raises(DispatchStateError):
        dispatcher(restore_state=broken)
