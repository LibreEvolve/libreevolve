"""Offline tests for the equal-budget ablation runner (#304).

Every model is a deterministic fake: either a scripted executor or the
``offline_providers`` fake Ollama SDK with sockets blocked. No test makes a
model request, and every report here is labeled ``offline_fixture``.
"""
from __future__ import annotations

import dataclasses
import json
import math
from pathlib import Path

import pytest

from libreevolve.core.candidate import CandidateWorkspace, apply_workspace_mutation
from libreevolve.problems.loader import Problem
from libreevolve.tools import ablation_runner as ar
from libreevolve.tools.model_comparison import (
    LOCALITY_LOCAL_LOOPBACK,
    LOCALITY_NON_LOOPBACK,
    LOCALITY_REMOTE,
    backend_locality,
    small_model_backends,
)
from tests.llm.provider_fakes import offline_providers  # noqa: F401

LOOPBACK = 'http://127.0.0.1:11434'
SMALL = {'type': 'ollama', 'model': 'small-fake', 'host': LOOPBACK}
LARGE = {'type': 'ollama', 'model': 'large-fake', 'host': LOOPBACK}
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
        name='toy_problem',
        task_description='Improve x.',
        metrics=[{'name': 'score', 'primary': True, 'bounds': [0.0, 1.0]}],
        primary_metric='score',
        primary_bounds=(0.0, 1.0),
        validate_path=problem_dir / 'validate.py',
        initial_programs=['x=1\n'],
        problem_dir=problem_dir,
    )


def _spec(**overrides) -> ar.AblationSpec:
    values = dict(
        base_config={'backends': [LARGE, SMALL], 'meta_prompt_interval': 2,
                     'mutation_mode': 'diff', 'max_generations': 3},
        seeds=(1, 2, 3), max_llm_calls=3, max_evaluations=4, small_model='small-fake',
    )
    values.update(overrides)
    return ar.AblationSpec(**values)


# ---------------------------------------------------------------- arm mapping


def test_arms_map_to_existing_switches_or_documented_gaps():
    plans = {p.name: p for p in ar.plan_arms(_spec())}
    assert set(plans) == set(ar.ALL_ARMS)
    assert plans['full'].kind == ar.KIND_LOOP and plans['full'].overrides == {}
    assert plans['no_evolution'].kind == ar.KIND_BEST_OF_N
    assert plans['no_meta_prompt'].overrides == {'meta_prompt_interval': 0}
    assert plans['small_llm_only'].overrides == {'backends': [SMALL]}
    for gap in ('no_context', 'no_full_file'):
        assert plans[gap].kind == ar.KIND_GAP and not plans[gap].runnable
        assert plans[gap].gap_reason and plans[gap].config_values is None


def test_meta_prompt_arm_is_a_gap_when_full_has_no_meta_prompt():
    spec = _spec(base_config={'backends': [LARGE, SMALL]})
    plans = {p.name: p for p in ar.plan_arms(spec)}
    assert plans['no_meta_prompt'].kind == ar.KIND_GAP
    assert 'would equal full' in plans['no_meta_prompt'].gap_reason


def test_small_llm_arm_gaps_without_ensemble_or_model():
    single = {p.name: p for p in ar.plan_arms(_spec(base_config={'backends': [SMALL]}))}
    assert single['small_llm_only'].kind == ar.KIND_GAP
    none = {p.name: p for p in ar.plan_arms(_spec(small_model=None))}
    assert none['small_llm_only'].kind == ar.KIND_GAP
    with pytest.raises(ar.AblationSpecError, match='not in base backends'):
        ar.plan_arms(_spec(small_model='missing'))


@pytest.mark.parametrize('key', ['max_llm_calls', 'max_evaluations', 'seed', 'log_dir'])
def test_base_config_may_not_set_runner_owned_keys(key):
    with pytest.raises(ar.AblationSpecError, match='runner-owned'):
        _spec(base_config={key: 1})


def test_unknown_config_field_is_refused():
    with pytest.raises(ar.AblationSpecError, match='unknown Config fields'):
        ar.plan_arms(_spec(base_config={'not_a_field': 1}))


