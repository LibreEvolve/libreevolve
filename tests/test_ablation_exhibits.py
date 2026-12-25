"""Offline tests for the Figure 8 ablation exhibits harness (#261)."""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from libreevolve.problems.benchmarks import ablation_exhibits as ex
from libreevolve.problems.benchmarks import ablation_registry as reg
from libreevolve.problems.benchmarks import ablation_results as res
from tests import _ablation_fixtures as fx

MATRIX = 'matrix_tensor_decomposition'
KISSING = 'kissing_number_sphere_packing'


def _results(**kwargs) -> dict:
    return res.build_ablation_results([
        res.ResultSource('toy_matrix', MATRIX, fx.runner_report(**kwargs)),
        res.ResultSource('toy:kissing', KISSING,
                         fx.runner_report(arms=('full', 'no_evolution', 'no_context'), **kwargs)),
    ])


def test_exhibits_are_written_and_listed_with_hashes(tmp_path: Path):
    manifest = ex.write_figure8_exhibits(_results(), tmp_path)
    assert ex.validate_figure8_exhibit(manifest) == []
    paths = [a['path'] for a in manifest['artifacts']]
    assert paths == ['figure8_panel_toy_matrix.svg', 'figure8_panel_toy_kissing.svg',
                     ex.CURVES_NAME, ex.SUMMARY_NAME]
    assert json.loads((tmp_path / ex.MANIFEST_NAME).read_text(encoding='utf-8')) == manifest
    assert ex.verify_exhibit_artifacts(manifest, tmp_path)['ok'] is True
    assert manifest['rendering']['interactive_backend'] is False
    assert manifest['rendering']['timestamps'] is False
    assert manifest['source_parity_verified'] is False
    matrix = manifest['panels'][0]
    assert [s['variant_id'] for s in matrix['series']] == list(
        reg.load_registry().panel_variant_ids[MATRIX])
    status = {s['variant_id']: s['status'] for s in matrix['series']}
    assert status['no_context_in_prompt'] == 'gap_not_run'
    assert status['no_full_file_evolution'] == 'gap_not_run'
    assert status['full_system'] == 'plotted'
    kissing = manifest['panels'][1]
    assert [s['variant_id'] for s in kissing['series']] == ['full_system', 'no_context_in_prompt', 'no_evolution']


def test_exhibits_are_byte_identical_across_runs_and_directories(tmp_path: Path):
    record = _results()
    ex.write_figure8_exhibits(record, tmp_path / 'one')
    ex.write_figure8_exhibits(json.loads(json.dumps(record)), tmp_path / 'two' / 'nested')
    names = sorted(p.name for p in (tmp_path / 'one').iterdir())
    assert len(names) == 5
    for name in names:
        first = (tmp_path / 'one' / name).read_bytes()
        assert first == (tmp_path / 'two' / 'nested' / name).read_bytes()
        assert b'\r\n' not in first
        assert str(tmp_path).encode() not in first
        assert re.search(rb'20\d\d-\d\d-\d\d', first) is None  # no dates or timestamps


def test_offline_fixture_exhibits_carry_a_visible_warning(tmp_path: Path):
    manifest = ex.write_figure8_exhibits(_results(), tmp_path)
    assert manifest['evidence']['evidence_label'] == 'offline_fixture'
    assert manifest['evidence_warning'] is True
    svg = (tmp_path / 'figure8_panel_toy_matrix.svg').read_text(encoding='utf-8')
    assert 'OFFLINE FIXTURE - NOT LIVE-MODEL EVIDENCE' in svg
    assert 'live_model_verified=false' in svg
    summary = (tmp_path / ex.SUMMARY_NAME).read_text(encoding='utf-8')
    assert '**WARNING: OFFLINE FIXTURE - NOT LIVE-MODEL EVIDENCE**' in summary
    assert 'not run' in summary and 'gap:' in summary
    rows = (tmp_path / ex.CURVES_NAME).read_text(encoding='utf-8').splitlines()
    assert rows[0].startswith('target_id,target_family,variant_id,budget_fraction')
    assert all(row.endswith(',offline_fixture,false') for row in rows[1:])


def test_svg_draws_only_completed_series(tmp_path: Path):
    ex.write_figure8_exhibits(_results(), tmp_path)
    svg = (tmp_path / 'figure8_panel_toy_matrix.svg').read_text(encoding='utf-8')
    assert svg.startswith('<svg xmlns="http://www.w3.org/2000/svg"')
    root = ET.fromstring(svg)
    assert root.tag == '{http://www.w3.org/2000/svg}svg'
    assert svg.count('<polyline') == 4
    assert f'stroke="{ex.SERIES_COLORS["no_context_in_prompt"]}"' not in svg
    assert 'No context in the prompt (gap not run)' in svg
    assert 'Full method (n=3)' in svg


