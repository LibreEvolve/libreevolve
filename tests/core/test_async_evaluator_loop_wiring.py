"""AsyncCandidateEvaluationController wiring into the window and lookahead (#646).

Offline only: fake evaluators, a fake in-process LLM and the local
characterization problem. Workers are synchronized with events and barriers,
never with sleeps, and no model request is made.
"""

from __future__ import annotations

import functools
import json
import shutil
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
from libreevolve.core.async_coordinator import EvaluationJob, QueueFull
from libreevolve.core.async_evaluation_dispatch import (
    ASYNC_EVALUATION_DISPATCH_LEDGER_SCHEMA,
    ASYNC_EVALUATION_DISPATCH_STATE_SCHEMA,
    DISPATCH_ASYNC_CONTROLLER,
    DISPATCH_DIRECT_COORDINATOR,
    ControllerEvaluationDispatcher,
    DispatchStateError,
    validate_dispatch_ledger,
)
from libreevolve.core.async_evaluator import (
    ASYNC_EVALUATION_CONTROLLER_SCHEMA,
    validate_async_evaluation_report,
)
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluation_window import (
    ITEM_RESOLVED,
    ITEM_SUBMITTED,
    AsyncEvaluationWindow,
    AsyncEvaluationWindowError,
    validate_async_evaluation_window_snapshot,
)
from libreevolve.core.evaluator import EvaluationResult
from libreevolve.core.lookahead import CrossGenerationLookahead
from libreevolve.core.replay_audit import audit_replay_pair
from tests.core.test_loop_characterization import DIFF, _config, _FakeLLM, _problem

WAIT = 60.0
CONTROLLER_KEY = "async_candidate_evaluation_controller"


def _workspace(code: str) -> CandidateWorkspace:
    return CandidateWorkspace.from_code(code)


def _result(score: float) -> EvaluationResult:
    return EvaluationResult(fitness=score, metrics={"score": score}, is_valid=True)


def _score_of(workspace: CandidateWorkspace) -> float:
    return float(workspace.code.split("=")[1])


def _plain_evaluate(workspace, diff_error):
    return _result(_score_of(workspace))


