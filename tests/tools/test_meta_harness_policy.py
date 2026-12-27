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
    if 'run_id' in base:
        assert first.run_id == base['run_id']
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
