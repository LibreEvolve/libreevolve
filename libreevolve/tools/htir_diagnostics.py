"""Read saved runs into a bounded, privacy-preserving diagnostic trajectory.

``normalize_run`` returns plain JSON-compatible values. Steps are ordered by
recorded generation, then by stream and line order; this is not a wall-clock
ordering. IDs are digests for linking within a report, never original IDs.
Failure counts cover all scanned records, even when the step list is truncated.
Missing optional streams are not failures. No artifact is modified.
"""

from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path


_STREAMS = ('llm_calls.jsonl', 'history.jsonl', 'failure_history.jsonl',
            'evaluator_results.jsonl', 'archive_events.jsonl')
_MAX_ROWS = 100_000
_MAX_LINE = 1_000_000
_MAX_STEPS = 10_000


def _identity(value):
    if not isinstance(value, str) or not value:
        return None
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _calls(row):
    metadata = _mapping(row.get('metadata'))
    llm = _mapping(row.get('llm'))
    lineage = _mapping(metadata.get('proposal_lineage'))
    calls = []
    for value in (metadata.get('llm_calls'), llm.get('calls'), lineage.get('calls')):
        if isinstance(value, list):
            calls.extend(value)
    failure_call = llm.get('failure_call')
    if isinstance(failure_call, dict):
        calls.append(failure_call)
    ids = lineage.get('llm_call_ids')
    if isinstance(ids, list):
        calls.extend({'id': value} for value in ids)
    return list(dict.fromkeys(i for item in calls if isinstance(item, dict)
                              if (i := _identity(item.get('id') or item.get('call_id')))))


def _classify(text, source):
    value = text.lower()
    if 'context' in value and any(word in value for word in ('overflow', 'exceed', 'too long', 'limit', 'length')):
        return 'context_overflow', 'context'
    if any(word in value for word in ('timed out', 'timeout', 'deadline exceeded', 'timeouterror')):
        return ('evaluator_timeout', 'execution') if source == 'evaluation' else ('provider_timeout', 'tool')
    if source == 'diff':
        if 'holdout' in value or 'prompt_guard' in value:
            return 'prompt_guard', 'governance'
        return 'diff_failure', 'tool'
    if any(word in value for word in ('cancelled', 'canceled', 'abort')):
        return 'cancelled', 'lifecycle'
    if any(word in value for word in ('holdout', 'prompt_guard', 'policy violation')):
        return 'prompt_guard', 'governance'
    if source == 'evaluation':
        return 'unknown', 'verification'
    return 'unknown', 'tool'


