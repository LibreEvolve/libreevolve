"""Offline coverage for bounded, ordered cross-candidate stage execution."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from libreevolve.core.stage_pipeline import (
    StagePipelineCoordinator,
    _count_cross_stage_overlaps,
)
from libreevolve.core.stage_scheduler import StageGraph, StageScheduler, StageVerdict


def test_overlap_pruning_order_and_backpressure():
    heavy_started, release_heavy, rejected = Event(), Event(), Event()
    pulled = []
    heavy_calls = []

    def candidates():
        for item in ("A", "B", "C"):
            pulled.append(item)
            yield item

    def fast(candidate):
        if candidate == "B":
            assert heavy_started.wait(5)
            rejected.set()
        return StageVerdict(candidate != "B", candidate)

    graph = StageGraph.from_stage_specs([{"name": "one"}, {"name": "two"}])

    def heavy(candidate, verdict):
        heavy_calls.append(candidate)
        if candidate == "A":
            heavy_started.set()
            assert release_heavy.wait(5)
        return StageScheduler(graph).run(lambda node: StageVerdict(True, node.name))

    pipeline = StagePipelineCoordinator(fast, heavy, fast_workers=2, heavy_workers=1, capacity=2)
    results = pipeline.evaluate(candidates())
    with ThreadPoolExecutor(max_workers=1) as caller:
        first = caller.submit(next, results)
        try:
            assert rejected.wait(5)
            assert not first.done()
            assert pulled == ["A", "B"]
        finally:
            release_heavy.set()
        a = first.result(timeout=5)
    rest = list(results)
    assert [out.candidate for out in [a, *rest]] == ["A", "B", "C"]
    assert [out.sequence for out in [a, *rest]] == [0, 1, 2]
    assert a.heavy.passed
    assert rest[0].fast.passed is False and rest[0].heavy is None
    assert heavy_calls == ["A", "C"]
    assert pipeline.interval_overlap_summary()["max_concurrency"] >= 2
    assert pipeline._cross_stage_overlap_count() == 1
    assert [out.candidate for out in pipeline.evaluate(["D"])] == ["D"]
    assert pipeline._cross_stage_overlap_count() == 0


def test_cross_stage_overlap_count_uses_positive_intersections_across_submissions():
    intervals = [
        ("heavy", 0, 1, 5),
        ("fast", 0, 2, 4),
        ("fast", 1, 2, 4),
        ("fast", 2, 3, 5),
        ("fast", 3, 5, 6),
        ("fast", 4, 2, 2),
        ("heavy", 5, 3, 3),
    ]
    assert _count_cross_stage_overlaps(intervals) == 2
    assert _count_cross_stage_overlaps(
        [("fast", 0, 1, 4), ("fast", 1, 2, 5)]
    ) == 0


@pytest.mark.parametrize("field", ["fast_workers", "heavy_workers", "capacity"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_invalid_capacity(field, value):
    args = {"fast_workers": 1, "heavy_workers": 1, "capacity": 1}
    args[field] = value
    with pytest.raises((TypeError, ValueError)):
        StagePipelineCoordinator(lambda x: StageVerdict(True), lambda x, y: None, **args)


def test_fast_failure_cancels_queued_work_and_joins_running_heavy():
    heavy_started, release_heavy, failed = Event(), Event(), Event()
    heavy_calls = []

    def fast(candidate):
        if candidate == 1:
            assert heavy_started.wait(5)
            failed.set()
            raise RuntimeError("filter failed")
        return StageVerdict(True)

    def heavy(candidate, verdict):
        heavy_calls.append(candidate)
        heavy_started.set()
        assert release_heavy.wait(5)

    pipeline = StagePipelineCoordinator(fast, heavy, fast_workers=1, heavy_workers=1, capacity=2)
    with ThreadPoolExecutor(max_workers=1) as caller:
        result = caller.submit(lambda: list(pipeline.evaluate([0, 1])))
        try:
            assert failed.wait(5)
            assert not result.done()
        finally:
            release_heavy.set()
        with pytest.raises(RuntimeError, match="filter failed"):
            result.result(timeout=5)
    assert heavy_calls == [0]


def test_close_stops_queued_work_and_joins_running_workers(monkeypatch):
    running, release, cancelled = Event(), Event(), Event()
    original_shutdown = ThreadPoolExecutor.shutdown

    def shutdown(pool, wait=True, *, cancel_futures=False):
        original_shutdown(pool, wait=wait, cancel_futures=cancel_futures)
        if not wait and cancel_futures:
            cancelled.set()

    monkeypatch.setattr(ThreadPoolExecutor, "shutdown", shutdown)
    calls = []

    def fast(candidate):
        calls.append(candidate)
        if candidate == 1:
            running.set()
            assert release.wait(5)
        return StageVerdict(candidate != 0)

    pipeline = StagePipelineCoordinator(fast, lambda c, v: None, fast_workers=1, heavy_workers=1, capacity=3)
    results = pipeline.evaluate([0, 1, 2])
    assert next(results).candidate == 0
    assert running.wait(5)
    with ThreadPoolExecutor(max_workers=1) as caller:
        closed = caller.submit(results.close)
        try:
            assert cancelled.wait(5)
            assert not closed.done()
        finally:
            release.set()
        closed.result(timeout=5)
    assert calls == [0, 1]


def test_wrong_fast_result_and_heavy_exception_propagate():
    bad_fast = StagePipelineCoordinator(lambda c: True, lambda c, v: None, fast_workers=1, heavy_workers=1, capacity=1)
    with pytest.raises(TypeError, match="StageVerdict"):
        list(bad_fast.evaluate([0]))

    def heavy(candidate, verdict):
        raise LookupError("heavy failed")

    bad_heavy = StagePipelineCoordinator(lambda c: StageVerdict(True), heavy, fast_workers=1, heavy_workers=1, capacity=1)
    with pytest.raises(LookupError, match="heavy failed"):
        list(bad_heavy.evaluate([0]))


def test_source_failure_and_coordinator_reuse():
    def broken_source():
        yield 1
        raise ValueError("source failed")

    pipeline = StagePipelineCoordinator(
        lambda c: StageVerdict(False, c), lambda c, v: None,
        fast_workers=1, heavy_workers=1, capacity=2,
    )
    with pytest.raises(ValueError, match="source failed"):
        list(pipeline.evaluate(broken_source()))
    assert [result.candidate for result in pipeline.evaluate([2])] == [2]
    assert list(pipeline.evaluate([])) == []
