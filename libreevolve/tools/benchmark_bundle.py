"""Deterministic, offline serialization of paired held-out benchmark records.

Callers supply public problem and arm identifiers and validated run records;
these identifiers and metric names are included verbatim in the output and
must themselves be suitable for sharing. This module does not read run
folders, publish files, verify the claims in records, or rank training runs.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
import csv
from dataclasses import replace
import hashlib
import html
import io
import json
import math
import operator
import string

from libreevolve.problems.benchmarks.scientific_report import (
    ArmRunRecord,
    ComparisonSpec,
    require_fair_comparison,
)


def _json_bytes(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, indent=2, ensure_ascii=True,
                       allow_nan=False) + "\n").encode("utf-8")


def _csv_bytes(fields: Sequence[str], rows: Iterable[Mapping[str, object]]) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n",
                            quoting=csv.QUOTE_ALL)
    writer.writeheader()
    for row in rows:
        safe = {}
        for field in fields:
            value = row[field]
            # Integer enums must use the same seed keys as plain integers.
            if isinstance(value, int) and not isinstance(value, bool):
                value = operator.index(value)
            # Spreadsheet applications can interpret text cells as formulas.
            elif isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@', "'")):
                value = "'" + value
            safe[field] = value
        writer.writerow(safe)
    return stream.getvalue().encode("utf-8")


def _markdown(value: object) -> str:
    # Numeric entities keep punctuation from being interpreted as Markdown or HTML.
    return ''.join(
        f'&#{ord(char)};' if char in string.punctuation or char in '\r\n'
        else html.escape(char, quote=True)
        for char in (value if isinstance(value, str) else str(value))
    )


def build_bundle(
    runs: Iterable[tuple[str, ArmRunRecord]],
    *,
    baseline_arm: str,
    confidence_level: float = 0.95,
    bootstrap_resamples: int = 2000,
    bootstrap_seed: int = 0,
    min_replicates: int = 3,
) -> dict[str, bytes]:
    """Return named UTF-8 artifacts and their SHA-256 inventory.

    Each problem needs a baseline and at least one other arm. Every other arm
    is paired with that baseline by seed and audited before any bytes are
    returned. The inventory covers all other artifacts, not itself. CSV scores
    are raw held-out observations; effects use the report's higher-is-better
    orientation. The heldout_paired_comparisons in summary.json mirror
    paired_stats.csv. An exact test that exceeds the pair limit has a null
    permutation p-value. Non-finite derived statistics are unavailable: JSON
    uses null, CSV uses an empty cell, and Markdown says "not computed".
    CSV text beginning, after whitespace, with =, +, -, @, or an apostrophe
    is prefixed with an apostrophe. Remove one leading apostrophe from a CSV
    text field to recover the original value.
    """
    if not isinstance(baseline_arm, str) or not baseline_arm.strip() or baseline_arm != baseline_arm.strip():
        raise ValueError("baseline_arm must be a non-empty, trimmed string")
    grouped: dict[str, list[ArmRunRecord]] = defaultdict(list)
    for problem, run in runs:
        if not isinstance(problem, str) or not problem.strip() or problem != problem.strip():
            raise ValueError("problem must be a non-empty, trimmed string")
        if not isinstance(run, ArmRunRecord):
            raise ValueError("runs must contain ArmRunRecord instances")
        grouped[problem].append(run)
    if not grouped:
        raise ValueError("at least one problem is required")

    stat_fields = (
        'problem', 'score_scope', 'baseline_arm', 'treatment_arm', 'metric', 'metric_direction',
        'pairs', 'mean_difference', 'ci_low', 'ci_high', 'ci_method',
        'confidence_level', 'bootstrap_resamples', 'bootstrap_seed', 'ci_excludes_zero',
        'difference_std', 'cohens_dz', 'hedges_g_av', 'cliffs_delta', 'wins',
        'ties', 'losses', 'exact_sign_flip_p_value',
    )
    run_rows: list[dict[str, object]] = []
    holdout_rows: list[dict[str, object]] = []
    stats_rows: list[dict[str, object]] = []
    summaries: list[dict[str, object]] = []
    for problem in sorted(grouped):
        problem_runs = sorted(grouped[problem], key=lambda r: (r.arm, r.seed))
        arms = sorted({r.arm for r in problem_runs})
        treatments = [arm for arm in arms if arm != baseline_arm]
        if not treatments:
            raise ValueError("each problem needs at least one treatment arm")
        template = ComparisonSpec(
            baseline_arm, treatments[0], confidence_level=confidence_level,
            bootstrap_resamples=bootstrap_resamples, bootstrap_seed=bootstrap_seed,
            min_replicates=min_replicates,
        )
        for arm in treatments:
            report = require_fair_comparison(problem_runs, replace(template, treatment_arm=arm))
            assert report.effect is not None
            stats = {
                'problem': problem, 'score_scope': 'heldout', 'baseline_arm': baseline_arm,
                'treatment_arm': arm, 'metric': report.metric,
                'metric_direction': report.metric_direction,
                **report.effect.to_record(),
            }
            row = {field: stats[field] for field in stat_fields}
            for field, value in row.items():
                if isinstance(value, float) and not math.isfinite(value):
                    row[field] = None
            if row['ci_low'] is None or row['ci_high'] is None:
                row['ci_excludes_zero'] = None
            stats_rows.append(row)
        for run in problem_runs:
            run_rows.append({'problem': problem, 'arm': run.arm, 'seed': run.seed})
            holdout_rows.append({
                'problem': problem, 'arm': run.arm, 'seed': run.seed,
                'metric': run.metric, 'metric_direction': run.metric_direction,
                'heldout_score': run.score,
            })
        summaries.append({'problem': problem, 'arms': arms, 'run_count': len(problem_runs)})

    lines = [
        '# Held-out benchmark comparisons', '',
        'Offline supplied records; effects are paired by seed and oriented higher is better.',
        'These observations do not rank training runs or establish independent reproduction.', '',
        '| Problem | Baseline | Treatment | Metric | Metric direction |'
        ' Pairs | Mean difference | CI low | CI high | Exact p-value |',
        '| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: |',
    ]
    markdown_fields = (
        'problem', 'baseline_arm', 'treatment_arm', 'metric', 'metric_direction',
        'pairs', 'mean_difference', 'ci_low', 'ci_high', 'exact_sign_flip_p_value',
    )
    for row in stats_rows:
        lines.append('| ' + ' | '.join(_markdown(row[f]) if row[f] is not None else 'not computed'
                                      for f in markdown_fields) + ' |')
    artifacts = {
        'summary.json': _json_bytes({
            'schema': 'libreevolve.benchmark_bundle.v1',
            'evidence_scope': 'offline_run_records',
            'problems': summaries,
            'heldout_paired_comparisons': stats_rows,
        }),
        'runs.csv': _csv_bytes(('problem', 'arm', 'seed'), run_rows),
        'holdout_summary.csv': _csv_bytes(
            ('problem', 'arm', 'seed', 'metric', 'metric_direction', 'heldout_score'),
            holdout_rows),
        'paired_stats.csv': _csv_bytes(stat_fields, stats_rows),
        'report.md': ('\n'.join(lines) + '\n').encode('utf-8'),
    }
    artifacts['bundle_manifest.json'] = _json_bytes({
        'schema': 'libreevolve.benchmark_bundle_manifest.v1',
        'files': {name: hashlib.sha256(content).hexdigest()
                  for name, content in sorted(artifacts.items())},
    })
    return artifacts
