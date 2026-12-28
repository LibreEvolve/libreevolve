from pathlib import Path
from random import Random
import inspect
import runpy
import typing

import pytest

from libreevolve.problems.benchmarks.fhe_ntt_scheduling import validate


SEED = Path('libreevolve/problems/benchmarks/fhe_ntt_scheduling/initial_programs/seed.py')


def test_fixed_random_transforms_and_products():
    rng = Random(428)
    for n in (8, 16):
        for _ in range(5):
            a = [rng.randrange(validate.Q) for _ in range(n)]
            b = [rng.randrange(validate.Q) for _ in range(n)]
            for negacyclic in (False, True):
                transformed = validate.scheduled_transform(a, 4, 4, negacyclic=negacyclic)
                assert transformed == validate.reference_transform(a, negacyclic=negacyclic)
                assert validate.scheduled_transform(transformed, 4, 4, inverse=True, negacyclic=negacyclic) == a
                assert validate.scheduled_product(a, b, 4, 4, negacyclic=negacyclic) == validate.reference_product(a, b, negacyclic=negacyclic)
    a = [0] * 8
    a[-1] = 1
    b = [0, 1] + [0] * 6
    assert validate.scheduled_product(a, b, 4, 4, negacyclic=True) == [validate.Q - 1] + [0] * 7


def test_wrong_transform_that_round_trips_is_rejected(monkeypatch):
    def identity(values, vector_tile, register_tile, *, inverse=False, negacyclic=False):
        return list(values)
    monkeypatch.setattr(validate, 'scheduled_transform', identity)
    assert not validate.evaluate(SEED.read_text())['is_valid']
    assert validate.evaluate(SEED.read_text())['quality'] == 0


@pytest.mark.parametrize('choice', [(0, 4), (4, -1), (True, 4), (4.0, 4), (33, 4), (4, 17), (4,), '4,4', None])
def test_malformed_tiles_rejected(choice):
    result = validate.evaluate(f'def choose_tiles():\n    return {choice!r}\n')
    assert not result['is_valid']
    assert result['quality'] == 0
    assert result['simulated_cycles'] == 0


def test_spill_threshold_changes_deterministic_score():
    low = 'def choose_tiles():\n    return (4, 8)\n'
    high = 'def choose_tiles():\n    return (4, 9)\n'
    a, b = validate.evaluate(low), validate.evaluate(high)
    assert a == validate.evaluate(low)
    assert b == validate.evaluate(high)
    assert a['is_valid'] and b['is_valid']
    assert a['spill_cycles'] == 0 < b['spill_cycles']
    assert a['quality'] > b['quality']


def test_seed_and_bad_candidate():
    assert validate.evaluate(SEED.read_text())['is_valid']
    assert not validate.evaluate('raise RuntimeError()')['is_valid']


def test_benchmark_interfaces_are_annotated():
    functions = [value for name, value in vars(validate).items()
                 if inspect.isfunction(value) and value.__module__ == validate.__name__]
    functions.append(runpy.run_path(str(SEED))['choose_tiles'])
    for function in functions:
        hints = typing.get_type_hints(function)
        assert 'return' in hints
        assert all(name in hints for name in inspect.signature(function).parameters)
    assert typing.get_type_hints(functions[-1])['return'] == tuple[int, int]


@pytest.mark.parametrize('exception', [KeyboardInterrupt, SystemExit])
def test_candidate_cancellation_propagates(exception):
    with pytest.raises(exception):
        validate.evaluate(f'raise {exception.__name__}()')


def test_scoring_cancellation_propagates(monkeypatch):
    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt()
    monkeypatch.setattr(validate, 'transform_cost', interrupt)
    with pytest.raises(KeyboardInterrupt):
        validate.evaluate(SEED.read_text())
