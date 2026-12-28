"""Offline tests for the asyncio candidate-evaluation controller.

Fake evaluators are gated with threading events (bounded timeouts) so tests
decide completion order; time comes from a counter clock. No test sleeps for
timing or makes network or model calls.
"""

from __future__ import annotations

import asyncio
import itertools
import threading

import pytest

from libreevolve.core.async_coordinator import (
    STATUS_CANCELLED,
    STATUS_EVALUATED,
    STATUS_FAILED,
    EvaluationJob,
    program_database_admitter,
)
from libreevolve.core.async_evaluator import (
    AsyncCandidateEvaluationController,
    validate_async_evaluation_report,
)
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.config import Config
from libreevolve.core.database import ProgramDatabase
from libreevolve.core.evaluator import EvaluationResult

WAIT = 5.0


class CounterClock:
    def __init__(self) -> None:
        self._counter = itertools.count()
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return float(next(self._counter))


def _job(index: int, code: str | None = None, **context) -> EvaluationJob:
    workspace = CandidateWorkspace.from_code(code if code is not None else f"x = {index}\n")
    return EvaluationJob(candidate_id=f"cand-{index}", workspace=workspace, context=context)


class Gate:
    """Evaluator whose per-candidate completion the test controls."""

    def __init__(self, *gated: int) -> None:
        self.release = {f"x = {index}\n": threading.Event() for index in gated}
        self.started: dict[str, threading.Event] = {}
        self.order: list[str] = []
        self._lock = threading.Lock()

    def _started(self, code: str) -> threading.Event:
        with self._lock:
            return self.started.setdefault(code, threading.Event())

    def evaluate(self, workspace: CandidateWorkspace, diff_error: object) -> EvaluationResult:
        self._started(workspace.code).set()
        gate = self.release.get(workspace.code)
        if gate is not None:
            assert gate.wait(WAIT), "test gate was never released"
        if workspace.code.startswith("fail"):
            raise RuntimeError("evaluator failed")
        with self._lock:
            self.order.append(workspace.code)
        score = float(workspace.code.split("=")[1]) / 10.0
        return EvaluationResult(fitness=score, metrics={"score": score}, is_valid=True)

    async def wait_started(self, index: int) -> None:
        assert await asyncio.to_thread(self._started(f"x = {index}\n").wait, WAIT)

    def open(self, index: int) -> None:
        self.release[f"x = {index}\n"].set()


def test_concurrent_evaluations_are_released_in_submission_order():
    async def scenario():
        gate = Gate(0, 1)
        controller = AsyncCandidateEvaluationController(
            gate.evaluate, worker_count=2, queue_capacity=4, clock=CounterClock()
        )
        def wait_for_second_completion():
            coordinator = controller._coordinator
            with coordinator._cv:
                return coordinator._cv.wait_for(
                    lambda: 1 in coordinator._completion_order, timeout=WAIT
                )

        async with controller:
            try:
                await controller.submit(_job(0))
                await controller.submit(_job(1))
                await gate.wait_started(0)
                await gate.wait_started(1)
                # Both intervals have started before either can finish.
                gate.open(1)
                assert await asyncio.to_thread(wait_for_second_completion)
                assert await asyncio.wait_for(controller.collect(), WAIT) == []
                gate.open(0)
                outcomes = []
                while len(outcomes) < 2:
                    outcomes.extend(await asyncio.wait_for(controller.collect(wait=True), WAIT))
            finally:
                gate.open(0)
                gate.open(1)
        return controller, outcomes, gate

    controller, outcomes, gate = asyncio.run(scenario())
    assert gate.order == ["x = 1\n", "x = 0\n"]
    assert [outcome.sequence for outcome in outcomes] == [0, 1]
    assert [outcome.candidate_id for outcome in outcomes] == ["cand-0", "cand-1"]
    assert [outcome.status for outcome in outcomes] == [STATUS_EVALUATED] * 2
    assert [outcome.result.fitness for outcome in outcomes] == [0.0, 0.1]
    assert [outcome.execution["admission_order"] for outcome in outcomes] == [0, 1]
    first, second = (outcome.execution for outcome in outcomes)
    assert first["started_monotonic_sec"] < second["finished_monotonic_sec"]
    assert second["started_monotonic_sec"] < first["finished_monotonic_sec"]
    report = controller.snapshot()
    assert report["validation"]["ok"] is True, report["validation"]
    assert report["max_running_observed"] == 2
    assert report["overlapping_pair_count"] == 1
    assert report["interval_overlap"]["max_concurrency"] == 2
    assert report["interval_overlap"]["compression_ratio"] > 1.0
    assert report["coordinator"]["completion_order"] == [1, 0]
    assert report["coordinator"]["admission_order"] == [0, 1]
    assert report["status"] == "terminal_async_evaluation_controller_drained"


