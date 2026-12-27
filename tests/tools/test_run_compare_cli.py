import json
import socket
import subprocess

from click.testing import CliRunner
import pytest

from libreevolve.cli import cli
from libreevolve.core.database import _validator_execution_policy
from libreevolve.core.evaluator import _validator_boundary_metadata


def make_run(path, *, validator='a', limit=5, optional=True):
    path.mkdir()
    rows = [
        {'id': 'one', 'parent_id': None, 'lineage': [], 'generation': 0,
         'code': 'raise RuntimeError("must not execute")', 'fitness': 0.3,
         'metrics': {'score': 0.3}, 'evaluation': {'is_valid': True},
         'metadata': {'archive_admission': {'admitted': True}}},
        {'id': 'two', 'parent_id': None, 'lineage': [], 'generation': 1,
         'code': '', 'fitness': 0.1, 'metrics': {'score': 0.1},
         'evaluation': {'is_valid': False},
         'metadata': {'archive_admission': {'admitted': False}}},
    ]
    for row in rows:
        row['evaluation']['metadata'] = {'validator_boundary': _validator_boundary_metadata()}
    (path / 'history.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
    manifest = {'policies': {'validator_execution': _validator_execution_policy('host')},
                'config': {'seed': 1}, 'problem': {'evaluator_sources': [{'sha256': validator}],
                'objective_schema': {'metrics': [{'name': 'score', 'direction': 'maximize'}]}},
                'runtime': {'status': 'completed', 'stop_reason': 'done',
                            'limits': {'max_evaluations': limit},
                            'consumed': {'evaluations': 2, 'llm_calls': 0}}}
    if not optional:
        manifest = {}
        for row in rows:
            row.pop('evaluation'); row.pop('metadata'); row.pop('metrics')
        (path / 'history.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
    (path / 'manifest.json').write_text(json.dumps(manifest))
    return path


def invoke(*args):
    return CliRunner().invoke(cli, ['compare', *map(str, args)])


def test_compare_matching_offline_and_read_only(tmp_path, monkeypatch):
    a, b = make_run(tmp_path / 'a'), make_run(tmp_path / 'b')
    before = {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    def forbidden(*args, **kwargs):
        raise AssertionError('unexpected external execution')
    monkeypatch.setattr(socket, 'socket', forbidden)
    monkeypatch.setattr(subprocess, 'Popen', forbidden)
    result = invoke('--json', a, b)
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data['warnings'] == []
    run = data['runs'][0]
    assert run['best_fitness'] == 0.3 and run['metrics'] == {'score': 0.3}
    assert run['valid_rate'] == {'numerator': 1, 'denominator': 2, 'rate': 0.5}
    assert run['admitted_rate'] == {'numerator': 1, 'denominator': 2, 'rate': 0.5}
    assert run['budget_consumed']['llm_calls'] == 0
    assert invoke('--json', a, b).output == result.output
    markdown = invoke(a, b)
    assert markdown.exit_code == 0 and '| Run |' in markdown.output and '1/2' in markdown.output
    assert before == {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}


def test_drift_and_missing(tmp_path):
    a = make_run(tmp_path / 'a')
    b = make_run(tmp_path / 'b', validator='b', limit=10)
    data = json.loads(invoke('--json', a, b).output)
    assert any('evaluator' in w for w in data['warnings'])
    assert any('budget' in w for w in data['warnings'])
    c = make_run(tmp_path / 'c', optional=False)
    data = json.loads(invoke('--json', a, c).output)
    assert data['runs'][1]['valid_rate'] is None
    assert data['runs'][1]['admitted_rate'] is None
    assert data['runs'][1]['budget_consumed'] is None
    assert any('unknown' in w for w in data['warnings'])


def test_invalid_input(tmp_path):
    a, b = make_run(tmp_path / 'a'), make_run(tmp_path / 'b')
    (b / 'history.jsonl').write_text('{bad')
    result = invoke('--json', a, b)
    assert result.exit_code != 0 and 'Malformed history' in result.output
    assert invoke(a).exit_code != 0


def test_metric_and_configuration_drift(tmp_path):
    a, b = make_run(tmp_path / 'a'), make_run(tmp_path / 'b')
    path = b / 'manifest.json'
    manifest = json.loads(path.read_text())
    manifest['problem']['objective_schema']['metrics'][0]['direction'] = 'minimize'
    manifest['config']['seed'] = 2
    path.write_text(json.dumps(manifest))
    result = invoke('--json', a, b)
    assert result.exit_code == 0, result.output
    warnings = json.loads(result.output)['warnings']
    assert any('metric definitions' in warning for warning in warnings)
    assert any('configuration' in warning for warning in warnings)


def test_incomplete_rate_and_invalid_budget(tmp_path):
    a, b = make_run(tmp_path / 'a'), make_run(tmp_path / 'b')
    path = b / 'history.jsonl'
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    del rows[1]['evaluation']['is_valid']
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
    result = invoke('--json', a, b)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)['runs'][1]['valid_rate'] is None
    path = b / 'manifest.json'
    manifest = json.loads(path.read_text())
    manifest['runtime']['consumed']['evaluations'] = -1
    path.write_text(json.dumps(manifest))
    assert invoke(a, b).exit_code != 0
