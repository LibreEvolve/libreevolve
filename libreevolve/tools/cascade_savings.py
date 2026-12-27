"""Read saved cascade evidence and estimate unexecuted evaluator work.

This module reads JSON only; it never imports or executes candidate programs.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from statistics import median

from libreevolve.core.stage_scheduler import StageGraph


def _number(value):
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(value) and value >= 0)


def _rows(path):
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def _work(record):
    """Return physical attempt count and complete attempt seconds, if known."""
    metadata = record.get('metadata') or {}
    samples = metadata.get('samples')
    if isinstance(samples, list):
        parts = [_work(sample) for sample in samples if isinstance(sample, dict)]
        if len(parts) != len(samples) or not parts:
            return None, None
        counts, seconds = zip(*parts)
        return (sum(counts) if all(x is not None for x in counts) else None,
                sum(seconds) if all(x is not None for x in seconds) else None)
    attempts = metadata.get('attempts')
    if not isinstance(attempts, list):
        return None, None
    spawned = [a for a in attempts if isinstance(a, dict)
               and a.get('error') != 'resource_budget_exhausted']
    if any(not isinstance(a, dict) for a in attempts):
        return None, None
    durations = [a.get('elapsed_sec') for a in spawned]
    return len(spawned), sum(durations) if all(_number(x) for x in durations) else None


def analyze_run(run_dir):
    """Return stage attrition and counterfactual estimates from a saved run directory."""
    path = Path(run_dir)
    manifest = json.loads((path / 'manifest.json').read_text(encoding='utf-8'))
    configured = manifest.get('config', {}).get('eval_stages', [])
    names = [s['name'] for s in configured if isinstance(s, dict) and isinstance(s.get('name'), str)]
    if len(names) == len(configured) and names:
        names = list(StageGraph.from_stage_specs(configured).order)
    report = manifest.get('evaluation_cascade_report') or {}
    reported = report.get('stages', []) if isinstance(report, dict) else []
    if not names and isinstance(reported, list):
        names = [s['name'] for s in reported if isinstance(s, dict) and isinstance(s.get('name'), str)]
    inconsistencies = []
    if not names or len(set(names)) != len(names):
        inconsistencies.append('Missing or duplicate configured stage names')
    stages = [dict(name=name, reached=0, passed=0, observed_attempts=0,
                   observed_evaluator_seconds=0.0, timing_sample_count=0,
                   attempt_sample_count=0) for name in names]
    observations = [[] for _ in names]
    timing_complete = [True for _ in names]
    attempts_complete = [True for _ in names]
    seen = set()
    for row in _rows(path / 'history.jsonl') + _rows(path / 'failure_history.jsonl'):
        if not isinstance(row, dict):
            inconsistencies.append('Non-object journal row')
            continue
        ident = row.get('id', row.get('program_id'))
        if not isinstance(ident, str) or not ident:
            inconsistencies.append('Journal row has no candidate id')
            continue
        if ident in seen:
            continue
        evaluation = row.get('evaluation') or {}
        metadata = evaluation.get('metadata') or {}
        cache = metadata.get('evaluation_cache') or (row.get('metadata') or {}).get('evaluation_cache') or {}
        if cache.get('cache_hit') is True:
            seen.add(ident)
            continue
        records = metadata.get('configured_stage_results')
        detailed = isinstance(records, list)
        if not detailed:
            records = evaluation.get('stages', [])
            records = [r for r in records if isinstance(r, dict) and r.get('name') in names]
        if not records:
            continue
        seen.add(ident)
        if not detailed and evaluation.get('is_valid') is False and records[-1].get('passed') is True:
            inconsistencies.append('Failure summary does not establish promotion for candidate ' + ident)
            continue
        if (len(records) > len(names) or any(not isinstance(r, dict) or r.get('name') != names[i]
                                             or not isinstance(r.get('passed'), bool)
                                             for i, r in enumerate(records))
                or any(r.get('passed') is not True for r in records[:-1])):
            inconsistencies.append('Invalid stage sequence for candidate ' + ident)
            continue
        for i, record in enumerate(records):
            stage = stages[i]
            stage['reached'] += 1
            stage['passed'] += int(record['passed'])
            count, seconds = _work(record)
            if count is None:
                attempts_complete[i] = False
            else:
                stage['observed_attempts'] += count
                stage['attempt_sample_count'] += 1
            if seconds is None:
                timing_complete[i] = False
            else:
                stage['observed_evaluator_seconds'] += seconds
                stage['timing_sample_count'] += 1
            observations[i].append((count, seconds))
    if isinstance(reported, list):
        for entry in reported:
            if not isinstance(entry, dict) or entry.get('name') not in names:
                continue
            stage = stages[names.index(entry['name'])]
            for key in ('reached', 'passed'):
                if key in entry and entry[key] != stage[key]:
                    inconsistencies.append('Manifest and journals disagree for ' + stage['name'] + ' ' + key)
    for i, stage in enumerate(stages):
        reached = stage['reached']
        stage['survival_rate'] = stage['passed'] / reached if reached else None
        if not attempts_complete[i]:
            stage['observed_attempts'] = None
        if not timing_complete[i]:
            stage['observed_evaluator_seconds'] = None
        # Count only failures at the immediately preceding stage; earlier failures
        # might themselves fail before reaching this stage.
        pruned = stages[i - 1]['reached'] - stages[i - 1]['passed'] if i else 0
        counts = [c for c, _ in observations[i] if c is not None and c > 0]
        durations = [t for c, t in observations[i] if c is not None and c > 0 and t is not None]
        stage['estimated_avoided_attempts'] = (None if inconsistencies else
            0 if pruned == 0 else pruned * min(counts) if counts else None)
        stage['estimated_avoided_evaluator_seconds'] = (None if inconsistencies else
            0.0 if pruned == 0 else pruned * median(durations) if durations else None)
    return {
        'stages': stages,
        'methodology_boundary': {
            'estimator': 'Immediately preceding failures times minimum observed attempts and median complete stage evaluator seconds',
            'sample_counts': {s['name']: {'attempts': s['attempt_sample_count'],
                                          'timings': s['timing_sample_count']} for s in stages},
            'limitations': ('Only failures immediately before a stage are counted; their unpruned outcomes are unknown. '
                            'Observed candidates may not represent pruned candidates; estimates are not measured '
                            'wall-clock improvements. Missing retry timings, cache hits, incomplete journals, '
                            'and missing stages limit inference; no execution is performed.'),
            'inconsistencies': inconsistencies,
        },
    }
