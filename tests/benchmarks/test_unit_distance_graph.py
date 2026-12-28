"""Tests of finite unit-distance certificates and bounded coloring search."""

from decimal import Decimal, localcontext
from typing import Literal, get_type_hints, is_typeddict

import pytest

from libreevolve.problems.examples.unit_distance_graph import validate


def test_verifier_declares_result_and_search_outcomes():
    hints = get_type_hints(validate.verify_graph)
    assert set(hints) == {'points', 'edges', 'requested_colors', 'max_nodes', 'return'}
    result = hints['return']
    assert is_typeddict(result)
    assert get_type_hints(result) == {
        'status': Literal['proved', 'colorable', 'exhausted', 'invalid'],
        'reason': str | None,
        'chromatic_lower_bound': int | None,
        'score': float,
    }
    assert get_type_hints(validate._colorable)['return'] == (bool | None)


def spindle():
    with localcontext() as ctx:
        ctx.prec = 60
        s3, s11 = Decimal(3).sqrt(), Decimal(11).sqrt()
        x, y = 5 * s3 / 6, s3 * s11 / 6
        points = [
            (0, 0), (s3 / 2, Decimal(1) / 2), (s3, 0),
            (s3 / 2, -Decimal(1) / 2),
            (x / 2 - y / (2 * s3), y / 2 + x / (2 * s3)),
            (x, y),
            (x / 2 + y / (2 * s3), y / 2 - x / (2 * s3)),
        ]
    edges = [(0, 1), (1, 2), (2, 3), (3, 0), (1, 3),
             (0, 4), (4, 5), (5, 6), (6, 0), (4, 6), (2, 5)]
    return points, edges


def test_spindle_proves_four_and_triangle_is_three_colorable():
    points, edges = spindle()
    result = validate.verify_graph(points, edges, 4)
    assert result['status'] == 'proved'
    assert result['chromatic_lower_bound'] == 4
    assert validate.verify_graph([points[i] for i in (0, 1, 3)], [(0, 1), (1, 2), (0, 2)], 4)['status'] == 'colorable'
    assert validate.verify_graph([points[i] for i in (0, 1, 3)], [(0, 1), (1, 2), (0, 2)], 3)['status'] == 'proved'


def test_geometry_tolerances_are_inclusive_and_apply_to_all_pairs():
    assert validate.verify_graph([(0, 0), ('0.000001', 0)], [], 2)['status'] == 'colorable'
    assert validate.verify_graph([(0, 0), ('0.000000999999', 0)], [], 2)['reason'] == 'vertices_too_close'
    # The squared distance is exactly 1 + 10^-12.
    assert validate.verify_graph([(0, 0), (1, '0.000001')], [(0, 1)], 2)['status'] == 'proved'
    assert validate.verify_graph([(0, 0), (1, '0.000001000001')], [(0, 1)], 2)['reason'] == 'non_unit_edge'
    assert validate.verify_graph([(0, 0), ('1.000001', 0)], [(0, 1)], 2)['reason'] == 'non_unit_edge'


@pytest.mark.parametrize('points,edges', [
    ([(0, 0), (float('nan'), 0)], []), ([(0, 0), (float('inf'), 0)], []),
    ([(0, 0), (True, 0)], []), ([(0,)], []), ([(0, 0), ('1e10000', 0)], []),
    ([(0, 0), (1, 0)], [(0, 2)]), ([(0, 0), (1, 0)], [(-1, 1)]),
    ([(0, 0), (1, 0)], [(True, 1)]), ([(0, 0), (1, 0)], [(0, 0)]),
    ([(0, 0), (1, 0)], [(0, 1), (1, 0)]),
])
def test_invalid_graphs_rejected_before_search(points, edges, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('search ran for invalid input')
    monkeypatch.setattr(validate, '_colorable', forbidden)
    assert validate.verify_graph(points, edges, 2)['status'] == 'invalid'


def test_exhaustion_and_size_limits_do_not_prove_anything():
    points, edges = spindle()
    result = validate.verify_graph(points, edges, 4, max_nodes=0)
    assert result['status'] == 'exhausted'
    assert result['chromatic_lower_bound'] is None
    assert validate.verify_graph([(i, 0) for i in range(validate.MAX_VERTICES + 1)], [], 2)['status'] == 'invalid'
    for invalid in (True, 0, -1, 2.0, validate.MAX_VERTICES + 2):
        assert validate.verify_graph(points, edges, invalid)['status'] == 'invalid'


def test_lower_edge_tolerance_and_score():
    within = [(0, 0), ('0.999999999999', '0.000001')]
    outside = [(0, 0), ('0.999999999999', '0.000000999999')]
    result = validate.verify_graph(within, [(0, 1)], 2)
    assert result['status'] == 'proved'
    assert result['score'] == 1.0
    assert validate.verify_graph(outside, [(0, 1)], 2)['reason'] == 'non_unit_edge'


def test_budget_is_deterministic_and_does_not_treat_partial_search_as_proof():
    points, edges = spindle()
    for budget in (0, 1, 5):
        result = validate.verify_graph(points, edges, 4, max_nodes=budget)
        assert result == validate.verify_graph(points, edges, 4, max_nodes=budget)
        assert result['status'] == 'exhausted'
        assert result['score'] == 0
    for budget in (-1, True, validate.MAX_SEARCH_NODES + 1):
        assert validate.verify_graph(points, edges, 4, max_nodes=budget)['status'] == 'invalid'


def test_module_can_be_staged_alone(tmp_path):
    import importlib.util
    import shutil
    from pathlib import Path

    path = tmp_path / 'validate.py'
    shutil.copyfile(validate.__file__, path)
    spec = importlib.util.spec_from_file_location('standalone_validator', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.verify_graph([(0, 0), (1, 0)], [(0, 1)], 2)['status'] == 'proved'