class _TickClock:
    """A thread-safe fake clock that advances one tick per reading.

    Real monotonic clocks can tick too coarsely (about 15.6 ms on Windows) for
    a short evaluation to get a non-zero span, and the overlap summary ignores
    zero-length spans.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._now = 0.0

    def __call__(self) -> float:
        with self._lock:
            self._now += 1.0
            return self._now


def _hook_cancel(dispatcher: ControllerEvaluationDispatcher, on_cancel) -> None:
    """Call ``on_cancel`` right after the coordinator cancels any ticket."""

    coordinator = dispatcher._controller._coordinator
    original = coordinator._cancel_locked

    def cancel_locked(sequence):
        original(sequence)
        on_cancel(sequence)

    coordinator._cancel_locked = cancel_locked


def _ledger_ok(ledger: dict) -> None:
    assert ledger["schema"] == ASYNC_EVALUATION_DISPATCH_LEDGER_SCHEMA
    assert validate_dispatch_ledger(ledger) == {"ok": True, "issues": []}
    assert ledger["exactly_once"] is True


# ------------------------------------------------------------------- window


def _drive_window(dispatch: str) -> tuple[list, AsyncEvaluationWindow]:
    window = AsyncEvaluationWindow(
        _plain_evaluate, worker_count=2, queue_capacity=4, dispatch=dispatch
    )
    window.submit("cand-0", "p0", _workspace("x=0.1\n"), None)
    window.add_resolved("cand-1", "p1", _result(0.5))
    window.submit("cand-2", "p2", _workspace("x=0.3\n"), "diff-error")
    window.add_deferred("cand-3", "p3")
    released = [
        (item.order, item.candidate_id, item.kind, item.payload,
         None if item.result is None else item.result.to_dict())
        for item in window.drain()
    ]
    window.submit("cand-4", "p4", _workspace("x=0.7\n"), None)
    released += [
        (item.order, item.candidate_id, item.kind, item.payload, item.result.to_dict())
        for item in window.drain()
    ]
    window.close()
    return released, window


def test_window_defaults_to_controller_dispatch_and_matches_direct_path():
    via_controller, window = _drive_window(DISPATCH_ASYNC_CONTROLLER)
    direct, direct_window = _drive_window(DISPATCH_DIRECT_COORDINATOR)

    assert AsyncEvaluationWindow(_plain_evaluate, worker_count=1, queue_capacity=1).dispatch == (
        DISPATCH_ASYNC_CONTROLLER
    )
    assert via_controller == direct
    snapshot = window.snapshot()
    direct_snapshot = direct_window.snapshot()
    # The existing record is unchanged; the controller block is additive.
    assert set(snapshot) - set(direct_snapshot) == {CONTROLLER_KEY}
    for key in direct_snapshot:
        if key != "coordinator":
            assert snapshot[key] == direct_snapshot[key], key
    assert snapshot["coordinator"]["admission_order"] == [0, 1, 2]
    assert validate_async_evaluation_window_snapshot(snapshot)["ok"] is True
    block = snapshot[CONTROLLER_KEY]
    assert block["dispatch"] == DISPATCH_ASYNC_CONTROLLER
    report = block["controller"]
    assert report["schema"] == ASYNC_EVALUATION_CONTROLLER_SCHEMA
    assert report["validation"] == {
        "schema": ASYNC_EVALUATION_CONTROLLER_SCHEMA,
        "ok": True,
        "issues": [],
    }
    assert validate_async_evaluation_report(report)["ok"] is True
    assert report["submitted_count"] == report["released_count"] == 3
    _ledger_ok(block["ledger"])
    assert block["ledger"]["dispatched"] == 3
    assert block["ledger"]["dispositions"]["released:evaluated"] == 3
    assert block["ledger"]["charged_evaluations"] == 3
    assert direct_window.dispatch_ledger() is None


def test_window_concurrency_preserves_submission_order_under_reversed_completion():
    # The barrier opens only when both workers evaluate at once; the later
    # candidate then finishes first.
    barrier = threading.Barrier(2, timeout=WAIT)
    later_done = threading.Event()

    def evaluate(workspace, diff_error):
        barrier.wait()
        if workspace.code.startswith("x=0.1"):
            assert later_done.wait(WAIT)
        result = _plain_evaluate(workspace, diff_error)
        if workspace.code.startswith("x=0.2"):
            later_done.set()
        return result

    # Both spans start before the barrier opens, so on a strictly increasing
    # clock they overlap whatever the platform's timer resolution.
    window = AsyncEvaluationWindow(
        evaluate, worker_count=2, queue_capacity=2, clock=_TickClock()
    )
    window.submit("cand-a", "a", _workspace("x=0.1\n"), None)
    window.submit("cand-b", "b", _workspace("x=0.2\n"), None)
    released = [(item.candidate_id, item.result.fitness) for item in window.drain()]
    window.close()

    assert released == [("cand-a", 0.1), ("cand-b", 0.2)]
    snapshot = window.snapshot()
    assert snapshot["coordinator"]["completion_order"] == [1, 0]
    assert snapshot["coordinator"]["admission_order"] == [0, 1]
    report = snapshot[CONTROLLER_KEY]["controller"]
    assert report["validation"]["ok"] is True
    assert report["max_running_observed"] == 2
    assert report["interval_overlap"]["max_concurrency"] == 2
    assert [record["submission_order"] for record in report["task_records"]] == [0, 1]


def test_window_evaluator_exception_is_reraised_and_counted_once():
    class Boom(Exception):
        pass

    error = Boom("bad candidate")

    def evaluate(workspace, diff_error):
        if "bad" in workspace.code:
            raise error
        return _plain_evaluate(workspace, diff_error)

    window = AsyncEvaluationWindow(evaluate, worker_count=1, queue_capacity=2)
    window.submit("cand-ok", "ok", _workspace("x=0.4\n"), None)
    window.submit("cand-bad", "bad", _workspace("bad=1\n"), None)
    assert window.release_next().candidate_id == "cand-ok"
    with pytest.raises(Boom) as raised:
        window.release_next()
    assert raised.value is error
    window.close()
    ledger = window.dispatch_ledger()
    _ledger_ok(ledger)
    assert ledger["dispositions"]["released:failed"] == 1
    assert ledger["charged_evaluations"] == 2


def test_window_timeout_mid_window_is_accounted_exactly_once():
    now = [0.0]
    started = threading.Event()
    gate = threading.Event()

    def evaluate(workspace, diff_error):
        if "slow" in workspace.code:
            started.set()
            assert gate.wait(WAIT)
        return _result(0.9)

    window = AsyncEvaluationWindow(
        evaluate, worker_count=2, queue_capacity=2, timeout_sec=5.0, clock=lambda: now[0]
    )
    window.submit("cand-fast", "fast", _workspace("fast=1\n"), None)
    window.submit("cand-slow", "slow", _workspace("slow=1\n"), None)
    assert window.release_next().candidate_id == "cand-fast"
    assert started.wait(WAIT)
    now[0] = 10.0
    with pytest.raises(AsyncEvaluationWindowError, match="timed_out"):
        window.release_next()
    gate.set()
    window.close()

    ledger = window.dispatch_ledger()
    _ledger_ok(ledger)
    assert ledger["dispatched"] == 2
    assert ledger["dispositions"]["released:evaluated"] == 1
    assert ledger["dispositions"]["released:timed_out"] == 1
    # A timed-out attempt is charged like a failed one, not as uncertain.
    assert ledger["charged_evaluations"] == 2
    assert ledger["uncertain_evaluations_charged"] == 0
    report = window.snapshot()[CONTROLLER_KEY]["controller"]
    assert report["status_counts"]["timed_out"] == 1
    assert report["validation"]["ok"] is True


def test_window_cancel_mid_window_charges_running_work_as_uncertain():
    running = threading.Event()
    gate = threading.Event()

    def evaluate(workspace, diff_error):
        if "block" in workspace.code:
            running.set()
            assert gate.wait(WAIT)
        return _result(0.3)

    window = AsyncEvaluationWindow(evaluate, worker_count=1, queue_capacity=3)
    window.submit("cand-done", "done", _workspace("done=1\n"), None)
    assert window.release_next().candidate_id == "cand-done"
    window.submit("cand-running", "running", _workspace("block=1\n"), None)
    window.submit("cand-queued-1", "q1", _workspace("q=1\n"), None)
    window.submit("cand-queued-2", "q2", _workspace("q=2\n"), None)
    assert running.wait(WAIT)
    # Unblock the running evaluation only once close() has cancelled it.
    _hook_cancel(window._dispatcher, lambda sequence: gate.set())
    window.close(cancel_pending=True, join_timeout=WAIT)

    assert window.pending_count == 3
    ledger = window.dispatch_ledger()
    _ledger_ok(ledger)
    assert ledger["dispatched"] == 4
    assert ledger["dispositions"]["released:evaluated"] == 1
    assert ledger["dispositions"]["settled_at_close:cancelled"] == 3
    assert ledger["uncertain_evaluations_charged"] == 1
    assert ledger["not_started"] == 2
    assert ledger["charged_evaluations"] == 2
    report = window.snapshot()[CONTROLLER_KEY]["controller"]
    assert report["validation"]["ok"] is True
    assert report["status_counts"]["cancelled"] == 3


# --------------------------------------------------------------- dispatcher


def test_dispatcher_refuses_over_dispatch_beyond_its_caps_without_deadlock():
    gate = threading.Event()
    running = threading.Event()

    def evaluate(workspace, diff_error):
        running.set()
        assert gate.wait(WAIT)
        return _result(0.1)

    dispatcher = ControllerEvaluationDispatcher(
        evaluate, worker_count=1, queue_capacity=1, max_backlog=2
    )
    try:
        dispatcher.submit(EvaluationJob("cand-0", _workspace("a=1\n")))
        assert running.wait(WAIT)
        dispatcher.submit(EvaluationJob("cand-1", _workspace("a=2\n")), block=False)
        # The backlog is full: both a blocking and a non-blocking submit are
        # refused at once, because only the calling thread collects.
        with pytest.raises(QueueFull):
            dispatcher.submit(EvaluationJob("cand-2", _workspace("a=3\n")))
        with pytest.raises(QueueFull):
            dispatcher.submit(EvaluationJob("cand-3", _workspace("a=4\n")), block=False)
        assert dispatcher.outstanding_count == 2
        gate.set()
        released = []
        while len(released) < 2:
            released.extend(dispatcher.collect(wait=True))
        assert [completed.candidate_id for completed in released] == ["cand-0", "cand-1"]
        dispatcher.submit(EvaluationJob("cand-2", _workspace("a=3\n")))
        released = dispatcher.collect(wait=True)
        assert [completed.candidate_id for completed in released] == ["cand-2"]
    finally:
        gate.set()
        dispatcher.close()
    ledger = dispatcher.ledger()
    _ledger_ok(ledger)
    assert ledger["dispatched"] == 3
    assert ledger["refused"] == 2
    report = dispatcher.controller_report()
    assert report["validation"]["ok"] is True
    assert report["coordinator"]["max_queue_depth_observed"] <= 1
    assert report["max_running_observed"] == 1


def test_dispatcher_cancel_before_and_after_start():
    gate = threading.Event()
    running = threading.Event()

    def evaluate(workspace, diff_error):
        running.set()
        assert gate.wait(WAIT)
        return _result(0.1)

    dispatcher = ControllerEvaluationDispatcher(evaluate, worker_count=1, queue_capacity=2)
    first = dispatcher.submit(EvaluationJob("cand-run", _workspace("a=1\n")))
    second = dispatcher.submit(EvaluationJob("cand-wait", _workspace("a=2\n")))
    assert running.wait(WAIT)
    assert dispatcher.cancel(first.sequence) is True
    assert dispatcher.cancel(second.sequence) is True
    assert dispatcher.cancel(second.sequence) is False
    released = dispatcher.collect(wait=True)
    gate.set()
    dispatcher.close()
    assert [(c.candidate_id, c.status) for c in released] == [
        ("cand-run", "cancelled"),
        ("cand-wait", "cancelled"),
    ]
    ledger = dispatcher.ledger()
    _ledger_ok(ledger)
    assert ledger["uncertain_evaluations_charged"] == 1
    assert ledger["not_started"] == 1


def test_dispatcher_close_before_start_is_a_clean_noop():
    dispatcher = ControllerEvaluationDispatcher(_plain_evaluate, worker_count=1, queue_capacity=1)
    dispatcher.close()
    _ledger_ok(dispatcher.ledger())
    assert dispatcher.ledger()["dispatched"] == 0
    with pytest.raises(RuntimeError, match="closed"):
        dispatcher.submit(EvaluationJob("cand-0", _workspace("a=1\n")))


# ------------------------------------------------------------------- resume


def test_window_dispatch_state_round_trips_across_segments():
    first = AsyncEvaluationWindow(_plain_evaluate, worker_count=2, queue_capacity=2)
    first.submit("cand-0", "p0", _workspace("x=0.1\n"), None)
    first.submit("cand-1", "p1", _workspace("x=0.2\n"), None)
    with pytest.raises(AsyncEvaluationWindowError, match="drained"):
        first.dispatch_state()
    assert [item.candidate_id for item in first.drain()] == ["cand-0", "cand-1"]
    state = json.loads(json.dumps(first.dispatch_state()))
    first.close()
    assert state["schema"] == ASYNC_EVALUATION_DISPATCH_STATE_SCHEMA

    second = AsyncEvaluationWindow(
        _plain_evaluate, worker_count=2, queue_capacity=2, restore_state=state
    )
    # Coordinator sequences restart per segment; candidate ids stay unique.
    second.submit("cand-2", "p2", _workspace("x=0.3\n"), None)
    assert [item.result.fitness for item in second.drain()] == [0.3]
    second.close()
    ledger = second.dispatch_ledger()
    _ledger_ok(ledger)
    assert ledger["segments"] == 2
    assert ledger["dispatched"] == 3
    assert ledger["charged_evaluations"] == 3
    again = json.loads(json.dumps(second.dispatch_state()))
    assert again["segments"] == 2 and again["ledger"] == ledger


def test_restore_state_fails_closed_on_bad_records():
    window = AsyncEvaluationWindow(_plain_evaluate, worker_count=1, queue_capacity=1)
    window.submit("cand-0", "p0", _workspace("x=0.1\n"), None)
    list(window.drain())
    state = window.dispatch_state()
    window.close()

    tampered = json.loads(json.dumps(state))
    tampered["ledger"]["dispatched"] = 5
    with pytest.raises(DispatchStateError, match="exactly_once"):
        AsyncEvaluationWindow(
            _plain_evaluate, worker_count=1, queue_capacity=1, restore_state=tampered
        )
    wrong_schema = dict(state, schema="libreevolve.async_evaluation_dispatch_state.v0")
    with pytest.raises(DispatchStateError, match="schema"):
        AsyncEvaluationWindow(
            _plain_evaluate, worker_count=1, queue_capacity=1, restore_state=wrong_schema
        )
    with pytest.raises(ValueError, match="restore_state"):
        AsyncEvaluationWindow(
            _plain_evaluate,
            worker_count=1,
            queue_capacity=1,
            dispatch=DISPATCH_DIRECT_COORDINATOR,
            restore_state=state,
        )


# ---------------------------------------------------------------- lookahead


def _drive_lookahead(dispatch: str, *, restore_state=None):
    pipeline = CrossGenerationLookahead(
        _plain_evaluate,
        window=2,
        proposals_per_generation=2,
        dispatch=dispatch,
        restore_state=restore_state,
    )
    released = []
    order = 0
    for generation in range(3):
        released += [
            (item.order, item.generation, item.payload, item.evaluated_by_worker,
             item.result.to_dict())
            for item in pipeline.drain_for_sampling(generation)
        ]
        for proposal in range(2):
            pipeline.mark_sampling(generation)
            if proposal == 1 and generation == 1:
                pipeline.submit(
                    order=order, generation=generation, payload=f"p{order}",
                    resolved=_result(0.05),
                )
            else:
                pipeline.submit(
                    order=order,
                    generation=generation,
                    payload=f"p{order}",
                    workspace=_workspace(f"x=0.{order + 1}\n"),
                    candidate_id=f"cand-{order}",
                )
            order += 1
    released += [
        (item.order, item.generation, item.payload, item.evaluated_by_worker,
         item.result.to_dict())
        for item in pipeline.drain_all()
    ]
    pipeline.close()
    return released, pipeline


def test_lookahead_controller_dispatch_matches_direct_path():
    via_controller, pipeline = _drive_lookahead(DISPATCH_ASYNC_CONTROLLER)
    direct, direct_pipeline = _drive_lookahead(DISPATCH_DIRECT_COORDINATOR)
    assert via_controller == direct
    assert [entry[0] for entry in via_controller] == list(range(6))

    telemetry = pipeline.telemetry()
    direct_telemetry = direct_pipeline.telemetry()
    assert set(telemetry) - set(direct_telemetry) == {CONTROLLER_KEY}
    for key in ("submitted_candidates", "worker_evaluations", "admitted_candidates",
                "resolved_without_worker", "abandoned_pending_candidates"):
        assert telemetry[key] == direct_telemetry[key]
    assert telemetry["cross_generation_overlap"]["evaluation_intervals"] == 5
    block = telemetry[CONTROLLER_KEY]
    assert block["controller"]["validation"]["ok"] is True
    assert block["controller"]["worker_count"] == 1
    _ledger_ok(block["ledger"])
    assert block["ledger"]["dispatched"] == 5


def test_lookahead_dispatch_state_round_trip():
    _released, first = _drive_lookahead(DISPATCH_ASYNC_CONTROLLER)
    state = json.loads(json.dumps(first.dispatch_state()))
    released, second = _drive_lookahead(DISPATCH_ASYNC_CONTROLLER, restore_state=state)
    assert len(released) == 6
    ledger = second.dispatch_ledger()
    _ledger_ok(ledger)
    assert ledger["segments"] == 2
    assert ledger["dispatched"] == 10


def test_lookahead_cancel_with_pending_work_accounts_every_candidate():
    running = threading.Event()
    gate = threading.Event()

    def evaluate(workspace, diff_error):
        if "block" in workspace.code:
            running.set()
            assert gate.wait(WAIT)
        return _result(0.2)

    pipeline = CrossGenerationLookahead(evaluate, window=2, proposals_per_generation=2)
    pipeline.submit(order=0, generation=0, payload="p0",
                    workspace=_workspace("block=1\n"), candidate_id="cand-0")
    pipeline.submit(order=1, generation=0, payload="p1",
                    workspace=_workspace("q=1\n"), candidate_id="cand-1")
    pipeline.submit(order=2, generation=1, payload="p2", resolved=_result(0.1))
    assert running.wait(WAIT)
    _hook_cancel(pipeline._dispatcher, lambda sequence: gate.set())
    pipeline.close(cancel_pending=True, join_timeout=WAIT)

    telemetry = pipeline.telemetry()
    assert telemetry["abandoned_pending_candidates"] == 3
    ledger = telemetry[CONTROLLER_KEY]["ledger"]
    _ledger_ok(ledger)
    assert ledger["dispatched"] == 2
    assert ledger["dispositions"]["settled_at_close:cancelled"] == 2
    assert ledger["uncertain_evaluations_charged"] == 1
    assert ledger["not_started"] == 1
    with pytest.raises(RuntimeError, match="drained"):
        pipeline.dispatch_state()


def test_lookahead_timeout_settles_head_once_before_later_work():
    started = threading.Event()
    gate = threading.Event()
    drain_finished = threading.Event()
    started_codes = []
    drained = []
    errors = []

    def evaluate(workspace, diff_error):
        started_codes.append(workspace.code)
        started.set()
        assert gate.wait(WAIT)
        return _result(0.2)

    pipeline = CrossGenerationLookahead(
        evaluate, window=2, proposals_per_generation=2, timeout_sec=1.0
    )

    def drain():
        try:
            drained.extend(pipeline.drain_all())
        except Exception as exc:
            errors.append(exc)
        finally:
            drain_finished.set()

    thread = None
    try:
        pipeline.submit(order=0, generation=0, payload="head",
                        workspace=_workspace("head=1\n"), candidate_id="head")
        assert started.wait(WAIT)
        pipeline.submit(order=1, generation=1, payload="queued",
                        workspace=_workspace("queued=1\n"), candidate_id="queued")
        pipeline.submit(order=2, generation=1, payload="resolved", resolved=_result(0.3))
        thread = threading.Thread(target=drain, daemon=True)
        thread.start()
        assert drain_finished.wait(10), "lookahead drain did not report the timeout"
        thread.join(timeout=WAIT)
        assert len(errors) == 1
        assert isinstance(errors[0], RuntimeError)
        assert "head" in str(errors[0]) and "timed_out" in str(errors[0])
        assert drained == []
        assert pipeline.pending_count == 2
        assert started_codes == ["head=1\n"]
        assert pipeline.telemetry()["admitted_candidates"] == 0

        # Release the blocked worker only after close has cancelled queued work.
        _hook_cancel(pipeline._dispatcher, lambda sequence: gate.set())
        pipeline.close(cancel_pending=True, join_timeout=WAIT)
        ledger = pipeline.dispatch_ledger()
        _ledger_ok(ledger)
        assert ledger["dispatched"] == 2
        assert ledger["started"] == 1
        assert ledger["not_started"] == 1
        assert ledger["charged_evaluations"] == 1
        assert ledger["uncertain_evaluations_charged"] == 0
        assert ledger["dispositions"]["released:timed_out"] == 1
        assert ledger["dispositions"]["settled_at_close:cancelled"] == 1
        assert started_codes == ["head=1\n"]
        pipeline.close(cancel_pending=True, join_timeout=WAIT)
        assert pipeline.dispatch_ledger() == ledger
        telemetry = pipeline.telemetry()
        assert telemetry["abandoned_pending_candidates"] == 2
        report = telemetry[CONTROLLER_KEY]["controller"]
        assert validate_async_evaluation_report(report)["ok"] is True
        assert report["validation"]["ok"] is True
        assert report["status_counts"]["timed_out"] == 1
        assert report["status_counts"]["cancelled"] == 1
    finally:
        gate.set()
        if thread is not None:
            thread.join(timeout=WAIT)
        pipeline.close(cancel_pending=True, join_timeout=WAIT)


def test_lookahead_capacity_still_refuses_over_dispatch():
    pipeline = CrossGenerationLookahead(_plain_evaluate, window=2, proposals_per_generation=1)
    pipeline.submit(order=0, generation=0, payload="p0", resolved=_result(0.1))
    pipeline.submit(order=1, generation=1, payload="p1", resolved=_result(0.2))
    with pytest.raises(RuntimeError, match="capacity"):
        pipeline.submit(order=2, generation=2, payload="p2", resolved=_result(0.3))
    pipeline.close()


# ---------------------------------------------------------- run equivalence

RESPONSES = (
    DIFF,
    "<<<SEARCH\nx=2\n===\nx=3\n>>>REPLACE",
    "<<<SEARCH\nx=1\n===\nx=4\n>>>REPLACE",
    "<<<SEARCH\nx=1\n===\nx=5\n>>>REPLACE",
)


def _evolve(work: Path, destination: Path, name: str, *, direct: bool, **overrides) -> Path:
    runs = work / "runs"
    if runs.exists():
        shutil.rmtree(runs)
    values = {
        "max_generations": 3,
        "proposals_per_generation": 2,
        "seed": 1234,
        "n_islands": 2,
        "migration_interval": 1,
        "max_evaluations": 50,
        "max_llm_calls": 50,
        "max_llm_provider_attempts": 50,
        "async_candidate_evaluation": True,
        "async_evaluator_workers": 2,
        "async_evaluation_queue_capacity": 4,
    }
    values.update(overrides)
    config = _config(work, name, **values)
    patches = [patch.object(loop_module, "build_llm", return_value=_FakeLLM(responses=RESPONSES))]
    if direct:
        patches += [
            patch.object(
                loop_module,
                "AsyncEvaluationWindow",
                functools.partial(AsyncEvaluationWindow, dispatch=DISPATCH_DIRECT_COORDINATOR),
            ),
            patch.object(
                loop_module,
                "CrossGenerationLookahead",
                functools.partial(
                    CrossGenerationLookahead, dispatch=DISPATCH_DIRECT_COORDINATOR
                ),
            ),
        ]
    for active in patches:
        active.start()
    try:
        if (work / "problem").exists():
            shutil.rmtree(work / "problem")
        loop_module.evolve(_problem(work), config)
    finally:
        for active in reversed(patches):
            active.stop()
    shutil.move(str(runs / name), str(destination))
    return destination


def _rows(run_dir: Path, name: str) -> list[dict]:
    path = run_dir / name
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


_TIMING_KEYS = ("elapsed_sec", "_seconds", "wall_clock")


def _without_timings(value: object) -> object:
    """Drop measured durations and wall-clock stamps; every other field stays."""

    if isinstance(value, dict):
        return {
            key: _without_timings(item)
            for key, item in value.items()
            if not any(key.endswith(suffix) for suffix in _TIMING_KEYS)
        }
    if isinstance(value, list):
        return [_without_timings(item) for item in value]
    return value


def _runtime(run_dir: Path) -> dict:
    return json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))["runtime"]


@pytest.mark.parametrize(
    ("mode", "overrides"),
    [("window", {}), ("lookahead", {"async_generation_window": 2})],
)
def test_run_results_match_the_direct_path(tmp_path, mode, overrides):
    work = tmp_path / "work"
    controller_run = _evolve(work, tmp_path / "controller", mode, direct=False, **overrides)
    direct_run = _evolve(work, tmp_path / "direct", mode, direct=True, **overrides)

    report = audit_replay_pair(controller_run, direct_run)
    volatile = ("/0/runtime/controller_telemetry/", "/0/runtime/async_evaluation_window/")
    findings = [
        finding.to_record()
        for finding in report.findings
        if not finding.to_record()["path"].startswith(volatile)
    ]
    assert findings == []
    assert report.digests_match
    assert _rows(controller_run, "archive_events.jsonl") == _rows(
        direct_run, "archive_events.jsonl"
    )
    controller_history = _rows(controller_run, "history.jsonl")
    assert len(controller_history) == 7
    assert _without_timings(controller_history) == _without_timings(
        _rows(direct_run, "history.jsonl")
    )

    runtime = _runtime(controller_run)
    direct_runtime = _runtime(direct_run)
    assert runtime["status"] == direct_runtime["status"] == "completed"
    if mode == "window":
        record, direct_record = (
            runtime["async_evaluation_window"],
            direct_runtime["async_evaluation_window"],
        )
    else:
        record, direct_record = (
            runtime["controller_telemetry"]["cross_generation_lookahead"],
            direct_runtime["controller_telemetry"]["cross_generation_lookahead"],
        )
    assert CONTROLLER_KEY in record and CONTROLLER_KEY not in direct_record
    block = record[CONTROLLER_KEY]
    assert block["controller"]["validation"]["ok"] is True
    _ledger_ok(block["ledger"])
    assert block["ledger"]["dispatched"] == block["controller"]["submitted_count"]
