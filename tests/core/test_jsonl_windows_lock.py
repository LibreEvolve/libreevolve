"""Offline tests for the Windows strict JSONL lock retry loop.

These run on every platform: a fake ``msvcrt`` module stands in for the
Windows CRT, and the clock, sleep and RNG are injected so nothing really
sleeps.
"""

from __future__ import annotations

import errno
import sys
import types
from pathlib import Path

import pytest

import libreevolve.core.jsonl as jsonl_module
from libreevolve.core.jsonl import (
    JsonlLockTimeoutError,
    StrictJsonlError,
    append_strict_jsonl,
    iter_strict_jsonl_objects,
)

LK_UNLCK = 0
LK_LOCK = 1
LK_NBLCK = 2


class FakeMsvcrt(types.ModuleType):
    """Records ``locking`` calls and replays a script of failures."""

    LK_UNLCK = LK_UNLCK
    LK_LOCK = LK_LOCK
    LK_NBLCK = LK_NBLCK

    def __init__(self, failures: list[BaseException] | None = None) -> None:
        super().__init__("msvcrt")
        self.failures = list(failures or [])
        self.calls: list[tuple[int, int, int, int]] = []
        self._handles: dict[int, object] = {}

    def track(self, handle) -> None:
        self._handles[handle.fileno()] = handle

    def locking(self, fd: int, mode: int, nbytes: int) -> None:
        handle = self._handles.get(fd)
        position = handle.tell() if handle is not None else -1
        self.calls.append((fd, mode, nbytes, position))
        if mode == LK_NBLCK and self.failures:
            raise self.failures.pop(0)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self.sleeps.append(seconds)
        self.now += seconds


def _contended(kind: str) -> OSError:
    if kind == "EACCES":
        return PermissionError(errno.EACCES, "Permission denied")
    if kind == "EDEADLK":
        return OSError(errno.EDEADLK, "Resource deadlock avoided")
    return BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")


@pytest.fixture
def lock_handle(tmp_path):
    lock_path = tmp_path / ".history.jsonl.lock"
    with lock_path.open("a+b") as handle:
        handle.write(b"\0")
        handle.flush()
        handle.seek(0, 2)  # leave the cursor away from byte 0
        yield handle, lock_path


@pytest.mark.parametrize("kind", ["EACCES", "EDEADLK", "BlockingIOError"])
def test_windows_lock_succeeds_after_more_than_ten_transient_failures(
    lock_handle, kind
):
    handle, lock_path = lock_handle
    fake = FakeMsvcrt([_contended(kind) for _ in range(12)])
    fake.track(handle)
    clock = FakeClock()

    attempts = jsonl_module._acquire_windows_jsonl_file_lock(
        handle,
        lock_path,
        fake,
        timeout_seconds=60.0,
        clock=clock,
        sleep=clock.sleep,
        rng=lambda: 0.5,
    )

    assert attempts == 13
    assert len(fake.calls) == 13
    assert all(mode == LK_NBLCK for _, mode, _, _ in fake.calls)
    # Every attempt locks the same one-byte range starting at offset 0.
    assert {(fd, nbytes, pos) for fd, _, nbytes, pos in fake.calls} == {
        (handle.fileno(), 1, 0)
    }
    assert len(clock.sleeps) == 12


def test_windows_lock_reraises_unrelated_oserror_immediately(lock_handle):
    handle, lock_path = lock_handle
    unrelated = OSError(errno.EBADF, "Bad file descriptor")
    fake = FakeMsvcrt([unrelated, _contended("EACCES")])
    clock = FakeClock()

    with pytest.raises(OSError) as excinfo:
        jsonl_module._acquire_windows_jsonl_file_lock(
            handle,
            lock_path,
            fake,
            timeout_seconds=60.0,
            clock=clock,
            sleep=clock.sleep,
            rng=lambda: 0.5,
        )

    assert excinfo.value is unrelated
    assert len(fake.calls) == 1
    assert clock.sleeps == []


def test_windows_lock_deadline_raises_typed_timeout_naming_lock_path(lock_handle):
    handle, lock_path = lock_handle
    fake = FakeMsvcrt([_contended("EDEADLK") for _ in range(10_000)])
    clock = FakeClock()

    with pytest.raises(JsonlLockTimeoutError) as excinfo:
        jsonl_module._acquire_windows_jsonl_file_lock(
            handle,
            lock_path,
            fake,
            timeout_seconds=2.0,
            clock=clock,
            sleep=clock.sleep,
            rng=lambda: 1.0,
        )

    error = excinfo.value
    assert isinstance(error, StrictJsonlError)
    assert error.lock_path == lock_path
    assert error.timeout_seconds == 2.0
    assert error.attempts == len(fake.calls)
    assert lock_path.name in str(error)
    assert "Timed out after 2s" in str(error)
    assert isinstance(error.__cause__, OSError)
    # Sleeps are clipped to the remaining budget, so the deadline is not overshot.
    assert clock.now == pytest.approx(1002.0)
    assert sum(clock.sleeps) == pytest.approx(2.0)


