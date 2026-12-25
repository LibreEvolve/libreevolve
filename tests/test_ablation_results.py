"""Offline tests for ablation results built from runner receipts (#261)."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from libreevolve.problems.benchmarks import ablation_results as res
from libreevolve.tools import ablation_runner as ar
from tests import _ablation_fixtures as fx

MATRIX = 'matrix_tensor_decomposition'
KISSING = 'kissing_number_sphere_packing'


def _results(**report_kwargs) -> dict:
    source = res.ResultSource('toy_matrix', MATRIX, fx.runner_report(**report_kwargs), 'fictional target')
    return res.build_ablation_results([source])


def _codes(record: dict) -> set[str]:
    return {issue.code for issue in res.validate_ablation_results(record).issues}


def test_results_record_is_built_from_runner_receipts():
    record = _results()
    validation = res.validate_ablation_results(record)
    assert validation.ok, validation.issues
    assert record['schema'] == res.RESULTS_SCHEMA
    assert record['source_parity_verified'] is False
    assert record['evidence'] == {'evidence_label': ar.EVIDENCE_OFFLINE_FIXTURE, 'offline_fixture': True,
                                  'genuine_model_run': False, 'live_model_verified': False}
    assert len(record['runs']) == 4 * 3
    assert validation.record_count == len(record['records']) == 4 * 3 * len(res.BUDGET_FRACTIONS)
    assert len(record['curve_summaries']) == 4 * len(res.BUDGET_FRACTIONS)
    assert {g['variant_id'] for g in record['gaps']} == {'no_context_in_prompt', 'no_full_file_evolution'}
    assert set(record['comparisons']['toy_matrix']) == {'vs_no_evolution', 'vs_full_system', 'vs_seed'}
    vs_full = record['comparisons']['toy_matrix']['vs_full_system']
    assert set(vs_full) == {'no_evolution', 'no_meta_prompt_evolution', 'small_base_llm_only'}
    assert vs_full['no_evolution']['paired_seeds'] == [1, 2, 3]
    assert record['pairing_rule'] == ar.PAIRING_RULE
    source = record['sources'][0]
    assert source['max_evaluations'] == fx.MAX_EVALS and source['label_downgrades'] == []
    assert len(source['runner_report_sha256']) == 64


def test_fraction_records_follow_the_best_so_far_curve():
    record = _results()
    rows = [r for r in record['records'] if r['variant_id'] == 'full_system' and r['seed'] == 2]
    assert [r['budget_fraction'] for r in rows] == list(res.BUDGET_FRACTIONS)
    assert [r['consumed_budget']['consumed'] for r in rows] == [1, 2, 3, 4]
    expected = [0.25, round(0.5 + 2 / 64, 6), round(0.75 + 2 / 64, 6), round(0.875 + 2 / 64, 6)]
    assert [r['score'] for r in rows] == pytest.approx(expected, abs=1e-12)
    final = next(s for s in record['curve_summaries']
                 if s['variant_id'] == 'full_system' and s['budget_fraction'] == 1.0)
    assert final['n'] == 3
    assert final['mean_score'] == pytest.approx(0.875 + 2 / 64, abs=1e-9)


def test_early_stopped_run_keeps_its_last_value_and_actual_consumption():
    def shorten(record):
        if record.arm == 'full' and record.seed == 1:
            record.best_so_far = record.best_so_far[:2]
            record.best_public_score = record.best_so_far[-1]
            record.evaluations_used = 2

    record = _results(mutate=shorten)
    assert res.validate_ablation_results(record).ok
    rows = [r for r in record['records'] if r['variant_id'] == 'full_system' and r['seed'] == 1]
    assert [r['consumed_budget']['consumed'] for r in rows] == [1, 2, 2, 2]
    assert rows[-1]['score'] == rows[1]['score']


def test_figure8_coverage_reports_missing_series():
    record = _results()
    panel = record['figure8_coverage'][MATRIX]
    assert panel['executed'] == ['full_system', 'no_meta_prompt_evolution', 'small_base_llm_only', 'no_evolution']
    assert panel['missing'] == ['no_context_in_prompt', 'no_full_file_evolution']
    assert record['figure8_complete'] is False
    other = res.build_ablation_results([res.ResultSource('toy', 'custom_family', fx.runner_report())])
    assert other['figure8_coverage'] == {} and other['figure8_complete'] is False


def test_live_labels_are_carried_from_provider_responses():
    record = _results(offline=False)
    assert res.validate_ablation_results(record).ok
    assert record['evidence']['live_model_verified'] is True
    assert record['evidence']['evidence_label'] == ar.EVIDENCE_LIVE_RESPONSES
    assert all(r['genuine_model_run'] for r in record['runs'])
    silent = _results(offline=False, responses=0)
    assert silent['evidence']['live_model_verified'] is False
    assert silent['evidence']['genuine_model_run'] is False
    assert silent['evidence']['evidence_label'] == ar.EVIDENCE_NO_RESPONSE


def test_forged_source_labels_are_lowered_and_listed():
    report = fx.runner_report()
    report['live_model_verified'] = True
    report['genuine_model_run'] = True
    report['runs'][0]['genuine_model_run'] = True
    record = res.build_ablation_results([res.ResultSource('toy', MATRIX, report)])
    assert record['evidence']['live_model_verified'] is False
    assert record['evidence']['genuine_model_run'] is False
    assert not any(r['genuine_model_run'] for r in record['runs'])
    assert len(record['sources'][0]['label_downgrades']) == 2
    assert res.validate_ablation_results(record).ok


def test_one_record_never_mixes_fixture_and_live_sources():
    with pytest.raises(res.AblationResultsError, match='mix offline fixtures'):
        res.build_ablation_results([
            res.ResultSource('a', MATRIX, fx.runner_report()),
            res.ResultSource('b', KISSING, fx.runner_report(offline=False)),
        ])


def test_two_targets_cover_both_panels():
    record = res.build_ablation_results([
        res.ResultSource('toy_matrix', MATRIX, fx.runner_report()),
        res.ResultSource('toy_kissing', KISSING,
                         fx.runner_report(arms=('full', 'no_evolution', 'no_context'))),
    ])
    assert res.validate_ablation_results(record).ok
    assert record['figure8_coverage'][KISSING]['missing'] == ['no_context_in_prompt']
    assert {t['target_id'] for t in record['targets']} == {'toy_matrix', 'toy_kissing'}


def test_typed_invalid_receipts_stay_listed_and_unscored():
    def break_one(record):
        if record.arm == 'small_llm_only' and record.seed == 3:
            record.best_public_score = 9.0  # disagrees with its curve

    record = _results(mutate=break_one)
    bad = next(r for r in record['runs'] if r['variant_id'] == 'small_base_llm_only' and r['seed'] == 3)
    assert bad['status'] == ar.STATUS_INVALID
    assert bad['invalid_reason'] == ar.REASON_SCORE_CURVE_MISMATCH
    assert bad['best_public_score'] is None
    assert not any(r['variant_id'] == 'small_base_llm_only' and r['seed'] == 3 for r in record['records'])
    assert res.validate_ablation_results(record).ok


def test_edited_saved_receipts_are_rechecked():
    report = fx.runner_report()
    report['runs'][0]['llm_calls_used'] = fx.MAX_CALLS + 5
    report['runs'][1]['evaluations_used'] = -1
    report['runs'][2]['best_so_far'] = [0.9, 0.1, 0.2, 0.3]
    report['runs'][3]['seed'] = 99
    record = res.build_ablation_results([res.ResultSource('toy', MATRIX, report)])
    reasons = [r['invalid_reason'] for r in record['runs'][:4]]
    assert reasons == [res.REASON_RECEIPT_OVER_BUDGET, res.REASON_RECEIPT_INVALID_COUNT,
                       res.REASON_RECEIPT_CURVE, res.REASON_RECEIPT_UNEXPECTED]
    assert all(r['status'] == ar.STATUS_INVALID for r in record['runs'][:4])
    assert res.validate_ablation_results(record).ok


@pytest.mark.parametrize('edit, code', [
    (lambda r: r['evidence'].update(live_model_verified=True), 'fixture_presented_as_live'),
    (lambda r: r['runs'][0].update(genuine_model_run=True), 'fixture_presented_as_live'),
    (lambda r: r['evidence'].update(evidence_label='live_provider_responses_recorded'), 'evidence_label_mismatch'),
    (lambda r: r['curve_summaries'][0].update(mean_score=123.0), 'curve_summary_value_mismatch'),
    (lambda r: r['records'][0]['consumed_budget'].update(consumed=99), 'budget_exceeds_limit'),
    (lambda r: r['records'][0]['consumed_budget'].update(consumed=4), 'budget_fraction_exceeded'),
    (lambda r: r['records'].append(dict(r['records'][0])), 'duplicate_record'),
    (lambda r: r['runs'][0].update(status=ar.STATUS_FAILED), 'record_without_completed_run'),
    (lambda r: r.update(figure8_complete=True), 'figure8_complete_mismatch'),
    (lambda r: r.update(source_parity_verified=True), 'parity_claimed'),
    (lambda r: r['records'][0].update(budget_fraction=0.3), 'invalid_budget_fraction'),
])
def test_validator_rejects_tampered_records(edit, code):
    record = _results()
    edit(record)
    assert code in _codes(record)


def test_live_record_cannot_claim_more_than_its_sources():
    record = _results(offline=False, responses=0)
    record['evidence']['live_model_verified'] = True
    record['evidence']['genuine_model_run'] = True
    assert {'unsupported_genuine_label', 'unsupported_live_label'} <= _codes(record)


def test_builder_refuses_malformed_sources():
    with pytest.raises(res.AblationResultsError):
        res.build_ablation_results([])
    with pytest.raises(res.AblationResultsError, match='not a ablation_runner_report_v1'):
        res.build_ablation_results([res.ResultSource('t', MATRIX, {'kind': 'other'})])
    with pytest.raises(res.AblationResultsError, match='target_family'):
        res.build_ablation_results([res.ResultSource('t', 'Bad Family', fx.runner_report())])
    with pytest.raises(res.AblationResultsError, match='only one source'):
        res.build_ablation_results([res.ResultSource('t', MATRIX, fx.runner_report())] * 2)
    report = fx.runner_report()
    report['budget_verification']['max_evaluations'] = 'four'
    with pytest.raises(res.AblationResultsError, match='malformed'):
        res.build_ablation_results([res.ResultSource('t', MATRIX, report)])


def test_results_round_trip_as_canonical_json(tmp_path: Path):
    record = _results()
    first = res.write_ablation_results(record, tmp_path / 'a' / 'results.json')
    second = res.write_ablation_results(copy.deepcopy(record), tmp_path / 'b' / 'results.json')
    assert first.read_bytes() == second.read_bytes()
    assert b'\r\n' not in first.read_bytes()
    assert res.load_ablation_results(first) == json.loads(json.dumps(record))
    (tmp_path / 'list.json').write_text('[]', encoding='utf-8')
    with pytest.raises(res.AblationResultsError):
        res.load_ablation_results(tmp_path / 'list.json')
