import json

import pytest

from libreevolve.tools.pool_divergence import Thresholds, analyze_run, summarize_runs, report_json


def row(id, code, generation, *, admitted=True, metrics=None, output=None):
    return {'id': id, 'generation': generation, 'code': code,
            'files': {'main.py': code}, 'primary_file': 'main.py',
            'metadata': {'archive_admission': {'admitted': admitted}},
            'metrics': metrics if metrics is not None else {'score': 1.0},
            'evaluation': {'output_partition': 'public', 'output_complete': True, 'output': output}}


def write_run(path, rows):
    path.mkdir()
    (path / 'history.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
    return path


def test_distances_thresholds_and_no_payload(tmp_path):
    seed = row('seed', 'def f(x):\n return x + 1\n', 0, output={'a': [1, 2]})
    same = row('same', seed['code'], 1, output={'a': [1, 2]})
    tweak = row('tweak', 'def f(x):\n return x + 2\n', 1, output={'a': [1, 2]})
    rewrite = row('rewrite', 'def f(x):\n for y in x:\n  if y:\n   yield y * 3\n', 1,
                  metrics={'score': 3.0}, output=[{'b': True}, 4, 5])
    report = analyze_run(write_run(tmp_path / 'run', [seed, same, tweak, rewrite,
                        row('rejected', 'x=1', 1, admitted=False)]), Thresholds(.2, .4, .3))
    rows = {r['candidate_id']: r for r in report['candidates']}
    assert set(rows) == {'seed', 'same', 'tweak', 'rewrite'}
    assert rows['same']['ast_distance'] == 0
    assert rows['same']['behavior_distance'] == 0
    assert rows['same']['substantially_different'] is False
    assert 0 < rows['tweak']['ast_distance'] < rows['rewrite']['ast_distance']
    assert rows['rewrite']['behavior_distance'] > .3
    assert rows['rewrite']['substantially_different'] is True
    assert 'def f' not in report_json(report) and '"a"' not in report_json(report)
    exact = rows['tweak']['ast_distance']
    equal = analyze_run(tmp_path / 'run', Thresholds(exact, 1, 1))
    assert next(r for r in equal['candidates'] if r['candidate_id'] == 'tweak')['substantially_different'] is True


def test_missing_and_heldout_evidence(tmp_path):
    seed = row('s', 'x=1', 0, metrics={'score': 1, 'held_out_score': 100}, output={'x': 1})
    candidate = row('c', 'x=2', 1, metrics={'score': 1, 'held_out_score': 999}, output={'x': 2})
    candidate['evaluation']['output_partition'] = 'held_out'
    candidate['files'] = {}
    candidate.pop('code')
    report = analyze_run(write_run(tmp_path / 'r', [candidate, seed]), Thresholds(.5, .5, .5))
    c = next(r for r in report['candidates'] if r['candidate_id'] == 'c')
    assert c['ast_distance'] is None and c['behavior_distance'] is None
    assert c['metric_distance'] is None and c['substantially_different'] is None


def test_nearest_seed_and_stable_aggregation(tmp_path):
    a = row('a', 'x=1', 0, metrics={'score': 1}, output=[1])
    b = row('b', 'x=2', 0, metrics={'score': 2}, output=[2])
    c = row('c', 'x=2', 1, metrics={'score': 2}, output=[2])
    first = analyze_run(write_run(tmp_path / 'one', [a, b, c]))
    second = analyze_run(write_run(tmp_path / 'two', [c, b, a]))
    assert first == second
    assert next(r for r in first['candidates'] if r['candidate_id'] == 'c')['nearest_seed_id'] == 'b'
    assert summarize_runs({'b': second, 'a': first}) == summarize_runs({'a': first, 'b': second})


def test_incomplete_seed_pool_and_invalid_inputs(tmp_path):
    seed = row('s', 'x=1', 0)
    missing = row('z', 'x=2', 0)
    missing.pop('code'); missing['files'] = {}
    c = row('c', 'x=1', 1)
    result = analyze_run(write_run(tmp_path / 'r', [seed, missing, c]))
    assert next(r for r in result['candidates'] if r['candidate_id'] == 'c')['nearest_seed_id'] is None
    with pytest.raises(ValueError):
        Thresholds(-1, .5, .5)
    with pytest.raises(ValueError):
        analyze_run(write_run(tmp_path / 'dup', [seed, seed]))


def test_incomplete_capture_and_metric_schema(tmp_path):
    seed = row('s', 'x=1', 0, output={'value': 1})
    incomplete = row('c', 'x=1', 1, metrics={'different': 1}, output={'value': 1})
    incomplete['evaluation']['output_complete'] = False
    result = analyze_run(write_run(tmp_path / 'r', [seed, incomplete]))
    c = next(r for r in result['candidates'] if r['candidate_id'] == 'c')
    assert c['ast_distance'] == 0 and c['metric_distance'] is None
    assert c['behavior_distance'] is None and c['substantially_different'] is None


def test_known_threshold_crossing_with_incomplete_output(tmp_path):
    seed = row('s', 'x=1', 0, output={'v': 1})
    candidate = row('c', 'x=2', 1, output={'v': 2})
    candidate['evaluation'].pop('output_complete')
    result = analyze_run(write_run(tmp_path / 'r', [seed, candidate]), Thresholds(0, 1, 1))
    c = next(r for r in result['candidates'] if r['candidate_id'] == 'c')
    assert c['behavior_distance'] is None and c['substantially_different'] is True
