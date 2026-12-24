from __future__ import annotations

import json
import random
import subprocess
import sys
from pathlib import Path

import pytest

from libreevolve.tools import ablation_comparison as ac

FIXTURES = Path(__file__).resolve().parents[1] / 'docs' / 'research' / '2506.13131' / 'ablation-comparison'
SPEC_PATH = FIXTURES / 'spec.json'
REPLAY_PATH = FIXTURES / 'replay.json'


def _spec_data() -> dict:
    return json.loads(SPEC_PATH.read_text(encoding='utf-8'))


def _spec(**changes) -> ac.ComparisonSpec:
    data = _spec_data()
    data.update(changes)
    return ac.parse_spec(json.dumps(data))


def _replay_data() -> dict:
    return json.loads(REPLAY_PATH.read_text(encoding='utf-8'))


def _mock_report(spec: ac.ComparisonSpec | None = None) -> dict:
    return ac.run_comparison(spec or _spec(), ac.DeterministicMockLLM(), evidence_kind='offline_mock')


def test_mock_comparison_is_comparable_with_matched_budget_and_honest_flags():
    report = _mock_report()
    assert report['status'] == 'comparable'
    assert report['reasons'] == []
    assert report['evidence_kind'] == 'offline_mock'
    assert report['live_model_verified'] is False
    assert report['source_parity_verified'] is False
    assert report['experiments_run_live'] is False
    assert 'no live ablation has been run' in report['interpretation']
    assert set(report['arms']) == set(ac.MODES)
    expected = 4 * 2
    per_arm = report['budget_accounting']['per_arm']
    assert set(per_arm) == set(ac.MODES) | set(ac.CONTROLS)
    for totals in per_arm.values():
        assert totals['llm_calls'] == expected
        assert totals['incomplete_seeds'] == []
        assert totals['evaluations'] + totals['parse_failures'] == totals['llm_calls']
    assert report['budget_accounting']['matched'] is True
    assert report['comparison']['reference_mode'] == 'loss_only_evolution'
    ref = report['comparison']['per_mode']['loss_only_evolution']
    assert ref['mean_paired_delta_vs_reference'] == 0.0


def test_mock_comparison_is_reproducible_and_does_not_touch_global_random():
    random.seed(1234)
    before = random.getstate()
    first = _mock_report()
    assert random.getstate() == before
    second = _mock_report()
    assert first == second
    assert first['report_sha256'] == second['report_sha256']
    other = _mock_report(_spec(seeds=[0, 2]))
    assert other['arms']['context_only']['0'] == first['arms']['context_only']['0']
    assert other['arms']['context_only']['2'] != first['arms']['context_only']['1']


def test_report_hash_covers_contents():
    report = _mock_report()
    claimed = report.pop('report_sha256')
    assert ac._sha256_text(ac._canonical(report)) == claimed


def test_mode_prompts_isolate_one_factor_each():
    report = _mock_report()
    for seed, run in report['arms']['context_only'].items():
        assert {c['instruction'] for c in run['calls']} == {ac.FIXED_INSTRUCTION}
        assert run['calls'][0]['context_size'] == 0
        assert max(c['context_size'] for c in run['calls']) == ac.CONTEXT_K
    for run in report['arms']['meta_prompt_evolution'].values():
        assert all(c['context_size'] == 0 for c in run['calls'])
        used = [c['instruction'] for c in run['calls']]
        assert used[:3] == list(ac.INSTRUCTION_POPULATION)
        stats = run['instruction_stats']
        assert sum(s['uses'] for s in stats.values()) == len(run['calls'])
    for run in report['arms']['loss_only_evolution'].values():
        assert all(c['context_size'] == 0 and c['instruction'] == ac.FIXED_INSTRUCTION for c in run['calls'])
        assert 'instruction_stats' not in run