@pytest.mark.parametrize('bad', [
    dict(seeds=()), dict(seeds=(1, 1)), dict(seeds=[1]), dict(max_llm_calls=0),
    dict(max_evaluations=1), dict(arms=('full', 'full')), dict(arms=('bogus',)),
    dict(arms=(['full'],)), dict(arms=({'name': 'full'},)), dict(arms=(True,)),
    dict(allow_non_local_providers=1),
])
def test_spec_validation_fails_closed(bad):
    with pytest.raises(ar.AblationSpecError):
        _spec(**bad)


# ---------------------------------------------------------------- equal budget


def _configs(spec, tmp_path):
    plans = [p for p in ar.plan_arms(spec) if p.runnable]
    return {p.name: [ar.run_config(spec, p, s, log_dir=str(tmp_path), problem_name=f'{p.name}{s}',
                                   run_id=f'{p.name}{s}') for s in spec.seeds] for p in plans}


def test_equal_budget_verification_passes_for_planned_arms(tmp_path):
    spec = _spec()
    configs = _configs(spec, tmp_path)
    ids = {arm: 'same' for arm in configs}
    result = ar.verify_equal_budget(spec, configs, ids)
    assert result['arms_verified'] == sorted(configs)
    assert result['max_llm_calls'] == 3 and result['max_evaluations'] == 4
    assert result['seeds'] == [1, 2, 3]


def test_equal_budget_fails_closed_on_each_mismatch(tmp_path):
    spec = _spec()
    good = _configs(spec, tmp_path)
    ids = {arm: 'same' for arm in good}

    def mutated(field, value, index=0):
        configs = {arm: list(per) for arm, per in good.items()}
        configs['full'][index] = dataclasses.replace(configs['full'][index], **{field: value})
        return configs

    with pytest.raises(ar.BudgetMismatchError, match='seed set'):
        ar.verify_equal_budget(spec, mutated('seed', 99), ids)
    with pytest.raises(ar.BudgetMismatchError, match='budget differs'):
        ar.verify_equal_budget(spec, mutated('max_llm_calls', 4), ids)
    with pytest.raises(ar.BudgetMismatchError, match='budget differs'):
        ar.verify_equal_budget(spec, mutated('max_evaluations', 5), ids)
    with pytest.raises(ar.BudgetMismatchError, match='shared budgets differ across seeds'):
        ar.verify_equal_budget(spec, mutated('max_generations', 9), ids)
    whole_arm = {arm: list(per) for arm, per in good.items()}
    whole_arm['full'] = [dataclasses.replace(c, max_generations=9) for c in whole_arm['full']]
    with pytest.raises(ar.BudgetMismatchError, match='between arms'):
        ar.verify_equal_budget(spec, whole_arm, ids)
    with pytest.raises(ar.BudgetMismatchError, match='evaluator identity'):
        ar.verify_equal_budget(spec, good, {**ids, 'full': 'other'})
    with pytest.raises(ar.BudgetMismatchError):
        ar.verify_equal_budget(spec, good, {'full': 'same'})


def test_arm_overrides_of_budget_or_evaluator_keys_are_refused(monkeypatch):
    original = ar._runnable

    def sneaky(name, kind, base, overrides, switches):
        if name == ar.ARM_NO_META_PROMPT:
            overrides = {**overrides, 'eval_timeout_sec': 1.0}
        return original(name, kind, base, overrides, switches)

    monkeypatch.setattr(ar, '_runnable', sneaky)
    with pytest.raises(ar.BudgetMismatchError, match='eval_timeout_sec'):
        ar.plan_arms(_spec())


def test_evaluator_identity_tracks_validator_and_stages(tmp_path):
    problem = _problem(tmp_path)
    spec = _spec()
    plan = ar.plan_arms(spec)[0]
    config = ar.run_config(spec, plan, 1, log_dir=str(tmp_path), problem_name='a', run_id='a')
    first = ar.evaluator_identity(problem, config)
    assert first == ar.evaluator_identity(problem, config)
    problem.validate_path.write_text('def evaluate(code):\n    return {}\n', encoding='utf-8')
    assert ar.evaluator_identity(problem, config) != first


# ---------------------------------------------------------------- providers


