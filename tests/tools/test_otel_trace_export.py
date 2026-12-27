import copy
import json
import re

import pytest

from libreevolve.tools.otel_trace_export import convert_run_artifacts, export_run_traces


def spans(result):
    return result['resourceSpans'][0]['scopeSpans'][0]['spans']


def attrs(span):
    return {a['key']: next(iter(a['value'].values())) for a in span['attributes']}


def fixture():
    manifest = {'config': {'run_id': 'run-1'}, 'runtime': {'wall_clock': {
        'started_at': '2025-01-01T00:00:00Z', 'finished_at': '2025-01-01T00:01:00Z'}}}
    history = [{'id': 'p1', 'generation': 1, 'code': 'secret source', 'metadata': {
        'proposal_lineage': {'llm_call_ids': ['call1', 'call2']},
        'prompt': 'secret prompt', 'path': '/private/location'}}]
    calls = [{'id': 'call1', 'retry_attempt': 0, 'prompt': 'secret prompt'},
             {'id': 'call2', 'retry_attempt': 1, 'held_out_label': 'secret label'},
             {'id': 'orphan'}]
    evaluations = [{'row_id': 'e1', 'candidate_id': 'p1', 'is_valid': True,
                    'metrics': {'held_out_label': 'secret label'}}]
    return manifest, history, evaluations, [], calls


def test_hierarchy_determinism_redaction_and_ids():
    args = fixture()
    original = copy.deepcopy(args)
    result = convert_run_artifacts(*args)
    assert result == convert_run_artifacts(*args)
    assert args == original
    ss = spans(result)
    root, proposal = ss[:2]
    models = [s for s in ss if s['name'] == 'model']
    evaluation = next(s for s in ss if s['name'] == 'evaluation')
    assert proposal['parentSpanId'] == root['spanId']
    assert [m['parentSpanId'] for m in models] == [proposal['spanId'], proposal['spanId'], root['spanId']]
    assert evaluation['parentSpanId'] == proposal['spanId']
    assert len({s['spanId'] for s in ss}) == len(ss)
    for span in ss:
        assert re.fullmatch('[0-9a-f]{32}', span['traceId']) and int(span['traceId'], 16)
        assert re.fullmatch('[0-9a-f]{16}', span['spanId']) and int(span['spanId'], 16)
        assert span['traceId'] == root['traceId']
        assert span['startTimeUnixNano'].isdigit() and span['endTimeUnixNano'].isdigit()
    assert int(root['startTimeUnixNano']) < int(root['endTimeUnixNano'])
    assert all(s['startTimeUnixNano'] == s['endTimeUnixNano'] == '0' for s in ss[1:])
    assert all(attrs(s)['libreevolve.clock'] == 'missing' for s in ss[1:])
    text = json.dumps(result)
    for private in ('secret', '/private/location', 'held_out_label', 'prompt'):
        assert private not in text
    other = copy.deepcopy(args)
    other[0]['config']['run_id'] = 'run-2'
    assert spans(convert_run_artifacts(*other))[0]['traceId'] != root['traceId']


def test_incomplete_and_incompatible_clock():
    manifest = {'config': {'run_id': 'x'}, 'runtime': {'wall_clock': {
        'started_at': '2025-01-01T00:00:00Z', 'finished_at': '2024-01-01T00:00:00Z'}}}
    root = spans(convert_run_artifacts(manifest))[0]
    assert root['startTimeUnixNano'] == root['endTimeUnixNano'] == '0'
    assert attrs(root)['libreevolve.clock'] == 'incompatible'
    manifest['runtime']['wall_clock'].pop('finished_at')
    root = spans(convert_run_artifacts(manifest))[0]
    assert root['endTimeUnixNano'] == '0'
    assert attrs(root)['libreevolve.clock'] == 'missing'
    with pytest.raises(ValueError):
        convert_run_artifacts({})


def test_ambiguous_links_and_duplicate_attempts():
    manifest, history, evaluations, archive, calls = fixture()
    history.append({'id': 'p2', 'metadata': {'llm_calls': [{'id': 'call1'}]}})
    calls.append({'id': 'call1', 'retry_attempt': 2})
    result = spans(convert_run_artifacts(manifest, history, evaluations, archive, calls))
    root = result[0]
    models = [s for s in result if s['name'] == 'model']
    assert models[0]['parentSpanId'] == root['spanId']
    assert models[-1]['parentSpanId'] == root['spanId']
    assert models[0]['spanId'] != models[-1]['spanId']


def test_read_saved_artifacts_and_missing_streams(tmp_path):
    manifest, history, evaluations, archive, calls = fixture()
    (tmp_path / 'manifest.json').write_text(json.dumps(manifest))
    for name, rows in [('history', history), ('evaluator_results', evaluations),
                       ('archive_events', archive), ('llm_calls', calls)]:
        (tmp_path / (name + '.jsonl')).write_text(''.join(json.dumps(r) + '\n' for r in rows))
    assert export_run_traces(tmp_path) == convert_run_artifacts(manifest, history, evaluations, archive, calls)
    (tmp_path / 'llm_calls.jsonl').unlink()
    assert len(spans(export_run_traces(tmp_path))) == 3
    (tmp_path / 'history.jsonl').write_text('{broken')
    with pytest.raises(ValueError):
        export_run_traces(tmp_path)


def test_archive_links_and_legacy_calls():
    manifest, history, evaluations, _, calls = fixture()
    history[0]['metadata'].pop('proposal_lineage')
    history[0]['metadata']['llm_calls'] = [{'id': 'call1'}]
    archive = [{'program_id': 'p1', 'admission_sequence': 1}, {'program_id': 'missing'}]
    result = spans(convert_run_artifacts(manifest, history, evaluations, archive, calls))
    proposal = result[1]
    assert next(s for s in result if s['name'] == 'model')['parentSpanId'] == proposal['spanId']
    events = [s for s in result if s['name'] == 'archive']
    assert events[0]['parentSpanId'] == proposal['spanId']
    assert events[1]['parentSpanId'] == result[0]['spanId']


def test_clock_offsets_and_unknown_values():
    manifest = {'config': {'run_id': 'r'}, 'runtime': {'wall_clock': {
        'started_at': '2025-01-01T01:00:00+01:00',
        'finished_at': '2025-01-01T00:00:01.000001Z'}}}
    root = spans(convert_run_artifacts(manifest))[0]
    assert int(root['startTimeUnixNano']) == 1735689600000000000
    assert int(root['endTimeUnixNano']) == 1735689601000001000
    assert attrs(root)['libreevolve.clock'] == 'recorded'
    manifest['runtime']['wall_clock']['clock'] = 'monotonic'
    incompatible = spans(convert_run_artifacts(manifest))[0]
    assert incompatible['startTimeUnixNano'] == incompatible['endTimeUnixNano'] == '0'
    assert attrs(incompatible)['libreevolve.clock'] == 'incompatible'
    manifest['runtime']['wall_clock'].pop('clock')
    manifest['runtime']['wall_clock']['started_at'] = '2025-01-01T00:00:00'
    root = spans(convert_run_artifacts(manifest))[0]
    assert root['startTimeUnixNano'] == '0'
    assert attrs(root)['libreevolve.clock'] == 'missing'