def test_prompt_never_reveals_target():
    seen: list[str] = []

    class Recorder:
        def propose(self, prompt: str, request: ac.ProposalRequest) -> str:
            seen.append(prompt)
            return json.dumps([v + 0.01 for v in request.parent])

    spec = _spec()
    ac.run_comparison(spec, Recorder(), evidence_kind='offline_mock')
    target_text = ac._vector_text(spec.target_vector)
    assert seen and all(target_text not in p for p in seen)


def test_replay_comparison_counts_parse_failures_within_budget():
    spec = _spec()
    replay = ac.parse_replay(REPLAY_PATH.read_text(encoding='utf-8'), spec)
    report = ac.run_comparison(spec, replay, evidence_kind='offline_replay', replay_sha256=replay.sha256)
    assert report['status'] == 'comparable'
    assert report['inputs']['replay_sha256'] == replay.sha256
    ctx = report['budget_accounting']['per_arm']['context_only']
    assert ctx == {'llm_calls': 8, 'evaluations': 7, 'parse_failures': 1, 'incomplete_seeds': []}
    failed = report['arms']['context_only']['0']['calls'][2]
    assert failed['parsed'] is False and failed['score'] is None


def test_exhausted_replay_is_not_comparable():
    spec = _spec()
    data = _replay_data()
    data['responses']['meta_prompt_evolution']['1'] = data['responses']['meta_prompt_evolution']['1'][:2]
    replay = ac.parse_replay(json.dumps(data), spec)
    report = ac.run_comparison(spec, replay, evidence_kind='offline_replay', replay_sha256=replay.sha256)
    assert report['status'] == 'not_comparable'
    assert report['reasons'] == ['budget_not_matched']
    assert report['comparison'] is None
    totals = report['budget_accounting']['per_arm']['meta_prompt_evolution']
    assert totals['llm_calls'] == 6 and totals['incomplete_seeds'] == [1]
    run = report['arms']['meta_prompt_evolution']['1']
    assert run['complete'] is False and 'no replay response' in run['error']


def test_unreviewed_inputs_are_not_comparable():
    spec = _spec(inputs_review={'reviewed': False, 'review_ref': None})
    report = _mock_report(spec)
    assert report['status'] == 'not_comparable'
    assert report['reasons'] == ['inputs_not_reviewed']
    assert report['comparison'] is None


def test_controls_detect_broken_harness(monkeypatch):
    monkeypatch.setattr(ac, '_PositiveControl', ac._NegativeControl)
    report = _mock_report()
    assert report['controls']['positive_passed'] is False
    assert 'positive_control_failed' in report['reasons']

    class Drifting:
        def propose(self, prompt, request):
            return json.dumps([(p + t) / 2 for p, t in zip(request.parent, request.target_vector)])

    monkeypatch.setattr(ac, '_NegativeControl', Drifting)
    report = _mock_report()
    assert report['controls']['negative_passed'] is False
    assert 'negative_control_failed' in report['reasons']
    assert report['status'] == 'not_comparable'


def test_controls_pass_and_bound_scores():
    report = _mock_report()
    assert report['controls']['positive_passed'] and report['controls']['negative_passed']
    for run in report['controls']['runs']['positive_control'].values():
        assert run['best_score'] == 1.0
    for run in report['controls']['runs']['negative_control'].values():
        assert run['improvement'] == 0.0
    for runs in report['arms'].values():
        for run in runs.values():
            assert 0.0 < run['initial_score'] <= run['best_score'] <= 1.0


@pytest.mark.parametrize('text', ['[1, 2]', '{"a": 1}', 'nope', '[1, 2, "x", 4]', '[1, 2, 3, NaN]', '[1, 2, 3, true]'])
def test_parse_candidate_rejects_bad_responses(text):
    with pytest.raises(ValueError):
        ac.parse_candidate(text, 4)