def test_provider_locality_classification():
    assert backend_locality(SMALL) == LOCALITY_LOCAL_LOOPBACK
    assert backend_locality({'type': 'ollama', 'model': 'm', 'host': 'localhost:11434'}) \
        == LOCALITY_LOCAL_LOOPBACK
    assert backend_locality({'type': 'ollama', 'model': 'm', 'host': 'http://[::1]:11434'}) \
        == LOCALITY_LOCAL_LOOPBACK
    assert backend_locality({'type': 'ollama', 'model': 'm', 'host': 'http://10.0.0.5:11434'}) \
        == LOCALITY_NON_LOOPBACK
    assert backend_locality({'type': 'ollama', 'model': 'm'}, environ={}) == LOCALITY_LOCAL_LOOPBACK
    for kind in ('codex', 'openai', 'anthropic', 'gemini', 'custom'):
        assert backend_locality({'type': kind, 'model': 'm'}) == LOCALITY_REMOTE
    assert small_model_backends([LARGE, SMALL], 'small-fake') == [SMALL]


def test_non_local_providers_are_refused_unless_explicitly_allowed():
    remote = {'type': 'codex', 'model': 'gpt-5.6-luna', 'reasoning_effort': 'high'}
    spec = _spec(base_config={'backends': [remote]}, arms=('full',))
    with pytest.raises(ar.AblationSpecError, match='non-local backend codex'):
        ar.check_providers(spec, ar.plan_arms(spec))
    lan = _spec(base_config={'backends': [{'type': 'ollama', 'model': 'm',
                                           'host': 'http://10.0.0.5:11434'}]}, arms=('full',))
    with pytest.raises(ar.AblationSpecError, match='non_loopback_host'):
        ar.check_providers(lan, ar.plan_arms(lan))
    allowed = dataclasses.replace(spec, allow_non_local_providers=True)
    rows = ar.check_providers(allowed, ar.plan_arms(allowed))
    assert rows['full'][0]['locality'] == LOCALITY_REMOTE
    # The Config default backend (Codex) is refused too when backends is omitted.
    default = _spec(base_config={}, arms=('full',))
    with pytest.raises(ar.AblationSpecError, match='non-local'):
        ar.check_providers(default, ar.plan_arms(default))


# ---------------------------------------------------------------- Best-of-N


def _result(fitness, valid=True):
    from libreevolve.core.evaluator import EvaluationResult
    return EvaluationResult(fitness=fitness, metrics={'score': fitness, 'is_valid': valid},
                            is_valid=valid)


class _RecordingSampler:
    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts: list[str] = []

    def generate(self, prompt, role='mutation'):
        self.prompts.append(prompt)
        return self.replies[len(self.prompts) - 1], 0


class _FeedbackEvaluator:
    """Scores vary per call: a conditioned prompt would change after each one."""

    def __init__(self):
        self.calls = 0

    def evaluate(self, workspace, diff_error):
        self.calls += 1
        if diff_error is not None:
            return _result(0.0, valid=False)
        return _result(1.0 if 'x=2' in workspace.code else 0.25 + 0.01 * self.calls)


def _bon_config(tmp_path, **kw):
    spec = _spec(base_config={'backends': [SMALL], 'mutation_mode': 'diff',
                              'max_generations': 10, **kw},
                 max_llm_calls=4, max_evaluations=10, arms=('no_evolution',))
    plan = ar.plan_arms(spec)[0]
    return ar.run_config(spec, plan, 1, log_dir=str(tmp_path), problem_name='b', run_id='b')


def test_best_of_n_prompt_is_fixed_and_unconditioned(tmp_path):
    seed = CandidateWorkspace.from_code('x=1\n')
    prompt = ar.build_best_of_n_prompt('Improve x.', seed.to_dict()['files'], 'diff')
    sampler = _RecordingSampler([EDIT, 'garbage', EDIT, 'garbage'])
    evaluator = _FeedbackEvaluator()
    progress, budget = ar.run_best_of_n(
        prompt=prompt, seed_workspaces=[seed], mutation_mode='diff',
        config=_bon_config(tmp_path), sampler=sampler, evaluator=evaluator,
        apply_mutation=apply_workspace_mutation)
    assert len(sampler.prompts) == 4 and set(sampler.prompts) == {prompt}
    assert ar.verify_prompt_invariance(progress.prompt_sha256s) == ar._sha256_text(prompt)
    # The repeated x=2 workspace is a cache hit, not a new evaluation; failed
    # edits are evaluated (as invalid), as the loop does.
    assert budget.llm_calls == 4 and budget.stop_reason == 'max_llm_calls'
    assert progress.cache_hits == 1
    assert budget.evaluations == 4 == evaluator.calls == len(progress.best_so_far)
    assert progress.best_so_far[0] == pytest.approx(0.26)
    assert progress.best_public_score == 1.0 and progress.provider_responses == 4
    curve = progress.best_so_far
    assert all(b >= a for a, b in zip(curve, curve[1:]))
    # The prompt's only inputs are task text, seed files and output format.
    assert 'Improve x.' in prompt and 'x=1' in prompt and 'SEARCH' in prompt


