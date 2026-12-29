import csv
from dataclasses import replace
from enum import Enum
import hashlib
from html import unescape
import io
import json
import random

import pytest

from libreevolve.problems.benchmarks.scientific_report import (
    ArmRunRecord, ComparisonSpec, ComputeBudget, ComputeUsage,
    UnfairComparisonError, require_fair_comparison,
)
from libreevolve.tools.benchmark_bundle import _csv_bytes, build_bundle
from libreevolve.tools import benchmark_bundle


def records():
    return [
        (problem, ArmRunRecord(
            arm=arm, seed=seed, model_id='model',
            request_parameters_sha256='a' * 64, evaluator_id='eval',
            evaluator_version='1', evaluator_config_sha256='b' * 64,
            heldout_split_sha256='c' * 64, metric='quality',
            metric_direction='maximize', score=seed + offset,
            compute_budget=ComputeBudget(evaluations=10),
            compute_usage=ComputeUsage(evaluations=5),
        ))
        for problem in ('p2', 'p1')
        for arm, offset in (('base', 0), ('other', 2), ('third', 1))
        for seed in (3, 1, 2)
    ]


def rows(bundle, name):
    return list(csv.DictReader(io.StringIO(bundle[name].decode('utf-8'))))


@pytest.mark.parametrize('sign', [1, -1])
def test_overflowing_derived_effect_is_unavailable_in_both_formats(sign):
    data = [
        (problem, replace(run, score=(run.seed * 1e-150 if run.arm == 'base'
                                      else sign * 1e170)))
        for problem, run in records() if problem == 'p1' and run.arm != 'third'
    ]
    bundle = build_bundle(data, baseline_arm='base', bootstrap_resamples=100)
    comparison, = json.loads(bundle['summary.json'])['heldout_paired_comparisons']
    stats, = rows(bundle, 'paired_stats.csv')
    assert comparison['hedges_g_av'] is None
    assert stats['hedges_g_av'] == ''
    assert comparison['mean_difference'] == sign * 1e170
    assert float(stats['mean_difference']) == comparison['mean_difference']
    manifest = json.loads(bundle['bundle_manifest.json'])
    assert manifest['files']['summary.json'] == hashlib.sha256(bundle['summary.json']).hexdigest()
    assert manifest['files']['paired_stats.csv'] == hashlib.sha256(bundle['paired_stats.csv']).hexdigest()


def test_nonfinite_interval_does_not_claim_to_exclude_zero(monkeypatch):
    def report_with_unavailable_values(*args, **kwargs):
        report = require_fair_comparison(*args, **kwargs)
        return replace(report, effect=replace(report.effect, ci_low=float('nan'),
                                              cohens_dz=float('inf')))

    monkeypatch.setattr(benchmark_bundle, 'require_fair_comparison', report_with_unavailable_values)
    data = [(p, r) for p, r in records() if p == 'p1' and r.arm != 'third']
    bundle = build_bundle(data, baseline_arm='base', bootstrap_resamples=100)
    comparison, = json.loads(bundle['summary.json'])['heldout_paired_comparisons']
    stats, = rows(bundle, 'paired_stats.csv')
    for field in ('ci_low', 'ci_excludes_zero', 'cohens_dz'):
        assert comparison[field] is None
        assert stats[field] == ''
    assert 'not computed' in bundle['report.md'].decode()