def test_unverified_live_and_verified_live_banners(tmp_path: Path):
    silent = ex.write_figure8_exhibits(_results(offline=False, responses=0), tmp_path / 'silent')
    assert silent['evidence_banner'] == 'NOT LIVE-MODEL VERIFIED (evidence: no_provider_response_recorded)'
    assert silent['evidence_warning'] is True
    live = ex.write_figure8_exhibits(_results(offline=False), tmp_path / 'live')
    assert live['evidence']['live_model_verified'] is True
    assert live['evidence_warning'] is False
    assert 'not a paper reproduction' in live['evidence_banner']


def test_invalid_results_are_refused(tmp_path: Path):
    record = _results()
    record['evidence']['live_model_verified'] = True
    with pytest.raises(ex.AblationExhibitError, match='fixture_presented_as_live'):
        ex.write_figure8_exhibits(record, tmp_path)
    assert not (tmp_path / ex.MANIFEST_NAME).exists()


def test_artifact_verification_detects_tampering_and_unsafe_paths(tmp_path: Path):
    manifest = ex.write_figure8_exhibits(_results(), tmp_path)
    (tmp_path / ex.CURVES_NAME).write_text('edited\n', encoding='utf-8')
    (tmp_path / ex.SUMMARY_NAME).unlink()
    manifest['artifacts'].append({'kind': 'panel_svg', 'path': '../escape.svg', 'sha256': '0' * 64, 'bytes': 1})
    statuses = {a['path']: a['status'] for a in ex.verify_exhibit_artifacts(manifest, tmp_path)['artifacts']}
    assert statuses[ex.CURVES_NAME] == 'hash_mismatch'
    assert statuses[ex.SUMMARY_NAME] == 'missing_file'
    assert statuses['../escape.svg'] == 'unsafe_path'
    assert 'unsafe_artifact_path' in ex.validate_figure8_exhibit(manifest)


@pytest.mark.parametrize('edit, code', [
    (lambda m: m['evidence'].update(live_model_verified=True), 'fixture_presented_as_live'),
    (lambda m: m.update(evidence_banner='all good'), 'evidence_banner_mismatch'),
    (lambda m: m['rendering'].update(timestamps=True), 'invalid_rendering'),
    (lambda m: m['panels'][0].update(artifact='other.svg'), 'panel_artifact_missing'),
    (lambda m: m['panels'][0]['series'][3].update(plotted=True), 'invalid_series_status'),
    (lambda m: m.update(source_parity_verified=True), 'parity_claimed'),
])
def test_manifest_validator_rejects_tampering(tmp_path: Path, edit, code):
    _, manifest = ex.build_figure8_exhibits(_results())
    edit(manifest)
    assert code in ex.validate_figure8_exhibit(manifest)


def test_panel_with_no_valid_run_says_so():
    def no_valid(record):
        record.best_so_far = [None] * len(record.best_so_far)
        record.best_public_score = None

    record = res.build_ablation_results([res.ResultSource('t', MATRIX, fx.runner_report(mutate=no_valid))])
    files, manifest = ex.build_figure8_exhibits(record)
    assert 'no completed run with a valid score' in files['figure8_panel_t.svg']
    assert all(s['status'] == 'no_completed_valid_run' or s['status'] == 'gap_not_run'
               for s in manifest['panels'][0]['series'])


def test_registry_cli_builds_results_and_exhibits_end_to_end(tmp_path: Path, capsys):
    report_path = tmp_path / 'runner' / 'ablation_report.json'
    report_path.parent.mkdir()
    report_path.write_text(json.dumps(fx.runner_report()), encoding='utf-8')
    results_path = tmp_path / 'results.json'
    assert reg.main(['results', str(results_path), '--source', 'toy', MATRIX, str(report_path)]) == 0
    assert 'evidence: offline_fixture' in capsys.readouterr().out
    assert res.validate_ablation_results(res.load_ablation_results(results_path)).ok
    assert reg.main(['exhibits', str(results_path), str(tmp_path / 'exhibits')]) == 0
    manifest = json.loads((tmp_path / 'exhibits' / ex.MANIFEST_NAME).read_text(encoding='utf-8'))
    assert ex.verify_exhibit_artifacts(manifest, tmp_path / 'exhibits')['ok']
    bad = tmp_path / 'bad.json'
    bad.write_text('{"schema": "nope"}', encoding='utf-8')
    assert reg.main(['exhibits', str(bad), str(tmp_path / 'never')]) == 1
    assert 'refused' in capsys.readouterr().err