def test_best_of_n_stops_at_the_shared_generation_limit(tmp_path):
    seed = CandidateWorkspace.from_code('x=1\n')
    config = _bon_config(tmp_path, max_generations=2)
    sampler = _RecordingSampler(['garbage'] * 4)
    progress, budget = ar.run_best_of_n(
        prompt='p', seed_workspaces=[seed], mutation_mode='diff', config=config,
        sampler=sampler, evaluator=_FeedbackEvaluator(),
        apply_mutation=apply_workspace_mutation)
    assert budget.llm_calls == 2 and budget.generations_started == 2
    assert budget.stop_reason == 'max_generations'


def test_unsupported_best_of_n_setting_is_refused():
    with pytest.raises(ar.AblationSpecError, match='Best-of-N cannot enforce'):
        ar.check_best_of_n_supported(type('C', (), {**ar.BEST_OF_N_NEUTRAL_SETTINGS,
                                                     'llm_fallback': True})())
    ar.check_best_of_n_supported(type('C', (), dict(ar.BEST_OF_N_NEUTRAL_SETTINGS))())


def test_prompt_invariance_check_rejects_changed_prompts():
    with pytest.raises(ar.PromptInvarianceError, match='changed'):
        ar.verify_prompt_invariance(['a', 'a', 'b'])
    with pytest.raises(ar.PromptInvarianceError, match='no Best-of-N'):
        ar.verify_prompt_invariance([])


# ---------------------------------------------------------------- run records


def _record(arm='full', seed=1, **kw):
    plan = {p.name: p for p in ar.plan_arms(_spec())}[arm]
    values = dict(arm=arm, seed=seed, status=ar.STATUS_COMPLETED,
                  provider_models=[f"{b['type']}:{b['model']}" for b in ar._plan_backends(plan)],
                  best_public_score=0.5, best_so_far=[0.25, 0.5], llm_calls_used=1,
                  provider_attempts_used=1, evaluations_used=2,
                  public_metric_names=['is_valid', 'score'], config_sha256=plan.config_sha256())
    if arm == 'no_evolution':
        values.update(conditioning=dict(ar.BEST_OF_N_CONDITIONING), prompt_sha256s=['a'])
    values.update(kw)
    return ar.RunRecord(**values)


@pytest.mark.parametrize('arm, kw, reason', [
    ('full', dict(public_metric_names=['held_out_score']), ar.REASON_HELD_OUT_IN_SEARCH),
    ('full', dict(public_metric_names=['holdoutAccuracy']), ar.REASON_HELD_OUT_IN_SEARCH),
    ('full', dict(llm_calls_used=4), ar.REASON_BUDGET_EXCEEDED),
    ('full', dict(evaluations_used=5), ar.REASON_BUDGET_EXCEEDED),
    ('full', dict(best_so_far=[0.1] * 3), ar.REASON_SCORE_CURVE_MISMATCH),
    ('full', dict(best_public_score=math.inf), ar.REASON_NON_FINITE),
    ('full', dict(provider_responses=2), ar.REASON_USAGE_EVIDENCE),
    ('full', dict(seed=99), ar.REASON_UNEXPECTED_RECORD),
    ('full', dict(offline_fixture='yes'), ar.REASON_INVALID_FIELD),
    ('no_evolution', dict(prompt_sha256s=['a', 'b'], llm_calls_used=2,
                          provider_attempts_used=2), ar.REASON_PROMPT_VARIANCE),
    ('no_evolution', dict(conditioning={**ar.BEST_OF_N_CONDITIONING, 'archive': True}),
     ar.REASON_CONDITIONING_ENABLED),
    ('full', dict(status='weird'), ar.REASON_UNKNOWN_STATUS),
])
def test_rule_breaking_records_become_invalid_not_dropped(arm, kw, reason):
    spec = _spec()
    plan = {p.name: p for p in ar.plan_arms(spec)}[arm]
    record = ar.validate_run_record(_record(arm, **kw), spec, plan)
    assert record.status == ar.STATUS_INVALID
    assert record.invalid_reason == reason and reason in record.error
    assert record.genuine_model_run is False


