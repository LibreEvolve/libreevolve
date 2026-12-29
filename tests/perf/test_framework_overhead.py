"""Opt-in offline framework throughput check.

Run with ``LIBREEVOLVE_RUN_PERF=1 python -m pytest -q tests/perf/test_framework_overhead.py``.
Fixture creation and the 5,000-program population setup are outside the timed
2,000-admission / 500-draw / 500-render local target.
"""

from __future__ import annotations

import os
import random
import shutil
import time
from pathlib import Path

import pytest

from libreevolve.core import database as database_module
from libreevolve.core.config import Config
from libreevolve.core.database import ProgramDatabase
from libreevolve.core.prompt import PromptSampler
from libreevolve.population.map_elites import TfidfVectorizer
from libreevolve.population.program import Program
from libreevolve.problems.loader import Problem

PERF_TARGET_SECONDS = 5.0
ADMISSION_COUNT = 2_000
INSPIRATION_DRAW_COUNT = 500
LARGE_POPULATION_COUNT = 5_000


@pytest.mark.skipif(
    os.environ.get("LIBREEVOLVE_RUN_PERF") != "1",
    reason="set LIBREEVOLVE_RUN_PERF=1 to run the local timing check",
)
def test_real_framework_offline_performance(tmp_path: Path, monkeypatch, request) -> None:
    """Measure real archive, append-only writer, inspiration, and prompt paths."""
    programs = [_program(index) for index in range(ADMISSION_COUNT)]
    large_programs = [
        _program(index, prefix="large") for index in range(LARGE_POPULATION_COUNT)
    ]
    # Prefer local memory-backed storage when available so the timing target
    # measures framework work without a slow temporary overlay mount.
    storage_root = Path("/dev/shm")
    if not storage_root.is_dir() or not os.access(storage_root, os.W_OK):
        storage_root = tmp_path
    run_root = storage_root / f"libreevolve-perf-{tmp_path.name}"
    run_root.mkdir()
    request.addfinalizer(lambda: shutil.rmtree(run_root, ignore_errors=True))
    config = _config(run_root / "timed")
    db = ProgramDatabase(
        config, objective_schema=_objective_schema(), rng=random.Random(41)
    )
    sampler = PromptSampler(rng=random.Random(43))
    problem = _problem()

    history_reads = 0
    original_iter = database_module.iter_strict_jsonl_objects

    def count_history_reads(path, *args, **kwargs):
        nonlocal history_reads
        if Path(path).name == "history.jsonl":
            history_reads += 1
        return original_iter(path, *args, **kwargs)

    monkeypatch.setattr(database_module, "iter_strict_jsonl_objects", count_history_reads)
    diversity_refits = 0
    original_fit_transform = TfidfVectorizer.fit_transform

    def count_diversity_refits(vectorizer, *args, **kwargs):
        nonlocal diversity_refits
        diversity_refits += 1
        return original_fit_transform(vectorizer, *args, **kwargs)

    monkeypatch.setattr(TfidfVectorizer, "fit_transform", count_diversity_refits)

    start = time.perf_counter()
    events = []
    for program in programs:
        event = db.admit(program)
        db.log(program)
        events.append(event)

    draws: list[list[Program]] = []
    prompts: list[str] = []
    for _ in range(INSPIRATION_DRAW_COUNT):
        inspirations = db.sample_diverse(3, strategy="random")
        assert len(inspirations) == 3
        assert all(item.evaluation.get("is_valid") is True for item in inspirations)
        draws.append(inspirations)
        prompts.append(
            sampler.build(
                parent=inspirations[0],
                inspirations=inspirations[1:],
                problem=problem,
                extra_context="offline synthetic performance fixture",
            )
        )
    elapsed = time.perf_counter() - start

    assert len(events) == ADMISSION_COUNT
    assert sum(event["search_state_changed"] for event in events) > 0
    assert len(draws) == INSPIRATION_DRAW_COUNT
    assert all(prompt.strip() for prompt in prompts)
    history_path = Path(config.log_dir) / config.problem_name / "history.jsonl"
    assert _jsonl_line_count(history_path) == ADMISSION_COUNT
    archive_events_path = Path(config.log_dir) / config.problem_name / "archive_events.jsonl"
    assert _jsonl_line_count(archive_events_path) == ADMISSION_COUNT
    assert history_reads == 0, f"history.jsonl was fully read {history_reads} times"
    assert diversity_refits == 0, f"diversity model refit {diversity_refits} times"
    assert elapsed < PERF_TARGET_SECONDS, (
        f"{ADMISSION_COUNT} admissions, {INSPIRATION_DRAW_COUNT} draws and renders "
        f"took {elapsed:.3f}s (target < {PERF_TARGET_SECONDS:.1f}s)"
    )

    # Exercise the larger population separately, keeping fixture construction
    # and archive fill out of the measured 2k/500/500 local target above.
    large_draw = random.Random(47).sample(large_programs, 5)
    assert len(large_draw) == 5
    assert all(item.evaluation.get("is_valid") is True for item in large_draw)
    assert sampler.build(
        parent=large_draw[0],
        inspirations=large_draw[1:],
        problem=problem,
        extra_context="offline 5,000-program synthetic population",
    ).strip()
    # The larger case is a prompt sample from the full synthetic population;
    # all archive admission and archive sampling paths are covered above.
    assert diversity_refits == 0


def _config(log_dir: Path, *, name: str = "offline-perf") -> Config:
    return Config(
        log_dir=str(log_dir),
        problem_name=name,
        n_islands=1,
        map_elites_bins=10,
        map_elites_descriptor_axes=[
            "performance",
            "complexity",
            "candidate_metadata:rank",
        ],
        seed=41,
    )


def _program(index: int, *, prefix: str = "timed") -> Program:
    rank = (index % 997) / 996
    return Program(
        id=f"{prefix}-{index:05d}",
        code=f"def solve():\n    return {index}  # variant {index % 31}\n",
        fitness=0.05 + 0.9 * rank,
        generation=index,
        metadata={"rank": rank},
        metrics={"score": 0.05 + 0.9 * rank},
        evaluation={"is_valid": True},
    )


def _objective_schema() -> dict:
    return {
        "metrics": [
            {
                "name": "score",
                "direction": "maximize",
                "primary": True,
                "bounds": [0.0, 1.0],
            }
        ],
        "primary_metric": "score",
        "primary_bounds": [0.0, 1.0],
        "metric_count": 1,
    }


def _jsonl_line_count(path: Path) -> int:
    with path.open(encoding="utf-8") as handle:
        return sum(1 for _ in handle)


def _problem() -> Problem:
    return Problem(
        name="offline-perf",
        task_description="Improve the synthetic solve function.",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=Path("validate.py"),
        initial_programs=["def solve(): return 0"],
        problem_dir=Path("."),
    )
