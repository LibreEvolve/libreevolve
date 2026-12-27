"""Read-only, bounded queries over saved public candidate evidence.

Only evaluator files referenced by a candidate's saved evaluation are read.
Redaction is best effort; callers must treat results as local research data.
"""
from __future__ import annotations

import fnmatch
import json
import math
import re
from pathlib import Path

from libreevolve.core.artifact_source_identity import read_selected_artifact, select_artifact_sources
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evidence_partition import is_held_out_metric_name
from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.problems.abstractions import workspace_sha256 as digest_workspace

_MAX_FILE = 2 * 1024 * 1024
_MAX_RUNS = 64
_MAX_RESULTS = 1000
_SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,80}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")


def _number(value):
    try:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    except OverflowError:
        return False


def _held(value):
    return isinstance(value, str) and is_held_out_metric_name(value)


def _references(value):
    if isinstance(value, dict):
        if any(_held(value.get(key)) for key in ('partition', 'stage', 'stage_name', 'name', 'role')):
            return
        for key, child in value.items():
            if _held(key):
                continue
            if key == 'artifacts' and isinstance(child, dict):
                files = child.get('files', [])
                if isinstance(files, list):
                    for item in files:
                        if isinstance(item, dict):
                            yield item
            else:
                yield from _references(child)
    elif isinstance(value, list):
        for child in value:
            yield from _references(child)


def _read(selection, expected=None):
    try:
        result = read_selected_artifact(selection, max_bytes=_MAX_FILE, expected_sha256=expected)
    except ValueError:
        return None
    return result.data if result.ok else None


def query_artifacts(run_dirs, *, min_score=None, metric_thresholds=None,
                    workspace_sha256=None, file_pattern=None, text=None, limit=100):
    """Return public candidate matches, sorted by score then candidate identity.

    Missing or invalid artifact evidence cannot satisfy a text filter. Manifest
    and history failures reject the run. All limits apply before results return.
    """
    runs = list(run_dirs)
    if len(runs) > _MAX_RUNS:
        raise ValueError('too many runs')
    if type(limit) is not int or not 1 <= limit <= _MAX_RESULTS:
        raise ValueError('invalid limit')
    if min_score is not None and not _number(min_score):
        raise ValueError('invalid score threshold')
    thresholds = {} if metric_thresholds is None else metric_thresholds
    if not isinstance(thresholds, dict) or any(not isinstance(k, str) or not k or len(k) > 128 or _held(k) or not _number(v) for k, v in thresholds.items()):
        raise ValueError('invalid metric thresholds')
    if workspace_sha256 is not None and (not isinstance(workspace_sha256, str) or not _SHA.fullmatch(workspace_sha256)):
        raise ValueError('invalid workspace digest')
    for value in (file_pattern, text):
        if value is not None and (not isinstance(value, str) or not 1 <= len(value) <= 256 or _held(value)):
            raise ValueError('invalid query text')
    rows = []
    for raw_run in sorted(runs, key=lambda p: str(p)):
        run = Path(raw_run).absolute()
        if any(p.is_symlink() for p in (run, *run.parents)) or not run.is_dir():
            raise ValueError('invalid run directory')
        selections, skips = select_artifact_sources(run, ['**'], max_entries=10000)
        if any(s.get('reason') in ('selection_entries', 'selection_scan_error') for s in skips):
            raise ValueError('incomplete run scan')
        selected = {s.relative_path: s for s in selections}
        if 'manifest.json' not in selected or 'history.jsonl' not in selected:
            raise ValueError('missing or linked run records')
        manifest_bytes = _read(selected['manifest.json'])
        try:
            manifest = json.loads(manifest_bytes)
            artifacts = manifest.get('runtime', {}).get('artifacts', {})
            history_record = artifacts.get('history', artifacts.get('history.jsonl', {}))
            expected = history_record.get('sha256') if isinstance(history_record, dict) else None
            if isinstance(history_record, dict) and 'sha256' in history_record and (not isinstance(expected, str) or not _SHA.fullmatch(expected)):
                raise ValueError('invalid history digest')
            history = _read(selected['history.jsonl'], expected)
            if history is None:
                raise ValueError('invalid history')
            records = [json.loads(line) for line in history.splitlines() if line.strip()]
        except (ValueError, TypeError, AttributeError, UnicodeError) as exc:
            raise ValueError('invalid run records') from exc
        for record in records:
            if not isinstance(record, dict):
                continue
            if any(_held(record.get(key)) for key in ('partition', 'stage', 'stage_name', 'role')):
                continue
            cid, score = record.get('id'), record.get('fitness')
            if not isinstance(cid, str) or not _SAFE_ID.fullmatch(cid) or redact_sensitive_text(cid) != cid or _held(cid) or not _number(score):
                continue
            if min_score is not None and score < min_score:
                continue
            metrics = record.get('metrics', {})
            if not isinstance(metrics, dict) or any(not _number(metrics.get(k)) or metrics[k] < v for k, v in thresholds.items()):
                continue
            try:
                workspace = CandidateWorkspace(files=record.get('files') or {record.get('primary_file', 'main.py'): record.get('code', '')}, primary_file=record.get('primary_file', 'main.py'), static_files=tuple(record.get('static_files', ())))
                digest = digest_workspace(workspace)
            except (ValueError, TypeError):
                continue
            if workspace_sha256 is not None and digest != workspace_sha256:
                continue
            metadata = record.get('metadata')
            changes = metadata.get('changed_files') if isinstance(metadata, dict) else None
            if file_pattern is not None and (not isinstance(changes, list) or not any(isinstance(p, str) and not _held(p) and fnmatch.fnmatchcase(p, file_pattern) for p in changes)):
                continue
            excerpt = None
            if text is not None:
                for ref in _references(record.get('evaluation')):
                    path = ref.get('artifact_path')
                    if any(_held(ref.get(key)) for key in ('path', 'stage_name', 'partition', 'role')):
                        continue
                    if not isinstance(path, str) or not path.startswith('evaluator_artifacts/') or _held(path) or path not in selected:
                        continue
                    if 'sha256' in ref and (not isinstance(ref['sha256'], str) or not _SHA.fullmatch(ref['sha256'])):
                        continue
                    data = _read(selected[path], ref.get('sha256'))
                    if data is None or b'\x00' in data:
                        continue
                    try:
                        content = data.decode('utf-8')
                    except UnicodeError:
                        continue
                    if _held(content):
                        continue
                    content = redact_sensitive_text(content)
                    pos = content.find(text)
                    if pos >= 0:
                        excerpt = content[max(0, pos - 128):pos + len(text) + 128]
                        break
                if excerpt is None:
                    continue
            rows.append({'candidate_id': cid, 'score': score, 'workspace_sha256': digest, 'excerpt': excerpt})
    rows.sort(key=lambda row: (-row['score'], row['candidate_id'], row['workspace_sha256'], row['excerpt'] or ''))
    return rows[:limit]
