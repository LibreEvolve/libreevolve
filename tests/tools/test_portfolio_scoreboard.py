import json
import math
import hashlib
from dataclasses import replace

import numpy as np
import pytest

from libreevolve.tools.portfolio_runner import (
    PortfolioSpec, TrialRecord, Verification, build_scoreboard,
    scoreboard_json, scoreboard_markdown,
)


def spec():
    return PortfolioSpec(
        problems=['bin_packing', 'sort|<ing>'], seeds=[7, 2],
        config_overrides={'max_generations': 2},
        targets={'bin_packing': 0.8, 'sort|<ing>': 1.0},
    )


def trial(problem, seed, training, holdout, tokens=10):
    return TrialRecord(problem=problem, seed=seed,
                       config_overrides={'max_generations': 2},
                       training=training, holdout=holdout,
                       elapsed_seconds=1.5, total_tokens=tokens,
                       saved_fitness=99.0)


def test_shuffled_records_threshold_and_independent_verification():
    passed = Verification('passed', 0.8)
    failed = Verification('failed')
    unavailable = Verification('unavailable')
    records = [trial('bin_packing', 7, passed, failed),
               trial('bin_packing', 2, failed, passed, None),
               trial('sort|<ing>', 7, Verification('passed', 1.0), unavailable),
               trial('sort|<ing>', 2, Verification('passed', 0.9), unavailable)]
    a = build_scoreboard(spec(), records)
    assert scoreboard_json(a) == scoreboard_json(build_scoreboard(spec(), records[::-1]))
    assert json.loads(scoreboard_json(a)) == a
    b, s = a['problems']
    assert b['threshold_successes'] == 1
    assert b['training_verification_failures'] == 1
    assert b['holdout_verification_failures'] == 1
    assert b['training_verification_passes'] == 1 and b['holdout_verification_passes'] == 1
    assert b['total_tokens'] is None and b['known_tokens'] == 10
    assert b['unknown_usage_trials'] == 1
    assert s['threshold_successes'] == 1 and s['holdout_unavailable'] == 2
    assert s['expected_trials'] == 2 and s['completed_trials'] == 2
    assert 'sort\\|&lt;ing&gt;' in scoreboard_markdown(a)
    assert a['trials'][0]['training']['status'] != a['trials'][0]['holdout']['status']


def test_missing_trials_are_in_denominator():
    report = build_scoreboard(spec(), [trial('bin_packing', 2, Verification('passed', 0.8), Verification('passed', 0.9))])
    b, s = report['problems']
    assert (b['expected_trials'], b['completed_trials'], b['missing_trials']) == (2, 1, 1)
    assert b['threshold_success_rate'] == 0.5
    assert s['threshold_success_rate'] == 0 and s['missing_trials'] == 2
    assert b['total_tokens'] is None and not b['elapsed_complete']


def test_numpy_training_score_serializes_threshold_results():
    report = build_scoreboard(spec(), [
        trial('bin_packing', 2, Verification('passed', np.mean([0.8])), Verification('unavailable')),
        trial('bin_packing', 7, Verification('passed', np.mean([0.7])), Verification('unavailable')),
    ])
    assert [row['threshold_success'] for row in report['trials']] == [True, False]
    assert all(type(row['threshold_success']) is bool for row in report['trials'])
    assert type(report['problems'][0]['threshold_successes']) is int
    assert report['problems'][0]['threshold_successes'] == 1
    assert json.loads(scoreboard_json(report)) == report


@pytest.mark.parametrize('kwargs', [
    {'problems': []}, {'problems': ['a', 'a']}, {'problems': ['']},
    {'seeds': []}, {'seeds': [1, 1]}, {'seeds': [True]},
    {'targets': {'bin_packing': math.nan, 'sort|<ing>': 1}},
    {'targets': {'bin_packing': 1}},
    {'config_overrides': {'seed': 3}},
    {'config_overrides': {'not_a_config': 1}},
    {'config_overrides': {'max_generations': -1}},
])
def test_invalid_spec(kwargs):
    values = dict(problems=['bin_packing', 'sort|<ing>'], seeds=[7, 2],
                  config_overrides={}, targets={'bin_packing': 1, 'sort|<ing>': 1})
    values.update(kwargs)
    with pytest.raises((ValueError, TypeError)):
        PortfolioSpec(**values)


