from concurrent.futures import ThreadPoolExecutor
from copy import copy
from threading import Barrier

import pytest

from libreevolve.core.budget import RunBudget


def budget(**kwargs):
    kwargs.setdefault("max_evaluator_seconds", None)
    return RunBudget(max_generations=1, max_evaluations=None,
                     max_runtime_seconds=None, started_at=0,
                     started_at_utc="2025-01-01T00:00:00Z", **kwargs)


def test_competing_reservations_are_atomic():
    ledger = budget(max_evaluator_subprocess_attempts=1,
                    max_evaluator_stage_samples=1).evaluator_allowance()
    barrier = Barrier(8)

    def compete(i):
        barrier.wait()
        return ledger.reserve(i, 1.0, configured_sample=True)

    with ThreadPoolExecutor(max_workers=8) as pool:
        handles = list(pool.map(compete, range(8)))
    assert sum(h is not None for h in handles) == 1
    winner = next(h for h in handles if h is not None)
    winner.settle(started=True, elapsed_sec=0.5)
    assert ledger.reserve("later", 0.0, configured_sample=True) is None


def test_rollback_retry_and_spent_work_before_ordered_accounting():
    ledger = budget(max_evaluator_subprocess_attempts=2,
                    max_evaluator_stage_samples=1,
                    max_evaluator_retry_attempts=1).evaluator_allowance()
    first = ledger.reserve("sample", 3, configured_sample=True)
    assert first is not None
    assert ledger.reserve("sample", 1, configured_sample=True) is None
    first.settle(started=False, elapsed_sec=0)
    first = ledger.reserve("sample", 3, configured_sample=True)
    assert first is not None
    first.settle(started=True, elapsed_sec=1)
    retry = ledger.reserve("sample", 2, configured_sample=True)
    assert retry is not None
    retry.settle(started=False, elapsed_sec=0)
    retry = ledger.reserve("sample", 2, configured_sample=True)
    assert retry is not None
    retry.settle(started=True, elapsed_sec=1)
    assert ledger.reserve("sample", 0, configured_sample=True) is None
    assert ledger.reserve("other", 0, configured_sample=True) is None
    with pytest.raises(RuntimeError):
        retry.settle(started=True, elapsed_sec=0)


def test_exact_limits_and_unused_time():
    b = budget(max_evaluator_seconds=3.0)
    ledger = b.evaluator_allowance()
    first = ledger.reserve(1, 3, configured_sample=True)
    assert first is not None
    assert ledger.reserve(2, 0.1, configured_sample=True) is None
    first.settle(started=True, elapsed_sec=1)
    second = ledger.reserve(2, 2, configured_sample=True)
    assert second is not None
    second.settle(started=True, elapsed_sec=2)
    assert ledger.reserve(3, 0.1, configured_sample=True) is None
    assert b.evaluator_seconds == 0


def test_restored_counters_and_unlimited_dimensions():
    b = budget(max_evaluator_subprocess_attempts=3)
    b.evaluator_subprocess_attempts = 2
    b.evaluator_stage_samples = 10
    b.evaluator_retry_attempts = 5
    b.evaluator_seconds = 20
    ledger = b.evaluator_allowance()
    h = ledger.reserve("new", 500, configured_sample=True)
    assert h is not None
    h.settle(started=True, elapsed_sec=500)
    assert ledger.reserve("next", 0, configured_sample=False) is None


def test_invalid_settlement_has_no_effect_and_overrun_is_retained():
    ledger = budget(max_evaluator_seconds=2).evaluator_allowance()
    h = ledger.reserve(1, 1, configured_sample=False)
    assert h is not None
    with pytest.raises(ValueError):
        h.settle(started=False, elapsed_sec=1)
    assert ledger.reserve(1, 0, configured_sample=False) is None
    h.settle(started=True, elapsed_sec=3)
    assert ledger.reserve(2, 0, configured_sample=False) is None


def test_input_validation_and_same_sample_configuration():
    ledger = budget().evaluator_allowance()
    for timeout in [-1, float('inf'), float('nan'), True]:
        with pytest.raises(ValueError):
            ledger.reserve(1, timeout, configured_sample=True)
    h = ledger.reserve(1, 1, configured_sample=True)
    assert h is not None
    h.settle(started=True, elapsed_sec=1)
    with pytest.raises(ValueError):
        ledger.reserve(1, 1, configured_sample=False)


