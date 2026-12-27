import asyncio

import pytest

from libreevolve.core.candidate import CandidateWorkspace, apply_workspace_mutation
from libreevolve.core.consistency_check import (
    ConsistencyDiagnostic,
    ConsistencyReport,
    check_workspace_consistency,
)
from libreevolve.core.self_repair import repair_mutation


def test_scripted_edit_and_syntax_failures_then_success():
    parent = CandidateWorkspace.from_code('value = 1\n')
    seen = []
    replies = iter(['value = (\n', 'value = 2\n'])

    def call(diagnostic):
        seen.append(diagnostic)
        return next(replies)

    result = repair_mutation(
        parent, 'search_not_found', max_attempts=2, remaining_allowance=2,
        call=call,
        apply=lambda workspace, response: apply_workspace_mutation(
            workspace, response, mutation_mode='full'
        ),
        validate=check_workspace_consistency,
    )
    assert result.workspace.code == 'value = 2\n'
    assert result.attempts == 2
    assert result.failure is None
    assert seen[0] == 'search_not_found'
    assert 'syntax_error' in seen[1]
    assert parent.code == 'value = 1\n'


def test_each_response_uses_original_parent_and_invalid_attempts_stop():
    parent = CandidateWorkspace.from_code('x = 1\n')
    seen = []

    def apply(workspace, response):
        seen.append(workspace.code)
        workspace.files['main.py'] = 'changed\n'
        return workspace, 'search_not_found'

    result = repair_mutation(parent, 'no_diff_blocks', max_attempts=2,
                             remaining_allowance=10, call=lambda _: 'invalid',
                             apply=apply, validate=lambda _: None)
    assert seen == ['x = 1\n', 'x = 1\n']
    assert parent.code == 'x = 1\n'
    assert result.workspace is None
    assert result.attempts == 2
    assert result.failure == 'search_not_found'


@pytest.mark.parametrize('limit,allowance', [(0, 2), (2, 0)])
def test_disabled_does_nothing(limit, allowance):
    def unexpected(*args):
        pytest.fail('callback called')

    result = repair_mutation(CandidateWorkspace.from_code('x=1'), 'search_not_found',
                             max_attempts=limit, remaining_allowance=allowance,
                             call=unexpected, apply=unexpected, validate=unexpected)
    assert result.attempts == 0
    assert result.failure == 'search_not_found'


@pytest.mark.parametrize('failure', [
    'novelty_rejected', 'copy_protection', 'untouched_file_violation',
    'syntax_error', 'search_not_found: private evaluator output',
    ConsistencyReport(status='failed', diagnostics=(
        ConsistencyDiagnostic('missing_relative_import', 'error', 'main.py', 1, 'private'),
    )),
    ConsistencyReport(status='skipped'),
])
def test_ineligible_failures_never_call(failure):
    def unexpected(*args):
        pytest.fail('callback called')

    result = repair_mutation(CandidateWorkspace.from_code('x=1'), failure,
                             max_attempts=2, remaining_allowance=2,
                             call=unexpected, apply=unexpected, validate=unexpected)
    assert result.attempts == 0
    assert result.failure == failure


def test_private_path_and_message_removed():
    failure = ConsistencyReport(status='failed', diagnostics=(
        ConsistencyDiagnostic('syntax_error', 'error', '/private/person/secret.py', 4,
                              'secret diagnostic at /private/person/secret.py'),
    ))
    seen = []
    repair_mutation(CandidateWorkspace.from_code('x=1'), failure, max_attempts=1,
                    remaining_allowance=1, call=lambda d: seen.append(d) or '',
                    apply=lambda w, r: (w, 'search_not_found'), validate=lambda _: None)
    assert seen == ['syntax_error at line 4']


@pytest.mark.parametrize('limit,allowance', [(-1, 1), (3, 1), (True, 1), (1, -1), (1, True)])
def test_invalid_limits_rejected(limit, allowance):
    with pytest.raises(ValueError):
        repair_mutation(CandidateWorkspace.from_code('x=1'), 'search_not_found',
                        max_attempts=limit, remaining_allowance=allowance,
                        call=lambda _: '', apply=lambda w, r: (w, None),
                        validate=lambda _: None)


@pytest.mark.parametrize('stage', ['call', 'apply', 'validate'])
def test_cancellation_propagates(stage):
    def cancel(*args):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        repair_mutation(CandidateWorkspace.from_code('x=1'), 'search_not_found',
                        max_attempts=2, remaining_allowance=2,
                        call=cancel if stage == 'call' else lambda _: '',
                        apply=cancel if stage == 'apply' else lambda w, r: (w, None),
                        validate=cancel if stage == 'validate' else lambda _: None)


def test_allowance_and_noncorrectable_retry_failure_stop():
    parent = CandidateWorkspace.from_code('x=1')
    calls = []
    result = repair_mutation(parent, 'search_not_found', max_attempts=2,
                             remaining_allowance=1, call=lambda d: calls.append(d) or '',
                             apply=lambda w, r: (w, 'search_not_found'),
                             validate=lambda _: None)
    assert result.attempts == len(calls) == 1

    calls.clear()
    result = repair_mutation(parent, 'search_not_found', max_attempts=2,
                             remaining_allowance=2, call=lambda d: calls.append(d) or '',
                             apply=lambda w, r: (w, 'untouched_file_violation'),
                             validate=lambda _: pytest.fail('validation called'))
    assert result.attempts == len(calls) == 1
    assert result.failure == 'untouched_file_violation'


def test_mixed_diagnostics_and_skipped_validation_do_not_retry_or_succeed():
    syntax = ConsistencyDiagnostic('syntax_error', 'error', 'main.py', 1, 'bad')
    other = ConsistencyDiagnostic('missing_workspace_module', 'error', 'main.py', 1, 'bad')
    for report in (ConsistencyReport(status='failed', diagnostics=(syntax, other)),
                   ConsistencyReport(status='skipped')):
        result = repair_mutation(CandidateWorkspace.from_code('x=1'), 'search_not_found',
                                 max_attempts=2, remaining_allowance=2,
                                 call=lambda _: '', apply=lambda w, r: (w, None),
                                 validate=lambda _: report)
        assert result.attempts == 1
        assert result.workspace is None
        assert result.failure == report