def normalize_run(run_dir, *, max_steps=1000):
    """Normalize available run evidence; limits and incomplete input are explicit.

    At most 100,000 rows per stream and 1 MB per line are scanned. ``truncated``
    means steps were omitted; ``scan_truncated`` means counts are incomplete.
    Unknown error text is never returned, nor are paths, prompts or source.
    """
    if isinstance(max_steps, bool) or not isinstance(max_steps, int) or not 1 <= max_steps <= _MAX_STEPS:
        raise ValueError('max_steps must be an integer between 1 and 10000')
    root = Path(run_dir)
    counts = Counter()
    steps = []
    scan_truncated = False
    run_status = 'unknown'
    try:
        with (root / 'manifest.json').open(encoding='utf-8') as f:
            manifest = json.load(f)
        status = _mapping(_mapping(manifest).get('runtime')).get('status')
        if status in ('completed', 'failed', 'aborted', 'running', 'cancelled'):
            run_status = status
    except (OSError, ValueError, UnicodeError):
        pass

    def add(kind, stream, index, row, *, outcome, failure=None, layer=None, calls=None):
        generation = row.get('generation')
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
            generation = None
        step = {'kind': kind, 'generation': generation,
                'candidate': _identity(row.get('program_id') or row.get('candidate_id') or (row.get('id') if kind == 'candidate' else None)),
                'call': _identity(row.get('id')) if kind == 'call' else None,
                'calls': calls or [], 'outcome': outcome, 'failure': failure, 'layer': layer}
        steps.append((generation if generation is not None else -1, stream, index, step))
        if failure:
            counts[failure] += 1

    rows = {}
    for stream_index, name in enumerate(_STREAMS):
        records = []
        try:
            with (root / name).open('rb') as f:
                index = 0
                while raw := f.readline(_MAX_LINE + 1):
                    if index >= _MAX_ROWS:
                        scan_truncated = True
                        break
                    try:
                        if len(raw) > _MAX_LINE:
                            while raw and not raw.endswith(b'\n'):
                                raw = f.readline(_MAX_LINE + 1)
                            raise ValueError('oversized')
                        row = json.loads(raw)
                        if not isinstance(row, dict):
                            raise ValueError('not an object')
                    except (ValueError, UnicodeError):
                        add('evidence', stream_index, index, {}, outcome='malformed',
                            failure='malformed_evidence', layer='observability')
                        index += 1
                        continue
                    records.append((index, row))
                    index += 1
        except FileNotFoundError:
            pass
        except OSError:
            add('evidence', stream_index, 0, {}, outcome='unreadable',
                failure='unreadable_evidence', layer='observability')
        rows[name] = records

    calls_by_id = {}
    for index, row in rows['llm_calls.jsonl']:
        if row.get('record_type') == 'reward':
            continue
        call_id = _identity(row.get('id'))
        if call_id:
            calls_by_id[call_id] = row
        status = row.get('status')
        failed = status in ('error', 'failed')
        failure, layer = _classify(' '.join(str(row.get(k) or '') for k in ('error', 'error_type', 'provider_failure_category')), 'call') if failed else (None, None)
        add('call', 0, index, row, outcome='failed' if failed else 'ok' if status == 'ok' else 'unknown', failure=failure, layer=layer)

    for index, row in rows['history.jsonl']:
        add('candidate', 1, index, row, outcome='recorded', calls=_calls(row))

    eval_ids = set()
    for index, row in rows['evaluator_results.jsonl']:
        candidate = _identity(row.get('candidate_id'))
        if candidate:
            eval_ids.add(candidate)
        error = row.get('error')
        failed = bool(error) or row.get('is_valid') is False
        failure, layer = _classify(str(error or ''), 'evaluation') if failed else (None, None)
        add('evaluation', 3, index, row, outcome='failed' if failed else 'valid' if row.get('is_valid') is True else 'unknown', failure=failure, layer=layer)

    for index, row in rows['history.jsonl']:
        candidate = _identity(row.get('id'))
        evaluation = _mapping(row.get('evaluation'))
        if not evaluation or candidate in eval_ids:
            continue
        if candidate:
            eval_ids.add(candidate)
        error = evaluation.get('error')
        failed = bool(error) or evaluation.get('is_valid') is False
        failure, layer = _classify(str(error or ''), 'evaluation') if failed else (None, None)
        record = {'candidate_id': row.get('id'), 'generation': row.get('generation')}
        add('evaluation', 3, index, record, outcome='failed' if failed else 'valid' if evaluation.get('is_valid') is True else 'unknown', failure=failure, layer=layer)

    for index, row in rows['failure_history.jsonl']:
        candidate = _identity(row.get('program_id'))
        ids = _calls(row)
        linked_failed_call = any(_mapping(calls_by_id.get(i)).get('status') in ('error', 'failed') for i in ids)
        evaluation = _mapping(row.get('evaluation'))
        error = row.get('error') or evaluation.get('error')
        diff = row.get('diff_error')
        reason = row.get('admission_reason') or _mapping(row.get('archive_admission')).get('reason')
        failure = layer = None
        if diff and not linked_failed_call:
            failure, layer = _classify(str(diff), 'diff')
        elif (error or row.get('is_valid') is False or evaluation.get('is_valid') is False) and candidate not in eval_ids and not linked_failed_call:
            failure, layer = _classify(str(error or ''), 'evaluation')
        elif not diff and not error and reason not in ('not_improving_cell',) and row.get('is_valid') is not True and evaluation.get('is_valid') is not True and not linked_failed_call and candidate not in eval_ids:
            failure, layer = 'unknown', 'verification'
        add('proposal', 2, index, row, outcome='failed' if failure or linked_failed_call else 'recorded', failure=failure, layer=layer, calls=ids)

    for index, row in rows['archive_events.jsonl']:
        if row.get('event_type') != 'admission':
            continue
        reason = row.get('reason')
        outcome = 'not_improving_cell' if reason == 'not_improving_cell' else 'admitted' if row.get('admitted') is True else 'rejected' if row.get('admitted') is False else 'unknown'
        add('archive', 4, index, row, outcome=outcome)

    steps.sort(key=lambda item: item[:3])
    return {'schema': 'libreevolve.htir_diagnostics.v1', 'run_status': run_status,
            'steps': [item[3] for item in steps[:max_steps]],
            'failure_counts': dict(sorted(counts.items())),
            'truncated': len(steps) > max_steps, 'scan_truncated': scan_truncated}
