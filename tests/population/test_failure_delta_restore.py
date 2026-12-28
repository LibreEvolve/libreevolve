import hashlib
import json

import pytest

from libreevolve.core.artifact_schema import ARTIFACT_SCHEMA_VERSION, FAILURE_RECORD_SCHEMA
from libreevolve.core.database import HistoryRestoreError, load_failure_history_records


def failure_row(program_id):
    mutation = 'bad mutation'
    return {
        'schema_version': ARTIFACT_SCHEMA_VERSION,
        'record_schema': FAILURE_RECORD_SCHEMA,
        'program_id': program_id,
        'parent_id': 'parent',
        'generation': 1,
        'score': None,
        'is_valid': False,
        'error': 'mutation_failed',
        'diff_error': 'no_diff_blocks',
        'changed_files': ['src/nested/main.py'],
        'file_deltas': [{'path': 'src/nested/main.py', 'change': 'modified'}],
        'mutation_text': mutation,
        'mutation_truncated': False,
        'mutation_sha256': hashlib.sha256(mutation.encode()).hexdigest(),
        'mutation_payload_type': 'str',
        'mutation_payload_text': True,
        'evaluation': {'is_valid': False, 'error': 'mutation_failed', 'stages': []},
        'repetition_count': 1,
    }


def write_rows(path, rows):
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')


@pytest.mark.parametrize('change', ['added', 'deleted', 'modified', 'seed'])
def test_restores_legal_changes_and_nested_paths(tmp_path, change):
    row = failure_row('p1')
    row['file_deltas'][0]['change'] = change
    path = tmp_path / 'failure_history.jsonl'
    write_rows(path, [row])
    assert load_failure_history_records(path)[0]['file_deltas'] == row['file_deltas']


@pytest.mark.parametrize('missing', [('file_deltas',), ('changed_files', 'file_deltas')])
def test_restores_older_rows_without_optional_deltas(tmp_path, missing):
    row = failure_row('p1')
    for key in missing:
        del row[key]
    path = tmp_path / 'failure_history.jsonl'
    write_rows(path, [row])
    assert load_failure_history_records(path)[0]['program_id'] == 'p1'


@pytest.mark.parametrize(
    ('field', 'value', 'diagnostic'),
    [
        ('changed_files', {}, 'changed_files must be a list'),
        ('changed_files', [None], 'path'),
        ('changed_files', [42], 'path'),
        ('changed_files', [[]], 'path'),
        ('changed_files', ['../escape.py'], 'path'),
        ('file_deltas', {}, 'file_deltas must be a list'),
        ('file_deltas', [None], 'file_deltas entries must be objects'),
        ('file_deltas', [{'path': None, 'change': 'added'}], 'path'),
        ('file_deltas', [{'path': {}, 'change': 'added'}], 'path'),
        ('file_deltas', [{'path': '/absolute.py', 'change': 'added'}], 'path'),
        ('file_deltas', [{'path': 'src/main.py', 'change': []}], 'file_deltas change'),
        ('file_deltas', [{'path': 'src/main.py', 'change': {}}], 'file_deltas change'),
        ('file_deltas', [{'path': 'src/main.py', 'change': 1}], 'file_deltas change'),
        ('file_deltas', [{'path': 'src/main.py', 'change': 'unknown'}], 'file_deltas change'),
    ],
)
def test_malformed_later_row_is_refused_without_rewriting(tmp_path, field, value, diagnostic):
    row = failure_row('p2')
    row[field] = value
    path = tmp_path / 'failure_history.jsonl'
    write_rows(path, [failure_row('p1'), row])
    original = path.read_bytes()
    with pytest.raises(HistoryRestoreError, match='failure_history.jsonl at line 2:.*' + diagnostic):
        load_failure_history_records(path)
    assert path.read_bytes() == original


def test_deltas_are_validated_without_changed_files(tmp_path):
    row = failure_row('p2')
    del row['changed_files']
    row['file_deltas'][0]['change'] = []
    path = tmp_path / 'failure_history.jsonl'
    write_rows(path, [failure_row('p1'), row])
    original = path.read_bytes()
    with pytest.raises(HistoryRestoreError, match='failure_history.jsonl at line 2:.*file_deltas change'):
        load_failure_history_records(path)
    assert path.read_bytes() == original
