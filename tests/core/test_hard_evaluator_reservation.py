from __future__ import annotations

import shutil
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.core.evaluator_allowance import EvaluatorAllowance
from libreevolve.problems.loader import Problem


def _problem() -> tuple[Problem, Path]:
    root = Path(tempfile.mkdtemp())
    (root / "validate.py").write_text(
        "def evaluate(c): return {'score': 1.0, 'is_valid': True}\n", encoding="utf-8"
    )
    problem = Problem(
        name="reservation-test", task_description="test",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score", primary_bounds=(0.0, 1.0),
        validate_path=root / "validate.py", initial_programs=[], problem_dir=root,
    )
    return problem, root


def test_shared_allowance_refuses_concurrent_calls_before_launch(monkeypatch):
    problem, root = _problem()
    try:
        evaluator = CascadeEvaluator(problem, timeout_sec=5)
        allowance = EvaluatorAllowance(
            max_attempts=2, max_samples=2, max_retries=0, max_seconds=10
        )
        barrier = threading.Barrier(2)
        lock = threading.Lock()
        launches = 0

        def launch(*args, **kwargs):
            nonlocal launches
            barrier.wait(timeout=5)
            with lock:
                launches += 1
            return original(*args, **kwargs)

        original = evaluator._run_subprocess
        monkeypatch.setattr(evaluator, "_run_subprocess", launch)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(
                lambda _: evaluator.evaluate("x = 1", None, evaluator_allowance=allowance),
                range(4),
            ))
        assert launches == 2
        assert sum(result.error == "resource_budget_exhausted" for result in results) == 2
    finally:
        shutil.rmtree(root)


def test_retry_reservation_exhaustion_and_local_validator(monkeypatch):
    problem, root = _problem()
    try:
        evaluator = CascadeEvaluator(problem, timeout_sec=3, stages=[{"name": "check", "retries": 2}])
        allowance = EvaluatorAllowance(
            max_attempts=2, max_samples=1, max_retries=1, max_seconds=6
        )
        original = evaluator._run_subprocess
        calls = 0

        def invalid_first(*args, **kwargs):
            nonlocal calls
            calls += 1
            result = original(*args, **kwargs)
            result.is_valid = False
            return result

        monkeypatch.setattr(evaluator, "_run_subprocess", invalid_first)
        result = evaluator.evaluate("x = 1", None, evaluator_allowance=allowance)
        assert calls == 2
        assert result.error == "resource_budget_exhausted"
        assert result.metadata["attempt_count"] == 3
        assert result.metadata["evaluator_allowance"]["consumed"]["attempts"] == 2
        assert result.metadata["evaluator_allowance"]["consumed"]["retries"] == 1
    finally:
        shutil.rmtree(root)


def test_unused_time_is_released_after_quick_validator():
    problem, root = _problem()
    try:
        evaluator = CascadeEvaluator(problem, timeout_sec=5)
        allowance = EvaluatorAllowance(
            max_attempts=2, max_samples=0, max_retries=0, max_seconds=10
        )
        first = evaluator.evaluate("x = 1", None, evaluator_allowance=allowance)
        second = evaluator.evaluate("x = 1", None, evaluator_allowance=allowance)
        assert first.is_valid and second.is_valid
        assert second.metadata["evaluator_allowance"]["consumed"]["attempts"] == 1
        assert second.metadata["evaluator_allowance"]["consumed"]["seconds"] < 5
    finally:
        shutil.rmtree(root)


def test_launch_exception_settles_started_reservation(monkeypatch):
    problem, root = _problem()
    try:
        evaluator = CascadeEvaluator(problem, timeout_sec=2)
        allowance = EvaluatorAllowance(
            max_attempts=1, max_samples=0, max_retries=0, max_seconds=2
        )

        def broken_launch(*args, **kwargs):
            raise OSError("launch failed")

        monkeypatch.setattr(evaluator, "_run_subprocess", broken_launch)
        with pytest.raises(OSError, match="launch failed"):
            evaluator.evaluate("x = 1", None, evaluator_allowance=allowance)
        refused = evaluator.evaluate("x = 1", None, evaluator_allowance=allowance)
        assert refused.error == "resource_budget_exhausted"
        assert refused.metadata["resource_budget_refusal"]["subprocess_spawned"] is False
    finally:
        shutil.rmtree(root)


def test_reserves_effective_stage_deadline_timeout(monkeypatch):
    problem, root = _problem()
    try:
        evaluator = CascadeEvaluator(
            problem,
            timeout_sec=5,
            stages=[{"name": "bounded", "timeout_sec": 5, "max_stage_seconds": 0.25}],
        )
        allowance = EvaluatorAllowance(
            max_attempts=1, max_samples=1, max_retries=0, max_seconds=0.25
        )
        original = evaluator._run_subprocess
        seen_timeout = []

        def capture_timeout(*args, **kwargs):
            seen_timeout.append(kwargs["timeout_sec"])
            return original(*args, **kwargs)

        monkeypatch.setattr(evaluator, "_run_subprocess", capture_timeout)
        result = evaluator.evaluate("x = 1", None, evaluator_allowance=allowance)
        assert result.is_valid
        assert len(seen_timeout) == 1
        assert 0 < seen_timeout[0] <= 0.25
        [reservation] = result.metadata["evaluator_allowance"]["reservations"]
        assert reservation["reserved_seconds"] == pytest.approx(seen_timeout[0])
    finally:
        shutil.rmtree(root)