def test_denial_in_late_dimension_does_not_hold_other_capacity():
    ledger = budget(max_evaluator_subprocess_attempts=1,
                    max_evaluator_stage_samples=1,
                    max_evaluator_seconds=1).evaluator_allowance()
    assert ledger.reserve("too-long", 2, configured_sample=True) is None
    h = ledger.reserve("fits", 1, configured_sample=True)
    assert h is not None
    h.settle(started=True, elapsed_sec=1)


def test_restored_snapshot_supplies_actual_counters():
    from libreevolve.core.config import Config

    config = Config(max_generations=1, max_evaluator_subprocess_attempts=2,
                    max_evaluator_stage_samples=2, max_evaluator_retry_attempts=1,
                    max_evaluator_seconds=4)
    original = RunBudget.from_config(config)
    original.record_evaluation(1, seed=True, accounting={
        "subprocess_attempts": 1, "configured_stage_samples": 1,
        "retry_attempts": 0, "timeout_count": 0,
        "sample_budget_exhaustions": 0, "stage_budget_exhaustions": 0,
    })
    restored = RunBudget.from_restored_snapshot(config, original.snapshot())
    ledger = restored.evaluator_allowance()
    assert ledger.reserve("too-long", 4, configured_sample=True) is None
    h = ledger.reserve("fits", 3, configured_sample=True)
    assert h is not None
    h.settle(started=True, elapsed_sec=3)
    assert ledger.reserve("other", 0, configured_sample=True) is None


def test_concurrent_duplicate_settlement_charges_only_once():
    ledger = budget(max_evaluator_subprocess_attempts=2).evaluator_allowance()
    h = ledger.reserve(1, 1, configured_sample=True)
    assert h is not None
    barrier = Barrier(2)

    def settle():
        barrier.wait()
        try:
            h.settle(started=True, elapsed_sec=0)
            return True
        except RuntimeError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: settle(), range(2))) == [False, True]
    assert ledger.reserve(2, 0, configured_sample=True) is not None


def test_copied_handle_cannot_release_live_reservation():
    ledger = budget(max_evaluator_subprocess_attempts=2).evaluator_allowance()
    first = ledger.reserve("a", 1, configured_sample=True)
    assert first is not None
    with pytest.raises(RuntimeError):
        copy(first).settle(started=False, elapsed_sec=0)
    first.settle(started=True, elapsed_sec=0)


def test_stale_copy_cannot_release_retry():
    ledger = budget(max_evaluator_subprocess_attempts=2).evaluator_allowance()
    first = ledger.reserve("a", 1, configured_sample=True)
    assert first is not None
    stale = copy(first)
    first.settle(started=True, elapsed_sec=0)
    retry = ledger.reserve("a", 1, configured_sample=True)
    assert retry is not None
    with pytest.raises(RuntimeError):
        stale.settle(started=False, elapsed_sec=0)
    assert ledger.reserve("b", 0, configured_sample=True) is None
    assert ledger.reserve("a", 0, configured_sample=True) is None
    retry.settle(started=True, elapsed_sec=0)
    assert ledger.reserve("b", 0, configured_sample=True) is None


def test_each_count_dimension_can_independently_refuse():
    samples = budget(max_evaluator_stage_samples=1).evaluator_allowance()
    first = samples.reserve("a", 0, configured_sample=True)
    assert first is not None
    first.settle(started=True, elapsed_sec=0)
    assert samples.reserve("b", 0, configured_sample=True) is None
    retry = samples.reserve("a", 0, configured_sample=True)
    assert retry is not None
    retry.settle(started=True, elapsed_sec=0)
    assert samples.reserve("unconfigured", 0, configured_sample=False) is not None

    retries = budget(max_evaluator_retry_attempts=0).evaluator_allowance()
    first = retries.reserve("a", 0, configured_sample=True)
    assert first is not None
    first.settle(started=True, elapsed_sec=0)
    assert retries.reserve("a", 0, configured_sample=True) is None
    assert retries.reserve("b", 0, configured_sample=True) is not None
