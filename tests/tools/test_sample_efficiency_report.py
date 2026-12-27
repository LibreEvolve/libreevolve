import json

import pytest

from libreevolve.tools.sample_efficiency import analyze_run


def write_rows(path, rows):
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')


def program(pid, fitness, valid, calls=(), admission=None, generation=1, kind='generated'):
    return {'id': pid, 'generation': generation, 'fitness': fitness,
            'evaluation': {'is_valid': valid},
            'metadata': {'candidate_type': kind, 'llm_calls': [{'id': c} for c in calls],
                         'archive_admission': admission or {}}}


def call(cid, status='ok', attempt=0):
    return {'record_type': 'call', 'id': cid, 'role': 'mutation',
            'status': status, 'attempt_index': attempt}


def test_multigeneration_retry_seed_ties_and_overlap(tmp_path):
    write_rows(tmp_path / 'llm_calls.jsonl', [call('a', 'error'), call('b', attempt=1),
               call('c'), call('d', 'error'), call('e')])
    write_rows(tmp_path / 'history.jsonl', [
        program('seed', 1, True, kind='seed', generation=0),
        program('p1', 3, True, ['a', 'b'], {'admitted': True, 'elite_retained': True}),
        program('p2', 3, True, ['c'], {'admitted': True, 'elite_retained': False}, 2),
        program('p3', 9, False, ['e'], {'admitted': False, 'elite_retained': False}, 3)])
    manifest = {'runtime': {'async_evaluation_window': {'async_candidate_evaluation_controller': {
        'controller': {'submitted_count': 2, 'released_count': 2, 'task_records_truncated': False,
                       'task_records': [
                           {'candidate_id': 'p1', 'started_monotonic_sec': 1, 'finished_monotonic_sec': 4},
                           {'candidate_id': 'p2', 'started_monotonic_sec': 2, 'finished_monotonic_sec': 5}]}}}}}
    (tmp_path / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    report = analyze_run(tmp_path, threshold=3)
    assert [p['best_fitness'] for p in report['curve']] == [1, 3, 3, 3, 3]
    assert [p['samples'] for p in report['curve']] == [0, 1, 2, 3, 4]
    assert report['auc'] == 12
    assert report['samples_to_threshold'] == 1
    assert report['threshold_status'] == 'reached'
    assert report['ratios']['valid']['value'] == .5
    assert report['ratios']['admitted']['value'] == .5
    assert report['ratios']['retained']['value'] == .25
    assert report['timing']['evaluator_seconds'] == 6
    assert report['timing']['wall_seconds'] == 4
    assert report['timing']['parallelism'] == 1.5
    json.dumps(report, allow_nan=False)
    assert analyze_run(tmp_path, threshold=4)['threshold_status'] == 'unreached'


def test_missing_outcomes_and_timing_are_unknown(tmp_path):
    write_rows(tmp_path / 'llm_calls.jsonl', [call('a'), call('b')])
    write_rows(tmp_path / 'history.jsonl', [program('seed', 0, True, kind='seed'),
        program('p', 2, True, ['a'], {'admitted': True})])
    report = analyze_run(tmp_path, threshold=3)
    assert report['curve'][-1]['outcome'] == 'missing'
    assert report['auc'] is None
    assert report['threshold_status'] == 'unknown'
    assert report['ratios']['valid']['value'] is None
    assert report['ratios']['retained']['value'] is None
    assert report['timing']['parallelism'] is None


def test_empty_missing_and_bad_evidence(tmp_path):
    report = analyze_run(tmp_path, threshold=1)
    assert report['sample_count'] is None
    assert report['ratios']['valid']['value'] is None
    write_rows(tmp_path / 'llm_calls.jsonl', [])
    write_rows(tmp_path / 'history.jsonl', [])
    report = analyze_run(tmp_path, threshold=1)
    assert report['sample_count'] == 0
    assert report['auc'] is None
    assert report['threshold_status'] == 'unreached'
    with pytest.raises(ValueError):
        analyze_run(tmp_path, threshold=float('nan'))
    (tmp_path / 'llm_calls.jsonl').write_text('{bad', encoding='utf-8')
    with pytest.raises(ValueError):
        analyze_run(tmp_path)


def test_ambiguous_links_and_incomplete_controller(tmp_path):
    write_rows(tmp_path / 'llm_calls.jsonl', [call('a')])
    write_rows(tmp_path / 'history.jsonl', [program('p1', 2, True, ['a']), program('p2', 4, True, ['a'])])
    (tmp_path / 'manifest.json').write_text(json.dumps({'runtime': {'async_evaluation_window': {
        'async_candidate_evaluation_controller': {'controller': {'submitted_count': 2,
        'released_count': 1, 'task_records_truncated': False, 'task_records': [
            {'candidate_id': 'p1', 'started_monotonic_sec': 1, 'finished_monotonic_sec': 2}]}}}}}), encoding='utf-8')
    report = analyze_run(tmp_path, threshold=3)
    assert report['curve'][-1]['outcome'] == 'ambiguous'
    assert report['samples_to_threshold'] is None
    assert report['timing']['parallelism'] is None


def test_failure_stream_and_archive_events_join_by_id(tmp_path):
    write_rows(tmp_path / 'llm_calls.jsonl', [call('a')])
    write_rows(tmp_path / 'history.jsonl', [program('seed', 1, True, kind='seed')])
    write_rows(tmp_path / 'failure_history.jsonl', [{'program_id': 'failed-candidate', 'score': 2,
        'is_valid': True, 'llm': {'calls': [{'id': 'a'}]},
        'evaluation': {'is_valid': True}}])
    write_rows(tmp_path / 'archive_events.jsonl', [{'event_type': 'admission',
        'program_id': 'failed-candidate', 'admitted': True, 'elite_retained': False}])
    report = analyze_run(tmp_path, threshold=2)
    assert report['curve'][-1]['candidate_id'] == 'failed-candidate'
    assert report['auc'] == 2
    assert report['ratios']['admitted']['value'] == 1
    assert report['ratios']['retained']['value'] == 0


def test_history_and_failure_for_same_candidate_are_not_two_outcomes(tmp_path):
    write_rows(tmp_path / 'llm_calls.jsonl', [call('a')])
    write_rows(tmp_path / 'history.jsonl', [program('seed', 0, True, kind='seed'),
        program('p', 1, True, ['a'], {'admitted': False, 'elite_retained': False})])
    write_rows(tmp_path / 'failure_history.jsonl', [{'program_id': 'p', 'score': 1,
        'is_valid': True, 'llm': {'calls': [{'id': 'a'}]}}])
    report = analyze_run(tmp_path)
    assert report['curve'][-1]['outcome'] == 'candidate'
    assert report['auc'] == 1


def test_truncated_retry_is_not_a_known_failure(tmp_path):
    write_rows(tmp_path / 'llm_calls.jsonl', [{**call('a', 'error'), 'will_retry': True}])
    write_rows(tmp_path / 'history.jsonl', [program('seed', 1, True, kind='seed')])
    report = analyze_run(tmp_path, threshold=2)
    assert report['curve'][-1]['outcome'] == 'missing'
    assert report['ratios']['valid']['value'] is None
    assert report['threshold_status'] == 'unknown'
