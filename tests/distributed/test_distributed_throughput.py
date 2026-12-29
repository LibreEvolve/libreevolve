"""Hand-calculated schedules for the offline throughput simulation."""

import pytest

from libreevolve.distributed.throughput_benchmark import Task, compare


def test_one_worker_and_parallel_staggered():
    tasks = (Task("a", 3), Task("b", 1), Task("c", 2))
    single = compare(tasks, workers=1, max_attempts=3)
    assert [single[m].makespan for m in single] == [6, 6, 6]
    assert all(single[m].throughput == 0.5 for m in single)
    result = compare(tasks, workers=2, max_attempts=3)
    assert [result[m].makespan for m in result] == [6, 3, 3]
    assert result["local_async"].speedup == 2
    assert result["leased"].completed_ids == ("a", "b", "c")
    assert all(result[m].simulation for m in result)


def test_overheads_are_worker_time_not_elapsed_sums():
    tasks = (Task("a", 3), Task("b", 1), Task("c", 2))
    result = compare(tasks, workers=2, max_attempts=3, serialization=1, lease_handling=1)
    assert result["serial"].makespan == 6
    assert result["local_async"].makespan == 3
    leased = result["leased"]
    assert leased.makespan == 7
    assert (leased.useful_time, leased.serialization_time, leased.lease_time) == (6, 3, 3)
    assert leased.speedup == pytest.approx(6 / 7)


def test_retry_consumes_budget_and_distinguishes_attempts():
    tasks = (Task("a", 2), Task("b", 1))
    result = compare(tasks, workers=1, max_attempts=3, retry_ids=frozenset({"a"}))
    leased = result["leased"]
    assert (leased.attempts, leased.completed_ids, leased.useful_time, leased.wasted_time) == (3, ("a", "b"), 3, 2)
    assert leased.makespan == 5
    assert leased.speedup == pytest.approx(3 / 5)
    limited = compare(tasks, workers=1, max_attempts=2, retry_ids=frozenset({"a"}))
    assert limited["leased"].completed_ids == ("b",)
    assert limited["leased"].attempts == 2
    assert all(limited[m].throughput is None and limited[m].speedup is None for m in limited)


def test_arbitrary_candidate_ids_survive_lease_retries():
    ids = ("candidate/1", "work-0", "é" * 150)
    tasks = tuple(Task(candidate_id, 2) for candidate_id in ids)
    result = compare(tasks, workers=2, max_attempts=4, retry_ids=frozenset({ids[0]}))
    assert all(r.completed_ids == ids for r in result.values())
    leased = result["leased"]
    assert (leased.attempts, leased.useful_time, leased.wasted_time) == (4, 6, 2)
    assert leased.throughput == pytest.approx(3 / leased.makespan)


@pytest.mark.parametrize("tasks,kwargs", [
    ((), {"workers": 1, "max_attempts": 1}),
    ((Task("a", 1), Task("a", 2)), {"workers": 1, "max_attempts": 2}),
    ((Task("a", 0),), {"workers": 1, "max_attempts": 1}),
    ((Task("a", 1),), {"workers": 0, "max_attempts": 1}),
    ((Task("a", 1),), {"workers": 1, "max_attempts": 0}),
    ((Task("a", 1),), {"workers": 1, "max_attempts": 1, "serialization": -1}),
    ((Task("a", 1),), {"workers": 1, "max_attempts": 1, "retry_ids": frozenset({"missing"})}),
])
def test_invalid_inputs(tasks, kwargs):
    with pytest.raises(ValueError):
        compare(tasks, **kwargs)


def test_parallel_retry_uses_manager_recovery(monkeypatch):
    from libreevolve.core.worker_pool import WorkerLeaseManager
    from libreevolve.distributed import throughput_benchmark

    instances = []

    class ObservedManager(WorkerLeaseManager):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            instances.append(self)

    monkeypatch.setattr(throughput_benchmark, "WorkerLeaseManager", ObservedManager)
    result = compare((Task("a", 2), Task("b", 3)), workers=2, max_attempts=3,
                     serialization=1, lease_handling=1, retry_ids=frozenset({"a"}))
    assert result["leased"].makespan == 8
    assert result["leased"].attempts == 3
    assert instances[0].recoveries["worker_dead"] == 1
    assert instances[0].completed == 2
    assert instances[0].physical_dispatches == 3


@pytest.mark.parametrize("tasks", [
    (Task("a", 2), Task("b", 2)),
    (Task("b", 2), Task("a", 2)),
])
@pytest.mark.parametrize("budget,completed,useful,makespan,lost", [
    (2, (), 0, 4, 2),
    (3, None, 2, 8, 1),
    (4, None, 4, 8, 0),
])
def test_simultaneous_first_failures_compete_for_final_dispatch(
    monkeypatch, tasks, budget, completed, useful, makespan, lost,
):
    from libreevolve.core.worker_pool import WorkerLeaseManager
    from libreevolve.distributed import throughput_benchmark

    instances = []

    class ObservedManager(WorkerLeaseManager):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            instances.append(self)

    monkeypatch.setattr(throughput_benchmark, "WorkerLeaseManager", ObservedManager)
    result = compare(
        tasks,
        workers=2,
        max_attempts=budget,
        serialization=1,
        lease_handling=1,
        retry_ids=frozenset({"a", "b"}),
    )

    task_ids = tuple(task.candidate_id for task in tasks)
    if completed is None:
        completed = (task_ids[0],) if budget == 3 else task_ids
    leased = result["leased"]
    assert leased.completed_ids == completed
    assert (leased.makespan, leased.useful_time, leased.wasted_time) == (makespan, useful, 4)
    assert (leased.attempts, leased.serialization_time, leased.lease_time) == (budget, budget, budget)
    assert result["serial"].completed_ids == task_ids[:min(budget, 2)]
    assert result["local_async"].completed_ids == task_ids
    assert (result["serial"].makespan, result["local_async"].makespan) == (4, 2)

    if budget < 4:
        assert all(mode.throughput is None and mode.speedup is None for mode in result.values())
    else:
        assert leased.throughput == pytest.approx(0.25)
        assert leased.speedup == pytest.approx(0.5)

    manager = instances[0]
    assert manager.recoveries["worker_dead"] == 2
    assert manager.recoveries["lease_expired"] == 0
    assert manager.completed == len(completed)
    assert manager.lost == lost
    assert manager.physical_dispatches == budget


def test_matched_partial_workload_is_comparable():
    result = compare((Task("a", 2), Task("b", 3)), workers=2, max_attempts=1)
    assert all(r.completed_ids == ("a",) for r in result.values())
    assert all(r.throughput == 0.5 and r.speedup == 1 for r in result.values())


def test_roadmap_retains_both_standalone_capabilities():
    from pathlib import Path

    roadmap = (Path(__file__).resolve().parents[2] / "docs" / "roadmap.md").read_text(encoding="utf-8")
    core_loop = roadmap.split("### 2. LLM Ensemble", 1)[0]
    assert "distributed/throughput_benchmark.py" in core_loop
    assert "core/evaluation_patience.py" in core_loop
