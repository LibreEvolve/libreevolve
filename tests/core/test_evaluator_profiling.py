"""Deterministic coverage of subprocess resource accounting."""

import sys
from types import SimpleNamespace

import pytest

import libreevolve.core.evaluator as evaluator
from libreevolve.core.compute_budget import EvaluatorResourceAllocation


@pytest.fixture
def scope():
    allocation = EvaluatorResourceAllocation(
        allocation_id="attempt",
        stage_name="validate",
        granted=True,
        refusal_reason=None,
        requested_elapsed_sec=10,
        elapsed_limit_sec=None,
        cpu_limit_sec=None,
        memory_limit_bytes=None,
        lease_id=None,
        plan={},
    )
    return evaluator._AttemptResourceScope(allocation)


@pytest.mark.parametrize(("platform", "rss"), [("linux", 4), ("darwin", 4096)])
def test_children_rusage_normalizes_peak_to_bytes(monkeypatch, platform, rss):
    calls = []
    fake_resource = SimpleNamespace(
        RUSAGE_CHILDREN=-1,
        getrusage=lambda who: calls.append(who)
        or SimpleNamespace(ru_utime=1.25, ru_stime=0.5, ru_maxrss=rss),
    )
    monkeypatch.setitem(sys.modules, "resource", fake_resource)
    monkeypatch.setattr(evaluator, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(sys, "platform", platform)

    assert evaluator._children_rusage() == (1.25, 0.5, 4096)
    assert calls == [-1]


def test_children_rusage_unavailable_on_windows_or_without_resource(monkeypatch):
    monkeypatch.setattr(evaluator, "os", SimpleNamespace(name="nt"))
    assert evaluator._children_rusage() is None

    monkeypatch.setattr(evaluator, "os", SimpleNamespace(name="posix"))
    monkeypatch.setitem(sys.modules, "resource", None)
    assert evaluator._children_rusage() is None


def test_process_observations_aggregate_and_keep_attribution(monkeypatch, scope):
    # The second window can include another candidate's reaped child; the
    # unchanged high-water mark does not reveal this child's own peak.
    readings = iter([(2.0, 1.0, 4096), (3.5, 1.25, 4096), (4.0, 2.0, 8192)])
    monkeypatch.setattr(evaluator, "_children_rusage", lambda: next(readings))
    first = evaluator._record_process_usage(scope, (1.0, 0.5, 1024), None, None, 0)
    second = evaluator._record_process_usage(scope, (2.0, 1.0, 4096), None, None, 0)
    third = evaluator._record_process_usage(scope, (3.5, 1.25, 4096), None, None, 0)

    assert [first["cpu_user_sec"], second["cpu_user_sec"], third["cpu_user_sec"]] == [
        1.0, 1.5, 0.5
    ]
    assert [first["cpu_system_sec"], second["cpu_system_sec"], third["cpu_system_sec"]] == [
        0.5, 0.25, 0.75
    ]
    assert [first["peak_memory_bytes"], second["peak_memory_bytes"], third["peak_memory_bytes"]] == [
        4096, None, 8192
    ]
    assert scope.process_usage == [first, second, third]
    assert all(r["attribution"] == "process_wide_children_window" for r in scope.process_usage)
    assert all(r["measurement"] == "posix_rusage_children_delta" for r in scope.process_usage)
    usage = scope.usage(7.5)
    assert usage.elapsed_sec == 7.5
    assert usage.cpu_user_sec == 3.0
    assert usage.cpu_system_sec == 1.5
    assert usage.cpu_sec == 4.5
    assert usage.peak_memory_bytes == 8192
    assert usage.measurement == "posix_rusage_children_delta"


def test_missing_measurements_are_distinct_from_measured_zero(monkeypatch, scope):
    empty = scope.usage(0)
    assert (empty.cpu_user_sec, empty.cpu_system_sec, empty.cpu_sec, empty.peak_memory_bytes) == (
        None, None, None, None
    )
    assert empty.measurement == "wall_clock_only"

    monkeypatch.setattr(evaluator, "_children_rusage", lambda: None)
    missing = evaluator._record_process_usage(scope, (1.0, 2.0, 4096), None, None, 0)
    assert missing["measurement"] == "unmeasured"
    assert (missing["cpu_user_sec"], missing["cpu_system_sec"], missing["peak_memory_bytes"]) == (
        None, None, None
    )
    assert scope.usage(1).cpu_sec is None

    monkeypatch.setattr(evaluator, "_children_rusage", lambda: (1.0, 2.0, 4096))
    zero = evaluator._record_process_usage(scope, (1.0, 2.0, 4096), None, None, 0)
    assert (zero["cpu_user_sec"], zero["cpu_system_sec"], zero["peak_memory_bytes"]) == (
        0.0, 0.0, None
    )
    usage = scope.usage(1.25)
    assert (usage.cpu_user_sec, usage.cpu_system_sec, usage.cpu_sec) == (0.0, 0.0, 0.0)
    assert usage.peak_memory_bytes is None
    assert usage.measurement == "posix_rusage_children_delta+unmeasured"


def test_overlapping_candidate_windows_are_marked_process_wide(monkeypatch, scope):
    other = evaluator._AttemptResourceScope(scope.allocation)
    # Both candidates start before either child is reaped. The first ending
    # window includes both children, so its total cannot be assigned solely
    # to the first candidate even though it is stored in that scope.
    before = (5.0, 1.0, 2048)
    readings = iter([(8.0, 2.0, 8192), (8.0, 2.0, 8192)])
    monkeypatch.setattr(evaluator, "_children_rusage", lambda: next(readings))
    first = evaluator._record_process_usage(scope, before, None, None, 0)
    second = evaluator._record_process_usage(other, before, None, None, 0)
    assert first["cpu_user_sec"] == second["cpu_user_sec"] == 3.0
    assert first["attribution"] == second["attribution"] == "process_wide_children_window"
    assert scope.process_usage[0] is first
    assert other.process_usage[0] is second


def test_no_scope_does_not_collect_or_record_usage(monkeypatch):
    def unexpected_read():
        pytest.fail("resource readings must not be requested without a scope")

    monkeypatch.setattr(evaluator, "_children_rusage", unexpected_read)
    assert evaluator._record_process_usage(None, (1.0, 1.0, 1024), None, None, 0) is None
