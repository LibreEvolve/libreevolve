"""Offline checks for the hello_world and embedded_evaluate_math examples.

Both seeds are loaded with ``load_problem`` and scored through
``CascadeEvaluator``. The archived ``hello_world_ensemble`` trace is checked for
its legacy shape, labelling and sanitization. No model requests are made.
"""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest
import yaml

from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.population.program import Program
from libreevolve.problems.loader import load_problem

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "libreevolve" / "problems" / "examples"
HELLO = EXAMPLES / "hello_world"
MATH = EXAMPLES / "embedded_evaluate_math"
TRACE = ROOT / "examples" / "runs" / "hello_world_ensemble"
RUNS_README = ROOT / "examples" / "runs" / "README.md"

CORRECT_GREET = 'def greet(name):\n    return f"Hello, {name}!"\n'
LEGACY_KEYS = {"id", "code", "fitness", "generation", "parent_id", "lineage", "metadata"}


def _hello_validator():
    spec = importlib.util.spec_from_file_location("hello_world_validate", HELLO / "validate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _math_stages() -> list[dict]:
    config = yaml.safe_load((MATH / "config.yaml").read_text(encoding="utf-8"))
    return config["eval_stages"]


def _trace_rows() -> list[dict]:
    text = (TRACE / "history.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


# --- hello_world ---------------------------------------------------------


def test_hello_world_loads_with_score_metric_and_one_seed():
    problem = load_problem(HELLO)
    assert problem.name == "hello_world"
    assert problem.primary_metric == "score"
    assert problem.primary_bounds == (0.0, 1.0)
    assert len(problem.initial_programs) == 1
    assert "greet" in problem.task_description
    assert problem.held_out is None


def test_hello_world_seed_is_valid_with_zero_score_through_cascade_evaluator():
    problem = load_problem(HELLO)
    result = CascadeEvaluator(problem, timeout_sec=30).evaluate(
        problem.initial_programs[0], None
    )
    assert result.is_valid, (result.error, result.stderr)
    assert result.error is None
    assert result.fitness == 0.0
    assert result.metrics == {"score": 0.0, "cases_passed": 0.0, "is_valid": True}


def test_hello_world_correct_and_invalid_candidates_through_cascade_evaluator():
    evaluator = CascadeEvaluator(load_problem(HELLO), timeout_sec=30)
    correct = evaluator.evaluate(CORRECT_GREET, None)
    assert correct.is_valid and correct.fitness == 1.0
    assert correct.metrics["cases_passed"] == 5.0
    missing = evaluator.evaluate("x = 1\n", None)
    assert not missing.is_valid
    assert missing.error == "domain_invalid"


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (CORRECT_GREET, {"score": 1.0, "cases_passed": 5.0, "is_valid": True}),
        ('def greet(name):\n    return f"Hi {name}"\n',
         {"score": 0.0, "cases_passed": 0.0, "is_valid": True}),
        ('def greet(name):\n    return "Hello, World!"\n',
         {"score": 0.2, "cases_passed": 1.0, "is_valid": True}),
        ("def greet(name):\n    return None\n",
         {"score": 0.0, "cases_passed": 0.0, "is_valid": False}),
        ("def greet(name):\n    raise ValueError(name)\n",
         {"score": 0.0, "cases_passed": 0.0, "is_valid": False}),
        ("greet = 3\n", {"score": 0.0, "cases_passed": 0.0, "is_valid": False}),
        ("def greet(:\n", {"score": 0.0, "cases_passed": 0.0, "is_valid": False}),
    ],
)
def test_hello_world_validator_direct_scores_are_deterministic(code, expected):
    validator = _hello_validator()
    assert validator.evaluate(code) == expected
    assert validator.evaluate(code) == expected


def test_hello_world_validator_rejects_str_subclass_results():
    code = (
        "class S(str):\n"
        "    def __eq__(self, other):\n"
        "        return True\n"
        "    __hash__ = str.__hash__\n"
        "def greet(name):\n"
        "    return S('x')\n"
    )
    assert _hello_validator().evaluate(code)["is_valid"] is False


# --- embedded_evaluate_math ---------------------------------------------


def test_embedded_math_loads_without_validate_py():
    problem = load_problem(MATH)
    assert not problem.validate_path.exists()
    assert problem.primary_metric == "score"
    assert len(problem.initial_programs) == 1
    assert "EVOLVE-BLOCK-START arithmetic_rule" in problem.initial_programs[0]
    assert [stage["mode"] for stage in _math_stages()] == ["embedded_evaluate"]


def test_embedded_math_seed_scores_one_quarter_through_cascade_evaluator():
    problem = load_problem(MATH)
    result = CascadeEvaluator(problem, timeout_sec=30, stages=_math_stages()).evaluate(
        problem.initial_programs[0], None
    )
    assert result.is_valid, (result.error, result.stderr)
    assert result.fitness == 0.25
    assert result.metadata["evaluator_mode"] == "embedded_evaluate"
    assert result.metadata["candidate_evaluator"]["eval_inputs"]["retained"] is False