def test_receipt_summaries_use_reference_verifier_reader():
    v1 = _record(reference_verification={
        'schema': 'libreevolve.reference_verification.v1', 'status': 'completed'})
    assert v1.to_json()['reference_verification']['acceptance_usable'] is False
    junk = _record(reference_verification={'schema': 'x', 'status': 'nope'})
    summary = junk.to_json()['reference_verification']
    assert summary['acceptance_usable'] is False and 'unknown' in summary['unusable_reason']


# ---------------------------------------------------------------- orchestration


class _ScriptedExecutor:
    """Deterministic fake: per-arm score tables, one crash and one invalid run."""

    offline_fixture = True

    def __init__(self):
        self.calls: list[tuple[str, int, int, int]] = []

    def run(self, plan, seed, config):
        self.calls.append((plan.name, seed, config.max_llm_calls, config.max_evaluations))
        if plan.name == 'small_llm_only' and seed == 2:
            raise RuntimeError('fake backend crashed')
        base = {'full': 0.8, 'no_evolution': 0.5, 'no_meta_prompt': 0.7,
                'small_llm_only': 0.6}[plan.name]
        final = base + 0.01 * seed
        curve = [0.25, 0.25, final - 0.05, final]
        record = ar.RunRecord(
            arm=plan.name, seed=seed, status=ar.STATUS_COMPLETED,
            provider_models=[f"{b['type']}:{b['model']}" for b in config.backends],
            genuine_model_run=False, best_public_score=final, best_so_far=curve,
            llm_calls_used=3, evaluations_used=4, public_metric_names=['score'],
            held_out_score=final - 0.1, config_sha256=plan.config_sha256())
        if plan.name == 'no_evolution':
            record.prompt_sha256s = ['p'] * 3
            record.conditioning = dict(ar.BEST_OF_N_CONDITIONING)
        if plan.name == 'no_meta_prompt' and seed == 3:
            record.public_metric_names = ['heldout_loss']
        return record


def test_run_ablation_reports_every_run_and_statistics(tmp_path):
    executor = _ScriptedExecutor()
    report = ar.run_ablation(_spec(), _problem(tmp_path), executor, output_dir=tmp_path / 'out')
    # Every runnable arm x seed ran with the same budget.
    assert {(c[2], c[3]) for c in executor.calls} == {(3, 4)}
    assert len(executor.calls) == 4 * 3
    assert len(report['runs']) == 12
    statuses = {(r['arm'], r['seed']): r['status'] for r in report['runs']}
    assert statuses[('small_llm_only', 2)] == ar.STATUS_FAILED
    assert statuses[('no_meta_prompt', 3)] == ar.STATUS_INVALID
    failed = next(r for r in report['runs'] if r['status'] == ar.STATUS_FAILED)
    assert 'fake backend crashed' in failed['error'] and failed['genuine_model_run'] is False
    arms = report['arms']
    assert arms['small_llm_only']['counts'] == {'completed': 2, 'failed': 1, 'invalid': 0}
    assert arms['no_meta_prompt']['counts'] == {'completed': 2, 'failed': 0, 'invalid': 1}
    full = arms['full']['final_public_score']
    assert full['n'] == 3 and full['mean'] == pytest.approx(0.82)
    assert full['std'] == pytest.approx(0.01)
    half = 4.303 * 0.01 / math.sqrt(3)
    assert full['ci95_low'] == pytest.approx(0.82 - half)
    assert full['ci95_high'] == pytest.approx(0.82 + half)
    curve = arms['full']['sample_efficiency_curve']
    assert [p['evaluation'] for p in curve] == [1, 2, 3, 4]
    assert curve[0]['mean'] == pytest.approx(0.25) and curve[3]['mean'] == pytest.approx(0.82)
    # Seed-paired comparisons against the matched-budget Best-of-N baseline and seed.
    vs_bon = report['comparisons']['vs_no_evolution']['full']
    assert vs_bon['mean'] == pytest.approx(0.3) and vs_bon['paired_seeds'] == [1, 2, 3]
    assert report['comparisons']['vs_no_evolution']['small_llm_only']['paired_seeds'] == [1, 3]
    assert report['seed_public_score'] == pytest.approx(0.25)
    assert report['comparisons']['vs_seed']['full']['mean'] == pytest.approx(0.57)
    # Held-out is post-search and separate; it never feeds the search curves.
    held = report['post_search_held_out']['arms']['full']
    assert held['mean'] == pytest.approx(0.72)
    assert all(p['mean'] is None or p['mean'] <= 0.84 for p in curve)
    assert {g['name'] for g in report['gaps']} == {'no_context', 'no_full_file'}
    assert report['arms']['no_context']['executed'] is False
    assert report['evidence_label'] == 'offline_fixture' and report['genuine_model_run'] is False
    assert report['source_parity_verified'] is False
    assert report['budget_verification']['evaluator_identity_sha256']
    json_path, md_path = ar.write_reports(report, tmp_path / 'out')
    assert json.loads(json_path.read_text(encoding='utf-8')) == report
    assert b'\r\n' not in md_path.read_bytes()
    md = md_path.read_text(encoding='utf-8')
    for heading in ('Final public score by arm', 'Sample-efficiency curves',
                    'Post-search held-out', 'Gaps (documented, not run)', 'All attempted runs',
                    'Difference vs no evolution'):
        assert heading in md
    assert 'offline_fixture' in md and 'fake backend crashed' in md


