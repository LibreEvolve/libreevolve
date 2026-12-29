"""Reproductions of the 23:41 UTC verification findings on #621 (#304).

Each test was written to fail on 4ef2aaaf. All model traffic goes to the
offline fake Ollama SDK with sockets blocked, or to scripted records; no test
makes a model request.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from libreevolve.problems.loader import Problem
from libreevolve.tools import ablation_runner as ar
from tests.llm.provider_fakes import offline_providers  # noqa: F401

LOOPBACK = 'http://127.0.0.1:11434'
FAKE = {'type': 'ollama', 'model': 'fake-model', 'host': LOOPBACK}
EDIT = '<<<SEARCH\nx=1\n===\nx=2\n>>>REPLACE'


def _problem(tmp_path: Path) -> Problem:
    problem_dir = tmp_path / 'toy_problem'
    problem_dir.mkdir(parents=True, exist_ok=True)
    (problem_dir / 'validate.py').write_text(
        "def evaluate(code):\n"
        "    return {'score': 1.0 if 'x=2' in code else 0.25, 'is_valid': True}\n",
        encoding='utf-8',
    )
    return Problem(
        name='toy_problem', task_description='Improve x.',
        metrics=[{'name': 'score', 'primary': True, 'bounds': [0.0, 1.0]}],
        primary_metric='score', primary_bounds=(0.0, 1.0),
        validate_path=problem_dir / 'validate.py', initial_programs=['x=1\n'],
        problem_dir=problem_dir,
    )


def _spec(arms=('full', 'no_evolution'), seeds=(7,), **base) -> ar.AblationSpec:
    config = {'backends': [FAKE], 'mutation_mode': 'diff', 'max_generations': 3}
    config.update(base)
    return ar.AblationSpec(base_config=config, seeds=seeds, max_llm_calls=3,
                           max_evaluations=4, arms=arms)


def _run(tmp_path, spec, *, offline_fixture=True, **executor_kw):
    problem = _problem(tmp_path)
    executor = ar.LoopArmExecutor(problem, offline_fixture=offline_fixture, **executor_kw)
    return ar.run_ablation(spec, problem, executor, output_dir=tmp_path / 'abl')


def _runs(report):
    return {(r['arm'], r['seed']): r for r in report['runs']}


# ------------------------------------------------- finding 1: unequal spending


@pytest.mark.parametrize('limit, expected', [
    ({'max_llm_provider_attempts': 0}, {'llm_calls_used': 0, 'evaluations_used': 1}),
    ({'max_llm_provider_attempts': 1}, {'llm_calls_used': 1, 'provider_attempts_used': 1}),
    ({'max_evaluator_subprocess_attempts': 1}, {'llm_calls_used': 0, 'evaluations_used': 1}),
])
def test_best_of_n_obeys_every_hard_limit_the_loop_obeys(tmp_path, offline_providers, limit,
                                                          expected):
    offline_providers.replies['ollama'] = EDIT
    report = _run(tmp_path, _spec(**limit))
    runs = _runs(report)
    full, bon = runs[('full', 7)], runs[('no_evolution', 7)]
    assert full['status'] == bon['status'] == ar.STATUS_COMPLETED, (full['error'], bon['error'])
    for key, value in expected.items():
        assert full[key] == value, (key, full)
        assert bon[key] == value, (key, bon)
    for key in ('llm_calls_used', 'provider_attempts_used', 'evaluations_used',
                'evaluator_subprocess_attempts_used'):
        assert full[key] == bon[key], key
    assert report['budget_verification']['shared_hard_limits']


def test_cached_rows_are_not_counted_as_new_evaluations(tmp_path, offline_providers):
    offline_providers.replies['ollama'] = EDIT
    report = _run(tmp_path, _spec(arms=('full',)))
    full = _runs(report)[('full', 7)]
    run_dir = tmp_path / 'abl' / 'runs' / 'full-seed7'
    history = (run_dir / 'history.jsonl').read_text(encoding='utf-8').splitlines()
    consumed = json.loads((run_dir / 'manifest.json').read_text(encoding='utf-8'))
    consumed = consumed['runtime']['consumed']
    assert len(history) == 4 and consumed['evaluations'] == 3
    assert full['evaluations_used'] == 3
    assert full['evaluation_cache_hits'] == 1
    assert len(full['best_so_far']) == 3


def test_failed_runs_still_report_what_they_spent(tmp_path, offline_providers):
    offline_providers.replies['ollama'] = EDIT
    from libreevolve.core.loop import evolve

    def evolve_then_crash(problem, config):
        evolve(problem, config)
        raise RuntimeError('crash after spending')

    report = _run(tmp_path, _spec(arms=('full',)), evolve_fn=evolve_then_crash)
    full = _runs(report)[('full', 7)]
    assert full['status'] == ar.STATUS_FAILED and 'crash after spending' in full['error']
    assert full['llm_calls_used'] == 3 and full['provider_attempts_used'] == 3
    assert full['evaluations_used'] == 3


class _SpendTracker:
    offline_fixture = True

    def __init__(self):
        self.calls = []

    def run(self, plan, seed, config):  # pragma: no cover - must never run
        self.calls.append(plan.name)
        raise AssertionError('executor ran before refusal')


@pytest.mark.parametrize('limit', [
    {'max_llm_seconds': 1.0}, {'max_evaluator_seconds': 5.0},
    {'max_evaluator_retry_attempts': 2}, {'llm_role_seconds_limits': {'mutation': 1.0}},
    {'llm_max_retries': 1}, {'llm_fallback': True}, {'async_candidate_evaluation': True},
])
def test_unsupported_best_of_n_limits_are_refused_before_spending(tmp_path, limit):
    tracker = _SpendTracker()
    with pytest.raises(ar.AblationSpecError, match='Best-of-N cannot enforce'):
        ar.run_ablation(_spec(**limit), _problem(tmp_path), tracker, output_dir=tmp_path)
    assert tracker.calls == []


def test_targeted_mutation_is_refused_before_any_ablation_arm(tmp_path):
    spec = _spec(mutation_mode='ast_evolve_block_diff')
    problem = _problem(tmp_path)
    tracker = _SpendTracker()
    with pytest.raises(ar.AblationSpecError, match='ast_evolve_block_diff'):
        ar.run_ablation(spec, problem, tracker, output_dir=tmp_path)
    assert tracker.calls == []

    # The mode remains usable when the Best-of-N arm is absent.
    ar.prepare_ablation(_spec(arms=('full',), mutation_mode='ast_evolve_block_diff'),
                        problem, output_dir=tmp_path)

    plan = next(p for p in ar.plan_arms(spec) if p.kind == ar.KIND_BEST_OF_N)
    config = ar.run_config(spec, plan, 7, log_dir=str(tmp_path),
                           problem_name='direct', run_id='direct')
    executor = ar.LoopArmExecutor(problem, offline_fixture=True,
                                  llm_factory=lambda _: pytest.fail('sampler created'))
    record = executor.run(plan, 7, config)
    assert record.status == ar.STATUS_FAILED
    assert 'ast_evolve_block_diff' in record.error
    assert record.llm_calls_used == 0


def test_unequal_actual_spend_is_not_paired(tmp_path):
    spec = _spec()
    plans = {p.name: p for p in ar.plan_arms(spec)}
    full = _record(plans['full'], llm_calls_used=0, provider_attempts_used=0,
                   evaluations_used=1, best_so_far=[0.25], best_public_score=0.25)
    bon = _record(plans['no_evolution'], llm_calls_used=3, provider_attempts_used=3,
                  evaluations_used=4, best_so_far=[0.25, 1.0, 1.0, 1.0],
                  best_public_score=1.0, prompt_sha256s=['p'] * 3)
    report = ar.build_report(spec, list(plans.values()), [full, bon], budget=_budget(),
                             providers={})
    pair = report['comparisons']['vs_no_evolution']['full']
    assert pair['n'] == 0 and pair['paired_seeds'] == []
    assert pair['excluded'] == [{'seed': 7, 'reason': ar.REASON_UNEQUAL_ACTUAL_SPEND}]
    assert {r['status'] for r in report['runs']} == {ar.STATUS_COMPLETED}


# ------------------------------------------------- finding 2: false live label


def test_zero_call_run_is_never_labeled_live(tmp_path, offline_providers):
    report = _run(tmp_path, _spec(arms=('full',), max_llm_provider_attempts=0),
                  offline_fixture=False)
    full = _runs(report)[('full', 7)]
    assert full['llm_calls_used'] == 0 and full['provider_responses'] == 0
    assert full['genuine_model_run'] is False
    assert report['genuine_model_run'] is False
    assert report['live_model_verified'] is False
    assert report['evidence_label'] == 'no_provider_response_recorded'


def test_offline_fixture_responses_are_never_labeled_live(tmp_path, offline_providers):
    offline_providers.replies['ollama'] = EDIT
    report = _run(tmp_path, _spec(arms=('full',)))
    full = _runs(report)[('full', 7)]
    assert full['provider_responses'] == 3
    assert full['genuine_model_run'] is False and report['live_model_verified'] is False
    assert report['evidence_label'] == 'offline_fixture'


def test_genuine_flag_is_recomputed_not_trusted(tmp_path):
    spec = _spec(arms=('full',))
    plan = ar.plan_arms(spec)[0]
    claimed = _record(plan, genuine_model_run=True, offline_fixture=False, provider_responses=0)
    report = ar.build_report(spec, [plan], [claimed], budget=_budget(), providers={})
    assert report['runs'][0]['genuine_model_run'] is False
    assert report['live_model_verified'] is False


# ------------------------------------------------- finding 3: invalid receipts


def _budget():
    return {'max_llm_calls': 3, 'max_evaluations': 4, 'seeds': [7],
            'evaluator_identity_sha256': 'x', 'shared_hard_limits': {}}


def _record(plan, **kw):
    values = dict(arm=plan.name, seed=7, status=ar.STATUS_COMPLETED,
                  provider_models=['ollama:fake-model'], offline_fixture=True,
                  best_public_score=1.0, best_so_far=[0.25, 1.0], llm_calls_used=1,
                  provider_attempts_used=1, evaluations_used=2,
                  public_metric_names=['is_valid', 'score'],
                  config_sha256=plan.config_sha256())
    if plan.kind == ar.KIND_BEST_OF_N:
        values.update(prompt_sha256s=['p'], conditioning=dict(ar.BEST_OF_N_CONDITIONING))
    values.update(kw)
    return ar.RunRecord(**values)


@pytest.mark.parametrize('arm, kw, reason', [
    ('full', dict(llm_calls_used=-1), ar.REASON_INVALID_COUNT),
    ('full', dict(evaluations_used=-2), ar.REASON_INVALID_COUNT),
    ('full', dict(provider_attempts_used=True), ar.REASON_INVALID_COUNT),
    ('full', dict(config_sha256='0' * 64), ar.REASON_CONFIG_HASH_MISMATCH),
    ('full', dict(provider_models=['codex:other']), ar.REASON_PROVIDER_MISMATCH),
    ('no_evolution', dict(prompt_sha256s=[]), ar.REASON_MISSING_PROMPT_EVIDENCE),
    ('no_evolution', dict(conditioning=None), ar.REASON_MISSING_PROMPT_EVIDENCE),
    ('no_evolution', dict(prompt_sha256s=['a', 'b'], llm_calls_used=2,
                          provider_attempts_used=2, evaluations_used=3,
                          best_so_far=[0.25, 1.0, 1.0]), ar.REASON_PROMPT_VARIANCE),
    ('full', dict(best_public_score=50.0), ar.REASON_SCORE_CURVE_MISMATCH),
    ('full', dict(best_so_far=[1.0, 0.25], best_public_score=1.0), ar.REASON_SCORE_CURVE_MISMATCH),
    ('full', dict(best_so_far=[0.25, 1.0, 1.0]), ar.REASON_SCORE_CURVE_MISMATCH),
    ('full', dict(best_public_score=math.nan), ar.REASON_NON_FINITE),
    ('full', dict(best_so_far=[0.25, math.inf], best_public_score=math.inf), ar.REASON_NON_FINITE),
    ('full', dict(held_out_score=math.nan), ar.REASON_NON_FINITE),
    ('full', dict(llm_calls_used=4, provider_attempts_used=4), ar.REASON_BUDGET_EXCEEDED),
])
def test_invalid_comparison_receipts_are_rejected_with_typed_reasons(arm, kw, reason):
    spec = _spec()
    plans = {p.name: p for p in ar.plan_arms(spec)}
    others = [_record(p) for name, p in plans.items() if name != arm]
    records = [_record(plans[arm], **kw), *others]
    report = ar.build_report(spec, list(plans.values()), records, budget=_budget(),
                             providers={})
    text = json.dumps(report, allow_nan=False)  # NaN never aborts the report
    assert 'NaN' not in text
    bad = next(r for r in report['runs'] if r['arm'] == arm)
    assert bad['status'] == ar.STATUS_INVALID
    assert bad['invalid_reason'] == reason
    assert report['arms'][arm]['counts']['invalid'] == 1
    assert report['arms'][arm]['final_public_score']['n'] == 0
    for table in report['comparisons'].values():
        assert all(arm not in (s.get('paired_seeds') or []) for s in table.values())
    assert 'vs_seed' not in report['comparisons'] or \
        report['comparisons']['vs_seed'][arm]['n'] == 0


def test_failed_records_are_kept_even_with_bad_counts():
    spec = _spec(arms=('full',))
    plan = ar.plan_arms(spec)[0]
    failed = _record(plan, status=ar.STATUS_FAILED, llm_calls_used=-5, error='boom')
    report = ar.build_report(spec, [plan], [failed], budget=_budget(), providers={})
    run = report['runs'][0]
    assert run['status'] == ar.STATUS_INVALID
    assert run['invalid_reason'] == ar.REASON_INVALID_COUNT
    assert 'boom' in run['error']


# ------------------------------------------------- 00:15 UTC review of #632


@pytest.mark.parametrize('bad', [{'max_generations': -1}, {'eval_timeout_sec': -1.0},
                                 {'max_llm_provider_attempts': None}])
def test_plan_only_runs_the_same_config_validation_as_execution(tmp_path, monkeypatch, capsys,
                                                                bad):
    import libreevolve.problems.loader as loader
    monkeypatch.setattr(loader, 'load_problem', lambda path: _problem(tmp_path))
    spec_path = tmp_path / 'spec.json'
    base = {'backends': [FAKE], 'mutation_mode': 'diff', 'max_generations': 3, **bad}
    spec_path.write_text(json.dumps({
        'kind': ar.SPEC_KIND, 'base_config': base, 'seeds': [1],
        'max_llm_calls': 3, 'max_evaluations': 4, 'arms': ['full', 'no_evolution'],
    }), encoding='utf-8')
    tracker = _SpendTracker()
    spec = ar.parse_spec(json.loads(spec_path.read_text(encoding='utf-8')))
    with pytest.raises(ValueError) as from_run:
        ar.run_ablation(spec, _problem(tmp_path), tracker, output_dir=tmp_path / 'run')
    assert tracker.calls == []
    with pytest.raises(ValueError) as from_plan:
        ar.prepare_ablation(spec, _problem(tmp_path), output_dir=tmp_path / 'plan')
    assert str(from_plan.value) == str(from_run.value)
    code = ar.main([str(spec_path), '--problem', str(tmp_path / 'toy_problem'),
                    '--output-dir', str(tmp_path / 'o'), '--plan-only'])
    captured = capsys.readouterr()
    assert code == 1 and 'ablation runner refused' in captured.err
    assert captured.out == ''


def test_plan_only_reports_verified_budget_for_a_valid_spec(tmp_path, monkeypatch, capsys):
    import libreevolve.problems.loader as loader
    monkeypatch.setattr(loader, 'load_problem', lambda path: _problem(tmp_path))
    spec_path = tmp_path / 'spec.json'
    spec_path.write_text(json.dumps(_spec(seeds=(1, 2)).to_json()), encoding='utf-8')
    assert ar.main([str(spec_path), '--problem', str(tmp_path / 'toy_problem'),
                    '--output-dir', str(tmp_path / 'o'), '--plan-only']) == 0
    out = json.loads(capsys.readouterr().out)
    assert out['budget_verification']['arms_verified'] == ['full', 'no_evolution']
    assert out['budget_verification']['shared_hard_limits']['max_generations'] == 3
    assert len(out['runs_planned']) == 4
    assert not (tmp_path / 'o').exists()


def test_pairing_is_equal_provider_spend_and_reports_evaluation_use(tmp_path):
    spec = _spec()
    plans = {p.name: p for p in ar.plan_arms(spec)}
    # Same provider spend; Best-of-N's duplicate proposal was a cache hit.
    full = _record(plans['full'], llm_calls_used=3, provider_attempts_used=3,
                   evaluations_used=3, evaluator_subprocess_attempts_used=2,
                   best_so_far=[0.25, 1.0, 1.0], best_public_score=1.0)
    bon = _record(plans['no_evolution'], llm_calls_used=3, provider_attempts_used=3,
                  evaluations_used=2, evaluation_cache_hits=1,
                  evaluator_subprocess_attempts_used=2, best_so_far=[0.25, 1.0],
                  best_public_score=1.0, prompt_sha256s=['p'] * 3)
    report = ar.build_report(spec, list(plans.values()), [full, bon], budget=_budget(),
                             providers={})
    assert report['pairing_rule'].startswith('equal provider spend with equal caps')
    assert 'NOT required to match' in report['pairing_rule']
    pair = report['comparisons']['vs_no_evolution']['full']
    assert pair['paired_seeds'] == [7] and pair['pairs_with_unequal_evaluations'] == 1
    assert pair['paired_evaluation_use'] == [{
        'seed': 7,
        'arm': {'evaluations_used': 3, 'evaluation_cache_hits': 0,
                'evaluator_subprocess_attempts_used': 2},
        'baseline': {'evaluations_used': 2, 'evaluation_cache_hits': 1,
                     'evaluator_subprocess_attempts_used': 2},
        'evaluations_equal': False,
    }]
    use = report['arms']
    assert use['full']['actual_evaluation_use']['evaluations_used']['mean'] == 3.0
    assert use['no_evolution']['actual_evaluation_use']['evaluations_used']['mean'] == 2.0
    assert use['no_evolution']['actual_evaluation_use']['evaluation_cache_hits']['max'] == 1.0
    md = ar.render_markdown(report)
    assert 'equal provider spend with equal caps' in md
    assert '## Actual evaluation use' in md
    assert '| full | 3 | 3-3 | 0 | 2 |' in md
    assert '| no_evolution | 2 | 2-2 | 1 | 2 |' in md
    assert 'Pairs with unequal evaluations' in md
