"""Evaluate an explicitly supplied training curve in bounded local processes.

This is process isolation for deadlines, not a security sandbox. The caller is
responsible for choosing training sizes and keeping held-out evidence separate.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import math
import multiprocessing
from numbers import Real
import time
from typing import Any


@dataclass(frozen=True)
class SizeOutcome:
    size: int
    valid: bool
    ratio: float | None = None
    error: str | None = None


@dataclass(frozen=True)
class SweepResult:
    valid: bool
    outcomes: tuple[SizeOutcome, ...]
    min_valid_size: int | None
    max_valid_size: int | None
    worst_case_ratio: float | None
    size_pass_fraction: float


def _evaluate(send: Any, evaluator: Callable, candidate: Any, size: int) -> None:
    try:
        result = evaluator(candidate, size)
        if not isinstance(result, (tuple, list)) or len(result) != 2:
            send.send((False, None, 'invalid_result'))
        else:
            valid, ratio = result
            if (type(valid) is not bool or isinstance(ratio, bool)
                    or not isinstance(ratio, Real) or not math.isfinite(ratio)
                    or ratio < 0):
                send.send((False, None, 'invalid_result'))
            elif not valid:
                send.send((False, None, None))
            else:
                send.send((True, float(ratio), None))
    except BaseException:
        send.send((False, None, 'exception'))
    finally:
        send.close()


def _run_size(candidate: Any, size: int, evaluator: Callable, timeout: float) -> SizeOutcome:
    # Spawn avoids inheriting unrelated process state and supports concurrent calls.
    # Its inputs must be pickleable; startup failures are unsuccessful outcomes.
    context = multiprocessing.get_context('spawn')
    receive, send = context.Pipe(duplex=False)
    process = context.Process(target=_evaluate, args=(send, evaluator, candidate, size))
    started = False
    deadline = time.monotonic() + timeout
    try:
        try:
            process.start()
            started = True
        except Exception:
            return SizeOutcome(size, False, error='exception')
        send.close()
        remaining = max(0.0, deadline - time.monotonic())
        if not receive.poll(remaining):
            return SizeOutcome(size, False, error='timeout')
        try:
            valid, ratio, error = receive.recv()
        except (EOFError, OSError):
            return SizeOutcome(size, False, error='exception')
        if time.monotonic() > deadline:
            return SizeOutcome(size, False, error='timeout')
        return SizeOutcome(size, valid, ratio, error)
    finally:
        receive.close()
        send.close()
        if started:
            process.join(timeout=max(0.0, deadline - time.monotonic()))
            if process.is_alive():
                process.terminate()
                process.join(timeout=0.2)
                if process.is_alive():
                    process.kill()
                    process.join()
            process.close()


def evaluate_parametric_sweep(
    candidate: Any,
    sizes: Sequence[int],
    evaluator_fn: Callable[[Any, int], tuple[bool, float]],
    per_size_timeout_sec: float = 10.0,
) -> SweepResult:
    """Evaluate each unique positive training size, in order.

    ``evaluator_fn(candidate, size)`` returns ``(valid, ratio)``. A ratio is
    a finite nonnegative number; larger ratios are considered worse. The
    callable and candidate must be pickleable under multiprocessing spawn.
    Each size runs in a fresh process; mutations there do not update the caller.
    Exceptions, invalid returns, process failures and deadlines fail that size.
    Successful-size extrema and worst ratio are None when no sizes succeed.
    """
    if (not isinstance(sizes, Sequence) or isinstance(sizes, (str, bytes))
            or not sizes or any(type(n) is not int or n <= 0 for n in sizes)
            or len(set(sizes)) != len(sizes)):
        raise ValueError('sizes must be a nonempty sequence of unique positive integers')
    if (isinstance(per_size_timeout_sec, bool) or not isinstance(per_size_timeout_sec, Real)
            or not math.isfinite(per_size_timeout_sec) or per_size_timeout_sec <= 0):
        raise ValueError('per_size_timeout_sec must be finite and positive')
    if not callable(evaluator_fn):
        raise ValueError('evaluator_fn must be callable')
    outcomes = tuple(_run_size(candidate, n, evaluator_fn, float(per_size_timeout_sec)) for n in sizes)
    successes = [outcome for outcome in outcomes if outcome.valid]
    return SweepResult(
        valid=len(successes) == len(outcomes),
        outcomes=outcomes,
        min_valid_size=min((o.size for o in successes), default=None),
        max_valid_size=max((o.size for o in successes), default=None),
        worst_case_ratio=max((o.ratio for o in successes if o.ratio is not None), default=None),
        size_pass_fraction=len(successes) / len(outcomes),
    )
