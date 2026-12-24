"""Evaluator CPU/GPU/memory/elapsed and cumulative resource budget caps.

All tests are offline.  Real subprocess enforcement tests are gated to the
platforms whose mechanism the enforcement plan claims (RLIMIT_CPU on POSIX,
RLIMIT_AS on Linux); everything else uses the deterministic ledger directly.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

import pytest

import libreevolve.core.evaluator as evaluator
from libreevolve.core.compute_budget import (
    EVALUATOR_RESOURCE_ACCOUNTING_SCHEMA,
    EVALUATOR_RESOURCE_LEDGER_SCHEMA,
    RESOURCE_BUDGET_EXHAUSTED_ERROR,
    ComputeBudgetError,
    ComputeBudgetStateError,
    EvaluatorResourceBudget,
    EvaluatorResourceCaps,
    EvaluatorResourceUsage,
    posix_rlimit_launch_args,
    resource_enforcement_plan,
)
from libreevolve.core.evaluator import CascadeEvaluator, evaluation_accounting
from libreevolve.problems.loader import Problem


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _linux_plan(caps: EvaluatorResourceCaps) -> dict:
    return resource_enforcement_plan(
        caps, os_name="posix", system="Linux", has_posix_resource=True
    )


def _budget(caps: EvaluatorResourceCaps) -> EvaluatorResourceBudget:
    return EvaluatorResourceBudget(caps, clock=_Clock(), plan=_linux_plan(caps))


def _problem(validate_src: str) -> tuple[Problem, Path]:
    d = Path(tempfile.mkdtemp())
    (d / "validate.py").write_text(validate_src, encoding="utf-8")
    return (
        Problem(
            name="t",
            task_description="t",
            metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
            primary_metric="score",
            primary_bounds=(0.0, 1.0),
            validate_path=d / "validate.py",
            initial_programs=[],
            problem_dir=d,
        ),
        d,
    )


_OK_VALIDATOR = "def evaluate(c): return {'score': 1.0, 'is_valid': True}\n"
_INVALID_VALIDATOR = "def evaluate(c): return {'score': 0.0, 'is_valid': False}\n"


# -- caps and enforcement plan ------------------------------------------------


def test_caps_round_trip_and_reject_invalid_values():
    caps = EvaluatorResourceCaps(
        max_attempt_elapsed_sec=5,
        max_attempt_cpu_sec=2,
        max_attempt_memory_mib=256,
        attempt_gpu_count=1,
        max_cumulative_compute_hours=1,
        max_attempts=3,
        strict=True,
    )
    assert EvaluatorResourceCaps.from_dict(caps.to_dict()) == caps
    with pytest.raises(ComputeBudgetError):
        EvaluatorResourceCaps(max_attempt_elapsed_sec=0)
    with pytest.raises(ComputeBudgetError):
        EvaluatorResourceCaps(max_attempt_memory_mib=1.5)
    with pytest.raises(ComputeBudgetError):
        EvaluatorResourceCaps(attempt_cpu_cores=0)
    with pytest.raises(ComputeBudgetError):
        EvaluatorResourceCaps(max_attempts=-1)
    with pytest.raises(ComputeBudgetError):
        EvaluatorResourceCaps(strict="yes")
    with pytest.raises(ComputeBudgetError, match="unknown"):
        EvaluatorResourceCaps.from_dict({"max_disk_gib": 1})


def test_enforcement_plan_is_platform_honest():
    caps = EvaluatorResourceCaps(
        max_attempt_cpu_sec=2, max_attempt_memory_mib=128, attempt_gpu_count=1
    )
    linux = _linux_plan(caps)
    assert linux["caps"]["cpu_time"]["mechanism"] == "posix_setrlimit_RLIMIT_CPU"
    assert linux["caps"]["memory"]["mechanism"] == "posix_setrlimit_RLIMIT_AS"
    assert linux["unenforced_caps"] == ["gpu"]
    assert linux["security_sandbox"] == "unsupported"

    darwin = resource_enforcement_plan(
        caps, os_name="posix", system="Darwin", has_posix_resource=True
    )
    assert darwin["caps"]["cpu_time"]["enforced"] is True
    assert darwin["caps"]["memory"]["enforced"] is False
    assert darwin["unenforced_caps"] == ["gpu", "memory"]

    windows = resource_enforcement_plan(caps, os_name="nt", system="Windows")
    assert windows["caps"]["cpu_time"]["mechanism"] == (
        "windows_job_object_per_job_user_time"
    )
    assert windows["caps"]["memory"]["mechanism"] == "windows_job_object_job_memory"

    unknown = resource_enforcement_plan(caps, os_name="java", system="Other")
    assert unknown["unenforced_caps"] == ["cpu_time", "gpu", "memory"]
    assert unknown["allocatable"] is True


def test_strict_mode_fails_closed_on_unenforceable_cap():
    caps = EvaluatorResourceCaps(max_attempt_memory_mib=128, strict=True)
    plan = resource_enforcement_plan(
        caps, os_name="posix", system="Darwin", has_posix_resource=True
    )
    assert plan["allocatable"] is False
    budget = EvaluatorResourceBudget(caps, clock=_Clock(), plan=plan)
    allocation = budget.allocate(stage_name="validate", requested_elapsed_sec=10)
    assert allocation.granted is False
    assert allocation.refusal_reason == "strict_unenforceable_cap:memory"
    [record] = budget.ledger
    assert record["status"] == "refused"
    assert record["usage"] is None
    assert record["unenforced_caps"] == ["memory"]


# -- pre-allocation checks ----------------------------------------------------


def test_elapsed_cap_clips_requested_timeout_and_limits_follow_plan():
    caps = EvaluatorResourceCaps(
        max_attempt_elapsed_sec=3, max_attempt_cpu_sec=2, max_attempt_memory_mib=64
    )
    budget = _budget(caps)
    allocation = budget.allocate(stage_name="validate", requested_elapsed_sec=60)
    assert allocation.granted
    assert allocation.elapsed_limit_sec == 3
    assert allocation.process_limits() == {
        "cpu_time_sec": 2.0,
        "memory_bytes": 64 * 1024 * 1024,
    }
    record = budget.settle(allocation, EvaluatorResourceUsage(elapsed_sec=3.0))
    assert record["limit_hits"] == ["elapsed"]
    assert record["schema"] == EVALUATOR_RESOURCE_ACCOUNTING_SCHEMA


def test_max_attempts_exhaustion_refuses_new_allocation():
    budget = _budget(EvaluatorResourceCaps(max_attempts=2))
    for _ in range(2):
        allocation = budget.allocate(stage_name="s", requested_elapsed_sec=1)
        budget.settle(allocation, EvaluatorResourceUsage(elapsed_sec=0.5))
    assert budget.exhausted_reason() == "max_attempts"
    refused = budget.allocate(stage_name="s", requested_elapsed_sec=1)
    assert refused.refusal_reason == "max_attempts"
    snapshot = budget.snapshot()
    assert snapshot["schema"] == EVALUATOR_RESOURCE_LEDGER_SCHEMA
    assert snapshot["totals"]["attempts_allocated"] == 2
    assert snapshot["totals"]["attempts_refused"] == 1
    assert [r["status"] for r in snapshot["attempts"]] == [
        "completed",
        "completed",
        "refused",
    ]


def test_cumulative_compute_hours_reserve_worst_case_then_settle_actual():
    # 0.01 compute-hours = 36 core-seconds; reservations are elapsed x cores.
    caps = EvaluatorResourceCaps(max_cumulative_compute_hours=0.01, attempt_cpu_cores=2)
    budget = _budget(caps)
    first = budget.allocate(stage_name="s", requested_elapsed_sec=10)  # 20 core-sec
    assert first.granted
    second = budget.allocate(stage_name="s", requested_elapsed_sec=10)
    assert second.refusal_reason == "max_cumulative_compute_hours"
    budget.settle(first, EvaluatorResourceUsage(elapsed_sec=1.0))  # 2 core-sec used
    third = budget.allocate(stage_name="s", requested_elapsed_sec=10)
    assert third.granted
    record = budget.settle(third, EvaluatorResourceUsage(elapsed_sec=17.0))
    assert record["totals_after"]["compute_hours"] == pytest.approx(36 / 3600)
    assert budget.exhausted_reason() == "max_cumulative_compute_hours"
    assert (
        budget.allocate(stage_name="s", requested_elapsed_sec=0.001).refusal_reason
        == "max_cumulative_compute_hours"
    )


def test_cumulative_cpu_hours_clip_per_attempt_cpu_limit_then_exhaust():
    caps = EvaluatorResourceCaps(max_cumulative_cpu_hours=10 / 3600, max_attempt_cpu_sec=8)
    budget = _budget(caps)
    first = budget.allocate(stage_name="s", requested_elapsed_sec=30)
    assert first.cpu_limit_sec == 8
    budget.settle(
        first,
        EvaluatorResourceUsage(elapsed_sec=6, cpu_user_sec=5, cpu_system_sec=1),
    )
    second = budget.allocate(stage_name="s", requested_elapsed_sec=30)
    assert second.cpu_limit_sec == pytest.approx(4.0)
    budget.settle(second, EvaluatorResourceUsage(elapsed_sec=4, cpu_user_sec=4))
    refused = budget.allocate(stage_name="s", requested_elapsed_sec=30)
    assert refused.refusal_reason == "max_cumulative_cpu_hours"


def test_gpu_hours_and_concurrent_caps_are_checked_before_spawn():
    caps = EvaluatorResourceCaps(
        attempt_gpu_count=1,
        attempt_cpu_cores=2,
        max_concurrent_cpu_cores=3,
        max_cumulative_gpu_hours=20 / 3600,
    )
    budget = _budget(caps)
    first = budget.allocate(stage_name="s", requested_elapsed_sec=10)
    assert first.granted
    concurrent = budget.allocate(stage_name="s", requested_elapsed_sec=1)
    assert concurrent.refusal_reason == "max_concurrent_cpu_cores"
    budget.settle(first, EvaluatorResourceUsage(elapsed_sec=10))
    too_long = budget.allocate(stage_name="s", requested_elapsed_sec=11)
    assert too_long.refusal_reason == "max_cumulative_gpu_hours"
    fits = budget.allocate(stage_name="s", requested_elapsed_sec=10)
    assert fits.granted
    budget.settle(fits, EvaluatorResourceUsage(elapsed_sec=10))
    assert budget.exhausted_reason() == "max_cumulative_gpu_hours"


def test_settle_requires_an_open_allocation():
    budget = _budget(EvaluatorResourceCaps())
    allocation = budget.allocate(stage_name="s", requested_elapsed_sec=1)
    budget.settle(allocation, EvaluatorResourceUsage(elapsed_sec=0.1))
    with pytest.raises(ComputeBudgetStateError):
        budget.settle(allocation, EvaluatorResourceUsage(elapsed_sec=0.1))
    with pytest.raises(ComputeBudgetError):
        budget.settle(
            budget.allocate(stage_name="s", requested_elapsed_sec=1),
            EvaluatorResourceUsage(elapsed_sec=0.1),
            status="unknown",
        )


def test_posix_launch_wrapper_only_wraps_when_limits_requested():
    args = ["/usr/bin/python3", "runner.py"]
    assert posix_rlimit_launch_args(
        args, cpu_time_sec=None, memory_bytes=None, python_executable="py"
    ) == args
    wrapped = posix_rlimit_launch_args(
        args, cpu_time_sec=1.2, memory_bytes=1024, python_executable="py"
    )
    assert wrapped[:2] == ["py", "-c"]
    assert wrapped[3] == '{"RLIMIT_AS": 1024, "RLIMIT_CPU": 2}'
    assert wrapped[4:] == args


def test_windows_job_usage_maps_into_attempt_evidence():
    budget = _budget(EvaluatorResourceCaps())
    allocation = budget.allocate(stage_name="s", requested_elapsed_sec=1)
    scope = evaluator._AttemptResourceScope(allocation)
    evaluator._record_process_usage(
        scope,
        None,
        {"assigned": True},
        {
            "queried": True,
            "cpu_user_sec": 1.5,
            "cpu_system_sec": 0.25,
            "peak_job_memory_bytes": 4096,
        },
        0,
    )
    usage = scope.usage(2.0)
    assert usage.measurement == "windows_job_object_accounting"
    assert usage.cpu_sec == pytest.approx(1.75)
    assert usage.peak_memory_bytes == 4096


# -- evaluator integration ----------------------------------------------------


def test_exhausted_budget_refuses_without_spawning_and_emits_evidence(monkeypatch):
    p, d = _problem(_OK_VALIDATOR)
    try:
        budget = _budget(EvaluatorResourceCaps(max_attempts=1))
        ev = CascadeEvaluator(p, timeout_sec=30, resource_budget=budget)
        first = ev.evaluate("x = 1", None)
        assert first.is_valid
        evidence = first.metadata["resource_accounting"]
        assert evidence["granted"] is True
        assert evidence["status"] == "completed"
        assert evidence["usage"]["elapsed_sec"] > 0
        assert evidence["allocation"]["elapsed_limit_sec"] == 30

        def _no_spawn(*args, **kwargs):
            raise AssertionError("refused attempts must not spawn a subprocess")

        monkeypatch.setattr(evaluator, "_run_validator_process", _no_spawn)
        second = ev.evaluate("x = 1", None)
        assert second.is_valid is False
        assert second.error == RESOURCE_BUDGET_EXHAUSTED_ERROR
        assert second.metadata["resource_budget_refusal"]["reason"] == "max_attempts"
        assert second.metadata["resource_budget_refusal"]["subprocess_spawned"] is False
        assert second.metadata["resource_accounting"]["status"] == "refused"
        assert evaluation_accounting(second)["subprocess_attempts"] == 0
        assert evaluation_accounting(first)["subprocess_attempts"] == 1
        assert [r["status"] for r in budget.ledger] == ["completed", "refused"]
    finally:
        shutil.rmtree(d)


def test_every_configured_retry_attempt_carries_resource_accounting():
    p, d = _problem(_INVALID_VALIDATOR)
    try:
        budget = _budget(EvaluatorResourceCaps(max_attempts=2))
        ev = CascadeEvaluator(
            p,
            timeout_sec=30,
            stages=[{"name": "gate", "retries": 3}],
            resource_budget=budget,
        )
        result = ev.evaluate("x = 1", None)
        assert result.error == RESOURCE_BUDGET_EXHAUSTED_ERROR
        attempts = result.metadata["attempts"]
        assert len(attempts) == 3
        assert all("resource_accounting" in attempt for attempt in attempts)
        assert [a["resource_accounting"]["status"] for a in attempts] == [
            "failed",
            "failed",
            "refused",
        ]
        accounting = evaluation_accounting(result)
        assert accounting["subprocess_attempts"] == 2
        assert accounting["retry_attempts"] == 1
        assert len(budget.ledger) == 3
    finally:
        shutil.rmtree(d)


def test_cancelled_attempt_is_settled_and_original_exception_preserved(monkeypatch):
    p, d = _problem(_OK_VALIDATOR)
    try:
        budget = _budget(EvaluatorResourceCaps())
        ev = CascadeEvaluator(p, timeout_sec=30, resource_budget=budget)

        def _interrupted(*args, **kwargs):
            raise KeyboardInterrupt("operator cancel")

        monkeypatch.setattr(ev, "_run_subprocess", _interrupted)
        with pytest.raises(KeyboardInterrupt, match="operator cancel"):
            ev.evaluate("x = 1", None)
        [record] = budget.ledger
        assert record["status"] == "cancelled"
        assert budget.snapshot()["totals"]["attempts_open"] == 0
    finally:
        shutil.rmtree(d)


def test_evaluator_without_budget_is_unchanged():
    p, d = _problem(_OK_VALIDATOR)
    try:
        result = CascadeEvaluator(p, timeout_sec=30).evaluate("x = 1", None)
        assert result.is_valid
        assert "resource_accounting" not in result.metadata
        with pytest.raises(TypeError):
            CascadeEvaluator(p, resource_budget=object())
    finally:
        shutil.rmtree(d)


@pytest.mark.skipif(sys.platform == "win32", reason="RLIMIT_CPU is POSIX only")
def test_posix_cpu_time_cap_terminates_busy_validator():
    p, d = _problem(
        "def evaluate(c):\n"
        "    while True:\n"
        "        pass\n"
    )
    try:
        caps = EvaluatorResourceCaps(max_attempt_cpu_sec=1)
        budget = EvaluatorResourceBudget(caps)
        assert budget.plan["caps"]["cpu_time"]["enforced"] is True
        result = CascadeEvaluator(p, timeout_sec=60, resource_budget=budget).evaluate(
            "x = 1", None
        )
        assert result.is_valid is False
        assert result.error != "timeout"
        evidence = result.metadata["resource_accounting"]
        assert evidence["allocation"]["enforced_process_limits"]["cpu_time_sec"] == 1.0
        assert "cpu_time" in evidence["limit_hits"]
        assert evidence["usage"]["elapsed_sec"] < 50
    finally:
        shutil.rmtree(d)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="RLIMIT_AS is Linux only")
def test_linux_memory_cap_denies_large_allocation():
    p, d = _problem(
        "def evaluate(c):\n"
        "    data = bytearray(1024 * 1024 * 1024)\n"
        "    return {'score': 1.0, 'is_valid': len(data) > 0}\n"
    )
    try:
        budget = EvaluatorResourceBudget(EvaluatorResourceCaps(max_attempt_memory_mib=256))
        ev = CascadeEvaluator(p, timeout_sec=60, resource_budget=budget)
        result = ev.evaluate("x = 1", None)
        assert result.is_valid is False
        evidence = result.metadata["resource_accounting"]
        assert evidence["allocation"]["enforced_process_limits"]["memory_bytes"] == (
            256 * 1024 * 1024
        )
        assert evidence["usage"]["measurement"] == "posix_rusage_children_delta"
    finally:
        shutil.rmtree(d)