def test_report_refuses_mixed_evidence_and_missing_runs(tmp_path):
    spec = _spec(arms=('full',))
    plans = ar.plan_arms(spec)
    budget = {'max_llm_calls': 3, 'max_evaluations': 4, 'seeds': [1, 2, 3],
              'evaluator_identity_sha256': 'x'}
    records = [_record(seed=s) for s in (1, 2, 3)]
    records[0].offline_fixture = False
    with pytest.raises(ar.AblationSpecError, match='mix'):
        ar.build_report(spec, plans, records, budget=budget, providers={})
    with pytest.raises(ar.AblationSpecError, match='exactly once'):
        ar.build_report(spec, plans, [_record(seed=1)], budget=budget, providers={})


def test_all_gap_arms_refuse_to_run(tmp_path):
    spec = _spec(arms=('no_context', 'no_full_file'))
    with pytest.raises(ar.AblationSpecError, match='every requested arm is a gap'):
        ar.run_ablation(spec, _problem(tmp_path), _ScriptedExecutor(), output_dir=tmp_path)


# ---------------------------------------------------------------- statistics


def test_summary_statistics_are_deterministic():
    assert ar.summarize([]) == {'n': 0, 'mean': None, 'std': None,
                                'ci95_low': None, 'ci95_high': None}
    one = ar.summarize([2.0])
    assert one['mean'] == 2.0 and one['std'] is None and one['ci95_low'] is None
    two = ar.summarize([1.0, 3.0])
    assert two['std'] == pytest.approx(math.sqrt(2))
    assert two['ci95_high'] - two['mean'] == pytest.approx(12.706 * math.sqrt(2) / math.sqrt(2))
    assert ar.t_critical_95(30) == 2.042 and ar.t_critical_95(500) == 1.960
    assert 2.000 < ar.t_critical_95(50) < 2.021
    with pytest.raises(ValueError):
        ar.t_critical_95(0)
    diff = ar.paired_difference({1: 1.0, 2: 2.0, 3: 5.0}, {1: 0.5, 2: 1.0})
    assert diff['paired_seeds'] == [1, 2] and diff['mean'] == pytest.approx(0.75)


# ---------------------------------------------------------------- loop executor


