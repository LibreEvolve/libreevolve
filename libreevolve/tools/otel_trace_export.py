"""Convert saved run records to OTLP JSON without executing or transmitting them.

Only the manifest's UTC run bounds are absolute timestamps in these artifacts.
Zero timestamps represent unknown times, with a clock attribute explaining why.
No record text or identifiers are copied into span attributes.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path


def _id(*parts: object, width: int) -> str:
    payload = json.dumps(parts, ensure_ascii=True, separators=(',', ':'))
    digest = hashlib.sha256(payload.encode('utf-8')).hexdigest()[:width]
    return digest if int(digest, 16) else '0' * (width - 1) + '1'


def _object(value: object) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _timestamp(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        delta = parsed.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
        ns = (delta.days * 86400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1000
        return ns if 0 < ns <= 2**64 - 1 else None
    except (ValueError, OverflowError):
        return None


def _clock(manifest: Mapping) -> tuple[int, int, str]:
    wall = _object(_object(manifest.get('runtime')).get('wall_clock'))
    if 'clock' in wall and wall['clock'] != 'UTC wall clock':
        return 0, 0, 'incompatible'
    start = _timestamp(wall.get('started_at'))
    end = _timestamp(wall.get('finished_at'))
    if start is not None and end is not None and end < start:
        return 0, 0, 'incompatible'
    return start or 0, end or 0, 'recorded' if start and end else 'missing'


def _linked_calls(row: Mapping) -> set[str]:
    metadata = _object(row.get('metadata'))
    lineage = _object(metadata.get('proposal_lineage'))
    ids = lineage.get('llm_call_ids')
    if not isinstance(ids, list):
        calls = metadata.get('llm_calls')
        ids = [item.get('id') for item in calls if isinstance(item, Mapping)] if isinstance(calls, list) else []
    return {item for item in ids if isinstance(item, str) and item}


def convert_run_artifacts(
    manifest: Mapping,
    history: Sequence[Mapping] = (),
    evaluator_results: Sequence[Mapping] = (),
    archive_events: Sequence[Mapping] = (),
    llm_calls: Sequence[Mapping] = (),
) -> dict:
    """Return an OTLP-JSON request from already-loaded artifact records.

    A nonempty config.run_id is required: paths and content-derived fallbacks
    do not establish run identity. Duplicate or ambiguous IDs are not joined.
    Input order identifies individual rows, including repeated attempts.
    """
    run_id = _object(_object(manifest).get('config')).get('run_id')
    if not isinstance(run_id, str) or not run_id:
        raise ValueError('manifest config.run_id is required')
    for rows in (history, evaluator_results, archive_events, llm_calls):
        if not isinstance(rows, (list, tuple)) or any(not isinstance(row, Mapping) for row in rows):
            raise ValueError('artifact streams must contain objects')

    trace_id = _id('trace', run_id, width=32)
    root_id = _id('span', run_id, 'run', width=16)
    start, end, clock = _clock(manifest)

    def span(name: str, span_id: str, parent: str | None, begin: int = 0,
             finish: int = 0, clock_status: str = 'missing') -> dict:
        result = {'traceId': trace_id, 'spanId': span_id, 'name': name,
                  'kind': 1, 'startTimeUnixNano': str(begin), 'endTimeUnixNano': str(finish),
                  'attributes': [{'key': 'libreevolve.clock', 'value': {'stringValue': clock_status}}]}
        if parent is not None:
            result['parentSpanId'] = parent
        return result

    output = [span('run', root_id, None, start, end, clock)]
    program_counts = Counter(row.get('id') for row in history if isinstance(row.get('id'), str))
    call_counts = Counter(row.get('id') for row in llm_calls if isinstance(row.get('id'), str))
    programs: dict[str, str] = {}
    owners: dict[str, set[str]] = defaultdict(set)
    for index, row in enumerate(history):
        ident = row.get('id')
        sid = _id('span', run_id, 'proposal', index, ident if isinstance(ident, str) else None, width=16)
        output.append(span('proposal', sid, root_id))
        if isinstance(ident, str) and ident and program_counts[ident] == 1:
            programs[ident] = sid
            for call_id in _linked_calls(row):
                owners[call_id].add(sid)

    for index, row in enumerate(llm_calls):
        ident = row.get('id')
        sid = _id('span', run_id, 'model', index, ident if isinstance(ident, str) else None, width=16)
        parents = owners.get(ident, set()) if isinstance(ident, str) else set()
        parent = next(iter(parents)) if len(parents) == 1 and call_counts[ident] == 1 else root_id
        output.append(span('model', sid, parent))
    for name, rows, key in (('evaluation', evaluator_results, 'candidate_id'),
                            ('archive', archive_events, 'program_id')):
        for index, row in enumerate(rows):
            ident = row.get('row_id') if name == 'evaluation' else row.get('admission_sequence')
            sid = _id('span', run_id, name, index, ident if isinstance(ident, (str, int)) else None, width=16)
            candidate = row.get(key)
            parent = programs.get(candidate, root_id) if isinstance(candidate, str) else root_id
            output.append(span(name, sid, parent))
    return {'resourceSpans': [{'resource': {'attributes': []}, 'scopeSpans': [{
        'scope': {'name': 'libreevolve.tools.otel_trace_export'}, 'spans': output}]}]}


def export_run_traces(run_dir: str | Path) -> dict:
    """Read saved JSON artifacts and return the conversion; never write files."""
    root = Path(run_dir)
    with (root / 'manifest.json').open(encoding='utf-8') as stream:
        manifest = json.load(stream)
    streams = []
    for name in ('history.jsonl', 'evaluator_results.jsonl', 'archive_events.jsonl', 'llm_calls.jsonl'):
        path = root / name
        try:
            with path.open(encoding='utf-8') as stream:
                rows = [json.loads(line) for line in stream if line.strip()]
        except FileNotFoundError:
            rows = []
        streams.append(rows)
    return convert_run_artifacts(manifest, *streams)
