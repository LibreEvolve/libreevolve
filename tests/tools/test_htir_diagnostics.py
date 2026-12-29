import json

import pytest

from libreevolve.tools.htir_diagnostics import normalize_run


def write(run, name, rows):
    (run / name).write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')


def manifest(run, status):
    (run / 'manifest.json').write_text(json.dumps({'runtime': {'status': status}}), encoding='utf-8')


def test_success_links_records_and_does_not_count_non_improving(tmp_path):
    manifest(tmp_path, 'completed')
    write(tmp_path, 'llm_calls.jsonl', [{'id': 'call-1', 'status': 'ok', 'prompt': 'secret prompt'}])
    write(tmp_path, 'history.jsonl', [{'id': 'p1', 'generation': 1, 'metadata': {'llm_calls': [{'id': 'call-1'}]}, 'code': 'secret source'}])
    write(tmp_path, 'evaluator_results.jsonl', [{'candidate_id': 'p1', 'generation': 1, 'is_valid': True}])
    write(tmp_path, 'archive_events.jsonl', [{'event_type': 'admission', 'program_id': 'p1', 'admitted': False, 'reason': 'not_improving_cell'}])
    write(tmp_path, 'failure_history.jsonl', [{'program_id': 'p1', 'generation': 1, 'admission_reason': 'not_improving_cell', 'evaluation': {'is_valid': True}}])
    result = normalize_run(tmp_path)
    assert result['run_status'] == 'completed'
    assert not result['failure_counts']
    steps = result['steps']
    assert any(s['kind'] == 'archive' and s['outcome'] == 'not_improving_cell' for s in steps)
    assert next(s for s in steps if s['kind'] == 'evaluation')['candidate'] == next(s for s in steps if s['kind'] == 'archive')['candidate']
    assert next(s for s in steps if s['kind'] == 'call')['call'] in next(s for s in steps if s['kind'] == 'candidate')['calls']
    assert 'secret' not in json.dumps(result)


def test_failures_are_classified_and_deduplicated(tmp_path):
    manifest(tmp_path, 'failed')
    write(tmp_path, 'llm_calls.jsonl', [{'id': 'c1', 'status': 'error', 'error': 'context window exceeded /private/path token=abc'}, {'id': 'c2', 'status': 'ok'}])
    write(tmp_path, 'failure_history.jsonl', [
        {'program_id': 'p1', 'generation': 1, 'llm': {'failure_call': {'id': 'c1', 'status': 'error'}}, 'diff_error': 'LLM mutation failed'},
        {'program_id': 'p2', 'generation': 2, 'diff_error': 'malformed SEARCH/REPLACE diff', 'llm': {'calls': [{'id': 'c2'}]}},
        {'program_id': 'p3', 'generation': 3, 'evaluation': {'is_valid': False, 'error': 'evaluation timed out'}},
        {'program_id': 'p4', 'generation': 4, 'error': 'unrecognized cause'},
    ])
    write(tmp_path, 'evaluator_results.jsonl', [{'candidate_id': 'p3', 'generation': 3, 'is_valid': False, 'error': 'evaluation timed out'}])
    result = normalize_run(tmp_path)
    assert result['run_status'] == 'failed'
    assert result['failure_counts'] == {'context_overflow': 1, 'diff_failure': 1, 'evaluator_timeout': 1, 'unknown': 1}
    assert {s['layer'] for s in result['steps'] if s['failure']} >= {'context', 'tool', 'execution', 'verification'}
    assert '/private' not in json.dumps(result) and 'abc' not in json.dumps(result)


def test_cancelled_missing_optional_and_bad_rows(tmp_path):
    manifest(tmp_path, 'aborted')
    (tmp_path / 'llm_calls.jsonl').write_text('{broken\n[]\n', encoding='utf-8')
    result = normalize_run(tmp_path)
    assert result['run_status'] == 'aborted'
    assert result['failure_counts'] == {'malformed_evidence': 2}
    assert all(s['layer'] == 'observability' for s in result['steps'] if s['failure'])
    assert not (tmp_path / 'history.jsonl').exists()


def test_limits_keep_counts_and_reject_invalid_bounds(tmp_path):
    write(tmp_path, 'llm_calls.jsonl', [{'id': str(i), 'status': 'error'} for i in range(4)])
    result = normalize_run(tmp_path, max_steps=2)
    assert len(result['steps']) == 2
    assert result['truncated'] is True
    assert result['failure_counts'] == {'unknown': 4}
    with pytest.raises(ValueError):
        normalize_run(tmp_path, max_steps=0)


def test_history_evaluation_fallback_and_governance(tmp_path):
    write(tmp_path, 'history.jsonl', [{'id': 'p1', 'generation': 1, 'evaluation': {'is_valid': False, 'error': 'timed out'}}])
    write(tmp_path, 'failure_history.jsonl', [
        {'program_id': 'p1', 'generation': 1, 'error': 'timed out'},
        {'program_id': 'p2', 'generation': 2, 'diff_error': 'prompt_guard holdout leak'},
    ])
    result = normalize_run(tmp_path)
    assert result['failure_counts'] == {'evaluator_timeout': 1, 'prompt_guard': 1}
    assert any(s['kind'] == 'evaluation' and s['failure'] == 'evaluator_timeout' for s in result['steps'])
    assert any(s['layer'] == 'governance' for s in result['steps'])


def test_oversized_line_is_one_bad_record_and_next_line_is_read(tmp_path, monkeypatch):
    import libreevolve.tools.htir_diagnostics as diagnostics

    monkeypatch.setattr(diagnostics, '_MAX_LINE', 80)
    (tmp_path / 'llm_calls.jsonl').write_text('x' * 1000 + '\n' + json.dumps({'id': 'c1', 'status': 'error'}) + '\n', encoding='utf-8')
    result = normalize_run(tmp_path)
    assert result['failure_counts'] == {'malformed_evidence': 1, 'unknown': 1}