def test_loop_executor_runs_full_and_best_of_n_with_fake_ollama(tmp_path, offline_providers):
    offline_providers.replies['ollama'] = EDIT
    problem = _problem(tmp_path)
    spec = ar.AblationSpec(
        base_config={'backends': [SMALL], 'mutation_mode': 'diff', 'max_generations': 2},
        seeds=(7,), max_llm_calls=2, max_evaluations=3,
        arms=('full', 'no_evolution', 'no_meta_prompt', 'no_context'),
    )
    executor = ar.LoopArmExecutor(problem, offline_fixture=True,
                                  held_out_scorer=lambda best: 0.5)
    report = ar.run_ablation(spec, problem, executor, output_dir=tmp_path / 'abl')
    runs = {r['arm']: r for r in report['runs']}
    assert set(runs) == {'full', 'no_evolution'}
    for arm, run in runs.items():
        assert run['status'] == ar.STATUS_COMPLETED, run['error']
        assert run['genuine_model_run'] is False
        assert run['provider_models'] == ['ollama:small-fake']
        assert run['best_public_score'] == 1.0
        assert run['llm_calls_used'] <= 2 and run['evaluations_used'] <= 3
        assert run['best_so_far'][0] == 0.25
        assert run['candidate_sha256'] and run['held_out_score'] == 0.5
    bon = runs['no_evolution']
    assert bon['llm_calls_used'] == 2 and bon['provider_attempts_used'] == 2
    # The second identical sample is a cache hit, not a new evaluation.
    assert bon['evaluations_used'] == 2 and bon['evaluation_cache_hits'] == 1
    assert len(set(bon['prompt_sha256s'])) == 1 and len(bon['prompt_sha256s']) == 2
    assert bon['conditioning'] == dict(ar.BEST_OF_N_CONDITIONING)
    # Both arms saw the same fake-ollama model and the same evaluator identity.
    assert report['budget_verification']['arms_verified'] == ['full', 'no_evolution']
    prompts = [req for req in offline_providers.requests['ollama']]
    assert prompts, 'fake Ollama received the requests'
    assert report['seed_public_score'] == 0.25


def test_plan_only_cli_runs_nothing(tmp_path, capsys, monkeypatch):
    problem_dir = tmp_path / 'p'
    problem_dir.mkdir()
    spec_path = tmp_path / 'spec.json'
    spec_path.write_text(json.dumps({
        'kind': ar.SPEC_KIND, 'base_config': {'backends': [SMALL]},
        'seeds': [1, 2], 'max_llm_calls': 2, 'max_evaluations': 3,
        'arms': ['full', 'no_evolution'],
    }), encoding='utf-8')
    import libreevolve.problems.loader as loader
    monkeypatch.setattr(loader, 'load_problem', lambda path: _problem(tmp_path))
    assert ar.main([str(spec_path), '--problem', str(problem_dir),
                    '--output-dir', str(tmp_path / 'o'), '--plan-only']) == 0
    out = json.loads(capsys.readouterr().out)
    assert [a['name'] for a in out['arms']] == ['full', 'no_evolution']
    assert not (tmp_path / 'o').exists()
    bad = tmp_path / 'bad.json'
    bad.write_text(json.dumps({'kind': 'nope'}), encoding='utf-8')
    assert ar.main([str(bad), '--problem', str(problem_dir), '--output-dir', str(tmp_path)]) == 1


@pytest.mark.parametrize('arms', [
    pytest.param([['full']], id='list'),
    pytest.param([{'name': 'full'}], id='object'),
    pytest.param([True], id='boolean'),
    pytest.param(['bogus'], id='unknown-name'),
    pytest.param(['full', 'full'], id='duplicate'),
])
def test_plan_only_rejects_malformed_arm_declarations(tmp_path, capsys, monkeypatch, arms):
    def unexpected_problem_load(_path):
        pytest.fail('malformed arms reached problem loading')

    monkeypatch.setattr('libreevolve.problems.loader.load_problem', unexpected_problem_load)
    spec = _spec().to_json()
    spec_path = tmp_path / 'spec.json'
    spec_path.write_text(json.dumps({**spec, 'arms': arms}), encoding='utf-8')
    output_dir = tmp_path / 'output'

    assert ar.main([str(spec_path), '--problem', str(tmp_path / 'problem'),
                    '--output-dir', str(output_dir), '--plan-only']) == 1
    captured = capsys.readouterr()
    assert 'ablation runner refused: arms must be distinct names' in captured.err
    assert captured.out == ''
    assert not output_dir.exists()

    ordered_arms = ['no_evolution', 'full']
    assert ar.parse_spec({**spec, 'arms': ordered_arms}).arms == tuple(ordered_arms)