@pytest.mark.parametrize('change', [
    {'kind': 'other'},
    {'seeds': []},
    {'seeds': [1, 1]},
    {'seeds': [-1]},
    {'seeds': [True]},
    {'modes': ['context_only', 'loss_only_evolution']},
    {'modes': ['context_only', 'context_only', 'loss_only_evolution']},
    {'budget': {'llm_calls_per_arm_seed': 0}},
    {'budget': {'llm_calls_per_arm_seed': 2.0}},
    {'budget': {'llm_calls_per_arm_seed': 3, 'evaluations': 3}},
    {'initial_candidate': [0.0, 0.0]},
    {'initial_candidate': [1.0, -2.0, 0.5, 3.0]},
    {'target': {'name': '', 'vector': [1.0]}},
    {'inputs_review': {'reviewed': True, 'review_ref': None}},
    {'inputs_review': {'reviewed': 'yes', 'review_ref': 'x'}},
    {'extra': 1},
])
def test_parse_spec_rejects_invalid_specs(change):
    data = _spec_data()
    data.update(change)
    with pytest.raises(ac.SpecError):
        ac.parse_spec(json.dumps(data))


def test_parse_spec_rejects_duplicates_and_nonfinite():
    with pytest.raises(ac.SpecError, match='duplicate'):
        ac.parse_spec('{"kind": "a", "kind": "b"}')
    text = SPEC_PATH.read_text(encoding='utf-8').replace('0.5', 'Infinity')
    with pytest.raises(ac.SpecError, match='non-finite'):
        ac.parse_spec(text)


def test_spec_digest_ignores_line_endings_and_whitespace():
    text = SPEC_PATH.read_text(encoding='utf-8')
    crlf = text.replace('\r\n', '\n').replace('\n', '\r\n')
    assert ac.parse_spec(text).sha256 == ac.parse_spec(crlf).sha256 == ac.parse_spec(json.dumps(_spec_data())).sha256


def test_parse_replay_requires_full_coverage():
    spec = _spec()
    data = _replay_data()
    del data['responses']['loss_only_evolution']
    with pytest.raises(ac.SpecError):
        ac.parse_replay(json.dumps(data), spec)
    data = _replay_data()
    data['responses']['context_only']['7'] = []
    with pytest.raises(ac.SpecError):
        ac.parse_replay(json.dumps(data), spec)
    data = _replay_data()
    data['responses']['context_only']['0'] = [1]
    with pytest.raises(ac.SpecError):
        ac.parse_replay(json.dumps(data), spec)


def test_invalid_evidence_kind_is_rejected():
    with pytest.raises(ac.SpecError):
        ac.run_comparison(_spec(), ac.DeterministicMockLLM(), evidence_kind='live')


def _cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, '-m', 'libreevolve.tools.ablation_comparison', *args],
                          capture_output=True, text=True, cwd=Path(__file__).resolve().parents[1])


def test_cli_mock_replay_and_exit_codes(tmp_path):
    mock = _cli(str(SPEC_PATH))
    assert mock.returncode == 0, mock.stderr
    assert json.loads(mock.stdout)['evidence_kind'] == 'offline_mock'

    out = tmp_path / 'report.json'
    replay = _cli(str(SPEC_PATH), '--replay', str(REPLAY_PATH), '--output', str(out))
    assert replay.returncode == 0, replay.stderr
    assert json.loads(out.read_text(encoding='utf-8'))['evidence_kind'] == 'offline_replay'

    data = _spec_data()
    data['inputs_review'] = {'reviewed': False, 'review_ref': None}
    unreviewed = tmp_path / 'unreviewed.json'
    unreviewed.write_text(json.dumps(data), encoding='utf-8')
    result = _cli(str(unreviewed))
    assert result.returncode == 1
    assert 'inputs_not_reviewed' in result.stderr

    bad = tmp_path / 'bad.json'
    bad.write_text('{"kind": 1, "kind": 2}', encoding='utf-8')
    result = _cli(str(bad))
    assert result.returncode == 2
    assert 'invalid comparison input' in result.stderr
