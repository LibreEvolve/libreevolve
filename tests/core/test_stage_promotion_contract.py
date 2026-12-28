"""The scheduler accepts only boolean promotion decisions."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

import libreevolve.core.stage_scheduler as scheduler_module
from libreevolve.core.stage_scheduler import StageGraph, StageScheduler, StageVerdict


class Opaque:
    def __bool__(self):
        raise AssertionError("must not inspect truthiness")

    def __repr__(self):
        raise AssertionError("must not render opaque values")


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("value", ["false", "", 0, 1, None, Opaque()])
def test_invalid_promotion_never_runs_dependent(workers, value):
    graph = StageGraph.from_stage_specs([
        {"name": "gate", "depends_on": []},
        {"name": "dependent", "depends_on": ["gate"]},
    ])
    calls = []

    def execute(node):
        calls.append(node.name)
        return StageVerdict(passed=value, payload=Opaque())

    with pytest.raises(TypeError, match=r"StageVerdict\.passed must be a bool"):
        StageScheduler(graph, max_concurrent=workers).run(execute)
    assert calls == ["gate"]


def test_invalid_verdict_waits_for_started_sibling(monkeypatch):
    graph = StageGraph.from_stage_specs([
        {"name": "gate", "depends_on": []},
        {"name": "sibling", "depends_on": []},
        {"name": "dependent", "depends_on": ["gate"]},
    ])
    sibling_started = threading.Event()
    release_sibling = threading.Event()
    sibling_finished = threading.Event()
    verdict_rejected = threading.Event()
    check_verdict = scheduler_module._checked_verdict

    def observe_check(verdict):
        try:
            return check_verdict(verdict)
        except TypeError:
            verdict_rejected.set()
            raise

    monkeypatch.setattr(scheduler_module, "_checked_verdict", observe_check)
    calls = []

    def execute(node):
        calls.append(node.name)
        if node.name == "gate":
            assert sibling_started.wait(5)
            return StageVerdict(passed="false", payload=Opaque())
        if node.name == "sibling":
            sibling_started.set()
            assert release_sibling.wait(5)
            sibling_finished.set()
            return StageVerdict(passed=True)
        pytest.fail("dependent stage ran")

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(StageScheduler(graph, max_concurrent=2).run, execute)
        try:
            assert verdict_rejected.wait(5)
            assert not future.done()
        finally:
            release_sibling.set()
        with pytest.raises(TypeError, match=r"StageVerdict\.passed must be a bool"):
            future.result(timeout=5)
    assert sibling_finished.is_set()
    assert sorted(calls) == ["gate", "sibling"]


@pytest.mark.parametrize("workers", [1, 2])
def test_false_fails_and_prunes(workers):
    graph = StageGraph.from_stage_specs([
        {"name": "gate", "depends_on": []},
        {"name": "dependent", "depends_on": ["gate"]},
    ])
    calls = []

    def execute(node):
        calls.append(node.name)
        return StageVerdict(passed=False)

    outcome = StageScheduler(graph, max_concurrent=workers).run(execute)
    assert calls == ["gate"]
    assert outcome.failed.name == "gate"
    assert outcome.records["gate"].status == "failed"
    assert outcome.records["dependent"].status == "pruned"
    assert outcome.records["dependent"].prune_reason == "upstream_failed"
    assert outcome.telemetry()["early_pruned_count"] == 1