def test_record_validation():
    good = trial('bin_packing', 2, Verification('passed', 0.8), Verification('unavailable'))
    for bad in [replace(good, problem='other'), replace(good, seed=8),
                replace(good, seed=True), replace(good, config_overrides={}),
                replace(good, elapsed_seconds=math.inf), replace(good, total_tokens=-1),
                replace(good, training=Verification('unavailable')),
                replace(good, training=Verification('passed', math.nan)),
                replace(good, holdout=Verification('failed', 1.0))]:
        with pytest.raises((ValueError, TypeError)):
            build_scoreboard(spec(), [bad])
    with pytest.raises(ValueError, match='duplicate'):
        build_scoreboard(spec(), [good, good])


def test_sorting_validator_has_no_holdout_entry_point():
    import ast
    from pathlib import Path

    validator = (Path(__file__).resolve().parents[2] / 'libreevolve' / 'problems'
                 / 'examples' / 'sorting' / 'validate.py')
    functions = {node.name for node in ast.parse(validator.read_text()).body
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert 'evaluate' in functions
    assert 'evaluate_holdout' not in functions


def test_complete_usage_and_markdown_escaping():
    report = build_scoreboard(spec(), [
        trial('bin_packing', seed, Verification('passed', 0.8), Verification('passed', 0.9), 0)
        for seed in (2, 7)
    ])
    assert report['problems'][0]['total_tokens'] == 0
    name = '*name* [link](url)\nnext|line'
    other = PortfolioSpec([name], [0], {}, {name: 1})
    text = scoreboard_markdown(build_scoreboard(other, []))
    assert r'\*name\* \[link\]\(url\)&#10;next\|line' in text


def test_scoreboard_excludes_private_overrides_but_compares_them():
    overrides = {
        'max_generations': 2,
        'evaluator_stdin_text': 'private-top-fixture',
        'eval_stages': [{'name': 'first', 'stdin_text': 'private-stage-fixture'}],
        'prompt_variants': ['private-prompt {task} {parent_code} {mutation_instructions}'],
        'prompt_variant_semantic_policy': 'compatibility',
        'prompt_guard_examples': ['private-example'],
        'prompt_holdout_labels': ['private-holdout-label'],
    }
    portfolio = PortfolioSpec(['p'], [1], overrides, {'p': 1})
    report = build_scoreboard(portfolio, [])
    rendered = scoreboard_json(report)
    for marker in ('private-top-fixture', 'private-stage-fixture', 'private-prompt',
                   'private-example', 'private-holdout-label'):
        assert marker not in rendered
    canonical = json.dumps(overrides, sort_keys=True, allow_nan=False, separators=(',', ':'))
    assert report['config_overrides_sha256'] == hashlib.sha256(canonical.encode()).hexdigest()
    assert report['config_overrides'] == {'max_generations': 2}
    reordered = dict(reversed(list(overrides.items())))
    assert build_scoreboard(replace(portfolio, config_overrides=reordered), []) == report
    record = TrialRecord('p', 1, reordered, Verification('passed', 1),
                         Verification('unavailable'), 1, 0)
    assert 'private-' not in scoreboard_json(build_scoreboard(portfolio, [record]))
    changed = dict(overrides, evaluator_stdin_text='different-private-fixture')
    with pytest.raises(ValueError, match='overrides differ'):
        build_scoreboard(portfolio, [replace(record, config_overrides=changed)])
    assert build_scoreboard(replace(portfolio, config_overrides=changed), [])['config_overrides_sha256'] != report['config_overrides_sha256']


def embedded_overrides(key):
    return {'eval_stages': [{'name': 'first', 'mode': 'embedded_evaluate', 'eval_inputs': {key: 5}}]}


def test_spec_rejects_integer_eval_input_key():
    with pytest.raises(ValueError, match='invalid shared config overrides'):
        replace(spec(), config_overrides=embedded_overrides(1))


def test_trial_integer_eval_input_key_cannot_match_string_key():
    portfolio = replace(spec(), config_overrides=embedded_overrides('1'))
    record = trial('bin_packing', 2, Verification('passed', 0.8), Verification('unavailable'))
    with pytest.raises(ValueError, match='invalid shared config overrides'):
        build_scoreboard(portfolio, [replace(record, config_overrides=embedded_overrides(1))])
