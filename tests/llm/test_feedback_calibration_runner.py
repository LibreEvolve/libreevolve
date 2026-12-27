"""Offline tests of the feedback calibration runner."""
import hashlib
import json
import socket

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.llm.feedback_calibration import validate_feedback_calibration_report
from libreevolve.problems.loader import Problem
from libreevolve.tools.feedback_calibration_runner import CalibrationCase, run_feedback_calibration


class ScriptedLLM:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def generate(self, prompt, role='mutation'):
        self.calls.append((prompt, role))
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return reply, 0


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError('network disabled')
    monkeypatch.setattr(socket.socket, 'connect', blocked)
    monkeypatch.setattr(socket, 'create_connection', blocked)


@pytest.fixture
def cases(tmp_path):
    problem = Problem(name='fixture', task_description='task', metrics=[{'name': 'score', 'primary': True, 'bounds': [0, 1]}], primary_metric='score',
                      primary_bounds=(0, 1), validate_path=tmp_path / 'validate.py',
                      initial_programs=[], problem_dir=tmp_path)
    workspace = CandidateWorkspace(files={'main.py': 'pass'})
    return [CalibrationCase(task_id=task, seed=seed, problem=problem, workspace=workspace,
                            reference_score=score, reference_discard=discard, control=control,
                            grader={'name': 'quality', 'bounds': [0, 1]})
            for task in ('task-a', 'task-b')
            for seed, score, discard, control in ((0, 1.0, False, 'positive'),
                                                   (1, 0.0, True, 'negative'))]


def reply(score, discard=False, feedback='ok'):
    return json.dumps({'score': score, 'discard': discard, 'feedback': feedback})


def run(cases, backend, tmp_path):
    data = b'fixture\n'
    (tmp_path / 'evidence.json').write_bytes(data)
    artifact = {'kind': 'raw_records', 'path': 'evidence.json',
                'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data)}
    return run_feedback_calibration(cases, backend, report_id='calibration',
                                    artifacts=[artifact], artifact_root=tmp_path)


def test_positive_and_inverted_controls(cases, tmp_path):
    llm = ScriptedLLM([reply(1), reply(0, True)] * 2)
    result = run(cases, llm, tmp_path)
    assert validate_feedback_calibration_report(result.report).calibration_ready
    assert result.inventory['ok']
    assert result.statistics['aggregate']['mean_absolute_error'] == 0
    assert result.statistics['aggregate']['rank_agreement'] == 1
    assert result.statistics['aggregate']['discard_agreement'] == 1
    assert len(llm.calls) == 4
    assert all(role == 'feedback:quality' for _, role in llm.calls)
    inverted = run(cases, ScriptedLLM([reply(0, True), reply(1)] * 2), tmp_path)
    assert inverted.statistics['aggregate']['mean_absolute_error'] == 1
    assert inverted.statistics['aggregate']['rank_agreement'] == -1
    assert inverted.statistics['tasks']['task-a']['discard_agreement'] == 0


def test_failures_ties_redaction_and_inventory(cases, tmp_path):
    secret = 'sk-proj-' + 'x' * 40  # pragma: allowlist secret
    result = run(cases, ScriptedLLM([reply(.5, feedback=secret), reply(.5),
                                    '{bad json', json.dumps({'feedback': secret})]), tmp_path)
    assert len(result.report['excluded_records']) == 2
    assert result.statistics['tasks']['task-a']['rank_agreement'] is None
    assert result.statistics['tasks']['task-b']['mean_absolute_error'] is None
    assert secret not in repr(result)
    assert result.inventory['ok']
    from libreevolve.llm.feedback_calibration import feedback_calibration_artifact_inventory
    (tmp_path / 'evidence.json').write_bytes(b'changed')
    assert not feedback_calibration_artifact_inventory(result.report, tmp_path)['ok']


def test_validation_happens_before_backend(cases, tmp_path):
    from dataclasses import replace
    for altered in (replace(cases[0], reference_score=float('nan')),
                    replace(cases[0], reference_discard=None),
                    replace(cases[0], grader={'name': 'quality', 'bounds': [0, 10]}),
                    replace(cases[0], control='unknown')):
        llm = ScriptedLLM([])
        with pytest.raises(ValueError):
            run([altered, *cases[1:]], llm, tmp_path)
        assert llm.calls == []


def test_preflight_rejects_missing_and_tampered_artifacts(cases, tmp_path):
    artifact = {'kind': 'raw_records', 'path': 'evidence.json',
                'sha256': hashlib.sha256(b'original').hexdigest(), 'bytes': 8}
    llm = ScriptedLLM([])
    for contents in (None, b'tampered'):
        if contents is not None:
            (tmp_path / 'evidence.json').write_bytes(contents)
        with pytest.raises(ValueError):
            run_feedback_calibration(cases, llm, report_id='calibration',
                                     artifacts=[artifact], artifact_root=tmp_path)
        assert not llm.calls


def test_missing_controls_and_duplicate_cases_refused(cases, tmp_path):
    llm = ScriptedLLM([])
    for suite in (cases[:3], [*cases, cases[0]], cases[:2]):
        with pytest.raises(ValueError):
            run(suite, llm, tmp_path)
        assert not llm.calls


def test_partial_ties_kendall_tau_b():
    from libreevolve.tools.feedback_calibration_runner import _statistics
    rows = [('task', 'grader', 0, 0, False, False),
            ('task', 'grader', 0, 1, True, True),
            ('task', 'grader', 1, 1, True, False)]
    stats = _statistics(rows)
    assert stats['rank_agreement'] == pytest.approx(0.5)
    assert stats['discard_agreement'] == pytest.approx(2 / 3)
