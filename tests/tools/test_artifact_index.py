import hashlib
import json

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.problems.abstractions import workspace_sha256
from libreevolve.tools.artifact_index import query_artifacts


def _run(root, name, score, *, changed=True):
    run = root / name
    run.mkdir()
    (run / 'evaluator_artifacts' / 'one').mkdir(parents=True)
    data = b'public result api_key=supersecretvalue123456789\n'
    (run / 'evaluator_artifacts' / 'one' / 'result.txt').write_bytes(data)
    (run / 'evaluator_artifacts' / 'one' / 'binary').write_bytes(b'\xff\x00')
    files = [{'artifact_path': 'evaluator_artifacts/one/result.txt', 'sha256': hashlib.sha256(data).hexdigest()},
             {'artifact_path': 'evaluator_artifacts/one/binary', 'sha256': hashlib.sha256(b'\xff\x00').hexdigest()}]
    record = {'id': name, 'fitness': score, 'files': {'main.py': 'pass'}, 'primary_file': 'main.py',
              'metrics': {'quality': score, 'held_out_score': 999},
              'evaluation': {'stages': [{'metadata': {'artifacts': {'files': files}}}]}}
    if changed:
        record['metadata'] = {'changed_files': ['src/main.py']}
    history = (json.dumps(record) + '\n').encode()
    (run / 'history.jsonl').write_bytes(history)
    (run / 'manifest.json').write_text(json.dumps({'runtime': {'artifacts': {'history': {'path': 'history.jsonl', 'sha256': hashlib.sha256(history).hexdigest()}}}}))
    return run


def test_query_multiple_runs_and_redaction(tmp_path):
    a = _run(tmp_path, 'a', .8)
    b = _run(tmp_path, 'b', .8, changed=False)
    digest = workspace_sha256(CandidateWorkspace(files={'main.py': 'pass'}))
    rows = query_artifacts([b, a], min_score=.7, metric_thresholds={'quality': .8}, workspace_sha256=digest, text='public result')
    assert [r['candidate_id'] for r in rows] == ['a', 'b']
    assert 'supersecretvalue' not in json.dumps(rows)
    assert query_artifacts([a, b], text='supersecretvalue') == []
    assert [r['candidate_id'] for r in query_artifacts([a, b], file_pattern='*.py')] == ['a']
    assert query_artifacts([a, b], metric_thresholds={'quality': .9}) == []
    with pytest.raises(ValueError):
        query_artifacts([a], metric_thresholds={'held_out_score': 0})
    with pytest.raises(ValueError):
        query_artifacts([a], min_score=float('nan'))


def test_tamper_links_and_held_out(tmp_path):
    a = _run(tmp_path, 'a', 1)
    artifact = a / 'evaluator_artifacts/one/result.txt'
    artifact.write_text('public result modified')
    assert query_artifacts([a], text='public result') == []
    artifact.unlink()
    artifact.symlink_to(tmp_path / 'outside')
    assert query_artifacts([a], text='public result') == []
    link = tmp_path / 'link'
    link.symlink_to(a, target_is_directory=True)
    with pytest.raises(ValueError):
        query_artifacts([link])
    (a / 'history.jsonl').write_text('{}\n')
    with pytest.raises(ValueError):
        query_artifacts([a])


def test_held_out_artifacts_and_missing_changed_files(tmp_path):
    a = _run(tmp_path, 'a', 1, changed=False)
    history = a / 'history.jsonl'
    row = json.loads(history.read_text())
    ref = row['evaluation']['stages'][0]['metadata']['artifacts']['files'][0]
    ref['stage_name'] = 'held_out'
    history.write_text(json.dumps(row) + '\n')
    (a / 'manifest.json').write_text('{}')
    assert query_artifacts([a], text='public result') == []
    assert query_artifacts([a], file_pattern='*') == []
    assert len(query_artifacts([a])) == 1


def test_limits_and_linked_history(tmp_path):
    a = _run(tmp_path, 'a', 1)
    for kwargs in ({'limit': 0}, {'text': 'x' * 257}, {'workspace_sha256': 'bad'}, {'metric_thresholds': {'quality': float('inf')}}):
        with pytest.raises(ValueError):
            query_artifacts([a], **kwargs)
    history = a / 'history.jsonl'
    history.unlink()
    history.symlink_to(a / 'manifest.json')
    with pytest.raises(ValueError):
        query_artifacts([a])