def test_never_runs_more_evaluations_than_workers():
    async def scenario():
        gate = Gate()
        async with AsyncCandidateEvaluationController(
            gate.evaluate, worker_count=2, queue_capacity=2, clock=CounterClock()
        ) as controller:
            outcomes = await controller.evaluate_all(_job(index) for index in range(9))
        return controller, outcomes

    controller, outcomes = asyncio.run(scenario())
    assert [outcome.sequence for outcome in outcomes] == list(range(9))
    report = controller.snapshot()
    assert report["max_running_observed"] <= 2
    assert report["coordinator"]["max_queue_depth_observed"] <= 2
    assert report["status_counts"][STATUS_EVALUATED] == 9
    assert report["validation"]["ok"] is True


def test_submit_waits_for_uncollected_backlog_instead_of_raising():
    async def scenario():
        gate = Gate(0)
        controller = AsyncCandidateEvaluationController(
            gate.evaluate, worker_count=1, queue_capacity=1
        )
        async with controller:
            await controller.submit(_job(0))
            await gate.wait_started(0)
            await controller.submit(_job(1))
            blocked = asyncio.create_task(controller.submit(_job(2)))
            for _ in range(20):
                await asyncio.sleep(0)
            # max_backlog defaults to queue_capacity + worker_count = 2.
            assert not blocked.done()
            gate.open(0)
            first = await controller.collect(wait=True)
            ticket = await blocked
            rest = []
            while len(first) + len(rest) < 3:
                rest.extend(await controller.collect(wait=True))
        return controller, ticket, first + rest

    controller, ticket, outcomes = asyncio.run(scenario())
    assert ticket.sequence == 2
    assert [outcome.sequence for outcome in outcomes] == [0, 1, 2]
    report = controller.snapshot()
    assert report["backpressure_wait_count"] == 1
    assert report["coordinator"]["max_queue_depth_observed"] == 1
    assert report["validation"]["ok"] is True


def test_submit_waits_for_queue_capacity():
    async def scenario():
        gate = Gate(0)
        controller = AsyncCandidateEvaluationController(
            gate.evaluate, worker_count=1, queue_capacity=1, max_backlog=8
        )
        async with controller:
            await controller.submit(_job(0))
            await gate.wait_started(0)
            await controller.submit(_job(1))  # fills the queue
            blocked = asyncio.create_task(controller.submit(_job(2)))
            for _ in range(20):
                await asyncio.sleep(0)
            assert not blocked.done()
            gate.open(0)
            await blocked
            outcomes = []
            while len(outcomes) < 3:
                outcomes.extend(await controller.collect(wait=True))
        return controller, outcomes

    controller, outcomes = asyncio.run(scenario())
    assert [outcome.sequence for outcome in outcomes] == [0, 1, 2]
    assert controller.snapshot()["backpressure_wait_count"] == 1


