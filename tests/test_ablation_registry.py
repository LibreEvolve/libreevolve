"""Offline tests for the Figure 8 ablation registry (#261). No model calls."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from libreevolve.problems.benchmarks import ablation_registry as reg
from libreevolve.tools import ablation_comparison as ac
from libreevolve.tools import ablation_runner as ar
from tests import _ablation_fixtures as fx


def _data() -> dict:
    return json.loads(reg.REGISTRY_PATH.read_text(encoding='utf-8'))


def _codes(data: dict) -> set[str]:
    return {issue.code for issue in reg.validate_registry_data(data).issues}


def test_shipped_registry_is_valid_and_maps_every_runner_arm():
    validation = reg.validate_registry()
    assert validation.ok, validation.issues
    registry = reg.load_registry()
    assert registry.variant_ids == (
        'full_system', 'no_evolution', 'no_context_in_prompt', 'no_meta_prompt_evolution',
        'no_full_file_evolution', 'small_base_llm_only')
    assert sorted(v.runner_arm for v in registry.variants) == sorted(ar.ALL_ARMS)
    assert registry.baseline.variant_id == 'full_system'
    assert registry.reference_mode == ac.REFERENCE_MODE == 'loss_only_evolution'
    assert registry.comparison_modes == ac.MODES
    for variant in registry.variants:
        assert variant.description and variant.rationale
        assert variant.runnable is (variant.status == reg.STATUS_IMPLEMENTED)
    assert not registry.variant('no_context_in_prompt').runnable
    assert not registry.variant('no_full_file_evolution').runnable


def test_config_transforms_produce_runner_overrides():
    registry = reg.load_registry()
    full = reg.apply_config_transform(registry.variant('full_system'), fx.BASE_CONFIG, small_model='small-fake')
    assert full.runnable and full.overrides == {} and full.config_values == fx.BASE_CONFIG
    no_meta = reg.apply_config_transform(registry.variant('no_meta_prompt_evolution'), fx.BASE_CONFIG)
    assert no_meta.overrides == {'meta_prompt_interval': 0}
    assert no_meta.config_values['meta_prompt_interval'] == 0
    small = reg.apply_config_transform(registry.variant('small_base_llm_only'), fx.BASE_CONFIG,
                                       small_model='small-fake')
    assert small.overrides == {'backends': [fx.SMALL]}
    best_of_n = reg.apply_config_transform(registry.variant('no_evolution'), fx.BASE_CONFIG)
    assert best_of_n.execution == reg.EXECUTION_BEST_OF_N and best_of_n.overrides == {}
    for gap in ('no_context_in_prompt', 'no_full_file_evolution'):
        result = reg.apply_config_transform(registry.variant(gap), fx.BASE_CONFIG)
        assert not result.runnable and result.gap_reason and result.config_values is None
    # The base config is never mutated.
    assert fx.BASE_CONFIG['meta_prompt_interval'] == 2


def test_transforms_become_gaps_when_they_would_equal_full():
    registry = reg.load_registry()
    base = {'backends': [fx.LARGE]}
    assert not reg.apply_config_transform(registry.variant('no_meta_prompt_evolution'), base).runnable
    assert not reg.apply_config_transform(registry.variant('small_base_llm_only'), base,
                                          small_model='large-fake').runnable
    assert not reg.apply_config_transform(registry.variant('small_base_llm_only'), fx.BASE_CONFIG).runnable
    with pytest.raises(reg.AblationRegistryError):
        reg.apply_config_transform(registry.variant('small_base_llm_only'), fx.BASE_CONFIG,
                                   small_model='missing-model')


@pytest.mark.parametrize('base, small', [
    (fx.BASE_CONFIG, 'small-fake'),
    ({'backends': [fx.LARGE, fx.SMALL]}, 'small-fake'),
    ({'backends': [fx.LARGE], 'meta_prompt_interval': 3}, None),
    ({'backends': [fx.LARGE, fx.SMALL], 'llm_role_backend_indices': {'mutation': [0]}}, 'small-fake'),
])
def test_registry_transforms_agree_with_the_runner_plan(base, small):
    assert reg.check_runner_parity(reg.load_registry(), base, small_model=small) == []


def test_runner_spec_for_maps_registry_ids_to_runner_arms():
    registry = reg.load_registry()
    spec = reg.runner_spec_for(registry, ['full_system', 'no_evolution', 'no_meta_prompt_evolution'],
                               base_config=fx.BASE_CONFIG, seeds=[1, 2], max_llm_calls=3,
                               max_evaluations=4)
    assert spec.arms == ('full', 'no_evolution', 'no_meta_prompt')
    assert spec.seeds == (1, 2) and spec.allow_non_local_providers is False
    with pytest.raises(reg.AblationRegistryError):
        reg.runner_spec_for(registry, ['loss_only'], base_config=fx.BASE_CONFIG, seeds=[1],
                            max_llm_calls=1, max_evaluations=2)


def test_registry_refuses_budget_overrides_and_structural_errors():
    data = _data()
    no_meta = next(v for v in data['variants'] if v['id'] == 'no_meta_prompt_evolution')
    no_meta['config_transform']['values']['max_llm_calls'] = 99
    no_meta['config_transform']['values']['not_a_field'] = 1
    codes = _codes(data)
    assert {'budget_key_override', 'unknown_config_field'} <= codes

    data = _data()
    data['variants'][1]['variant_role'] = 'baseline'
    data['variants'][2]['status'] = 'implemented'
    data['variants'][3]['runner_arm'] = 'full'
    data['variants'][4]['config_transform'] = {'op': 'gap'}
    codes = _codes(data)
    assert {'invalid_baseline_count', 'invalid_status', 'duplicate_runner_arm',
            'unmapped_runner_arm', 'missing_gap_reason'} <= codes

    data = _data()
    data['variants'][0]['config_transform'] = {'op': 'set', 'values': {'meta_prompt_interval': 0}}
    data['variants'][1]['execution'] = 'evolution_loop'
    data['controlled_comparison']['reference_mode'] = 'context_only'
    data['panel_variant_ids']['kissing_number_sphere_packing'] = ['no_evolution', 'full_system']
    codes = _codes(data)
    assert {'baseline_not_identity', 'transform_execution_mismatch', 'invalid_reference_mode',
            'panel_baseline_first'} <= codes
    assert _codes([]) == {'invalid_shape'}


def test_load_registry_raises_with_issue_codes(tmp_path: Path):
    bad = tmp_path / 'bad.json'
    data = _data()
    data['schema'] = 'something.else'
    bad.write_text(json.dumps(data), encoding='utf-8')
    with pytest.raises(reg.AblationRegistryError, match='invalid_schema'):
        reg.load_registry(bad)
    broken = tmp_path / 'broken.json'
    broken.write_text('{', encoding='utf-8')
    assert reg.validate_registry(broken).issues[0].code == 'read_error'


def test_runner_report_is_an_equal_budget_controlled_comparison():
    check = reg.validate_controlled_comparison(fx.runner_report())
    assert check.ok and check.equal_budget
    assert check.arms == ('full', 'no_evolution', 'no_meta_prompt', 'small_llm_only')
    assert check.evidence_label == ar.EVIDENCE_OFFLINE_FIXTURE
    assert check.genuine_model_run is False and check.live_model_verified is False
    assert check.to_json()['schema'] == reg.CONTROLLED_COMPARISON_SCHEMA


def test_forged_live_label_is_lowered_never_raised():
    report = fx.runner_report()
    report['live_model_verified'] = True
    report['genuine_model_run'] = True
    check = reg.validate_controlled_comparison(report)
    assert not check.ok
    assert check.live_model_verified is False and check.genuine_model_run is False
    assert {i.code for i in check.issues} == {'evidence_label_downgraded'}


def test_live_labels_follow_recorded_provider_responses():
    live = reg.validate_controlled_comparison(fx.runner_report(offline=False))
    assert live.ok and live.live_model_verified and live.genuine_model_run
    assert live.evidence_label == ar.EVIDENCE_LIVE_RESPONSES
    silent = reg.validate_controlled_comparison(fx.runner_report(offline=False, responses=0))
    assert silent.ok and not silent.live_model_verified and not silent.genuine_model_run
    assert silent.evidence_label == ar.EVIDENCE_NO_RESPONSE


def test_edited_runner_report_over_budget_is_not_equal_budget():
    report = fx.runner_report()
    report['runs'][0]['llm_calls_used'] = fx.MAX_CALLS + 1
    check = reg.validate_controlled_comparison(report)
    assert not check.ok and not check.equal_budget
    assert 'run_over_budget' in {i.code for i in check.issues}
    report = fx.runner_report()
    del report['budget_verification']
    assert 'missing_budget_verification' in {i.code for i in reg.validate_controlled_comparison(report).issues}


def test_loss_only_harness_report_is_checked_for_matched_budget():
    spec_path = Path(__file__).resolve().parents[1] / 'docs' / 'research' / '2506.13131' / \
        'ablation-comparison' / 'spec.json'
    spec = ac.parse_spec(spec_path.read_text(encoding='utf-8'))
    report = ac.run_comparison(spec, ac.DeterministicMockLLM(), evidence_kind='offline_mock')
    check = reg.validate_controlled_comparison(report)
    assert check.ok and check.arms == ac.MODES and check.live_model_verified is False
    tampered = copy.deepcopy(report)
    tampered['budget_accounting']['per_arm']['loss_only_evolution']['llm_calls'] -= 1
    tampered['live_model_verified'] = True
    codes = {i.code for i in reg.validate_controlled_comparison(tampered).issues}
    assert {'budget_not_matched', 'evidence_label_downgraded'} <= codes
    assert reg.validate_controlled_comparison({'kind': 'other'}).issues[0].code == 'unknown_report_kind'


def test_module_cli_lists_validates_and_checks(tmp_path: Path, capsys):
    assert reg.main(['list']) == 0
    out = capsys.readouterr().out
    assert 'no_evolution\tno_evolution\tbest_of_n' in out
    assert reg.main(['validate']) == 0
    report_path = tmp_path / 'report.json'
    report_path.write_text(json.dumps(fx.runner_report()), encoding='utf-8')
    assert reg.main(['check', str(report_path)]) == 0
    assert json.loads(capsys.readouterr().out.split('ok\n', 1)[-1])['equal_budget'] is True
    assert reg.main(['check', str(tmp_path / 'missing.json')]) == 1
