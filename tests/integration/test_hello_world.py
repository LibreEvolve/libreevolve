"""End-to-end runs of the hello_world and embedded_evaluate_math examples.

The offline tests drive the real ``evolve`` loop, evaluator and archive with a
scripted in-process LLM, so they make no model requests and run in CI. The one
live test is marked ``integration`` and runs only with an explicit opt-in
environment variable, because it calls the configured Codex lane.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
from libreevolve.cli import _build_config
from libreevolve.core.loop import evolve
from libreevolve.problems.loader import load_problem
from tests.core.test_loop_characterization import _FakeLLM

EXAMPLES = Path(__file__).resolve().parents[2] / "libreevolve" / "problems" / "examples"
HELLO_DIFF = '<<<SEARCH\n    return f"Hi {name}"\n===\n    return f"Hello, {name}!"\n>>>REPLACE'
MATH_DIFF = "<<<SEARCH\n    return x + 1\n===\n    return x * (x + 1)\n>>>REPLACE"
LIVE_OPT_IN = "LIBREEVOLVE_LIVE_HELLO_WORLD"


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _offline_run(example: str, diff: str, tmp_path: Path):
    problem = load_problem(EXAMPLES / example)
    config = _build_config(problem, max_generations=1, seed=1234)
    config.mutation_mode = "diff"
    config.log_dir = str(tmp_path / "runs")
    llm = _FakeLLM(responses=(diff,))
    with patch.object(loop_module, "build_llm", return_value=llm):
        best = evolve(problem, config)
    return best, tmp_path / "runs" / problem.name, llm


@pytest.mark.parametrize(
    ("example", "diff", "seed_fitness"),
    [("hello_world", HELLO_DIFF, 0.0), ("embedded_evaluate_math", MATH_DIFF, 0.25)],
)
def test_offline_scripted_run_improves_seed_to_full_score(tmp_path, example, diff, seed_fitness):
    best, run_dir, llm = _offline_run(example, diff, tmp_path)

    assert best is not None
    assert best.fitness == 1.0
    assert llm.call_history, "the scripted LLM must have been asked for a mutation"
    history = _rows(run_dir / "history.jsonl")
    assert history[0]["fitness"] == seed_fitness
    assert max(row["fitness"] for row in history) == 1.0
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["runtime"]["status"] == "completed"
    assert (run_dir / "best_workspace").is_dir()


@pytest.mark.integration
@pytest.mark.skipif(
    os.environ.get(LIVE_OPT_IN) != "1",
    reason=f"live model run; set {LIVE_OPT_IN}=1 to opt in",
)
def test_live_hello_world_completes(tmp_path):
    """Two bounded generations through the configured Codex OAuth lane."""
    problem = load_problem(EXAMPLES / "hello_world")
    config = _build_config(problem, max_generations=2, max_llm_calls=2)
    config.log_dir = str(tmp_path / "runs")
    best = evolve(problem, config)
    assert best is not None
    assert isinstance(best.fitness, float) and best.fitness >= 0.0
    assert best.code