def test_evaluator_failure_is_released_in_order_and_drains():
    async def scenario():
        gate = Gate()
        async with AsyncCandidateEvaluationController(
            gate.evaluate, worker_count=2, queue_capacity=2
        ) as controller:
            outcomes = await controller.evaluate_all(
                [_job(0), _job(1, code="fail = 1\n"), _job(2)]
            )
        return controller, outcomes

    controller, outcomes = asyncio.run(scenario())
    assert [outcome.status for outcome in outcomes] == [
        STATUS_EVALUATED,
        STATUS_FAILED,
        STATUS_EVALUATED,
    ]
    assert outcomes[1].result is None
    assert outcomes[1].execution["error_type"] == "RuntimeError"
    report = controller.snapshot()
    assert report["status_counts"][STATUS_FAILED] == 1
    assert report["validation"]["ok"] is True


def _objective_schema() -> dict:
    return {
        "metrics": [
            {"name": "score", "primary": True, "direction": "maximize", "bounds": [0.0, 1.0]}
        ],
        "primary_metric": "score",
        "primary_bounds": [0.0, 1.0],
        "metric_count": 1,
    }


def test_admission_to_program_database_is_serial_and_ordered(tmp_path):
    database = ProgramDatabase(
        Config(log_dir=str(tmp_path), problem_name="t"), objective_schema=_objective_schema()
    )
    admitted: list[str] = []
    admit = program_database_admitter(database)

    def recording_admit(completed):
        admitted.append(completed.candidate_id)
        return admit(completed)

    async def scenario():
        gate = Gate(0)
        controller = AsyncCandidateEvaluationController(
            gate.evaluate, worker_count=3, queue_capacity=3, admit=recording_admit
        )
        async with controller:
            for index in range(3):
                await controller.submit(_job(index, generation=1))
            await gate.wait_started(0)
            gate.open(0)
            outcomes = []
            while len(outcomes) < 3:
                outcomes.extend(await controller.collect(wait=True))
        return outcomes

    outcomes = asyncio.run(scenario())
    assert admitted == ["cand-0", "cand-1", "cand-2"]
    assert all(isinstance(outcome.admission, dict) for outcome in outcomes)
    assert [outcome.admission["program_id"] for outcome in outcomes] == [
        "cand-0",
        "cand-1",
        "cand-2",
    ]
    assert database.best().id == "cand-2"


def test_duplicate_candidate_and_closed_controller_are_rejected():
    async def scenario():
        gate = Gate(0)
        controller = AsyncCandidateEvaluationController(
            gate.evaluate, worker_count=1, queue_capacity=2
        )
        async with controller:
            await controller.submit(_job(0))
            with pytest.raises(ValueError, match="duplicate candidate_id"):
                await controller.submit(_job(0, code="x = 9\n"))
            with pytest.raises(ValueError, match="EvaluationJob"):
                await controller.submit("job")  # type: ignore[arg-type]
            gate.open(0)
            await controller.collect(wait=True)
        with pytest.raises(RuntimeError, match="closed"):
            await controller.submit(_job(5))

    asyncio.run(scenario())


def test_exception_in_context_cancels_pending_and_is_preserved():
    class Boom(Exception):
        pass

    async def scenario():
        gate = Gate(0)
        controller = AsyncCandidateEvaluationController(
            gate.evaluate, worker_count=1, queue_capacity=2
        )
        async def open_after_cancel() -> None:
            # Release the running job only once close() has cancelled the queue.
            while controller.snapshot()["coordinator"]["status_counts"][STATUS_CANCELLED] < 2:
                await asyncio.sleep(0)
            gate.open(0)

        with pytest.raises(Boom):
            async with controller:
                await controller.submit(_job(0))
                await gate.wait_started(0)
                await controller.submit(_job(1))
                opener = asyncio.create_task(open_after_cancel())
                raise Boom
        await opener
        return controller, await controller.collect()

    controller, outcomes = asyncio.run(scenario())
    assert [outcome.status for outcome in outcomes] == [STATUS_CANCELLED] * 2
    assert outcomes[1].execution["started_monotonic_sec"] is None
    report = controller.snapshot()
    assert report["close_error"] is None
    assert report["validation"]["ok"] is True


