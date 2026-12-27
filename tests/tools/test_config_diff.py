import json

import pytest

from libreevolve.core.config import ConfigError
from libreevolve.tools.config_diff import diff_config_profiles


def profiles(tmp_path, left, right):
    a, b = tmp_path / 'left.yaml', tmp_path / 'right.yaml'
    a.write_text(left)
    b.write_text(right)
    return a, b


def test_defaults_and_mapping_order(tmp_path):
    a, b = profiles(tmp_path, '{}', 'max_evaluations: 4\nseed: 42\n')
    assert not any(diff_config_profiles(a, b)['changes'].values())
    a, b = profiles(tmp_path, 'backends:\n - type: codex\n   model: gpt-5.6-luna\n   reasoning_effort: high\n', 'backends:\n - reasoning_effort: high\n   model: gpt-5.6-luna\n   type: codex\n')
    assert not any(diff_config_profiles(a, b)['changes'].values())


def test_nested_changes_budgets_and_fairness(tmp_path):
    a, b = profiles(tmp_path, 'max_evaluations: 4\nseed: 42\nbackends:\n - type: openai\n   model: alpha\n   max_tokens: 20\n', 'max_evaluations: 8\nseed: 43\nbackends:\n - type: openai\n   model: beta\n   max_tokens: 30\n')
    result = diff_config_profiles(a, b)
    assert {c['path'] for c in result['changes']['budgets']} == {'max_evaluations'}
    assert {c['path'] for c in result['changes']['backends']} == {'backends[0].model', 'backends[0].max_tokens'}
    assert set(result['fairness']) == {'max_evaluations', 'seed'}
    assert 'alpha' not in json.dumps(result) and 'beta' not in json.dumps(result)


def test_list_order_and_evaluation_limits(tmp_path):
    a, b = profiles(tmp_path, 'eval_stages: []\nmax_evaluator_timeouts: 1\n', 'eval_stages: []\nmax_evaluator_timeouts: 2\n')
    result = diff_config_profiles(a, b)
    assert result['fairness'] == ['max_evaluator_timeouts']
    a, b = profiles(tmp_path, 'prompt_guard_examples: [one, two]\n', 'prompt_guard_examples: [two, one]\n')
    assert diff_config_profiles(a, b)['changes']['prompt_and_context']


def test_invalid_values_and_unknown_fields_are_safe(tmp_path):
    for bad in ('max_evaluations: -1', 'unrecognized: private-value'):
        a, b = profiles(tmp_path, '{}', bad)
        with pytest.raises(ConfigError) as exc:
            diff_config_profiles(a, b)
        assert 'private-value' not in str(exc.value)


def test_links_and_credentials_rejected(tmp_path):
    a, b = profiles(tmp_path, '{}', 'backends:\n - api_key: very-private-value\n')
    with pytest.raises(ConfigError) as exc:
        diff_config_profiles(a, b)
    assert 'very-private-value' not in str(exc.value)
    link = tmp_path / 'link.yaml'
    link.symlink_to(a)
    with pytest.raises(ConfigError):
        diff_config_profiles(link, a)


def test_stage_order_and_timeout_are_fairness_changes(tmp_path):
    a, b = profiles(tmp_path,
        'eval_stages: [{name: first}, {name: second}]\neval_timeout_sec: 10\n',
        'eval_stages: [{name: second}, {name: first}]\neval_timeout_sec: 20\n')
    result = diff_config_profiles(a, b)
    assert result['fairness'] == ['eval_stages', 'eval_timeout_sec']
    assert {c['path'] for c in result['changes']['evaluator']} == {'eval_stages', 'eval_timeout_sec'}


def test_environment_reference_is_never_resolved_or_displayed(tmp_path, monkeypatch):
    monkeypatch.setenv('FIRST_KEY', 'environment-secret-value')
    a, b = profiles(tmp_path,
        'backends: [{type: openai, model: test, api_key_env: FIRST_KEY}]',
        'backends: [{type: openai, model: test, api_key_env: SECOND_KEY}]')
    result = diff_config_profiles(a, b)
    assert result['changes']['backends'][0]['path'] == 'backends[0].api_key_env'
    assert 'FIRST_KEY' not in json.dumps(result)
    assert 'environment-secret-value' not in json.dumps(result)
