"""Warm evaluator zygote: a long-lived local Python process that forks one
fresh child per evaluation.

This file is executed by path (``python warm_worker_zygote.py <preload json>``)
by :mod:`libreevolve.core.warm_worker`. It depends on the standard library
only and never imports :mod:`libreevolve`.

The zygote imports the preload modules once, then waits for requests on its
original stdin. For every ``run`` request it ``fork()``s a child that becomes
the evaluation process: a new session, the requested rlimits, stdio redirected
to parent-owned capture files, every other descriptor closed, the requested
working directory and an environment replaced in full, fresh global random
state, then the requested script executed as ``__main__``. The zygote itself
never executes candidate or validator code, so whatever a child changes
(module state, ``sys.modules``, cwd, environment, temporary files, random
state) dies with that child and cannot reach the next one.

Wire format, both directions: a 4-byte big-endian length followed by that
many bytes of UTF-8 JSON (one object per frame). The protocol descriptors are
moved off fds 0 and 1 at startup and closed in every child, so code running in
a child cannot write protocol frames.

The zygote is single threaded (``fork`` from a threaded process is unsafe), it
detects child exit through ``SIGCHLD`` and a wakeup pipe, and it heartbeats
while a child runs. This is process separation on one host, not a security
sandbox.
"""

from __future__ import annotations

import errno
import json
import os
import select
import signal
import struct
import sys
import time

_HEADER = struct.Struct(">I")
MAX_FRAME_BYTES = 16 * 1024 * 1024


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        try:
            written = os.write(fd, view)
        except InterruptedError:
            continue
        view = view[written:]


def _send(fd: int, message: dict) -> None:
    payload = json.dumps(message, sort_keys=True, separators=(",", ":")).encode("utf-8")
    _write_all(fd, _HEADER.pack(len(payload)) + payload)


class _FrameReader:
    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.buffer = bytearray()
        self.eof = False

    def fill(self) -> None:
        try:
            chunk = os.read(self.fd, 65536)
        except InterruptedError:
            return
        if not chunk:
            self.eof = True
        self.buffer.extend(chunk)

    def frames(self) -> list[dict]:
        out: list[dict] = []
        while len(self.buffer) >= _HEADER.size:
            (length,) = _HEADER.unpack_from(self.buffer)
            if length > MAX_FRAME_BYTES:
                raise ValueError("frame too large")
            if len(self.buffer) < _HEADER.size + length:
                break
            payload = bytes(self.buffer[_HEADER.size:_HEADER.size + length])
            del self.buffer[:_HEADER.size + length]
            message = json.loads(payload.decode("utf-8"))
            if not isinstance(message, dict):
                raise ValueError("frame is not a JSON object")
            out.append(message)
        return out


def _rss_bytes() -> int | None:
    try:
        import resource
    except ImportError:  # pragma: no cover - POSIX only module
        return None
    scale = 1 if sys.platform == "darwin" else 1024
    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * scale


def _apply_rlimits(limits: dict) -> None:
    # Same tightening rule as compute_budget.POSIX_RLIMIT_BOOTSTRAP.
    import resource

    for name, value in sorted(limits.items()):
        which = getattr(resource, name)
        soft, hard = resource.getrlimit(which)
        v = int(value)
        if hard != resource.RLIM_INFINITY and hard < v:
            v = hard
        h = v + 1 if name == "RLIMIT_CPU" else v
        if hard != resource.RLIM_INFINITY and hard < h:
            h = hard
        resource.setrlimit(which, (v, h))
    # Same core-dump suppression as the cold bootstrap (#645): a forked
    # validator that is CPU or memory limited never writes a core file.
    if limits and hasattr(resource, "RLIMIT_CORE"):
        try:
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        except (OSError, ValueError):
            pass


def _set_parent_death_signal() -> None:
    if not sys.platform.startswith("linux"):
        return
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        PR_SET_PDEATHSIG = 1
        libc.prctl(PR_SET_PDEATHSIG, int(signal.SIGKILL), 0, 0, 0)
    except Exception:
        pass


def _exit_code(exc: SystemExit) -> int:
    code = exc.code
    if code is None:
        return 0
    if isinstance(code, bool):
        return int(code)
    if isinstance(code, int):
        return code & 0xFF
    try:
        sys.stderr.write(f"{code}\n")
    except Exception:
        pass
    return 1