def test_identical_workspaces_get_separate_interval_records():
    async def scenario():
        gate = Gate()
        async with AsyncCandidateEvaluationController(
            gate.evaluate, worker_count=2, queue_capacity=2, clock=CounterClock()
        ) as controller:
            shared = CandidateWorkspace.from_code("x = 3\n")
            jobs = [EvaluationJob(candidate_id=f"same-{i}", workspace=shared) for i in range(2)]
            return await controller.evaluate_all(jobs)

    outcomes = asyncio.run(scenario())
    starts = [outcome.execution["started_monotonic_sec"] for outcome in outcomes]
    assert None not in starts and len(set(starts)) == 2
    assert outcomes[0].job.workspace is outcomes[1].job.workspace


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"worker_count": 0, "queue_capacity": 1}, "worker_count"),
        ({"worker_count": 65, "queue_capacity": 1}, "worker_count"),
        ({"worker_count": 1, "queue_capacity": 0}, "queue_capacity"),
        ({"worker_count": 1, "queue_capacity": True}, "queue_capacity"),
        ({"worker_count": 2, "queue_capacity": 1, "max_backlog": 1}, "max_backlog"),
        ({"worker_count": 1, "queue_capacity": 1, "telemetry_limit": 0}, "telemetry_limit"),
        ({"worker_count": 1, "queue_capacity": 1, "timeout_sec": -1}, "timeout_sec"),
    ],
)
def test_rejects_invalid_configuration(kwargs, message):
    with pytest.raises(ValueError, match=message):
        AsyncCandidateEvaluationController(Gate().evaluate, **kwargs)


def test_report_validator_rejects_overclaims_and_drift():
    async def scenario():
        gate = Gate()
        async with AsyncCandidateEvaluationController(
            gate.evaluate, worker_count=1, queue_capacity=1
        ) as controller:
            await controller.evaluate_all([_job(0), _job(1)])
        return controller.snapshot()

    report = asyncio.run(scenario())
    assert report["validation"]["ok"] is True

    def codes(mutated) -> set[str]:
        return {item["code"] for item in validate_async_evaluation_report(mutated)["issues"]}

    assert "distributed_overclaim" in codes({**report, "distributed": True})
    assert "sandbox_overclaim" in codes({**report, "security_sandbox": True})
    assert "count_mismatch" in codes({**report, "released_count": 3})
    assert "worker_bound_exceeded" in codes({**report, "max_running_observed": 2})
    assert "not_terminal" in codes({**report, "status": "async_evaluation_controller_running"})
    swapped = [dict(report["task_records"][1]), dict(report["task_records"][0])]
    assert "nondeterministic_admission_order" in codes({**report, "task_records": swapped})
    assert "nondeterministic_admission_order" in codes(
        {**report, "coordinator": {**report["coordinator"], "admission_order": [1, 0]}}
    )
    assert "queue_bound_exceeded" in codes(
        {**report, "coordinator": {**report["coordinator"], "max_queue_depth_observed": 5}}
    )
    assert codes(None) == {"invalid_report"}


def test_evaluate_all_surfaces_submission_errors_without_hanging():
    async def scenario():
        gate = Gate()
        async with AsyncCandidateEvaluationController(
            gate.evaluate, worker_count=1, queue_capacity=1
        ) as controller:
            with pytest.raises(ValueError, match="duplicate candidate_id"):
                await asyncio.wait_for(
                    controller.evaluate_all([_job(0), _job(0, code="x = 1\n")]), WAIT
                )
            leftover = await controller.collect(wait=True)
        return leftover

    assert [outcome.candidate_id for outcome in asyncio.run(scenario())] == ["cand-0"]
