"""Blocking access to the standalone async sampler on a private loop thread.

Each worker receives a sampler from ``sampler_factory``. The controller asks
the caller for requests as capacity opens and releases outcomes in order.
The owner must close the dispatcher (or use it as a context manager). Running
backend calls cannot be interrupted; cancellation waits for them to return.
Backend report reads fail during shutdown; other readers wait for the final
report. Loop callbacks read telemetry directly. Neither loop callbacks nor
backends may synchronously submit work to or close their own dispatcher.
Workers start with an empty context and do not forward caller ContextVars.
Ordinary history metadata errors produce failed outcomes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterable, Iterator, Mapping
from concurrent.futures import Future
from contextlib import closing, contextmanager
from contextvars import Context
from copy import deepcopy
from dataclasses import dataclass
from queue import SimpleQueue
import threading
from typing import Any, TypeVar

from libreevolve.core.async_sampler import (
    MAX_ASYNC_LLM_SAMPLER_WORKERS,
    AsyncLLMSamplerController,
    SamplerOutcome,
    SamplerRequest,
    _PullResult,
    _batch_requests,
    _in_sampler_backend,
    _next_request,
)

_T = TypeVar("_T")


@dataclass(frozen=True)
class _Raised:
    error: BaseException


class ControllerSamplerDispatcher:
    """A synchronous owner for one async sampler controller and its workers."""

    def __init__(
        self,
        sampler_factory: Callable[[], object],
        *,
        worker_count: int,
        queue_capacity: int,
        max_backlog: int | None = None,
        max_calls_by_role: Mapping[str, int] | None = None,
        telemetry_limit: int = 200,
    ) -> None:
        if not callable(sampler_factory):
            raise ValueError("sampler_factory must be callable")
        if (isinstance(worker_count, bool) or not isinstance(worker_count, int)
                or not 1 <= worker_count <= MAX_ASYNC_LLM_SAMPLER_WORKERS):
            raise ValueError("worker_count is outside the supported range")
        self._controller = AsyncLLMSamplerController(
            [sampler_factory() for _ in range(worker_count)],
            queue_capacity=queue_capacity,
            max_backlog=max_backlog,
            max_calls_by_role=max_calls_by_role,
            telemetry_limit=telemetry_limit,
        )
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._state_lock = threading.RLock()
        self._batch_lock = threading.Lock()
        self._pending_request: asyncio.Future[_PullResult] | None = None
        self._close_lock = threading.RLock()
        self._entered = False
        self._closed = False
        self._final_report: dict[str, Any] | None = None
        self._close_error: BaseException | None = None

    @staticmethod
    def _run_loop(loop: asyncio.AbstractEventLoop, ready: Future[None]) -> None:
        try:
            asyncio.set_event_loop(loop)
            loop.call_soon(ready.set_result, None)
            loop.run_forever()
            if not ready.done():
                raise RuntimeError("sampler loop stopped during startup")
        except BaseException as exc:
            if ready.done():
                raise
            ready.set_exception(exc)
        finally:
            loop.close()

    def _post(
        self, factory: Callable[[], Coroutine[Any, Any, _T]], *, during_shutdown: bool = False
    ) -> Future[_T | _Raised]:
        assert self._loop is not None

        async def guarded() -> _T | _Raised:
            try:
                return await factory()
            except BaseException as exc:  # noqa: BLE001 - propagated on calling thread
                return _Raised(exc)

        # Shutdown must not stop the loop between checking and posting.
        # Release the lock before waiting so close can cancel pending work.
        with self._state_lock:
            if self._closed and not during_shutdown:
                raise RuntimeError("sampler dispatcher is closed")
            return asyncio.run_coroutine_threadsafe(guarded(), self._loop)

    def _call(
        self, factory: Callable[[], Coroutine[Any, Any, _T]], *, during_shutdown: bool = False
    ) -> _T:
        future = self._post(factory, during_shutdown=during_shutdown)
        return self._result(future)

    @staticmethod
    def _result(future: Future[_T | _Raised]) -> _T:
        try:
            result = future.result()
        except BaseException:
            future.cancel()
            raise
        if isinstance(result, _Raised):
            raise result.error
        return result

    def start(self) -> None:
        with self._state_lock:
            self._start()

    def _start(self) -> None:
        if self._closed:
            raise RuntimeError("sampler dispatcher is closed")
        if self._entered:
            return
        loop = asyncio.new_event_loop()
        ready: Future[None] = Future()
        running = False
        thread = threading.Thread(target=self._run_loop, args=(loop, ready),
                                  name="libreevolve-async-sampler-dispatch", daemon=True)
        self._loop, self._thread = loop, thread
        try:
            thread.start()
            ready.result()
            running = True
            # run_coroutine_threadsafe captures its caller's context. Workers
            # outlive that caller and copy their context into every to_thread.
            Context().run(self._call, self._controller.__aenter__)
            self._entered = True
        except BaseException:
            self._closed = True
            if running:
                try:
                    self._call(
                        lambda: self._controller.aclose(cancel_pending=True), during_shutdown=True
                    )
                except BaseException:  # noqa: BLE001 - preserve startup error
                    pass
                try:
                    self._stop_loop()
                except BaseException:  # noqa: BLE001 - preserve startup error
                    pass
            elif thread.ident is None:
                loop.close()
            else:
                # A caller interrupt may also have ended the wait early.
                if not ready.done() or ready.exception() is None:
                    try:
                        loop.call_soon_threadsafe(loop.stop)
                    except RuntimeError:
                        pass  # already closed
                thread.join()
            raise

    def _check_blocking_call(self) -> None:
        if threading.current_thread() is self._thread or _in_sampler_backend.get() is self._controller:
            raise RuntimeError("a sampler cannot block on its own dispatcher")

    @contextmanager
    def _operation(self) -> Iterator[None]:
        self._check_blocking_call()
        self.start()
        try:
            yield
        except BaseException:
            try:
                self.close(cancel_pending=True)
            except BaseException:  # noqa: BLE001 - preserve initiating error
                pass
            raise

    def sample_all(self, requests: Iterable[SamplerRequest]) -> list[SamplerOutcome]:
        """Pull requests on the caller thread as queue and backlog space opens.

        Use finite inputs. The ordered result list retains all requests.
        If iteration or submission fails, the controller cancels queued work
        and shutdown waits for running calls. Overlapping batches are rejected.
        Concurrent close drains accepted requests. The caller checks for
        exhaustion and raises RuntimeError if another request was rejected.
        """
        # The controller has one ordered result stream shared by all collectors.
        if not self._batch_lock.acquire(blocking=False):
            raise RuntimeError("a sampler batch is already active")
        try:
            with self._operation(), closing(_batch_requests(requests)) as iterator:
                return self._run_batch(iterator)
        finally:
            self._batch_lock.release()

    def _run_batch(self, iterator: Iterator[SamplerRequest | BaseException]) -> list[SamplerOutcome]:
        # A single outstanding demand lets the caller run arbitrary
        # iterator code without blocking the loop or its shutdown.
        demand: SimpleQueue[bool] = SimpleQueue()

        async def pull() -> _PullResult:
            self._pending_request = asyncio.get_running_loop().create_future()
            demand.put(True)
            try:
                return await self._pending_request
            finally:
                self._pending_request = None

        batch = self._post(lambda: self._controller._sample_all(pull, dispatcher_owned=True))
        batch.add_done_callback(lambda _: demand.put(False))
        pulled = 0
        request: _PullResult = None
        try:
            while demand.get():
                request = _next_request(iterator)
                if isinstance(request, SamplerRequest):
                    pulled += 1
                with self._state_lock:
                    if self._closed:
                        break
                    assert self._loop is not None
                    self._loop.call_soon_threadsafe(self._deliver_request, request)
        except BaseException:
            batch.cancel()
            raise
        outcomes = self._result(batch)
        # Shutdown can interrupt a pull or a capacity wait. Check for one
        # rejected item on the caller thread only, after accepted work drains.
        if pulled == len(outcomes) and not isinstance(request, BaseException):
            request = next(iterator, None)
        if isinstance(request, BaseException):
            raise request
        if request is not None:
            raise RuntimeError("sampler dispatcher is closed")
        return outcomes

    def _deliver_request(self, request: _PullResult) -> None:
        # Only the private loop touches the pending future.
        if self._pending_request is not None and not self._pending_request.done():
            self._pending_request.set_result(request)

    def record_reward(self, task_id: str, reward: float) -> dict | None:
        """Route a reward to the worker that produced a merged task."""
        with self._operation():
            return self._call(lambda: self._controller.record_reward(task_id, reward))

    def close(self, *, cancel_pending: bool = False) -> dict[str, Any]:
        """Drain or cancel queued work, then stop and join the private loop."""
        self._check_blocking_call()
        with self._close_lock:
            return self._close(cancel_pending=cancel_pending)

    def _close(self, *, cancel_pending: bool) -> dict[str, Any]:
        with self._state_lock:
            if self._closed:
                if self._close_error is not None:
                    raise self._close_error
                return self.controller_report()
            self._start()
            self._closed = True

        async def drain() -> dict[str, Any]:
            # Finish collecting accepted work even if next() is still blocked.
            # The caller rejects any further item when the iterator resumes.
            self._deliver_request(None)
            return await self._controller.aclose(cancel_pending=cancel_pending)

        try:
            self._final_report = self._call(drain, during_shutdown=True)
        except BaseException as exc:
            self._close_error = exc
            try:
                self._stop_loop()
            except BaseException:  # noqa: BLE001 - preserve close error
                pass
            raise
        try:
            self._stop_loop()
        except BaseException as exc:
            self._close_error = exc
            raise
        return self.controller_report()

    def _stop_loop(self) -> None:
        assert self._loop is not None and self._thread is not None
        loop = self._loop

        async def shutdown() -> None:
            tasks = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await loop.shutdown_asyncgens()
            await loop.shutdown_default_executor()

        try:
            self._call(shutdown, during_shutdown=True)
        finally:
            loop.call_soon_threadsafe(loop.stop)
            self._thread.join()

    def controller_report(self) -> dict[str, Any]:
        """Return an independent copy of controller telemetry, including terminal validation after close."""
        if threading.current_thread() is self._thread:
            return self._controller.snapshot()
        if _in_sampler_backend.get() is self._controller:
            # Never wait for shutdown from a backend that shutdown must join.
            # _call checks closure and posts the snapshot under the state lock.
            return self._call(self._snapshot)
        with self._close_lock:
            return self._report()

    async def _snapshot(self) -> dict[str, Any]:
        return self._controller.snapshot()

    def _report(self) -> dict[str, Any]:
        if self._final_report is not None:
            return deepcopy(self._final_report)
        if self._entered and not self._closed:
            return self._call(self._snapshot)
        return self._controller.snapshot()

    def __enter__(self) -> ControllerSamplerDispatcher:
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if exc_type is None:
            self.close()
        else:
            try:
                self.close(cancel_pending=True)
            except BaseException:  # noqa: BLE001 - preserve body exception
                pass
