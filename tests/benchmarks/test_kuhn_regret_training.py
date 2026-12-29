"""Offline checks for trusted Kuhn CFR+ training and editable update rules."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
PROBLEM = ROOT / "libreevolve/problems/benchmarks/imperfect_info_games"


def load_validator():
    spec = importlib.util.spec_from_file_location("kuhn_training_validate", PROBLEM / "validate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_seed_beats_uniform_at_fixed_budget_and_is_repeatable():
    validate = load_validator()
    code = (PROBLEM / "initial_programs/seed.py").read_text(encoding="utf-8")
    first = validate.evaluate(code)
    second = validate.evaluate(code)
    baseline = validate.evaluate(code, update=validate.uniform_update)
    assert first == second
    assert first["iterations"] == validate.ITERATIONS
    assert first["exploitability_direction"] == "both_players_best_response_gain"
    assert first["exploitability"] < validate.EXPLOITABILITY_THRESHOLD
    assert first["exploitability"] < baseline["exploitability"]
    assert first["equilibrium_certified"] is False
    assert first["status"] == "finite_training_progress"


@pytest.mark.parametrize("source", [
    "def regret_policy(regrets): return [-0.1, 1.1]",
    "def regret_policy(regrets): return [0.2, 0.2]",
    "def regret_policy(regrets): return [float('nan'), 1.0]",
    "def regret_policy(regrets): return [float('inf'), 0.0]",
    "def regret_policy(regrets): return [0.0]",
])
def test_rejects_invalid_update_before_scoring(source):
    with pytest.raises(ValueError, match="probabilit|action"):
        load_validator().evaluate(source)


def test_update_source_must_define_callable():
    with pytest.raises(ValueError, match="regret_policy"):
        load_validator().evaluate("answer = 42")
