import json

import pytest
import yaml

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.tools.benchmark_audit import audit_problem


def make_problem(root, validator=None):
    root.mkdir()
    (root / 'task_description.txt').write_text('A public task', encoding='utf-8')
    (root / 'metrics.yaml').write_text(yaml.safe_dump({'metrics': [
        {'name': 'score', 'direction': 'maximize', 'bounds': [0, 1]},
        {'name': 'other', 'direction': 'minimize', 'bounds': [0, 1]},
    ]}), encoding='utf-8')
    (root / 'validate.py').write_text(validator or '''def evaluate(code):
    return {'score': 0.5, 'other': 0.2, 'is_valid': 'broken' not in code}
''', encoding='utf-8')
    (root / 'initial_programs').mkdir()
    (root / 'initial_programs' / 'seed.py').write_text('x = 1\n', encoding='utf-8')
    (root / 'held_out').mkdir()
    (root / 'held_out' / 'private-case.json').write_text('private case data 12345', encoding='utf-8')
    return root


def negative():
    return CandidateWorkspace({'main.py': '# broken\nx = 0\n'}, 'main.py')


def statuses(report):
    return {item['check']: item['status'] for item in report['checks']}


def test_clean_and_stable(tmp_path):
    root = make_problem(tmp_path / 'task')
    a = audit_problem(root, negative_fixtures=[negative()])
    b = audit_problem(root, negative_fixtures=[negative()])
    assert a == b
    assert a['passed']
    assert all(value == 'passed' for value in statuses(a).values())
    text = json.dumps(a)
    assert 'private-case.json' not in text and 'x = 1' not in text


def test_missing_metric_and_accepted_negative(tmp_path):
    root = make_problem(tmp_path / 'task', "def evaluate(code):\n    return {'score': 0.5, 'is_valid': True}\n")
    report = audit_problem(root, negative_fixtures=[negative()])
    assert not report['passed']
    assert statuses(report)['seed_validity'] == 'failed'
    assert statuses(report)['negative_controls'] == 'failed'


@pytest.mark.parametrize('location', ['task_description.txt', 'context/info.txt'])
def test_holdout_filename_is_never_disclosed(tmp_path, location):
    root = make_problem(tmp_path / 'task')
    path = root / location
    path.parent.mkdir(exist_ok=True)
    path.write_text('Look at private-case.json', encoding='utf-8')
    report = audit_problem(root, negative_fixtures=[negative()])
    assert not report['passed']
    assert 'private-case.json' not in json.dumps(report)
    assert statuses(report)['problem_load'] == 'failed'


def test_skipped_negative_and_expected_invalid_seed(tmp_path):
    root = make_problem(tmp_path / 'task', "def evaluate(code):\n    return {'score': 0.5, 'other': 0.2, 'is_valid': False}\n")
    report = audit_problem(root, expected_seed_validity=[False])
    assert statuses(report)['seed_validity'] == 'passed'
    assert statuses(report)['negative_controls'] == 'skipped'
    assert not report['passed']


def test_replay_changes_and_validator_failure(tmp_path, monkeypatch):
    from libreevolve.core.evaluator import CascadeEvaluator, EvaluationResult
    root = make_problem(tmp_path / 'task')
    calls = iter([EvaluationResult(0.5, {'score': 0.5, 'other': 0.2}, True),
                  EvaluationResult(0.6, {'score': 0.6, 'other': 0.2}, True),
                  EvaluationResult(0.0, {}, False, error='timeout')])
    monkeypatch.setattr(CascadeEvaluator, 'evaluate', lambda *args, **kwargs: next(calls))
    report = audit_problem(root, negative_fixtures=[negative()])
    assert statuses(report)['replay'] == 'failed'
    assert statuses(report)['negative_controls'] == 'failed'


def test_accepted_control(tmp_path):
    root = make_problem(tmp_path / 'task', "def evaluate(code):\n    return {'score': 0.5, 'other': 0.2, 'is_valid': True}\n")
    report = audit_problem(root, negative_fixtures=[negative()])
    assert statuses(report)['negative_controls'] == 'failed'
    assert any(item['code'] == 'negative_accepted' for item in report['findings'])


def test_invalid_direction_prevents_evaluation(tmp_path, monkeypatch):
    from libreevolve.core.evaluator import CascadeEvaluator
    root = make_problem(tmp_path / 'task')
    (root / 'metrics.yaml').write_text('metrics:\n- name: score\n  direction: sideways\n', encoding='utf-8')
    monkeypatch.setattr(CascadeEvaluator, 'evaluate', lambda *args: pytest.fail('must not run'))
    report = audit_problem(root, negative_fixtures=[negative()])
    assert statuses(report)['problem_load'] == 'failed'
    assert statuses(report)['replay'] == 'skipped'


def test_nonfinite_output_is_not_a_valid_seed(tmp_path):
    root = make_problem(tmp_path / 'task', "def evaluate(code):\n    return {'score': float('nan'), 'other': 0.2, 'is_valid': True}\n")
    assert statuses(audit_problem(root))['seed_validity'] == 'failed'


def test_unexpected_invalid_seed(tmp_path):
    root = make_problem(tmp_path / 'task', "def evaluate(code):\n    return {'score': 0.5, 'other': 0.2, 'is_valid': False}\n")
    assert statuses(audit_problem(root))['seed_validity'] == 'failed'


def test_configured_training_input_applies_to_every_evaluation(tmp_path):
    root = make_problem(tmp_path / 'task', '''import sys

def evaluate(code):
    ok = sys.stdin.read() == 'ready\\n' and 'broken' not in code
    return {'score': 0.5, 'other': 0.2, 'is_valid': ok}
''')
    (root / 'config.yaml').write_text(yaml.safe_dump({'evaluator_stdin_text': 'ready\n'}), encoding='utf-8')
    assert audit_problem(root, negative_fixtures=[negative()])['passed']


def test_unreadable_config_does_not_use_default_evaluator(tmp_path, monkeypatch):
    from libreevolve.core.evaluator import CascadeEvaluator
    root = make_problem(tmp_path / 'task')
    (root / 'config.yaml').write_text('invalid: [', encoding='utf-8')
    monkeypatch.setattr(CascadeEvaluator, 'evaluate', lambda *args: pytest.fail('must not run'))
    report = audit_problem(root, negative_fixtures=[negative()])
    assert not report['passed']
    assert statuses(report)['seed_validity'] == 'failed'
    assert statuses(report)['negative_controls'] == 'skipped'
