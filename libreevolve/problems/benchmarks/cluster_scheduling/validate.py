"""Offline synthetic cluster placement benchmark with validator-owned scoring."""
from __future__ import annotations

from fractions import Fraction
from typing import Any

from libreevolve.problems.benchmarks.cluster_scheduling import simulator

TRAIN_SEEDS = (3181, 3182, 3183)
EVALUATION_SEEDS = (9417, 9418)
MACHINES = (
    simulator.Machine("cpu-a", (32, 96, 0), frozenset({"cpu", "ssd"})),
    simulator.Machine("cpu-b", (32, 96, 0), frozenset({"cpu"})),
    simulator.Machine("gpu-a", (24, 64, 2), frozenset({"gpu", "ssd"})),
    simulator.Machine("gpu-b", (24, 64, 2), frozenset({"gpu"})),
    simulator.Machine("mixed", (48, 128, 1), frozenset({"cpu", "gpu", "ssd"})),
)


def _cases(seeds: tuple[int, ...]) -> tuple[simulator.Case, ...]:
    """Build traces inside the validator; candidates receive no trace corpus."""
    return tuple(simulator.generate_case(seed, MACHINES, 180) for seed in seeds)


def _invalid() -> dict[str, Any]:
    return {"quality": 0.0, "stranded_capacity_pct": 0.0,
            "failed_placements": 0, "p95_scheduling_latency_us": 0.0,
            "is_valid": False}


def _evaluate(code: str, cases: tuple[simulator.Case, ...]) -> dict[str, Any]:
    try:
        namespace: dict[str, Any] = {}
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
        policy = namespace.get("score")
        if not callable(policy):
            return _invalid()
        results = [simulator.simulate(case, policy) for case in cases]
    except BaseException:
        return _invalid()
    task_count = sum(len(case.tasks) for case in cases)
    failures = sum(result.failed_placements for result in results)
    stranded = sum((result.stranded_capacity_pct for result in results), Fraction()) / max(1, len(results))
    # Fitness depends only on deterministic placements and exact capacity accounting.
    fail_fraction = Fraction(failures, task_count) if task_count else Fraction()
    quality = (1 - fail_fraction) * (1 - stranded / 100)
    latency = max((result.p95_scheduling_latency_us for result in results), default=0.0)
    return {"quality": float(quality), "stranded_capacity_pct": float(stranded),
            "failed_placements": failures, "p95_scheduling_latency_us": latency,
            "is_valid": True}


def evaluate(code: str) -> dict[str, Any]:
    """Return training-only search fitness."""
    result = _evaluate(code, _cases(TRAIN_SEEDS))
    result.pop("p95_scheduling_latency_us")
    return result


def evaluate_diagnostics(code: str) -> dict[str, Any]:
    """Return training metrics including wall-clock latency for offline reporting."""
    return _evaluate(code, _cases(TRAIN_SEEDS))


def evaluate_evaluation(code: str) -> dict[str, Any]:
    """Score a frozen candidate on a separate reporting-only trace set."""
    return _evaluate(code, _cases(EVALUATION_SEEDS))
