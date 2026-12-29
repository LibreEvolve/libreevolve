"""Tests of finite unit-distance certificates and bounded coloring search."""

import json
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Literal, get_type_hints, is_typeddict

import pytest
from click.testing import CliRunner

from libreevolve.cli import EXIT_VERIFICATION_FAILED, cli
from libreevolve.cli_benchmarks import scaffold_problem
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.examples.unit_distance_graph import validate
from libreevolve.problems.examples.unit_distance_graph.initial_programs.seed import solve
from libreevolve.problems.loader import load_problem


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

    path = tmp_path / 'validate.py'
    shutil.copyfile(validate.__file__, path)
    spec = importlib.util.spec_from_file_location('standalone_validator', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.verify_graph([(0, 0), (1, 0)], [(0, 1)], 2)['status'] == 'proved'


def test_seed_matches_reference_and_penalizes_extra_vertices():
    cases = validate.reference_cases('')
    assert cases == [4]
    witness = json.loads(json.dumps(solve(4)))
    assert len(witness['points']) == 7
    assert len(witness['edges']) == 11
    result = validate.reference_score('', cases, [witness])
    assert result['is_valid']
    assert result['chromatic_lower_bound'] == 4
    assert result['score'] == 4 + 1 / 7
    witness['points'].append([10, 10])
    padded = validate.reference_score('', cases, [witness])
    assert padded['chromatic_lower_bound'] == 4
    assert padded['score'] == 4 + 1 / 8 < result['score']


@pytest.mark.parametrize(('change', 'reason'), [
    ('stretch', 'non_unit_edge'),
    ('duplicate', 'vertices_too_close'),
    ('remove_bridge', 'colorable'),
    ('overclaim', 'colorable'),
    ('below_minimum', 'invalid_requested_colors'),
    ('forged_score', 'invalid_witness'),
])
def test_benchmark_rechecks_geometry_and_coloring(change, reason):
    witness = solve(4)
    if change == 'stretch':
        witness['points'][1][0] += 0.01
    elif change == 'duplicate':
        witness['points'].append([0, 0])
    elif change == 'remove_bridge':
        witness['edges'].remove([2, 5])
    elif change == 'overclaim':
        witness['requested_colors'] = 5
    elif change == 'below_minimum':
        witness['requested_colors'] = 3
    else:
        witness['score'] = 5
    result = validate.reference_score('', [4], [witness])
    assert validate.evaluate(f'def solve(minimum): return {witness!r}') == result
    assert not result['is_valid']
    assert result['score'] == result['chromatic_lower_bound'] == 0
    assert result['outputs']['reason'] == reason


def test_benchmark_exhaustion_cannot_earn_a_bound(monkeypatch):
    monkeypatch.setattr(validate, '_colorable', lambda *args: None)
    result = validate.reference_score('', [4], [solve(4)])
    assert result['outputs']['reason'] == 'exhausted'
    assert not result['is_valid']
    assert result['score'] == result['chromatic_lower_bound'] == 0


def test_reference_requires_the_single_public_case_and_witness():
    witness = solve(4)
    for cases, outputs in (([4.0], [witness]), ([3], [witness]), ([], []),
                           ([4], []), ([4], [witness, witness])):
        result = validate.reference_score('', cases, outputs)
        assert not result['is_valid']
        assert result['outputs']['reason'] == 'unexpected_reference_cases_or_outputs'


def test_benchmark_uses_decimal_strings_for_json_transport():
    points, edges = spindle()
    witness = {'points': points, 'edges': edges, 'requested_colors': 4}
    code = f'from decimal import Decimal\ndef solve(minimum): return {witness!r}'
    assert validate.evaluate(code)['outputs']['reason'] == 'non_json_coordinate'
    serialized = json.loads(json.dumps(witness, default=str))
    assert validate.reference_score('', [4], [serialized])['chromatic_lower_bound'] == 4


def test_scaffolded_seed_and_cli_verification_agree(tmp_path: Path):
    task = tmp_path / 'task'
    assert scaffold_problem('unit_distance_graph', task).seed_count == 1
    code = (task / 'initial_programs' / 'seed.py').read_text(encoding='utf-8')
    result = CascadeEvaluator(load_problem(task)).evaluate(code, None)
    assert result.is_valid, (result.error, result.stderr)
    assert result.metrics['chromatic_lower_bound'] == 4
    assert result.metrics['score'] == 4 + 1 / 7
    run = CliRunner().invoke(cli, ['benchmark', 'verify', 'unit_distance_graph', '--json'])
    assert run.exit_code == 0, run.output
    verdict = json.loads(run.output)
    assert verdict['accepted'] is True
    assert verdict['validity']['case_count'] == 1
    assert verdict['quality']['observed'] == result.metrics['score']
    assert verdict['reference_verification']['metrics']['chromatic_lower_bound'] == 4


def test_cli_rejects_three_colorable_candidate(tmp_path: Path):
    witness = solve(4)
    witness['edges'].remove([2, 5])
    candidate = tmp_path / 'main.py'
    candidate.write_text(f'def solve(minimum): return {witness!r}\n', encoding='utf-8')
    run = CliRunner().invoke(cli, [
        'benchmark', 'verify', 'unit_distance_graph', '--candidate', str(candidate), '--json',
    ])
    assert run.exit_code == EXIT_VERIFICATION_FAILED, run.output
    verdict = json.loads(run.output)
    assert not verdict['accepted']
    assert verdict['quality']['observed'] == 0
    assert verdict['reference_verification']['metrics']['outputs']['reason'] == 'colorable'
