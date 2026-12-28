"""Offline tests for the strict integral kissing witness."""
import json
import subprocess
import sys
from fractions import Fraction
from itertools import product
from pathlib import Path

import pytest
import yaml

from libreevolve.problems.benchmarks.geometry_validators import (
    root_system_kissing,
    verify_kissing_configuration,
)
from libreevolve.problems.benchmarks.kissing_numbers.validate import evaluate, verify
from libreevolve.problems.loader import load_problem


def e8_roots():
    roots = [[2 * x for x in p] for p in root_system_kissing(8)]
    roots.extend(list(s) for s in product((-1, 1), repeat=8) if s.count(-1) % 2 == 0)
    return roots


@pytest.mark.parametrize("points,dimension,count,norm", [
    (root_system_kissing(4), 4, 24, 2),
    (e8_roots(), 8, 240, 8),
])
def test_root_systems(points, dimension, count, norm):
    result = verify(points, dimension)
    assert result['is_valid']
    assert result['count'] == count
    assert result['max_squared_norm'] == norm
    assert result['min_squared_separation'] == norm
    assert result['margin'] == 0
    assert result['angle_valid'] is True


def test_seed_is_runnable_and_scored():
    base = Path(__file__).resolve().parents[2] / 'libreevolve/problems/benchmarks/kissing_numbers'
    problem = load_problem(base)
    assert len(problem.initial_programs) == 1
    result = evaluate(problem.initial_programs[0])
    assert result['is_valid'] and result['count'] == 22
    assert result['outputs']['margin'] == 1
    assert yaml.safe_load((base / 'metrics.yaml').read_text())['metrics'][0]['name'] == 'count'


def test_long_orthogonal_vector_fails_stronger_bound():
    points = [[100, 0, 0], [0, 1, 0], [0, 0, 1]]
    assert verify_kissing_configuration(points, 3).valid
    result = verify(points, 3)
    assert not result['is_valid']
    assert result['min_squared_separation'] == 2
    assert result['max_squared_norm'] == 10000
    assert result['margin'] == -9998


def test_duplicate_and_near_kissing_fail():
    points = root_system_kissing(4)
    for invalid in (points + [points[0]], [[2, 0], [2, 1]]):
        result = verify(invalid, len(invalid[0]))
        assert not result['is_valid']
        assert result['margin'] < 0


@pytest.mark.parametrize('points,dimension', [
    ([[1.0, 0], [0, 1]], 2), ([[True, 0], [0, 1]], 2),
    ([[Fraction(1), 0], [0, 1]], 2), ([[0, 0], [0, 1]], 2),
    ([[1, 0], [0, 1, 0]], 2), ([], 2), ([[1, 0]], 2),
    ([[1, 0], [0, 1]], True), ([[1, 0], [0, 1]], 33),
    ('invalid', 2),
])
def test_bad_inputs_are_rejected(points, dimension):
    assert not verify(points, dimension)['is_valid']


def test_arbitrary_precision_integer_arithmetic():
    n = 10**100
    result = verify([[n, 0], [0, n], [-n, 0]], 2)
    assert result['is_valid'] and result['margin'] == n*n


@pytest.mark.parametrize('code', [
    'raise ValueError()', 'raise SystemExit()', 'x = 1', 'def solve(d): raise RuntimeError()',
    'def solve(d): return [[1.0] * d, [1] * d]',
])
def test_bad_candidate_is_invalid(code):
    result = evaluate(code)
    assert not result['is_valid'] and result['count'] == 0


def test_independent_angle_check_is_required_after_integer_bound(monkeypatch):
    from types import SimpleNamespace
    from libreevolve.problems.benchmarks.kissing_numbers import validate

    calls = []

    def reject_angle(points, dimension):
        calls.append((points, dimension))
        return SimpleNamespace(valid=False, issues=('angle rejected',))

    monkeypatch.setattr(validate, 'verify_kissing_configuration', reject_angle)
    assert not validate.verify([[1, 0], [1, 0]], 2)['is_valid']
    assert not calls
    result = validate.verify([[1, 0], [0, 1]], 2)
    assert not result['is_valid'] and result['angle_valid'] is False
    assert 'angle rejected' in result['reason']
    assert len(calls) == 1


@pytest.mark.parametrize("code", [
    "raise KeyboardInterrupt()",
    "def solve(d): raise KeyboardInterrupt()",
])
def test_candidate_cancellation_propagates(code):
    with pytest.raises(KeyboardInterrupt):
        evaluate(code)


def test_verification_cancellation_propagates(monkeypatch):
    from libreevolve.problems.benchmarks.kissing_numbers import validate

    def interrupted(*args):
        raise KeyboardInterrupt()

    monkeypatch.setattr(validate, "verify", interrupted)
    with pytest.raises(KeyboardInterrupt):
        validate.evaluate("def solve(d): return []")


def test_worker_preserves_large_witness_score_and_certificate(tmp_path):
    from libreevolve.core.evaluator import _RUNNER

    validator = Path(__file__).resolve().parents[2] / (
        "libreevolve/problems/benchmarks/kissing_numbers/validate.py"
    )
    candidate = tmp_path / "candidate.py"
    candidate.write_text(
        "def solve(d): return [[x] + [0] * (d - 1) for x in (10**2200, -10**2200)]",
        encoding="utf-8",
    )
    stage = tmp_path / "stage.json"
    stage.write_text("{}", encoding="utf-8")
    result_path = tmp_path / "result.json"
    subprocess.run(
        [sys.executable, "-c", _RUNNER, validator, candidate, tmp_path, stage,
         result_path, validator.parent, "[]"],
        check=True,
    )
    envelope = json.loads(result_path.read_text(encoding="utf-8"))
    assert envelope["ok"], envelope.get("message")
    result = envelope["result"]
    assert result["is_valid"] and result["count"] == 2
    outputs = result["outputs"]
    assert int(outputs["max_squared_norm"], 16) == 10**4400
    assert int(outputs["min_squared_separation"], 16) == 4 * 10**4400
    assert int(outputs["margin"], 16) == 3 * 10**4400


def test_large_negative_margin_retains_sign():
    n = 10**2200
    assert verify([[n], [n]], 1)["margin"] == -(n**2)
    result = evaluate("def solve(d): return [[10**2200] + [0] * (d - 1)] * 2")
    assert not result["is_valid"] and result["count"] == 0
    assert result["outputs"]["min_squared_separation"] == 0
    assert result["outputs"]["margin"] == hex(-(n**2))


def test_output_encoding_applies_per_measurement_at_decimal_limit():
    result = evaluate("def solve(d): return [[x] + [0] * (d - 1) for x in (5*10**319, -5*10**319)]")
    outputs = result["outputs"]
    assert outputs["max_squared_norm"] == 25 * 10**638
    assert outputs["min_squared_separation"] == hex(10**640)
    assert outputs["margin"] == 75 * 10**638


@pytest.mark.parametrize("base", ["list", "tuple"])
@pytest.mark.parametrize("outer", [True, False])
def test_misleading_container_cannot_earn_a_score(base, outer):
    result = evaluate(f"""
class PretendBuiltin(type):
    def __eq__(cls, other):
        return other is {base}

class Misleading({base}, metaclass=PretendBuiltin):
    def __len__(self):
        return 4096 if {outer} else 11

def solve(d):
    points = [[x] + [0] * (d - 1) for x in (1, -1)]
    if {outer}:
        return Misleading(points)
    return [Misleading(point) for point in points]
""")
    assert not result["is_valid"]
    assert result["count"] == 0
    assert result["outputs"]["angle_valid"] is None
