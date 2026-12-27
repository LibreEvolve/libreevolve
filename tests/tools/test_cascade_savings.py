import json

import pytest

from libreevolve.tools.cascade_savings import analyze_run


def stage(name, passed, duration, attempts=1):
    return {"name": name, "passed": passed, "elapsed_sec": duration,
            "metadata": {"attempts": [{"elapsed_sec": duration / attempts} for _ in range(attempts)]}}


def write_run(path, rows, failures=(), report=None):
    (path / 'manifest.json').write_text(json.dumps({
        'config': {'eval_stages': [{'name': 'smoke'}, {'name': 'full'}]},
        'evaluation_cascade_report': report,
    }))
    for name, records in [('history.jsonl', rows), ('failure_history.jsonl', failures)]:
        (path / name).write_text(''.join(json.dumps(row) + '\n' for row in records))


def row(id, stages, cache=False):
    return {'id': id, 'evaluation': {'metadata': {
        'configured_stage_results': stages,
        'evaluation_cache': {'cache_hit': cache},
    }}}


def test_mixed_pruning_and_duplicate_failure(tmp_path):
    failures = [row(str(i), [stage('smoke', False, .05)]) for i in range(4)]
    passed = row('4', [stage('smoke', True, .05), stage('full', True, 1)])
    # Failure rows may duplicate history, but are keyed as program_id.
    duplicate = {'program_id': '0', 'evaluation': failures[0]['evaluation']}
    write_run(tmp_path, failures + [passed], [duplicate])
    result = analyze_run(tmp_path)
    assert [(s['reached'], s['passed']) for s in result['stages']] == [(5, 1), (1, 1)]
    assert result['stages'][0]['observed_evaluator_seconds'] == pytest.approx(.25)
    assert result['stages'][1]['estimated_avoided_attempts'] == 4
    assert result['stages'][1]['estimated_avoided_evaluator_seconds'] == 4
    assert result['stages'][1]['timing_sample_count'] == 1


def test_all_pass_and_cache_and_retries(tmp_path):
    evaluation = [stage('smoke', True, .1, 2), stage('full', True, 1)]
    write_run(tmp_path, [row('a', evaluation), row('b', evaluation, True)])
    result = analyze_run(tmp_path)
    assert [s['reached'] for s in result['stages']] == [1, 1]
    assert result['stages'][0]['observed_attempts'] == 2
    assert result['stages'][0]['observed_evaluator_seconds'] == pytest.approx(.1)
    assert result['stages'][1]['estimated_avoided_attempts'] == 0


def test_missing_timing_and_no_observations(tmp_path):
    write_run(tmp_path, [row('a', [stage('smoke', False, .05)])])
    result = analyze_run(tmp_path)
    assert result['stages'][1]['estimated_avoided_attempts'] is None
    assert result['stages'][1]['estimated_avoided_evaluator_seconds'] is None
    later = stage('full', True, 1)
    later['metadata']['attempts'][0].pop('elapsed_sec')
    write_run(tmp_path, [row('a', [stage('smoke', False, .05)]),
                         row('b', [stage('smoke', True, .05), later])])
    result = analyze_run(tmp_path)
    assert result['stages'][1]['estimated_avoided_attempts'] == 1
    assert result['stages'][1]['estimated_avoided_evaluator_seconds'] is None
    assert result['stages'][1]['observed_evaluator_seconds'] is None


def test_inconsistent_totals_refuse_estimate(tmp_path):
    write_run(tmp_path, [row('a', [stage('smoke', True, .05), stage('full', True, 1)])],
              report={'stages': [{'name': 'smoke', 'reached': 2, 'passed': 1},
                                 {'name': 'full', 'reached': 1, 'passed': 1}]})
    result = analyze_run(tmp_path)
    assert result['stages'][1]['estimated_avoided_attempts'] is None
    assert result['methodology_boundary']['inconsistencies']


def test_failure_summary_and_multiple_stages(tmp_path):
    manifest = {'config': {'eval_stages': [{'name': n} for n in ['smoke', 'mid', 'full']]}}
    (tmp_path / 'manifest.json').write_text(json.dumps(manifest))
    failure = {'program_id': 'a', 'evaluation': {'stages': [
        {'name': 'smoke', 'passed': False, 'elapsed_sec': .05}]}}
    success = row('b', [stage('smoke', True, .05), stage('mid', True, 1),
                        stage('full', True, 2)])
    (tmp_path / 'failure_history.jsonl').write_text(json.dumps(failure) + '\n')
    (tmp_path / 'history.jsonl').write_text(json.dumps(success) + '\n')
    result = analyze_run(tmp_path)
    assert [s['reached'] for s in result['stages']] == [2, 1, 1]
    assert result['stages'][0]['observed_evaluator_seconds'] is None
    assert result['stages'][1]['estimated_avoided_attempts'] == 1
    assert result['stages'][2]['estimated_avoided_attempts'] == 0


def test_failure_summary_cannot_prove_gate_promotion(tmp_path):
    failure = {'program_id': 'a', 'evaluation': {'is_valid': False, 'stages': [
        {'name': 'smoke', 'passed': True}]}}
    write_run(tmp_path, [row('b', [stage('smoke', True, .05), stage('full', True, 1)])],
              [failure])
    result = analyze_run(tmp_path)
    assert result['methodology_boundary']['inconsistencies']
    assert result['stages'][1]['estimated_avoided_attempts'] is None