def _run_child(request: dict, base_path: list[str], protocol_fds: tuple[int, ...],
               startup_environ: dict[str, str]) -> None:
    """Become the evaluation process. Never returns."""
    code = 1
    try:
        signal.set_wakeup_fd(-1)
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        for fd in protocol_fds:
            try:
                os.close(fd)
            except OSError:
                pass
        os.setsid()
        _set_parent_death_signal()
        if request.get("rlimits"):
            _apply_rlimits(request["rlimits"])
        stdin_path = request.get("stdin_path") or os.devnull
        in_fd = os.open(stdin_path, os.O_RDONLY)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        out_fd = os.open(request["stdout_path"], flags, 0o600)
        err_fd = os.open(request["stderr_path"], flags, 0o600)
        for source, target in ((in_fd, 0), (out_fd, 1), (err_fd, 2)):
            os.dup2(source, target)
        try:
            max_fd = os.sysconf("SC_OPEN_MAX")
        except (AttributeError, ValueError, OSError):
            max_fd = 4096
        os.closerange(3, max(3, int(max_fd)))
        os.chdir(request["cwd"])
        # The zygote was started with exactly the request's start-up variables,
        # so anything else in its start-up environment was added by the
        # interpreter itself (PEP 538 locale coercion) and a cold process
        # would carry it too.
        environ = {key: value for key, value in startup_environ.items()
                   if key not in request["env"]}
        environ.update(request["env"])
        os.environ.clear()
        os.environ.update(environ)
        if "tempfile" in sys.modules:
            sys.modules["tempfile"].tempdir = None
        import random

        random.seed()
        numpy = sys.modules.get("numpy")
        if numpy is not None:
            try:
                numpy.random.seed()
            except Exception:
                pass
        argv = [str(item) for item in request["argv"]]
        script = os.path.abspath(argv[0])
        sys.argv = argv
        # CPython computes sys.path[0] from the realpath of the script.
        sys.path[:] = [os.path.dirname(os.path.realpath(script)), *base_path]
        import builtins
        import types

        main = types.ModuleType("__main__")
        main.__file__ = script
        main.__builtins__ = builtins
        main.__spec__ = None
        main.__loader__ = None
        sys.modules["__main__"] = main
        with open(script, "rb") as handle:
            source = handle.read()
        compiled = compile(source, script, "exec", dont_inherit=True)
        del request, source
        try:
            exec(compiled, main.__dict__)
            code = 0
        except SystemExit as exc:
            code = _exit_code(exc)
        except BaseException as exc:  # mirror the interpreter's top level
            import traceback

            tb = exc.__traceback__.tb_next if exc.__traceback__ is not None else None
            traceback.print_exception(type(exc), exc, tb)
            code = 1
        import threading

        for thread in threading.enumerate():
            if thread is not threading.main_thread() and not thread.daemon:
                thread.join()
        import atexit

        try:
            atexit._run_exitfuncs()
        except BaseException:
            pass
    except BaseException as exc:  # setup failure inside the child
        try:
            os.write(2, f"libreevolve warm worker child setup failed: {type(exc).__name__}: {exc}\n".encode())
        except Exception:
            pass
        code = 127
    finally:
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except BaseException:
                pass
        os._exit(code)


