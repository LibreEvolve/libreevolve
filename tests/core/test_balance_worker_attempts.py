"""Accounting reports must reconcile across the entire lease lifecycle."""

from copy import deepcopy

import pytest

from libreevolve.core.worker_pool import (
    ProcessWorkerPool,
    WorkerLeaseManager,
    validate_worker_pool_report,
)


@pytest.fixture
def reports():
    now = [0]
    manager = WorkerLeaseManager(ttl_seconds=1, max_attempts_per_item=2,
                                 max_dispatches=3, clock=lambda: now[0])
    manager.add("a")
    manager.add("b")
    snapshots = [manager.report()]
    grant = manager.claim("w")
    snapshots.append(manager.report())
    now[0] += 1_000_000_000
    manager.reap_expired()
    snapshots.append(manager.report())
    retry = manager.claim("w")  # b is ahead of the requeued item
    assert manager.complete(retry.work_id, retry.generation, "w", None).accepted
    retry = manager.claim("w")
    assert retry.work_id == grant.work_id
    snapshots.append(manager.report())
    now[0] += 1_000_000_000
    manager.reap_expired()
    snapshots.append(manager.report())
    return snapshots


def test_real_reports_and_process_extension(reports):
    for report in reports:
        validate_worker_pool_report(report)
        validate_worker_pool_report({**report, "process_pool": {"workers": 1}})
    assert [r["physical_dispatches"] for r in reports] == [0, 1, 1, 3, 3]
    assert reports[-1]["lost"] == 1
    manager = WorkerLeaseManager(ttl_seconds=1, max_attempts_per_item=1, max_dispatches=1)
    pool = ProcessWorkerPool(lambda task: task, manager=manager, workers=1,
                             heartbeat_interval_seconds=0.1)
    validate_worker_pool_report(pool.report())


@pytest.mark.parametrize("field", [
    "work_items", "max_dispatches", "max_attempts_per_item", "physical_dispatches",
    "completed", "uncertain_evaluations_charged", "active_leases", "lost",
    "fenced_results", "fenced_heartbeats", "heartbeats_accepted", "admitted_sequences",
    "states", "attempts", "lost_reasons", "recoveries",
])
def test_missing_fields_are_value_errors(reports, field):
    report = deepcopy(reports[-1])
    del report[field]
    with pytest.raises(ValueError):
        validate_worker_pool_report(report)


@pytest.mark.parametrize("field", [
    "work_items", "physical_dispatches", "completed", "uncertain_evaluations_charged",
    "active_leases", "lost", "fenced_results", "fenced_heartbeats",
    "heartbeats_accepted", "admitted_sequences", "max_dispatches", "max_attempts_per_item",
])
@pytest.mark.parametrize("bad", [True, -1, 1.0, "1", None])
def test_bad_counters(reports, field, bad):
    report = deepcopy(reports[-1])
    report[field] = bad
    with pytest.raises(ValueError):
        validate_worker_pool_report(report)


@pytest.mark.parametrize("field", ["max_dispatches", "max_attempts_per_item"])
def test_limits_must_be_positive(reports, field):
    report = deepcopy(reports[0])
    report[field] = 0
    with pytest.raises(ValueError):
        validate_worker_pool_report(report)


@pytest.mark.parametrize("field,bad", [
    ("states", None), ("states", {}), ("states", {"pending": -1, "leased": 1,
                                                    "completed": 1, "lost": 1}),
    ("states", {"pending": True, "leased": 0, "completed": 1, "lost": 1}),
    ("attempts", []), ("attempts", {"a": -1, "b": 4}),
    ("attempts", {"a": True, "b": 2}), ("attempts", {"bad id": 2, "b": 1}),
    ("lost_reasons", None), ("lost_reasons", {"a": "unknown"}),
    ("lost_reasons", {"unknown": "max_attempts_exhausted"}),
    ("recoveries", []), ("recoveries", {}),
    ("recoveries", {"lease_expired": -1, "worker_dead": 3}),
    ("recoveries", {"lease_expired": True, "worker_dead": 1}),
])
def test_malformed_maps(reports, field, bad):
    report = deepcopy(reports[-1])
    report[field] = bad
    with pytest.raises(ValueError):
        validate_worker_pool_report(report)


def test_independent_balances(reports):
    mutations = [
        (0, lambda r: r.update(work_items=3)),
        (0, lambda r: r["states"].update(pending=1)),
        (1, lambda r: r["states"].update(pending=2, leased=0)),
        (3, lambda r: r["attempts"].update(a=1)),
        (4, lambda r: r["lost_reasons"].clear()),
        (4, lambda r: r["recoveries"].update(lease_expired=1)),
        (4, lambda r: r.update(admitted_sequences=0)),
        (4, lambda r: r.update(max_dispatches=2)),
        (4, lambda r: r.update(max_attempts_per_item=1)),
    ]
    for index, mutate in mutations:
        report = deepcopy(reports[index])
        mutate(report)
        with pytest.raises(ValueError):
            validate_worker_pool_report(report)


def test_wrong_report_type_and_schema():
    for report in (None, [], {}, {"schema": "wrong"}):
        with pytest.raises(ValueError):
            validate_worker_pool_report(report)
