"""Opt-in warm evaluator worker pool (issue #352).

A cold validator launch starts a fresh interpreter for every evaluation. The
warm pool keeps a few long-lived local *zygote* processes
(:mod:`libreevolve.core.warm_worker_zygote`) that import the interpreter
start-up modules once and ``fork()`` one fresh child per evaluation. The child
runs the same runner script, with the same arguments, working directory,
environment, stdin and rlimits as the cold launch would have used, so the
evaluator reads its result exactly as it does for a cold process.

Isolation between candidates: the zygote never executes candidate or validator
code. Every evaluation is a fresh fork of that pristine process, in its own
session, with stdio redirected to parent-owned capture files, all other
descriptors closed, the environment replaced in full and global random state
reseeded. Module state, ``sys.modules``, cwd, environment and random state die
with the child; anything left in the child's session is killed when it exits.

Crash and hang recovery reuse :class:`~libreevolve.core.worker_pool.WorkerLeaseManager`
(#638). Each warm evaluation is one lease with ``max_attempts_per_item=1``:

* a zygote that dies mid-evaluation is recovered once (``worker_dead``);
* a zygote that stops heartbeating is recovered once when its lease expires
  (``lease_expired``) and is killed together with the evaluation's session.

A recovered evaluation is charged as uncertain and is **not** re-run, so the
number of physical evaluations equals the number of evaluator launches, as on
the cold path. The evaluator's own retry and budget logic above this layer is
unchanged. A candidate that times out is killed by the zygote and reported as
a timeout, exactly like the cold path; that lease completes normally.

The pool declines (``try_run`` returns ``None``) before dispatching anything
when the launch is not one it can reproduce faithfully, for example a Windows
host, a launch wrapper it does not recognise, a ``-c`` command, or its own
dispatch cap is exhausted. The evaluator then launches the process cold. Any
restriction wrapper added to the launch arguments therefore keeps the
evaluation on the cold path rather than being bypassed.

Boundaries, stated plainly:

* POSIX only (needs ``os.fork``). Local processes on one host; this is not a
  security sandbox or a remote worker transport.
* Children share the zygote's interpreter start-up state. Variables that only
  matter at interpreter start-up (``PYTHON*``, ``HOME``, ``LANG``, ``LC_*``)
  are applied by starting the zygote with exactly those values; a request with
  different values recycles an idle zygote. Without ``PYTHONHASHSEED`` all
  children of one zygote share its random hash secret, where cold processes
  each draw a new one.
* Process accounting uses ``wait4`` on the child (exact attribution) instead of
  the cold path's process-wide ``RUSAGE_CHILDREN`` window.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from libreevolve.core.compute_budget import POSIX_RLIMIT_BOOTSTRAP
from libreevolve.core.worker_pool import (
    MAX_WORKERS,
    MAX_WORK_ITEMS,
    STATUS_EVALUATED,
    STATUS_FAILED,
    WorkerLeaseManager,
)

WARM_WORKER_POOL_REPORT_SCHEMA = "libreevolve.warm_worker_pool_report.v1"
ZYGOTE_SCRIPT = Path(__file__).with_name("warm_worker_zygote.py")
DEFAULT_PRELOAD_MODULES: tuple[str, ...] = (
    "json", "math", "io", "inspect", "importlib.util", "sysconfig", "random",
    "builtins", "types", "traceback", "atexit", "threading",
)
STARTUP_ENV_KEYS = frozenset({"HOME", "LANG", "LANGUAGE"})
_HEADER = struct.Struct(">I")
_MAX_FRAME_BYTES = 16 * 1024 * 1024

RECOVERY_ZYGOTE_DIED = "zygote_died"
RECOVERY_ZYGOTE_UNRESPONSIVE = "zygote_unresponsive"
RECOVERY_LEASE_EXPIRED = "lease_expired"
RECOVERY_RESULT_FENCED = "result_fenced"

__all__ = [
    "DEFAULT_PRELOAD_MODULES",
    "WARM_WORKER_POOL_REPORT_SCHEMA",
    "WarmEvaluatorPool",
    "WarmProcessOutcome",
    "WarmWorkerConfig",
    "WarmWorkerUnavailable",
    "parse_warm_launch",
    "startup_env",
    "warm_workers_supported",
]


class WarmWorkerUnavailable(RuntimeError):
    """Raised when a zygote cannot be started."""


def warm_workers_supported() -> bool:
    """True when this host can run the fork-based warm pool."""
    return os.name == "posix" and hasattr(os, "fork")


def startup_env(env: dict[str, str]) -> dict[str, str]:
    """The subset of ``env`` that only takes effect at interpreter start-up."""
    return {
        key: value for key, value in env.items()
        if key.startswith("PYTHON") or key.startswith("LC_") or key in STARTUP_ENV_KEYS
    }


def _startup_key(env: dict[str, str]) -> tuple[tuple[str, str], ...]:
    return tuple(sorted(startup_env(env).items()))


def parse_warm_launch(
    args: list[str], *, python_executable: str | None = None
) -> tuple[list[str], dict[str, int]] | None:
    """Return ``(script argv, rlimits)`` for a launch the pool reproduces.

    Exactly two final launch shapes are accepted:

    * ``[python, script.py, *args]``
    * ``[python, "-c", POSIX_RLIMIT_BOOTSTRAP, limits_json, python, script.py, *args]``

    Anything else returns ``None`` so the caller launches cold.
    """
    python = python_executable or sys.executable
    argv = [str(item) for item in args]
    limits: dict[str, int] = {}
    if len(argv) >= 4 and argv[0] == python and argv[1] == "-c":
        if argv[2] != POSIX_RLIMIT_BOOTSTRAP:
            return None
        try:
            parsed = json.loads(argv[3])
        except ValueError:
            return None
        if not isinstance(parsed, dict) or not set(parsed) <= {"RLIMIT_CPU", "RLIMIT_AS"}:
            return None
        if any(type(value) is not int or value < 0 for value in parsed.values()):
            return None
        limits = dict(parsed)
        argv = argv[4:]
    if len(argv) < 2 or argv[0] != python:
        return None
    script = argv[1]
    if script.startswith("-") or not script.endswith(".py") or not os.path.isfile(script):
        return None
    return argv[1:], limits


@dataclass(frozen=True)
class WarmWorkerConfig:
    """Settings for :class:`WarmEvaluatorPool`. The pool is off unless built."""

    workers: int = 2
    max_tasks_per_worker: int = 1000
    max_worker_rss_bytes: int | None = None
    preload_modules: tuple[str, ...] = DEFAULT_PRELOAD_MODULES
    heartbeat_interval_seconds: float = 0.5
    lease_ttl_seconds: float = 5.0
    kill_grace_seconds: float = 5.0
    startup_timeout_seconds: float = 30.0
    max_dispatches: int = MAX_WORK_ITEMS

    def __post_init__(self) -> None:
        if type(self.workers) is not int or not 1 <= self.workers <= MAX_WORKERS:
            raise ValueError(f"workers must be an int in [1, {MAX_WORKERS}]")
        if type(self.max_tasks_per_worker) is not int or self.max_tasks_per_worker < 1:
            raise ValueError("max_tasks_per_worker must be an int >= 1")
        if self.max_worker_rss_bytes is not None and (
            type(self.max_worker_rss_bytes) is not int or self.max_worker_rss_bytes < 1
        ):
            raise ValueError("max_worker_rss_bytes must be None or an int >= 1")
        modules = tuple(self.preload_modules)
        if any(not isinstance(name, str) or not name.replace(".", "_").isidentifier()
               for name in modules):
            raise ValueError("preload_modules must be dotted module names")
        object.__setattr__(self, "preload_modules", modules)
        for name in ("heartbeat_interval_seconds", "lease_ttl_seconds",
                     "kill_grace_seconds", "startup_timeout_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
                raise ValueError(f"{name} must be a number > 0")
        if self.heartbeat_interval_seconds * 2 > self.lease_ttl_seconds:
            raise ValueError("heartbeat_interval_seconds must be at most half lease_ttl_seconds")
        if type(self.max_dispatches) is not int or not 1 <= self.max_dispatches <= MAX_WORK_ITEMS:
            raise ValueError(f"max_dispatches must be an int in [1, {MAX_WORK_ITEMS}]")

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "WarmWorkerConfig":
        allowed = set(cls.__dataclass_fields__)
        unknown = set(raw) - allowed
        if unknown:
            raise ValueError(f"unknown warm worker settings: {sorted(unknown)}")
        values = dict(raw)
        if "preload_modules" in values:
            values["preload_modules"] = tuple(values["preload_modules"])
        return cls(**values)


@dataclass
class WarmProcessOutcome:
    """What one warm evaluation produced, in cold-launch terms."""

    returncode: int | None
    stdout: bytes
    stderr: bytes
    timed_out: bool = False
    cleanup: dict = field(default_factory=dict)
    rusage: dict | None = None
    worker_id: str = ""
    work_id: str = ""
    recovery: str | None = None


class _FrameReader:
    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.buffer = bytearray()
        self.eof = False

    def read_available(self, timeout: float) -> list[dict]:
        frames = self._frames()
        if frames or self.eof:
            return frames
        ready, _, _ = select.select([self.fd], [], [], max(0.0, timeout))
        if ready:
            try:
                chunk = os.read(self.fd, 65536)
            except (BlockingIOError, InterruptedError):
                chunk = None
            except OSError:
                chunk = b""
            if chunk == b"":
                self.eof = True
            elif chunk:
                self.buffer.extend(chunk)
        return self._frames()

    def _frames(self) -> list[dict]:
        out: list[dict] = []
        while len(self.buffer) >= _HEADER.size:
            (length,) = _HEADER.unpack_from(self.buffer)
            if length > _MAX_FRAME_BYTES:
                self.eof = True
                self.buffer.clear()
                break
            if len(self.buffer) < _HEADER.size + length:
                break
            payload = bytes(self.buffer[_HEADER.size:_HEADER.size + length])
            del self.buffer[:_HEADER.size + length]
            try:
                message = json.loads(payload.decode("utf-8"))
            except ValueError:
                continue
            if isinstance(message, dict):
                out.append(message)
        return out


class _Zygote:
    def __init__(self, worker_id: str, key: tuple[tuple[str, str], ...],
                 config: WarmWorkerConfig, log_dir: Path) -> None:
        self.worker_id = worker_id
        self.key = key
        self.tasks = 0
        self.rss_bytes: int | None = None
        self.log_path = log_dir / f"{worker_id}.stderr.log"
        with open(self.log_path, "wb") as log:
            self.process = subprocess.Popen(
                [sys.executable, str(ZYGOTE_SCRIPT), json.dumps(list(config.preload_modules))],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=log,
                cwd=str(log_dir),
                env=dict(key),
                start_new_session=True,
            )
        assert self.process.stdout is not None and self.process.stdin is not None
        self.reader = _FrameReader(self.process.stdout.fileno())
        self.ready_info: dict = {}
        deadline = time.monotonic() + config.startup_timeout_seconds
        while not self.ready_info:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self.reader.eof:
                self.kill()
                raise WarmWorkerUnavailable(f"warm worker {worker_id} did not start")
            for message in self.reader.read_available(min(remaining, 0.5)):
                if message.get("op") == "ready":
                    self.ready_info = message
                    self.rss_bytes = message.get("rss_bytes")

    @property
    def pid(self) -> int:
        return self.process.pid

    def alive(self) -> bool:
        return self.process.poll() is None and not self.reader.eof

    def send(self, message: dict) -> bool:
        payload = json.dumps(message, sort_keys=True, separators=(",", ":")).encode("utf-8")
        try:
            assert self.process.stdin is not None
            self.process.stdin.write(_HEADER.pack(len(payload)) + payload)
            self.process.stdin.flush()
            return True
        except (BrokenPipeError, OSError, ValueError):
            return False

    def stop(self, timeout: float = 2.0) -> None:
        if self.process.poll() is None:
            self.send({"op": "stop"})
            try:
                self.process.wait(timeout)
            except subprocess.TimeoutExpired:
                self.kill()
        self._close_pipes()

    def kill(self) -> None:
        if self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                self.process.kill()
        try:
            self.process.wait(5.0)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            pass
        self._close_pipes()

    def _close_pipes(self) -> None:
        for stream in (self.process.stdin, self.process.stdout):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass


def _kill_session(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.killpg(pid, signal.SIGKILL)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


class WarmEvaluatorPool:
    """Thread-safe pool of warm zygotes; see the module docstring."""

    def __init__(self, config: WarmWorkerConfig | dict | None = None, *,
                 journal_path: str | Path | None = None) -> None:
        if not warm_workers_supported():
            raise WarmWorkerUnavailable("warm worker pool requires POSIX fork")
        if config is None:
            config = WarmWorkerConfig()
        elif isinstance(config, dict):
            config = WarmWorkerConfig.from_mapping(config)
        elif not isinstance(config, WarmWorkerConfig):
            raise TypeError("config must be a WarmWorkerConfig or mapping")
        self.config = config
        self.manager = WorkerLeaseManager(
            ttl_seconds=config.lease_ttl_seconds,
            max_attempts_per_item=1,
            max_dispatches=config.max_dispatches,
            journal_path=journal_path,
        )
        self._lock = threading.Condition()
        self._idle: list[_Zygote] = []
        self._busy = 0
        self._incarnations = 0
        self._work_counter = 0
        self._closed = False
        self._state_dir = Path(tempfile.mkdtemp(prefix="libreevolve-warm-")).resolve()
        self.zygotes_started = 0
        self.zygotes_recycled = 0
        self.zygote_deaths = 0
        self.declined = 0
        self.timeouts = 0
        self.recoveries: dict[str, int] = {}

    # -------------------------------------------------------------- lifecycle

    def __enter__(self) -> "WarmEvaluatorPool":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            idle, self._idle = self._idle, []
            self._lock.notify_all()
        for zygote in idle:
            zygote.stop()
        shutil.rmtree(self._state_dir, ignore_errors=True)

    def zygote_pids(self) -> list[int]:
        with self._lock:
            return [zygote.pid for zygote in self._idle]

    def report(self) -> dict[str, Any]:
        report = self.manager.report()
        report["warm_pool"] = {
            "schema": WARM_WORKER_POOL_REPORT_SCHEMA,
            "workers": self.config.workers,
            "zygotes_started": self.zygotes_started,
            "zygotes_recycled": self.zygotes_recycled,
            "zygote_deaths": self.zygote_deaths,
            "declined_launches": self.declined,
            "timeouts": self.timeouts,
            "recoveries": dict(self.recoveries),
        }
        return report

    # ------------------------------------------------------------- acquiring

    def _acquire(self, key: tuple[tuple[str, str], ...]) -> _Zygote | None:
        """Take an idle zygote for ``key`` (starting one if needed)."""
        recycle: _Zygote | None = None
        with self._lock:
            while True:
                if self._closed:
                    return None
                for index, zygote in enumerate(self._idle):
                    if zygote.key == key:
                        self._busy += 1
                        return self._idle.pop(index)
                if self._busy + len(self._idle) < self.config.workers:
                    self._busy += 1
                    break
                if self._idle:
                    recycle = self._idle.pop(0)
                    self._busy += 1
                    self.zygotes_recycled += 1
                    break
                self._lock.wait()
        if recycle is not None:
            recycle.stop()
        try:
            return self._start(key)
        except WarmWorkerUnavailable:
            self._release(None)
            return None

    def _start(self, key: tuple[tuple[str, str], ...]) -> _Zygote:
        with self._lock:
            worker_id = f"warm-{self._incarnations}"
            self._incarnations += 1
        zygote = _Zygote(worker_id, key, self.config, self._state_dir)
        with self._lock:
            self.zygotes_started += 1
        return zygote

    def _release(self, zygote: _Zygote | None) -> None:
        retire = None
        with self._lock:
            self._busy -= 1
            if zygote is not None:
                worn = zygote.tasks >= self.config.max_tasks_per_worker or (
                    self.config.max_worker_rss_bytes is not None
                    and zygote.rss_bytes is not None
                    and zygote.rss_bytes > self.config.max_worker_rss_bytes
                )
                if self._closed or worn or not zygote.alive():
                    retire = zygote
                    if worn and not self._closed:
                        self.zygotes_recycled += 1
                else:
                    self._idle.append(zygote)
            self._lock.notify()
        if retire is not None:
            retire.stop()

    # ------------------------------------------------------------------- run

    def try_run(
        self,
        args: list[str],
        *,
        cwd: str | Path,
        env: dict[str, str],
        timeout_sec: float,
        stdin_bytes: bytes | None = None,
    ) -> WarmProcessOutcome | None:
        """Run one launch warm, or return ``None`` (nothing ran) to go cold."""
        parsed = parse_warm_launch(args)
        if parsed is None or self._closed:
            with self._lock:
                self.declined += 1
            return None
        argv, rlimits = parsed
        env = {str(key): str(value) for key, value in env.items()}
        with self._lock:
            if self.manager.physical_dispatches >= self.manager.max_dispatches:
                self.declined += 1
                return None
        zygote = self._acquire(_startup_key(env))
        if zygote is None:
            with self._lock:
                self.declined += 1
            return None
        healthy = False
        try:
            outcome, healthy = self._run_on(zygote, argv, rlimits, cwd, env,
                                            timeout_sec, stdin_bytes)
            return outcome
        finally:
            if not healthy:
                zygote.kill()
            self._release(zygote)

    def _run_on(self, zygote: _Zygote, argv: list[str], rlimits: dict[str, int],
                cwd: str | Path, env: dict[str, str], timeout_sec: float,
                stdin_bytes: bytes | None) -> tuple[WarmProcessOutcome | None, bool]:
        with self._lock:
            work_id = f"warm-eval-{self._work_counter}"
            self._work_counter += 1
            self.manager.add(work_id)
            grant = self.manager.claim(zygote.worker_id)
        if grant is None:  # dispatch cap raced; nothing ran
            with self._lock:
                self.declined += 1
            return None, True
        io_dir = Path(tempfile.mkdtemp(prefix=f"{work_id}-", dir=self._state_dir))
        try:
            return self._dispatch(zygote, grant.work_id, grant.generation, io_dir, argv,
                                  rlimits, cwd, env, timeout_sec, stdin_bytes)
        finally:
            shutil.rmtree(io_dir, ignore_errors=True)

    def _dispatch(self, zygote: _Zygote, work_id: str, generation: int, io_dir: Path,
                  argv: list[str], rlimits: dict[str, int], cwd: str | Path,
                  env: dict[str, str], timeout_sec: float,
                  stdin_bytes: bytes | None) -> tuple[WarmProcessOutcome, bool]:
        stdout_path = io_dir / "stdout"
        stderr_path = io_dir / "stderr"
        stdin_path = None
        if stdin_bytes is not None:
            stdin_path = io_dir / "stdin"
            stdin_path.write_bytes(stdin_bytes)
        request = {
            "op": "run", "work_id": work_id, "generation": generation,
            "argv": argv, "cwd": str(cwd), "env": env, "rlimits": rlimits,
            "stdin_path": None if stdin_path is None else str(stdin_path),
            "stdout_path": str(stdout_path), "stderr_path": str(stderr_path),
            "heartbeat_interval": self.config.heartbeat_interval_seconds,
        }
        child_pid: int | None = None
        kill_sent_at: float | None = None
        deadline = time.monotonic() + float(timeout_sec)

        def outcome(returncode: int | None, *, timed_out: bool = False,
                    cleanup: dict | None = None, rusage: dict | None = None,
                    recovery: str | None = None) -> WarmProcessOutcome:
            def read(path: Path) -> bytes:
                try:
                    return path.read_bytes()
                except OSError:
                    return b""
            return WarmProcessOutcome(
                returncode, read(stdout_path), read(stderr_path), timed_out=timed_out,
                cleanup=dict(cleanup or {}), rusage=rusage, worker_id=zygote.worker_id,
                work_id=work_id, recovery=recovery,
            )

        def recovered(reason: str) -> tuple[WarmProcessOutcome, bool]:
            # Lease recovery is exactly-once inside the manager; the session of
            # the evaluation is killed so nothing outlives the dead zygote.
            if reason in (RECOVERY_ZYGOTE_DIED, RECOVERY_ZYGOTE_UNRESPONSIVE):
                self.manager.revoke_worker(zygote.worker_id)
            with self._lock:
                self.recoveries[reason] = self.recoveries.get(reason, 0) + 1
                self.zygote_deaths += 1
            zygote.kill()
            session_killed = _kill_session(child_pid)
            return outcome(
                None, timed_out=kill_sent_at is not None,
                cleanup={"method": "warm_worker_recovery", "recovery": reason,
                         "pid": child_pid, "session_signalled": session_killed,
                         "worker_id": zygote.worker_id},
                recovery=reason,
            ), False

        if not zygote.send(request):
            return recovered(RECOVERY_ZYGOTE_DIED)
        while True:
            now = time.monotonic()
            if kill_sent_at is None and now >= deadline:
                kill_sent_at = now
                if not zygote.send({"op": "kill", "work_id": work_id,
                                    "generation": generation}):
                    return recovered(RECOVERY_ZYGOTE_DIED)
            if kill_sent_at is not None and now - kill_sent_at > self.config.kill_grace_seconds:
                return recovered(RECOVERY_ZYGOTE_UNRESPONSIVE)
            wait_for = self.config.heartbeat_interval_seconds
            wait_for = min(wait_for, max(0.0, deadline - now)) if kill_sent_at is None else wait_for
            expiry = self.manager.next_expiry_ns()
            if expiry is not None:
                wait_for = min(wait_for, max(0.0, (expiry - time.monotonic_ns()) / 1e9))
            for message in zygote.reader.read_available(max(wait_for, 0.001)):
                op = message.get("op")
                if message.get("work_id") != work_id or message.get("generation") != generation:
                    continue
                if op == "started":
                    child_pid = message.get("pid")
                elif op == "heartbeat":
                    self.manager.heartbeat(work_id, generation, zygote.worker_id)
                elif op == "error":
                    # Fork failed: nothing executed, but the claim was a dispatch.
                    self.manager.complete(work_id, generation, zygote.worker_id,
                                          message.get("message"), status=STATUS_FAILED)
                    return outcome(None, cleanup={"method": "warm_worker_error",
                                                  "message": message.get("message")}), False
                elif op == "exited":
                    zygote.tasks += 1
                    zygote.rss_bytes = message.get("zygote_rss_bytes", zygote.rss_bytes)
                    timed_out = kill_sent_at is not None
                    cleanup: dict = {}
                    if timed_out:
                        with self._lock:
                            self.timeouts += 1
                        cleanup = {"pid": child_pid, "method": "warm_zygote_killpg",
                                   "signal": "SIGKILL", "signalled": bool(message.get("killed"))}
                    cleanup["leftover_session_signalled"] = bool(
                        message.get("leftover_group_signalled"))
                    status = STATUS_EVALUATED
                    decision = self.manager.complete(
                        work_id, generation, zygote.worker_id,
                        message.get("returncode"), status=status,
                    )
                    if not decision.accepted:
                        with self._lock:
                            self.recoveries[RECOVERY_RESULT_FENCED] = (
                                self.recoveries.get(RECOVERY_RESULT_FENCED, 0) + 1)
                        return outcome(None, timed_out=timed_out,
                                       cleanup={**cleanup, "method": "warm_worker_recovery",
                                                "recovery": RECOVERY_RESULT_FENCED,
                                                "fence_reason": decision.reason}), True
                    return outcome(message.get("returncode"), timed_out=timed_out,
                                   cleanup=cleanup, rusage=message.get("rusage")), True
            if zygote.reader.eof or zygote.process.poll() is not None:
                return recovered(RECOVERY_ZYGOTE_DIED)
            self.manager.reap_expired()
            if work_id not in self.manager.active_leases():
                return recovered(RECOVERY_LEASE_EXPIRED)