def test_deterministic_bundle_inventory_and_paired_statistics():
    data = records()
    first = build_bundle(data, baseline_arm='base', bootstrap_resamples=100)
    random.Random(45).shuffle(data)
    assert build_bundle(data, baseline_arm='base', bootstrap_resamples=100) == first
    assert set(first) == {'summary.json', 'runs.csv', 'holdout_summary.csv',
                          'paired_stats.csv', 'report.md', 'bundle_manifest.json'}
    manifest = json.loads(first['bundle_manifest.json'])
    assert manifest['files'] == {
        name: hashlib.sha256(content).hexdigest()
        for name, content in first.items() if name != 'bundle_manifest.json'
    }
    runs = rows(first, 'runs.csv')
    assert [(r['problem'], r['arm'], int(r['seed'])) for r in runs] == sorted(
        (p, r.arm, r.seed) for p, r in data
    )
    assert 'score' not in runs[0] and b'2.0' not in first['runs.csv']
    heldout = rows(first, 'holdout_summary.csv')
    assert len(heldout) == len(data) and 'heldout_score' in heldout[0]
    stats = rows(first, 'paired_stats.csv')
    assert len(stats) == 4
    assert all(row['score_scope'] == 'heldout' for row in stats)
    comparisons = json.loads(first['summary.json'])['heldout_paired_comparisons']
    assert [
        {key: '' if value is None else str(value) for key, value in comparison.items()}
        for comparison in comparisons
    ] == stats
    expected = require_fair_comparison(
        [r for p, r in data if p == 'p1'],
        ComparisonSpec('base', 'other', bootstrap_resamples=100),
    ).effect
    row = next(r for r in stats if r['problem'] == 'p1' and r['treatment_arm'] == 'other')
    assert expected is not None
    assert float(row['ci_low']) == expected.ci_low
    assert float(row['ci_high']) == expected.ci_high
    assert float(row['exact_sign_flip_p_value']) == expected.exact_sign_flip_p_value
    assert 'held-out' in first['report.md'].decode().lower()
    assert 'ranking' not in first['summary.json'].decode().lower()


def test_minimizing_heldout_comparison_agrees_across_artifacts():
    problem = 'paper-plane'
    data = [
        (problem, replace(run, metric='flight-time', metric_direction='minimize',
                          score=run.seed if run.arm == 'base' else 2 * run.seed))
        for label, run in records() if label == 'p1' and run.arm != 'third'
    ]
    bundle = build_bundle(data, baseline_arm='base', bootstrap_resamples=100)
    assert build_bundle(reversed(data), baseline_arm='base', bootstrap_resamples=100) == bundle

    summary = json.loads(bundle['summary.json'])
    assert summary['schema'] == 'libreevolve.benchmark_bundle.v1'
    assert summary['evidence_scope'] == 'offline_run_records'
    assert summary['problems'] == [{'problem': problem, 'arms': ['base', 'other'], 'run_count': 6}]
    comparison, = summary['heldout_paired_comparisons']
    stats, = rows(bundle, 'paired_stats.csv')
    assert comparison['score_scope'] == stats['score_scope'] == 'heldout'

    effect = require_fair_comparison(
        [run for _, run in data], ComparisonSpec('base', 'other', bootstrap_resamples=100)
    ).effect
    assert effect is not None
    assert effect.ci_low < effect.ci_high < 0
    expected = {
        'problem': problem, 'baseline_arm': 'base', 'treatment_arm': 'other',
        'metric': 'flight-time', 'metric_direction': 'minimize', 'pairs': 3,
        'mean_difference': -2.0, 'ci_low': effect.ci_low, 'ci_high': effect.ci_high,
        'exact_sign_flip_p_value': 0.25,
    }
    assert {field: comparison[field] for field in expected} == expected
    assert {field: stats[field] for field in expected} == {
        field: str(value) for field, value in expected.items()
    }
    header, alignment, row = bundle['report.md'].decode().splitlines()[-3:]
    assert [cell.strip() for cell in header.split('|')[1:-1]][3:5] == [
        'Metric', 'Metric direction'
    ]
    assert alignment.count('|') == header.count('|')
    assert [unescape(cell.strip()) for cell in row.split('|')[1:-1]] == [
        str(value) for value in expected.values()
    ]

    runs = rows(bundle, 'runs.csv')
    assert len(runs) == len(data) and all(set(row) == {'problem', 'arm', 'seed'} for row in runs)
    heldout = rows(bundle, 'holdout_summary.csv')
    assert len(heldout) == len(data)
    assert {(row['problem'], row['arm'], int(row['seed']), float(row['heldout_score']))
            for row in heldout} == {(label, run.arm, run.seed, run.score) for label, run in data}


