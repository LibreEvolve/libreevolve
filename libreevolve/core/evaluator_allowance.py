"""In-process reservations for evaluator work, independent of run artifacts.

Create one ledger at a quiescent budget boundary and share it among workers.
Sample keys must be unique for the lifetime of the ledger and reused for retries.
A caller must settle every granted handle, including failed subprocess launches.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from threading import Lock
from typing import Hashable


def _number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite non-negative number")
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be a finite non-negative number") from exc
    if not math.isfinite(result) or result < 0:
        raise ValueError(f"{name} must be a finite non-negative number")
    return result


def _count(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


@dataclass(frozen=True)
class _Amounts:
    attempts: int
    samples: int
    retries: int
    seconds: Fraction


class EvaluatorAllowance:
    """Atomic reservations against initial usage plus all work settled here.

    Settlement retains actual elapsed time, even if it exceeds the reserved
    timeout; such an overrun blocks further grants until capacity permits.
    Ordered RunBudget accounting must not be added to this ledger a second time.
    """

    def __init__(self, *, max_attempts: int | None, max_samples: int | None,
                 max_retries: int | None, max_seconds: float | None,
                 attempts: int = 0, samples: int = 0, retries: int = 0,
                 seconds: float = 0.0) -> None:
        self._limits = (
            None if max_attempts is None else _count(max_attempts, "max_attempts"),
            None if max_samples is None else _count(max_samples, "max_samples"),
            None if max_retries is None else _count(max_retries, "max_retries"),
            None if max_seconds is None else Fraction.from_float(_number(max_seconds, "max_seconds")),
        )
        self._spent = [
            _count(attempts, "attempts"), _count(samples, "samples"),
            _count(retries, "retries"), Fraction.from_float(_number(seconds, "seconds")),
        ]
        self._reserved: list[int | Fraction] = [0, 0, 0, Fraction(0)]
        self._lock = Lock()
        self._completed_samples: dict[Hashable, bool] = {}
        self._active_samples: dict[Hashable, EvaluatorResourceReservation] = {}

    def reserve(self, sample: Hashable, timeout_sec: float, *,
                configured_sample: bool) -> EvaluatorResourceReservation | None:
        """Reserve one attempt and its timeout, or return None without mutation.

        Set configured_sample for a configured stage. Retries reuse the same
        key; only a successfully started first attempt charges the sample.
        At most one attempt for a sample may be in flight at a time.
        """
        timeout = Fraction.from_float(_number(timeout_sec, "timeout_sec"))
        if not isinstance(configured_sample, bool):
            raise ValueError("configured_sample must be boolean")
        hash(sample)
        with self._lock:
            if sample in self._active_samples:
                return None
            retry = sample in self._completed_samples
            if retry and self._completed_samples[sample] != configured_sample:
                raise ValueError("sample configuration cannot change between attempts")
            amounts = _Amounts(1, int(configured_sample and not retry), int(retry), timeout)
            requested = (amounts.attempts, amounts.samples, amounts.retries, amounts.seconds)
            if any(limit is not None and used + held + want > limit
                   for limit, used, held, want in
                   zip(self._limits, self._spent, self._reserved, requested)):
                return None
            for i, value in enumerate(requested):
                self._reserved[i] += value
            handle = EvaluatorResourceReservation(self, sample, configured_sample, amounts)
            self._active_samples[sample] = handle
            return handle

    def _settle(self, handle: EvaluatorResourceReservation, *, started: bool,
                elapsed_sec: float) -> None:
        if not isinstance(started, bool):
            raise ValueError("started must be boolean")
        elapsed = Fraction.from_float(_number(elapsed_sec, "elapsed_sec"))
        if not started and elapsed != 0:
            raise ValueError("an unstarted attempt cannot consume time")
        with self._lock:
            if self._active_samples.get(handle._sample) is not handle:
                raise RuntimeError("reservation is not active")
            amounts = handle._amounts
            reserved = (amounts.attempts, amounts.samples, amounts.retries, amounts.seconds)
            for i, value in enumerate(reserved):
                self._reserved[i] -= value
            if started:
                for i, value in enumerate((amounts.attempts, amounts.samples,
                                           amounts.retries, elapsed)):
                    self._spent[i] += value
                self._completed_samples[handle._sample] = handle._configured_sample
            del self._active_samples[handle._sample]


class EvaluatorResourceReservation:
    """A single-use handle returned by :meth:`EvaluatorAllowance.reserve`."""

    def __init__(self, ledger: EvaluatorAllowance, sample: Hashable,
                 configured_sample: bool, amounts: _Amounts) -> None:
        self._ledger = ledger
        self._sample = sample
        self._configured_sample = configured_sample
        self._amounts = amounts

    def settle(self, *, started: bool, elapsed_sec: float) -> None:
        """Release unstarted capacity or retain started work and actual time."""
        self._ledger._settle(self, started=started, elapsed_sec=elapsed_sec)