def _kill_group(pid: int) -> bool:
    try:
        os.killpg(pid, signal.SIGKILL)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def main(argv: list[str]) -> int:
    preload = json.loads(argv[1]) if len(argv) > 1 else []
    startup_environ = dict(os.environ)
    # Move the protocol off fds 0/1 so nothing printed by imported modules can
    # corrupt it, then point 0/1 at /dev/null.
    proto_in = os.dup(0)
    proto_out = os.dup(1)
    null = os.open(os.devnull, os.O_RDWR)
    os.dup2(null, 0)
    os.dup2(null, 1)
    os.close(null)
    here = os.path.normcase(os.path.realpath(os.path.dirname(os.path.abspath(__file__))))
    base_path = [
        entry for entry in sys.path
        if entry and os.path.normcase(os.path.realpath(os.path.abspath(entry))) != here
    ]
    sys.path[:] = base_path
    loaded: list[str] = []
    failed: dict[str, str] = {}
    for name in preload:
        try:
            __import__(str(name))
            loaded.append(str(name))
        except Exception as exc:
            failed[str(name)] = f"{type(exc).__name__}: {exc}"[:200]
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)
    signal.set_wakeup_fd(wake_w)
    signal.signal(signal.SIGCHLD, lambda signum, frame: None)
    protocol_fds = (proto_in, proto_out, wake_r, wake_w)
    reader = _FrameReader(proto_in)
    _send(proto_out, {"op": "ready", "pid": os.getpid(), "preloaded": loaded,
                      "preload_failed": failed, "rss_bytes": _rss_bytes()})
    child: dict | None = None
    while True:
        timeout = None
        if child is not None:
            timeout = max(0.0, child["next_beat"] - time.monotonic())
        try:
            ready, _, _ = select.select([proto_in, wake_r], [], [], timeout)
        except InterruptedError:
            ready = []
        if wake_r in ready:
            try:
                while os.read(wake_r, 4096):
                    pass
            except (BlockingIOError, InterruptedError):
                pass
        if proto_in in ready:
            reader.fill()
            for message in reader.frames():
                op = message.get("op")
                if op == "stop":
                    if child is not None:
                        _kill_group(child["pid"])
                    return 0
                if op == "run" and child is None:
                    try:
                        pid = os.fork()
                    except OSError as exc:
                        _send(proto_out, {"op": "error", "work_id": message.get("work_id"),
                                          "generation": message.get("generation"),
                                          "message": f"fork failed: {exc}"})
                        continue
                    if pid == 0:
                        _run_child(message, base_path, protocol_fds, startup_environ)
                    interval = float(message.get("heartbeat_interval", 0.5))
                    child = {"pid": pid, "work_id": message["work_id"],
                             "generation": message["generation"], "killed": False,
                             "interval": interval, "next_beat": time.monotonic() + interval}
                    _send(proto_out, {"op": "started", "work_id": child["work_id"],
                                      "generation": child["generation"], "pid": pid})
                elif op == "kill" and child is not None and (
                    message.get("work_id") == child["work_id"]
                    and message.get("generation") == child["generation"]
                ):
                    child["killed"] = _kill_group(child["pid"]) or child["killed"]
            if reader.eof:
                if child is not None:
                    _kill_group(child["pid"])
                return 0
        if child is not None:
            leftovers = False
            exited = False
            if hasattr(os, "waitid") and hasattr(os, "WNOWAIT"):
                # Observe the exit without reaping, so the session id cannot be
                # reused while leftover descendants are killed.
                try:
                    exited = os.waitid(os.P_PID, child["pid"],
                                       os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
                except ChildProcessError:
                    exited = True
                except InterruptedError:
                    exited = False
                if exited:
                    leftovers = _kill_group(child["pid"])
            try:
                pid, status, usage = os.wait4(child["pid"], 0 if exited else os.WNOHANG)
            except ChildProcessError:
                pid, status, usage = child["pid"], 0, None
            except OSError as exc:  # pragma: no cover - defensive
                if exc.errno != errno.EINTR:
                    raise
                pid = 0
            if pid:
                # Kill anything the evaluation left behind in its session.
                leftovers = _kill_group(child["pid"]) or leftovers
                scale = 1 if sys.platform == "darwin" else 1024
                _send(proto_out, {
                    "op": "exited", "work_id": child["work_id"],
                    "generation": child["generation"],
                    "returncode": os.waitstatus_to_exitcode(status) if usage is not None else None,
                    "killed": child["killed"],
                    "leftover_group_signalled": leftovers,
                    "rusage": None if usage is None else {
                        "cpu_user_sec": float(usage.ru_utime),
                        "cpu_system_sec": float(usage.ru_stime),
                        "peak_memory_bytes": int(usage.ru_maxrss) * scale,
                    },
                    "zygote_rss_bytes": _rss_bytes(),
                })
                child = None
            elif time.monotonic() >= child["next_beat"]:
                _send(proto_out, {"op": "heartbeat", "work_id": child["work_id"],
                                  "generation": child["generation"]})
                child["next_beat"] = time.monotonic() + child["interval"]


if __name__ == "__main__":
    sys.exit(main(sys.argv))
