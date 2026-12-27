from dataclasses import replace

import pytest

from libreevolve.core.config import Config
from libreevolve.tools.ablation_runner import BudgetMismatchError
from libreevolve.tools.seed_variant_benchmark import Trial, reduce_trials


DIGESTS = {'a': 'a' * 64, 'b': 'b' * 64, 'c': 'c' * 64}


def fixture():
    values = {
        ('a', 1): [1, 3, 2], ('a', 2): [2, 2, 4],
        ('b', 1): [2, 2, 5], ('b', 2): [1, 3, 3],
        ('c', 1): [1, 1, 1], ('c', 2): [4, 4, 4],
    }
    return [Trial(variant=name, seed=seed, workspace_sha256=DIGESTS[name],
                  evaluator_identity='e' * 64,
                  config=Config(seed=seed, max_llm_calls=2, max_evaluations=4),
                  observations=tuple(enumerate(scores, 1)), llm_calls_used=2,
                  provider_attempts_used=2, evaluations_used=3, completed=True)
            for (name, seed), scores in values.items()]


def reduce(rows):
    return reduce_trials(rows, seeds=(1, 2), max_llm_calls=2, max_evaluations=4)


def test_hand_calculated_and_order_independent():
    rows = fixture()
    result = reduce(rows)
    assert result == reduce(list(reversed(rows)))
    assert result['kind'] == 'libreevolve.seed_variant_benchmark.v1'
    a = result['variants']['a']
    assert a['seed_workspace_sha256'] == DIGESTS['a']
    assert a['trials'][0]['baseline'] == 1
    assert a['trials'][0]['best_so_far'] == [1, 3, 3, 3]
    assert a['trials'][0]['area'] == 8  # trapezoids on evaluations 1..4
    assert a['trials'][1]['area'] == 9
    pair = result['comparisons']['a']['b']
    assert pair['final']['per_seed'] == [{'seed': 1, 'delta': -2}, {'seed': 2, 'delta': 1}]
    assert pair['final']['summary']['mean'] == -0.5
    assert pair['area']['summary']['mean'] == -0.75
    assert result['variants']['c']['trials'][0]['best_so_far'] == [1, 1, 1, 1]


@pytest.mark.parametrize('mutation', [
    lambda r: r[:-1],
    lambda r: r + [r[0]],
    lambda r: [replace(r[0], completed=False), *r[1:]],
    lambda r: [replace(r[0], observations=((1, 1), (1, 2), (3, 3))), *r[1:]],
    lambda r: [replace(r[0], observations=((1, 1), (3, 2))), *r[1:]],
    lambda r: [replace(r[0], observations=((1, float('nan')), (2, 2), (3, 3))), *r[1:]],
    lambda r: [replace(r[0], workspace_sha256='f' * 64), *r[1:]],
    lambda r: [replace(r[0], evaluator_identity='f' * 64), *r[1:]],
    lambda r: [replace(r[0], llm_calls_used=1), *r[1:]],
    lambda r: [replace(r[0], evaluations_used=5), *r[1:]],
    lambda r: [replace(r[0], config=replace(r[0].config, max_llm_calls=3)), *r[1:]],
    lambda r: [replace(r[0], config=replace(r[0].config, max_evaluations=5)), *r[1:]],
    lambda r: [replace(r[0], config=replace(r[0].config, max_generations=99)), *r[1:]],
])
def test_invalid_trials_are_refused(mutation):
    with pytest.raises((ValueError, BudgetMismatchError)):
        reduce(mutation(fixture()))


def test_reordered_observations_and_seed_schedule():
    rows = fixture()
    rows[0] = replace(rows[0], observations=tuple(reversed(rows[0].observations)))
    assert reduce(rows) == reduce(fixture())
    with pytest.raises(ValueError):
        reduce_trials(rows, seeds=(1, 1), max_llm_calls=2, max_evaluations=4)


def test_unequal_evaluation_use_is_retained():
    rows = fixture()
    rows[0] = replace(rows[0], evaluations_used=2, observations=((1, 1), (2, 3)))
    result = reduce(rows)
    trial = result['variants']['a']['trials'][0]
    assert trial['evaluations_used'] == 2
    assert trial['best_so_far'] == [1, 3, 3, 3]
    assert result['comparisons']['a']['b']['final']['summary']['n'] == 2


@pytest.mark.parametrize('changes', [
    {'provider_attempts_used': 4},
    {'provider_attempts_used': 1},
    {'llm_calls_used': True},
    {'workspace_sha256': 'bad'},
    {'observations': ((2, 1), (3, 2), (4, 3))},
    {'observations': ((1, 1), (2, float('inf')), (3, 3))},
])
def test_more_invalid_evidence(changes):
    rows = fixture()
    rows[0] = replace(rows[0], **changes)
    with pytest.raises(ValueError):
        reduce(rows)
