from pathlib import Path

import pytest

from libreevolve.core.config import Config
from libreevolve.core.prompt import DEFAULT_TEMPLATE
from libreevolve.tools.meta_harness import HarnessCandidate, prepare_candidates


def candidate(**kwargs):
    return HarnessCandidate(prompt_template=DEFAULT_TEMPLATE, **kwargs)


@pytest.mark.parametrize('overrides', [
    {'max_evaluations': 999}, {'seed': 2}, {'backends': []},
    {'eval_timeout_sec': 100}, {'explore_ratio': {'max_evaluations': 9}},
    {'unknown': 1}, {'prompt_variants': [DEFAULT_TEMPLATE]},
])
def test_rejects_forbidden_and_nested_overrides(overrides):
    with pytest.raises(ValueError):
        candidate(config_overrides=overrides)


def test_template_validation():
    for template in ('{parent_code}', DEFAULT_TEMPLATE + ' [[prompt:broken',
                     DEFAULT_TEMPLATE + ' [[prompt:missing]]'):
        with pytest.raises(ValueError):
            HarnessCandidate(prompt_template=template)


def test_mutation_validation():
    for policy in ({'mutation_mode': 'bad'},
                   {'mutation_mode': 'full', 'adaptive_mutation_full_max_files': 2},
                   {'max_evaluations': 999}, {'mutation_mode': 'diff', 'seed': 1}):
        with pytest.raises(ValueError):
            candidate(mutation_policy=policy)
    candidate(mutation_policy={'mutation_mode': 'adaptive', 'adaptive_mutation_full_max_files': 2})


def test_identity_is_canonical_and_input_is_snapshotted():
    overrides = {'explore_ratio': 0.2, 'num_inspirations': 2}
    policy = {'mutation_mode': 'adaptive', 'adaptive_mutation_full_max_files': 2}
    a = candidate(config_overrides=overrides, mutation_policy=policy)
    b = candidate(config_overrides=dict(reversed(list(overrides.items()))),
                  mutation_policy=dict(reversed(list(policy.items()))))
    assert a.identity == b.identity
    overrides['explore_ratio'] = 0.9
    policy['mutation_mode'] = 'full'
    assert a.identity == b.identity
    with pytest.raises(TypeError):
        a.config_overrides['explore_ratio'] = 0.9


def test_schedule_and_shared_config_are_snapshotted():
    a, b = candidate(), candidate(config_overrides={'explore_ratio': 0.5})
    base = {'max_evaluations': 4, 'seed': 7, 'backends': Config().backends}
    expected_backends = Config().backends
    plan = prepare_candidates([a, b], base_config=base,
                              training_tasks=['one', 'two'], held_out_tasks=['three'],
                              seeds=[4, 5])
    base['max_evaluations'] = 500
    base['backends'].clear()
    assert len(plan.schedule) == 8
    assert {(r.candidate_id, r.task_id, r.seed) for r in plan.schedule} == {
        (c.identity, task, seed) for c in (a, b) for task in ('one', 'two') for seed in (4, 5)
    }
    assert all(r.config.max_evaluations == 4 and r.config.seed == r.seed for r in plan.schedule)
    assert plan.schedule[0].config.backends == expected_backends
    cfg = plan.schedule[0].config
    cfg.max_evaluations = 999
    assert plan.schedule[0].config.max_evaluations == 4


@pytest.mark.parametrize('base', [{}, {'compute_budget': {'enabled': True}},
                                  {'run_id': 'given', 'compute_budget': {'enabled': True}}])
def test_scheduled_config_keeps_resolved_run_identity(base):
    row = prepare_candidates([candidate()], base_config=base, training_tasks=['a'],
                             held_out_tasks=['b'], seeds=[1]).schedule[0]
    first, second = row.config, row.config
    assert first is not second
    assert first.run_id == second.run_id
    if first.compute_budget is not None:
        assert first.compute_budget is not second.compute_budget
        assert first.compute_budget['budget_id'] == second.compute_budget['budget_id'] == first.run_id


def test_set_validation_rejects_overlap_duplicates_and_bad_seeds():
    a = candidate()
    for candidates, train, held, seeds in [
        ([a], ['same'], ['same'], [1]), ([a, a], ['a'], ['b'], [1]),
        ([a], ['a', 'a'], ['b'], [1]), ([a], ['a'], ['b'], [1, 1]),
        ([a], ['a'], ['b'], [True]), ([], ['a'], ['b'], [1]),
    ]:
        with pytest.raises(ValueError):
            prepare_candidates(candidates, base_config={}, training_tasks=train,
                               held_out_tasks=held, seeds=seeds)


def test_config_validation_applies_to_search_and_shared_settings():
    with pytest.raises(ValueError):
        candidate(config_overrides={'explore_ratio': 2})
    with pytest.raises(ValueError):
        prepare_candidates([candidate()], base_config={'max_evaluations': -1},
                           training_tasks=['a'], held_out_tasks=['b'], seeds=[1])


@pytest.mark.parametrize('base', [
    {}, {'run_id': 'given', 'log_dir': 'artifacts', 'problem_name': 'example',
         'compute_budget': {'enabled': True}},
])
def test_schedule_has_distinct_safe_paths_and_run_identities(base):
    candidates = [candidate(), candidate(config_overrides={'explore_ratio': 0.5})]
    plan = prepare_candidates(candidates, base_config=base,
                              training_tasks=['../unsafe/task', 'other'],
                              held_out_tasks=['held'], seeds=[1, 2])
    configs = [row.config for row in plan.schedule]
    paths = [(Path(cfg.log_dir) / cfg.problem_name).resolve() for cfg in configs]
    assert len(set(paths)) == len(plan.schedule) == 8
    root = Path(base.get('log_dir', 'runs')).resolve()
    assert all(path.is_relative_to(root) for path in paths)
    assert len({cfg.run_id for cfg in configs}) == len(configs)
    assert [row.config.run_id for row in plan.schedule] == [cfg.run_id for cfg in configs]
    if 'compute_budget' in base:
        assert [cfg.compute_budget['budget_id'] for cfg in configs] == [
            cfg.run_id for cfg in configs]
        again = prepare_candidates(candidates, base_config=base,
                                   training_tasks=['../unsafe/task', 'other'],
                                   held_out_tasks=['held'], seeds=[1, 2])
        assert [row.config.run_id for row in again.schedule] == [cfg.run_id for cfg in configs]


def test_generated_plan_namespaces_are_distinct():
    def make_plan():
        return prepare_candidates([candidate()], base_config={}, training_tasks=['a'],
                                  held_out_tasks=['b'], seeds=[1])
    first, second = make_plan().schedule[0].config, make_plan().schedule[0].config
    assert first.run_id != second.run_id
    assert Path(first.log_dir) / first.problem_name != Path(second.log_dir) / second.problem_name


def test_supplied_run_id_produces_distinct_stable_trial_and_budget_ids():
    plan = prepare_candidates([candidate(), candidate(config_overrides={'explore_ratio': 0.5})],
                              base_config={'run_id': 'given', 'compute_budget': {'enabled': True}},
                              training_tasks=['a', 'b'], held_out_tasks=['held'], seeds=[1, 2])
    ids = [row.config.run_id for row in plan.schedule]
    assert len(set(ids)) == len(ids) == 8
    assert [row.config.run_id for row in plan.schedule] == ids
    assert [row.config.compute_budget['budget_id'] for row in plan.schedule] == ids
