"""Offline divergence of saved programs from their initial seed pool.

Run with ``python -m libreevolve.tools.pool_divergence RUN [RUN ...]``.
History generation-zero rows define the pool, including seeds not admitted to
an archive. Only admitted rows are reported. No candidate code is imported.

AST distance is Levenshtein distance over preorder AST node/field/value tokens,
normalized by the longer token sequence; Python files are compared by matching
relative names. Metric distance is the mean of |a-b|/(2 * max(1, |a|, |b|)) over
identical finite public metric sets. Behavior uses the same edit distance over
JSON structure and scalar values. Output is eligible only when explicitly
marked public and complete in evaluation.output_partition, evaluation.output_complete
and evaluation.output.
All components compare to the same nearest AST seed, ties broken by seed id.
If any seed lacks comparable source, the nearest seed is unknown. Thresholds
are inclusive, OR-combined: a known crossing is true; otherwise any missing
component makes the result unknown. These are descriptive, not validation.
"""
from __future__ import annotations

import argparse
import ast
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
from typing import Any

from libreevolve.core.evidence_partition import is_held_out_metric_name

SCHEMA = 'libreevolve.pool_divergence_report.v1'
_MAX_TOKENS = 4000


@dataclass(frozen=True)
class Thresholds:
    ast: float = 0.2
    metric: float = 0.2
    behavior: float = 0.2

    def __post_init__(self) -> None:
        for value in asdict(self).values():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError('thresholds must be finite numbers between 0 and 1')


def _distance(a: list[str], b: list[str]) -> float | None:
    if max(len(a), len(b)) > _MAX_TOKENS:
        return None
    if not a and not b:
        return 0.0
    if len(b) > len(a):
        a, b = b, a
    previous = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        current = [i]
        for j, y in enumerate(b, 1):
            current.append(min(current[-1] + 1, previous[j] + 1, previous[j-1] + (x != y)))
        previous = current
    return previous[-1] / len(a)


def _ast_tokens(record: dict) -> list[str] | None:
    files = record.get('files')
    if files is None and isinstance(record.get('code'), str):
        files = {record.get('primary_file', 'main.py'): record['code']}
    if not isinstance(files, dict) or not files or any(not isinstance(k, str) or not isinstance(v, str) or not k.endswith('.py') or is_held_out_metric_name(k) for k, v in files.items()):
        return None
    tokens: list[str] = []

    def visit(node: Any) -> None:
        if isinstance(node, ast.AST):
            tokens.append(type(node).__name__)
            for name, value in ast.iter_fields(node):
                tokens.append('field:' + name)
                visit(value)
        elif isinstance(node, list):
            tokens.append('list')
            for value in node:
                visit(value)
            tokens.append('end')
        else:
            tokens.append(repr(node))

    try:
        for name, source in sorted(files.items()):
            tokens.append('file:' + name)
            visit(ast.parse(source))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    return tokens if len(tokens) <= _MAX_TOKENS else None


def _metrics(record: dict) -> dict[str, float] | None:
    values = record.get('metrics')
    if not isinstance(values, dict):
        return None
    result = {}
    for name, value in values.items():
        if not isinstance(name, str):
            return None
        if is_held_out_metric_name(name) or name == 'is_valid':
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        try:
            number = float(value)
        except (OverflowError, ValueError):
            return None
        if not math.isfinite(number):
            return None
        result[name] = number
    return result or None


def _metric_distance(a: dict, b: dict) -> float | None:
    x, y = _metrics(a), _metrics(b)
    if x is None or y is None or x.keys() != y.keys():
        return None
    # Divide before subtracting to avoid overflowing for extreme values.
    return math.fsum(abs(x[k] / max(1, abs(x[k]), abs(y[k])) - y[k] / max(1, abs(x[k]), abs(y[k]))) / 2 for k in sorted(x)) / len(x)


def _output_tokens(record: dict) -> list[str] | None:
    evaluation = record.get('evaluation')
    if not isinstance(evaluation, dict) or evaluation.get('output_partition') != 'public' or 'output' not in evaluation or evaluation.get('output_complete') is not True:
        return None
    tokens: list[str] = []

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            if any(not isinstance(k, str) or is_held_out_metric_name(k) for k in value):
                raise ValueError
            tokens.append('object')
            for key in sorted(value):
                tokens.append('key:' + key)
                visit(value[key])
            tokens.append('end')
        elif isinstance(value, list):
            tokens.append('array')
            for item in value:
                visit(item)
            tokens.append('end')
        elif value is None or isinstance(value, (str, bool, int, float)):
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError
            tokens.append(json.dumps(value, ensure_ascii=True, allow_nan=False))
        else:
            raise ValueError
        if len(tokens) > _MAX_TOKENS:
            raise ValueError

    try:
        visit(evaluation['output'])
    except (ValueError, RecursionError, OverflowError):
        return None
    return tokens