def test_integer_enums_preserve_seed_joins_and_bootstrap_settings():
    class Setting(int, Enum):
        FIRST = 1
        RESAMPLES = 100

    data = [
        (problem, replace(run, seed=Setting.FIRST)
         if run.arm == 'other' and run.seed == 1 else run)
        for problem, run in records() if problem == 'p1' and run.arm != 'third'
    ]
    bundle = build_bundle(data, baseline_arm='base', bootstrap_seed=Setting.FIRST,
                          bootstrap_resamples=Setting.RESAMPLES)
    stats, = rows(bundle, 'paired_stats.csv')
    assert int(stats['pairs']) == 3
    for name in ('runs.csv', 'holdout_summary.csv'):
        observations = rows(bundle, name)
        for arm in ('base', 'other'):
            assert [r['seed'] for r in observations if r['arm'] == arm] == ['1', '2', '3']
    assert int(stats['bootstrap_seed']) == 1
    assert int(stats['bootstrap_resamples']) == 100
    assert stats['ci_excludes_zero'] == 'True'


def test_string_enum_problem_matches_csv_in_either_input_order():
    class Problem(str, Enum):
        ONE = 'p1'

    data = [
        (Problem.ONE if run.seed == 3 else problem, run)
        for problem, run in records() if problem == 'p1' and run.arm != 'third'
    ]
    bundle = build_bundle(data, baseline_arm='base', bootstrap_resamples=100)
    assert build_bundle(reversed(data), baseline_arm='base', bootstrap_resamples=100) == bundle
    problem = rows(bundle, 'paired_stats.csv')[0]['problem']
    assert problem == 'p1'
    assert bundle['report.md'].decode().splitlines()[-1].startswith(f'| {problem} |')


@pytest.mark.parametrize('change,code', [
    ({'evaluator_id': 'different'}, 'evaluator_mismatch'),
    ({'compute_budget': ComputeBudget(evaluations=11)}, 'compute_budget_mismatch'),
])
def test_unfair_comparisons_are_refused(change, code):
    data = [(p, replace(r, **change) if r.arm == 'other' else r) for p, r in records()]
    with pytest.raises(UnfairComparisonError) as exc:
        build_bundle(data, baseline_arm='base')
    assert code in exc.value.codes


def test_reject_missing_baseline_duplicate_and_invalid_input():
    data = records()
    with pytest.raises(UnfairComparisonError):
        build_bundle([(p, r) for p, r in data if r.arm != 'base'], baseline_arm='base')
    with pytest.raises(UnfairComparisonError):
        build_bundle(data + [data[0]], baseline_arm='base')
    with pytest.raises(ValueError):
        build_bundle([], baseline_arm='base')
    with pytest.raises(ValueError):
        build_bundle([('', data[0][1])], baseline_arm='base')
    with pytest.raises(ValueError):
        build_bundle([('p', object())], baseline_arm='base')
    with pytest.raises(ValueError):
        build_bundle([(p, r) for p, r in data if r.arm == 'base'], baseline_arm='base')


def test_allowlist_and_escaping():
    data = records()
    data = [("=p|<tag>\nnext", replace(r, arm='=arm' if r.arm == 'other' else r.arm))
            for p, r in data if p == 'p1' and r.arm != 'third']
    object.__setattr__(data[0][1], 'private_field', 'SECRET_PRIVATE_MARKER')
    bundle = build_bundle(data, baseline_arm='base', bootstrap_resamples=100)
    assert all(b'SECRET_PRIVATE_MARKER' not in content for content in bundle.values())
    assert rows(bundle, 'runs.csv')[0]['problem'].startswith("'=")
    report = bundle['report.md'].decode()
    assert '<tag>' not in report and '&#124;' in report and '&#10;' in report


def test_csv_identifiers_escape_reversibly_without_collisions():
    template = records()[0][1]
    data = [
        (problem, replace(template, arm=arm, seed=seed, metric=metric,
                          score=seed + offset))
        for problem, metric in [('=p', '=metric'), ("'=p", "'=metric")]
        for arm, offset in [('=arm', 0), ("'=arm", 2)]
        for seed in (1, 2, 3)
    ]
    bundle = build_bundle(data, baseline_arm='=arm', bootstrap_resamples=100)

    def decode(value):
        return value[1:] if value.startswith("'") else value

    runs = rows(bundle, 'runs.csv')
    assert {(decode(r['problem']), decode(r['arm']), int(r['seed'])) for r in runs} == {
        (problem, run.arm, run.seed) for problem, run in data
    }
    heldout = rows(bundle, 'holdout_summary.csv')
    assert {(decode(r['problem']), decode(r['arm']), int(r['seed']),
             decode(r['metric']), float(r['heldout_score'])) for r in heldout} == {
        (problem, run.arm, run.seed, run.metric, run.score) for problem, run in data
    }
    stats = rows(bundle, 'paired_stats.csv')
    assert {(decode(r['problem']), decode(r['baseline_arm']),
             decode(r['treatment_arm']), decode(r['metric'])) for r in stats} == {
        ('=p', '=arm', "'=arm", '=metric'),
        ("'=p", '=arm', "'=arm", "'=metric"),
    }

    values = ['plain', '=x', "'=x", "''=x", '  =x', "  '=x", '+x', '-x', '@x']
    encoded = list(csv.DictReader(io.StringIO(
        _csv_bytes(('value',), ({'value': value} for value in values)).decode()
    )))
    assert [decode(row['value']) for row in encoded] == values
    assert len({row['value'] for row in encoded}) == len(values)