def test_embedded_math_correct_rule_scores_one_and_is_repeatable():
    problem = load_problem(MATH)
    seed = problem.initial_programs[0]
    improved = seed.replace("return x + 1", "return x * (x + 1)")
    assert improved != seed
    evaluator = CascadeEvaluator(problem, timeout_sec=30, stages=_math_stages())
    first = evaluator.evaluate(improved, None)
    second = evaluator.evaluate(improved, None)
    assert first.is_valid and first.fitness == 1.0
    assert (second.fitness, second.metrics) == (first.fitness, first.metrics)


def test_embedded_math_config_builds_a_strict_engine_config():
    from libreevolve.cli import _build_config

    problem = load_problem(MATH)
    config = _build_config(problem, max_generations=1)
    config.validate()
    assert config.initial_program_validity_policy == "alphaevolve_strict"
    assert config.eval_stages == _math_stages()
    assert problem.config_source["status"] == "ok"


def test_hello_world_has_no_config_and_builds_default_engine_config():
    from libreevolve.cli import _build_config

    problem = load_problem(HELLO)
    config = _build_config(problem, max_generations=1)
    config.validate()
    assert problem.config_source == {"path": "config.yaml", "status": "absent"}


# --- archived hello_world_ensemble trace --------------------------------


def test_trace_rows_have_the_legacy_program_shape_and_valid_lineage():
    rows = _trace_rows()
    assert len(rows) == 11
    ids = [row["id"] for row in rows]
    assert len(set(ids)) == len(ids)
    for index, row in enumerate(rows):
        assert set(row) == LEGACY_KEYS
        assert row["id"] == f"hw-legacy-{index:02d}"
        assert set(row["metadata"]) <= {"prompt", "diff"}
        program = Program(**row)
        assert program.code == row["code"]
        if index == 0:
            assert row["parent_id"] is None and row["lineage"] == []
            continue
        assert row["parent_id"] in ids[:index]
        assert row["lineage"][-1] == row["parent_id"]
        assert set(row["lineage"]) <= set(ids[:index])


def test_trace_best_py_matches_best_history_row():
    rows = _trace_rows()
    best = max(rows, key=lambda row: row["fitness"])
    assert (best["fitness"], best["generation"]) == (1.0, 0)
    best_py = (TRACE / "best.py").read_text(encoding="utf-8").replace("\r\n", "\n")
    assert best_py == best["code"] == CORRECT_GREET


def test_trace_legacy_fitness_values_are_documented():
    rows = _trace_rows()
    assert {row["fitness"] for row in rows} == {1.0, -0.1, -0.4}
    for row in rows:
        if row["fitness"] == -0.4:
            # No diff block: the parent's code was kept and penalized.
            assert "<<<SEARCH" not in row["metadata"]["diff"]
    readme = RUNS_README.read_text(encoding="utf-8")
    for value in ("`1.0`", "`-0.1`", "`-0.4`"):
        assert value in readme


def test_trace_codes_rescore_offline_with_current_validator():
    validator = _hello_validator()
    for row in _trace_rows():
        metrics = validator.evaluate(row["code"])
        assert metrics["is_valid"] is True
        assert metrics["score"] == (1.0 if row["code"] == CORRECT_GREET else 0.0)


_SENSITIVE = [
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    re.compile(r"https?://", re.IGNORECASE),
    re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{8,}"),
    re.compile(r"api[_-]?key|secret|password|bearer|authorization", re.IGNORECASE),
    re.compile(r"/home/|/Users/|[A-Za-z]:\\\\|\\\\\\\\"),
    re.compile(r"\b(?:req|request|chatcmpl|msg|resp)[_-][A-Za-z0-9]{8,}"),
    re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}"),
    re.compile(r"\.(?:local|internal|corp|lan)\b", re.IGNORECASE),
]


@pytest.mark.parametrize("name", ["history.jsonl", "best.py"])
def test_trace_is_sanitized(name):
    text = (TRACE / name).read_text(encoding="utf-8")
    for pattern in _SENSITIVE:
        assert not pattern.search(text), (name, pattern.pattern)


def test_runs_readme_labels_trace_honestly():
    readme = RUNS_README.read_text(encoding="utf-8")
    assert "legacy history-only" in readme
    assert "experimental" in readme
    assert "does **not** record which model" in readme
    assert "not fresh live evidence" in readme


def test_show_reads_trace_through_legacy_path():
    from click.testing import CliRunner

    from libreevolve.cli import cli

    result = CliRunner().invoke(cli, ["show", str(TRACE)])
    assert result.exit_code == 0, result.output
    assert "Total programs: 11" in result.output
    assert "legacy history-only (manifest.json missing)" in result.output
    assert "Best fitness:   1.000000 (generation 0)" in result.output
