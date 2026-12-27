"""Read-only comparison of saved run inspection evidence."""
from __future__ import annotations

import json
import math
from pathlib import Path

from libreevolve.core import run_inspection as inspection
from libreevolve.core.run_inspection import RunInspectionError


def _object(parent: dict, key: str) -> dict | None:
    value = parent.get(key)
    if value is not None and not isinstance(value, dict):
        raise RunInspectionError(f"Malformed manifest.json: {key} must be an object")
    return value


def _rate(rows: list[dict], section: str, key: str) -> dict | None:
    values = []
    for row in rows:
        obj = row.get(section)
        if section == 'metadata' and isinstance(obj, dict):
            obj = obj.get('archive_admission')
        value = obj.get(key) if isinstance(obj, dict) else None
        if value is not None and not isinstance(value, bool):
            raise RunInspectionError(f"Malformed history.jsonl: {section}.{key} must be a boolean")
        if value is None:
            return None
        values.append(value)
    return {'numerator': sum(values), 'denominator': len(values),
            'rate': sum(values) / len(values) if values else None}


def _budget(value: object, label: str) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise RunInspectionError(f"Malformed manifest.json: runtime.{label} must be an object")
    def validate(item: object) -> None:
        if isinstance(item, dict):
            for nested in item.values():
                validate(nested)
        elif item is not None and (isinstance(item, bool) or not isinstance(item, (int, float))
                                   or not math.isfinite(item) or item < 0):
            raise RunInspectionError(f"Malformed manifest.json: runtime.{label} contains an invalid value")
    validate(value)
    return value


def _read_run(path: Path) -> dict:
    result = inspection.inspect_run(path)
    manifest_path = path / 'manifest.json'
    manifest = inspection.read_manifest(manifest_path) if manifest_path.exists() else {}
    config = _object(manifest, 'config')
    problem = _object(manifest, 'problem') or {}
    runtime = _object(manifest, 'runtime') or {}
    # Run identifiers and storage locations do not describe experiment configuration.
    comparable_config = ({k: v for k, v in config.items() if k not in
                          {'log_dir', 'log_dir_metadata', 'run_id', 'run_collision_policy'}}
                         if config is not None else None)
    rows = [r for _, r in inspection._iter_history_records(
        path / 'history.jsonl', archive_cell_upper_bound=inspection._show_archive_cell_upper_bound(path))]
    eligible = ([row for row in rows if inspection._is_archive_admitted_valid(row)]
                if result.selection == 'archive-retained valid' else rows)
    best = max(eligible, key=lambda row: row['fitness'])
    selection = ('highest fitness among archive-admitted valid history rows'
                 if result.selection == 'archive-retained valid' else result.selection)
    evaluator = problem.get('evaluator_sources')
    schema = problem.get('objective_schema')
    if evaluator is not None and not isinstance(evaluator, list):
        raise RunInspectionError('Malformed manifest.json: evaluator_sources must be an array')
    if schema is not None and not isinstance(schema, dict):
        raise RunInspectionError('Malformed manifest.json: objective_schema must be an object')
    return {'run': str(path), 'selection': selection, 'status': result.runtime_status,
            'best_fitness': best['fitness'], 'metrics': best.get('metrics'),
            'valid_rate': _rate(rows, 'evaluation', 'is_valid'),
            'admitted_rate': _rate(rows, 'metadata', 'admitted'),
            'budget_consumed': _budget(runtime.get('consumed'), 'consumed'),
            'budget_limits': _budget(runtime.get('limits'), 'limits'),
            'evaluator': evaluator if evaluator and all(isinstance(source, dict) and source.get('sha256') for source in evaluator) else None, 'metric_schema': schema or None,
            'configuration': comparable_config}


def compare_runs(paths: tuple[Path, ...]) -> dict:
    if len(paths) < 2:
        raise RunInspectionError('Compare requires at least two run directories')
    runs = [_read_run(Path(path)) for path in paths]
    warnings = []
    for field, label in [('evaluator', 'evaluator identity'), ('configuration', 'configuration'),
                         ('metric_schema', 'metric definitions'), ('budget_limits', 'budget limits')]:
        values = [run[field] for run in runs]
        if any(value is None for value in values):
            warnings.append(f'{label}: unknown for at least one run; comparability is unproven')
        known = [value for value in values if value is not None]
        if known and any(value != known[0] for value in known[1:]):
            warnings.append(f'{label}: differs across runs; interpret differences with care')
    data = {'warnings': warnings, 'runs': runs}
    try:
        json.dumps(data, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise RunInspectionError('Malformed manifest.json: non-finite or invalid value') from exc
    return data


def render_markdown(data: dict) -> str:
    lines = ['Comparison of saved training results (rates are over logged history rows).']
    if data['warnings']:
        lines.extend(['', *[f'- Warning: {warning}' for warning in data['warnings']]])
    lines.extend(['', '| Run | Selection | Best fitness | Metrics | Valid | Admitted | Budget consumed | Budget limits |',
                  '| --- | --- | ---: | --- | --- | --- | --- | --- |'])
    def cell(value: object) -> str:
        if value is None:
            return 'unknown'
        if isinstance(value, dict) and set(value) == {'numerator', 'denominator', 'rate'}:
            return f"{value['numerator']}/{value['denominator']} ({value['rate']:.1%})"
        text = json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False) if isinstance(value, dict) else str(value)
        return text.replace('|', '\\|').replace('\n', ' ')
    for run in data['runs']:
        values = [run[k] for k in ('run', 'selection', 'best_fitness', 'metrics',
                                    'valid_rate', 'admitted_rate', 'budget_consumed', 'budget_limits')]
        lines.append('| ' + ' | '.join(cell(v) for v in values) + ' |')
    return '\n'.join(lines)