def test_csv_round_trips_carriage_returns_in_identifiers():
    template = records()[0][1]
    problem, baseline, treatment, metric = (
        'trial\rsecond', 'base\rarm', 'other\rarm', 'quality\rmetric'
    )
    data = [
        (problem, replace(template, arm=arm, seed=seed, metric=metric,
                          score=seed + offset))
        for arm, offset in ((baseline, 0), (treatment, 2))
        for seed in (1, 2, 3)
    ]
    bundle = build_bundle(data, baseline_arm=baseline, bootstrap_resamples=100)

    def read(name):
        return list(csv.DictReader(io.StringIO(bundle[name].decode('utf-8'), newline='')))

    # Quote every field consistently, including on CSV writers that do not
    # automatically quote bare carriage returns with an LF line terminator.
    assert bundle['runs.csv'].startswith(b'"problem","arm","seed"\n')
    runs = read('runs.csv')
    assert len(runs) == len(data)
    assert [(r['problem'], r['arm'], int(r['seed'])) for r in runs] == sorted(
        (p, r.arm, r.seed) for p, r in data
    )
    heldout = read('holdout_summary.csv')
    assert len(heldout) == len(data)
    assert [(r['problem'], r['arm'], int(r['seed']), r['metric'],
             float(r['heldout_score'])) for r in heldout] == sorted(
        (p, r.arm, r.seed, r.metric, r.score) for p, r in data
    )
    stats = read('paired_stats.csv')
    assert len(stats) == 1
    assert (stats[0]['problem'], stats[0]['baseline_arm'],
            stats[0]['treatment_arm'], stats[0]['metric']) == (
        problem, baseline, treatment, metric
    )


def test_minimize_orientation_and_unpaired_or_over_budget_refusal():
    data = [(p, replace(r, metric_direction='minimize')) for p, r in records()]
    bundle = build_bundle(data, baseline_arm='base', bootstrap_resamples=100)
    row = next(r for r in rows(bundle, 'paired_stats.csv')
               if r['problem'] == 'p1' and r['treatment_arm'] == 'other')
    assert float(row['mean_difference']) == -2.0
    missing = [(p, r) for p, r in data if not (p == 'p1' and r.arm == 'other' and r.seed == 1)]
    with pytest.raises(UnfairComparisonError) as exc:
        build_bundle(missing, baseline_arm='base')
    assert 'seed_mismatch' in exc.value.codes
    over = [(p, replace(r, compute_usage=ComputeUsage(evaluations=11))
             if p == 'p1' and r.arm == 'other' and r.seed == 1 else r) for p, r in data]
    with pytest.raises(UnfairComparisonError) as exc:
        build_bundle(over, baseline_arm='base')
    assert 'budget_overrun' in exc.value.codes


def test_large_pair_count_marks_permutation_unavailable():
    template = records()[0][1]
    data = [('p', replace(template, arm=arm, seed=seed, score=seed + offset))
            for arm, offset in [('base', 0), ('other', 1)] for seed in range(17)]
    bundle = build_bundle(data, baseline_arm='base', bootstrap_resamples=100)
    assert rows(bundle, 'paired_stats.csv')[0]['exact_sign_flip_p_value'] == ''
    comparison, = json.loads(bundle['summary.json'])['heldout_paired_comparisons']
    assert comparison['exact_sign_flip_p_value'] is None
    assert bundle['report.md'].decode().splitlines()[-1].endswith(' | not computed |')