def test_windows_lock_sleeps_are_jittered_exponential_and_capped(lock_handle):
    handle, lock_path = lock_handle
    fake = FakeMsvcrt([_contended("EACCES") for _ in range(20)])
    draws = iter([0.0, 1.0] * 10)
    clock = FakeClock()

    jsonl_module._acquire_windows_jsonl_file_lock(
        handle,
        lock_path,
        fake,
        timeout_seconds=60.0,
        clock=clock,
        sleep=clock.sleep,
        rng=lambda: next(draws),
    )

    initial = jsonl_module._WINDOWS_LOCK_INITIAL_SLEEP_SECONDS
    cap = jsonl_module._WINDOWS_LOCK_MAX_SLEEP_SECONDS
    assert len(clock.sleeps) == 20
    for index, slept in enumerate(clock.sleeps, start=1):
        ceiling = min(cap, initial * 2 ** (index - 1))
        assert ceiling / 2 <= slept <= ceiling
        assert 0 < slept <= cap
    # Jitter: alternating RNG draws give distinct sleeps at the same ceiling.
    assert clock.sleeps[-2] == pytest.approx(cap / 2)
    assert clock.sleeps[-1] == pytest.approx(cap)
    # Exponential growth before the cap is reached.
    assert clock.sleeps[2] > clock.sleeps[0]


def test_windows_lock_backoff_clamps_out_of_range_rng():
    cap = jsonl_module._WINDOWS_LOCK_MAX_SLEEP_SECONDS
    assert jsonl_module._windows_lock_backoff_seconds(10_000, lambda: 5.0) == cap
    assert jsonl_module._windows_lock_backoff_seconds(10_000, lambda: -1.0) == cap / 2


def test_windows_lock_timeout_is_configurable_by_environment(monkeypatch):
    monkeypatch.delenv(jsonl_module.JSONL_LOCK_TIMEOUT_ENV, raising=False)
    assert (
        jsonl_module.jsonl_lock_timeout_seconds()
        == jsonl_module.DEFAULT_JSONL_LOCK_TIMEOUT_SECONDS
    )
    monkeypatch.setenv(jsonl_module.JSONL_LOCK_TIMEOUT_ENV, "7.5")
    assert jsonl_module.jsonl_lock_timeout_seconds() == 7.5


@pytest.mark.parametrize("raw", ["0", "-1", "nan", "inf", "soon"])
def test_windows_lock_timeout_rejects_invalid_environment(monkeypatch, raw):
    monkeypatch.setenv(jsonl_module.JSONL_LOCK_TIMEOUT_ENV, raw)
    with pytest.raises(StrictJsonlError, match=jsonl_module.JSONL_LOCK_TIMEOUT_ENV):
        jsonl_module.jsonl_lock_timeout_seconds()


def test_windows_lock_uses_environment_timeout_when_not_given(
    monkeypatch, lock_handle
):
    handle, lock_path = lock_handle
    monkeypatch.setenv(jsonl_module.JSONL_LOCK_TIMEOUT_ENV, "0.5")
    fake = FakeMsvcrt([_contended("EACCES") for _ in range(10_000)])
    clock = FakeClock()

    with pytest.raises(JsonlLockTimeoutError) as excinfo:
        jsonl_module._acquire_windows_jsonl_file_lock(
            handle, lock_path, fake, clock=clock, sleep=clock.sleep, rng=lambda: 0.0
        )

    assert excinfo.value.timeout_seconds == 0.5
    assert clock.now == pytest.approx(1000.5)


@pytest.fixture
def fake_windows(monkeypatch):
    fake = FakeMsvcrt()
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setattr(jsonl_module, "_is_windows_lock_platform", lambda: True)
    return fake


def test_windows_append_locks_with_nblck_and_releases_same_range(
    fake_windows, monkeypatch, tmp_path
):
    real_open = Path.open

    def tracking_open(self, *args, **kwargs):
        handle = real_open(self, *args, **kwargs)
        if self.name.endswith(".lock"):
            fake_windows.track(handle)
        return handle

    monkeypatch.setattr(Path, "open", tracking_open)
    fake_windows.failures = [_contended("EDEADLK"), _contended("EACCES")]
    monkeypatch.setattr(jsonl_module.time, "sleep", lambda _seconds: None)
    path = tmp_path / "history.jsonl"

    append_strict_jsonl(path, {"index": 0})

    assert list(iter_strict_jsonl_objects(path)) == [{"index": 0}]
    modes = [mode for _, mode, _, _ in fake_windows.calls]
    assert modes == [LK_NBLCK, LK_NBLCK, LK_NBLCK, LK_UNLCK]
    assert LK_LOCK not in modes
    fds = {fd for fd, _, _, _ in fake_windows.calls}
    assert len(fds) == 1
    # Lock and unlock target the identical one-byte range at offset 0.
    assert {(nbytes, pos) for _, _, nbytes, pos in fake_windows.calls} == {(1, 0)}


def test_windows_append_wraps_unrelated_lock_error_as_strict_error(
    fake_windows, tmp_path
):
    fake_windows.failures = [OSError(errno.EINVAL, "Invalid argument")]
    path = tmp_path / "history.jsonl"

    with pytest.raises(StrictJsonlError, match="Could not acquire strict JSONL lock") as excinfo:
        append_strict_jsonl(path, {"index": 0})

    assert not isinstance(excinfo.value, JsonlLockTimeoutError)
    assert len(fake_windows.calls) == 1
    assert not path.exists()


def test_windows_append_propagates_timeout_and_closes_handle(
    fake_windows, monkeypatch, tmp_path
):
    monkeypatch.setenv(jsonl_module.JSONL_LOCK_TIMEOUT_ENV, "0.01")
    fake_windows.failures = [_contended("EACCES") for _ in range(10_000)]
    path = tmp_path / "history.jsonl"

    with pytest.raises(JsonlLockTimeoutError) as excinfo:
        append_strict_jsonl(path, {"index": 0})

    assert excinfo.value.lock_path.name == ".history.jsonl.lock"
    # The lock was never acquired, so it must not be released.
    assert all(mode == LK_NBLCK for _, mode, _, _ in fake_windows.calls)
    assert not path.exists()