def _admitted(row: dict) -> bool:
    metadata = row.get('metadata')
    admission = metadata.get('archive_admission') if isinstance(metadata, dict) else None
    return isinstance(admission, dict) and admission.get('admitted') is True


def analyze_run(run_dir: str | Path, thresholds: Thresholds = Thresholds()) -> dict:
    rows = []
    ids = set()
    with (Path(run_dir) / 'history.jsonl').open(encoding='utf-8') as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line, parse_constant=lambda _: (_ for _ in ()).throw(ValueError('non-finite JSON')))
            if not isinstance(row, dict) or not isinstance(row.get('id'), str) or not row['id'] or row['id'] in ids:
                raise ValueError('history rows must have unique nonempty ids')
            ids.add(row['id'])
            rows.append(row)
    seeds = sorted((r for r in rows if r.get('generation') == 0), key=lambda r: r['id'])
    seed_tokens = [(s, _ast_tokens(s)) for s in seeds]
    candidates = []
    for row in sorted((r for r in rows if _admitted(r)), key=lambda r: r['id']):
        source = _ast_tokens(row)
        distances = []
        if source is not None and seed_tokens and all(tokens is not None for _, tokens in seed_tokens):
            for seed, tokens in seed_tokens:
                distance = _distance(source, tokens)
                if distance is None:
                    distances = []
                    break
                distances.append((distance, seed['id'], seed))
        nearest = min(distances, key=lambda d: (d[0], d[1])) if distances else None
        ast_distance = nearest[0] if nearest else None
        seed = nearest[2] if nearest else None
        metric = _metric_distance(row, seed) if seed else None
        output, seed_output = _output_tokens(row), _output_tokens(seed) if seed else None
        behavior = _distance(output, seed_output) if output is not None and seed_output is not None else None
        values = (ast_distance, metric, behavior)
        limits = (thresholds.ast, thresholds.metric, thresholds.behavior)
        crossing = any(v is not None and v >= limit for v, limit in zip(values, limits))
        classified = True if crossing else None if any(v is None for v in values) else False
        candidates.append({'candidate_id': row['id'], 'nearest_seed_id': nearest[1] if nearest else None,
                           'ast_distance': ast_distance, 'metric_distance': metric,
                           'behavior_distance': behavior, 'substantially_different': classified})
    return {'schema': SCHEMA, 'thresholds': asdict(thresholds), 'seed_count': len(seeds), 'candidates': candidates}


def summarize_runs(runs: dict[str, dict]) -> dict:
    table = []
    for name, report in sorted(runs.items()):
        if report.get('schema') != SCHEMA:
            raise ValueError('unsupported report schema')
        rows = report['candidates']
        table.append({'run_id': name, 'candidate_count': len(rows),
                      'substantially_different': sum(r['substantially_different'] is True for r in rows),
                      'not_substantially_different': sum(r['substantially_different'] is False for r in rows),
                      'unknown': sum(r['substantially_different'] is None for r in rows),
                      **{key + '_mean': (math.fsum(sorted(r[key] for r in rows if r[key] is not None)) / sum(r[key] is not None for r in rows) if any(r[key] is not None for r in rows) else None) for key in ('ast_distance', 'metric_distance', 'behavior_distance')},
                      'thresholds': report['thresholds']})
    return {'schema': 'libreevolve.pool_divergence_summary.v1', 'runs': table}


def report_json(report: dict) -> str:
    return json.dumps(report, sort_keys=True, indent=2, ensure_ascii=True, allow_nan=False) + '\n'


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('runs', nargs='+', type=Path)
    parser.add_argument('--ast-threshold', type=float, default=.2)
    parser.add_argument('--metric-threshold', type=float, default=.2)
    parser.add_argument('--behavior-threshold', type=float, default=.2)
    args = parser.parse_args()
    thresholds = Thresholds(args.ast_threshold, args.metric_threshold, args.behavior_threshold)
    names = [p.name for p in args.runs]
    if len(set(names)) != len(names):
        parser.error('run directory names must be unique')
    reports = {p.name: analyze_run(p, thresholds) for p in args.runs}
    print(report_json({'reports': reports, 'summary': summarize_runs(reports)}), end='')


if __name__ == '__main__':
    main()
