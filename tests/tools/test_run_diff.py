import json

import pytest

from libreevolve.tools.run_diff import compare_runs


def _run(path, rows):
    path.mkdir()
    (path / 'history.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))
    return path


def _row(pid, parent, fitness, files, metrics):
    return {'id': pid, 'parent_id': parent, 'generation': 0 if parent is None else 1,
            'lineage': [] if parent is None else [parent], 'fitness': fitness,
            'files': files, 'primary_file': 'main.py', 'code': files['main.py'],
            'metrics': metrics}


def test_comparison_multifile_and_lineage(tmp_path):
    a = _run(tmp_path / 'a', [_row('a0', None, 1, {'main.py': 'x = 0\n'}, {}),
        _row('a1', 'a0', 2, {'main.py': 'def f():\n    return 1\n', 'old.txt': 'old\n'}, {'score': 1, 'only_a': 2})])
    b = _run(tmp_path / 'b', [_row('b0', None, 1, {'main.py': 'x = 0\n'}, {}),
        _row('b1', 'b0', 2, {'main.py': 'x = 1\n'}, {}),
        _row('b2', 'b1', 3, {'main.py': 'def f():\n    return 2\n', 'new.txt': 'new\n'}, {'score': 4, 'only_b': 3})])
    before = [(p / 'history.jsonl').read_bytes() for p in (a, b)]
    result = compare_runs(a, b)
    assert [f['path'] for f in result['files']] == ['main.py', 'new.txt', 'old.txt']
    assert [f['status'] for f in result['files']] == ['modified', 'added', 'removed']
    assert '-    return 1' in result['files'][0]['diff']
    assert result['files'][0]['ast']['changed'] is True
    assert result['metrics']['score'] == 3
    assert 'only_a' not in result['metrics'] and 'only_b' not in result['metrics']
    assert result['lineage']['a']['depth'] == 1 and result['lineage']['b']['depth'] == 2
    assert before == [(p / 'history.jsonl').read_bytes() for p in (a, b)]


def test_incomplete_ancestry_and_formatting(tmp_path):
    a = _run(tmp_path / 'a', [_row('a', 'missing', 1, {'main.py': 'x=1\n', 'raw.js': 'one\n'}, {})])
    b = _run(tmp_path / 'b', [_row('b', None, 1, {'main.py': 'x = 1\n', 'raw.js': 'two\n'}, {})])
    result = compare_runs(a, b)
    assert result['lineage']['a']['depth'] is None
    assert result['lineage']['a']['missing_parent'] == 'missing'
    assert result['files'][0]['ast']['changed'] is False
    assert result['files'][0]['diff']
    assert result['files'][1]['ast'] is None


def test_redaction_truncation_and_invalid_syntax(tmp_path):
    a = _run(tmp_path / 'a', [_row('a', None, 1, {'main.py': 'bad (\n'}, {})])
    b = _run(tmp_path / 'b', [_row('b', None, 1, {'main.py': 'password = "sensitive-value"\n\x1b[31m' + 'x' * 500}, {})])
    file = compare_runs(a, b, max_diff_chars=120)['files'][0]
    assert file['ast'] is None
    assert file['truncated'] is True and len(file['diff']) <= 120
    assert 'sensitive-value' not in file['diff'] and '\x1b' not in file['diff']
    with pytest.raises(ValueError):
        compare_runs(a, b, max_diff_chars=0)


def test_finite_metrics_and_legacy_code(tmp_path):
    left = _row('a', None, 1, {'main.py': 'x=1\n'}, {'score': -1e308, 'is_valid': True})
    right = _row('b', None, 1, {'main.py': 'x=2\n'}, {'score': 1e308, 'is_valid': False})
    for row in (left, right):
        del row['files']
        del row['primary_file']
    a = _run(tmp_path / 'a', [left])
    b = _run(tmp_path / 'b', [right])
    result = compare_runs(a, b)
    assert result['metrics'] == {}
    assert result['files'][0]['path'] == 'seed.py'
    assert result['files'][0]['ast']['changed'] is True


def test_untruncated_redaction_and_control_escaping(tmp_path):
    a = _run(tmp_path / 'a', [_row('a', None, 1, {'main.py': 'x = 1\n'}, {})])
    b = _run(tmp_path / 'b', [_row('b', None, 1, {'main.py': 'password = "sensitive-value"\n# \x1b'}, {})])
    diff = compare_runs(a, b)['files'][0]['diff']
    assert '[REDACTED]' in diff and 'sensitive-value' not in diff
    assert '\\u001b' in diff and '\x1b' not in diff
