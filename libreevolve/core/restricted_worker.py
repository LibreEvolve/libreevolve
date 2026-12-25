"""Dedicated restricted, no-network, resource-bounded candidate workers.

:func:`launch_restricted` runs any argv, and :func:`launch_restricted_python`
runs a Python script, in a fresh local child process with every restriction
this host supports:

* **No network.** On Linux the child calls
  ``unshare(CLONE_NEWUSER | CLONE_NEWNET)`` before running the candidate, so
  it lands in an empty network namespace whose loopback is down. That needs
  only an unprivileged user namespace; no setuid helper and no uid map. Python
  targets also get an in-process socket guard as defence in depth. That guard
  is bypassable by native code and is never counted as network isolation.
* **Resource bounds.** On POSIX, ``setrlimit`` for CPU time, open files, file
  size and (when configured) processes, plus address space on Linux. On
  Windows, a kill-on-close Job Object with per-process CPU-time, memory and
  active-process limits. The parent enforces the output cap and wall timeout
  on every platform.
* **A scrubbed environment.** Only allowlisted variables survive, and any name
  or value that looks like a credential is dropped even when allowlisted.
* **A private temporary directory.** It is the default working directory and
  the ``HOME``/``TMPDIR``/``TEMP``/``TMP`` of the child, and it is removed
  afterwards.

Every launch returns a ``libreevolve.restricted_worker_isolation.v1`` record
that names each layer and its status on this launch: ``active``,
``unavailable``, ``not_applicable`` or ``not_configured``. The child reports
the layers it applied over a private status pipe, so the record states what
was actually applied, not what was requested.

This is **not** a full security sandbox. There is no seccomp filter (the
standard library has no binding, so none is attempted), no filesystem
namespace, and no protection against kernel or native-code escapes. The
candidate can still read every file the invoking user can read. Use the
digest-pinned ``oci_container_v1`` environment when you need stronger
isolation. A limit that crosses gives a typed reason from
:data:`RESTRICTED_WORKER_FAILURE_REASONS`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import functools
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from libreevolve.core.redaction import redact_sensitive_text

RESTRICTED_WORKER_ISOLATION_SCHEMA = "libreevolve.restricted_worker_isolation.v1"
RESTRICTED_WORKER_RESULT_SCHEMA = "libreevolve.restricted_worker_result.v1"

LAYER_ACTIVE = "active"
LAYER_UNAVAILABLE = "unavailable"
LAYER_NOT_APPLICABLE = "not_applicable"
LAYER_NOT_CONFIGURED = "not_configured"
LAYER_UNKNOWN = "unknown"
LAYER_STATUSES = frozenset(
    {LAYER_ACTIVE, LAYER_UNAVAILABLE, LAYER_NOT_APPLICABLE, LAYER_NOT_CONFIGURED, LAYER_UNKNOWN}
)

# Every layer the isolation record names, in a fixed order.
ISOLATION_LAYERS: tuple[str, ...] = (
    "network_namespace",
    "seccomp_filter",
    "python_socket_guard",
    "rlimit_cpu",
    "rlimit_address_space",
    "rlimit_open_files",
    "rlimit_processes",
    "rlimit_file_size",
    "windows_job_object",
    "output_cap",
    "wall_timeout",
    "environment_scrub",
    "private_tmpdir",
)

RESTRICTED_WORKER_FAILURE_REASONS = frozenset(
    {
        "restricted_worker_cpu_time_exceeded",
        "restricted_worker_memory_exceeded",
        "restricted_worker_output_exceeded",
        "restricted_worker_file_size_exceeded",
        "restricted_worker_open_files_exceeded",
        "restricted_worker_process_limit_exceeded",
        "restricted_worker_network_denied",
        "restricted_worker_network_isolation_unavailable",
        "restricted_worker_wall_timeout",
        "restricted_worker_spawn_error",
        "restricted_worker_nonzero_exit",
    }
)

NETWORK_DENY = "deny"
NETWORK_ALLOW = "allow"
NETWORK_POLICIES = (NETWORK_DENY, NETWORK_ALLOW)

DEFAULT_CPU_SECONDS = 60
DEFAULT_MEMORY_BYTES = 2 * 1024**3
DEFAULT_MAX_OPEN_FILES = 256
DEFAULT_MAX_FILE_BYTES = 256 * 1024**2
DEFAULT_MAX_OUTPUT_BYTES = 8 * 1024**2
DEFAULT_WALL_TIMEOUT_SEC = 120.0

_MAX_CPU_SECONDS = 7 * 24 * 3600
_MAX_PROCESSES = 65536
_MAX_OPEN_FILES = 1 << 20
_MIN_MEMORY_BYTES = 16 * 1024**2
_MIN_OPEN_FILES = 8

# Exit status the child uses when it refuses to start the candidate because a
# required isolation layer is missing. The status pipe says why.
_SETUP_REFUSED_EXIT = 125
_EXEC_FAILED_EXIT = 127
_LIMIT_EXIT = 3
_KILL_WAIT_SEC = 5.0
_READ_CHUNK = 65536
_MARKER_RE = re.compile(r"@@LIBREEVOLVE_RESTRICTED_WORKER:([a-z_]+)@@")
_MARKER_REASONS = {
    "memory_exceeded": "restricted_worker_memory_exceeded",
    "open_files_exceeded": "restricted_worker_open_files_exceeded",
    "process_limit_exceeded": "restricted_worker_process_limit_exceeded",
    "file_size_exceeded": "restricted_worker_file_size_exceeded",
    "network_denied": "restricted_worker_network_denied",
}

# Variables a child may need to start at all. Anything else must be
# allowlisted by the caller. Names compare case-insensitively on Windows.
BASE_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "LANG",
    "LANGUAGE",
    "LC_ALL",
    "LC_CTYPE",
    "LC_NUMERIC",
    "LC_MESSAGES",
    "TZ",
    "TERM",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
)
_CREDENTIAL_NAME_RE = re.compile(
    r"(?i)(key|token|secret|passw|pwd|credential|auth|cookie|session|private|"
    r"cert|bearer|oauth|signature|ssh|gpg|aws_|azure_|gcp_|google_application)"
)
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")


class RestrictedWorkerConfigError(ValueError):
    """Raised for an invalid restricted-worker policy."""


def _optional_int(name: str, value: object, *, minimum: int, maximum: int) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise RestrictedWorkerConfigError(f"{name} must be an integer or None")
    if not minimum <= value <= maximum:
        raise RestrictedWorkerConfigError(f"{name} must be between {minimum} and {maximum}")
    return value


@dataclass(frozen=True)
class RestrictedWorkerLimits:
    """Per-launch resource bounds. ``None`` leaves a bound unconfigured."""

    cpu_seconds: int | None = DEFAULT_CPU_SECONDS
    memory_bytes: int | None = DEFAULT_MEMORY_BYTES
    max_open_files: int | None = DEFAULT_MAX_OPEN_FILES
    # RLIMIT_NPROC counts processes per real uid. Inside the private user
    # namespace it counts only the worker's own processes; without one it
    # counts every process the user owns, so it is off by default.
    max_processes: int | None = None
    max_file_bytes: int | None = DEFAULT_MAX_FILE_BYTES
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    wall_timeout_sec: float = DEFAULT_WALL_TIMEOUT_SEC

    def __post_init__(self) -> None:
        _optional_int("cpu_seconds", self.cpu_seconds, minimum=1, maximum=_MAX_CPU_SECONDS)
        _optional_int("memory_bytes", self.memory_bytes, minimum=_MIN_MEMORY_BYTES, maximum=1 << 50)
        _optional_int("max_open_files", self.max_open_files, minimum=_MIN_OPEN_FILES, maximum=_MAX_OPEN_FILES)
        _optional_int("max_processes", self.max_processes, minimum=1, maximum=_MAX_PROCESSES)
        _optional_int("max_file_bytes", self.max_file_bytes, minimum=1, maximum=1 << 50)
        _optional_int("max_output_bytes", self.max_output_bytes, minimum=1, maximum=1 << 34)
        timeout = self.wall_timeout_sec
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < float(timeout) <= _MAX_CPU_SECONDS:
            raise RestrictedWorkerConfigError("wall_timeout_sec must be a positive number")

    def to_dict(self) -> dict[str, Any]:
        return {
            "cpu_seconds": self.cpu_seconds,
            "memory_bytes": self.memory_bytes,
            "max_open_files": self.max_open_files,
            "max_processes": self.max_processes,
            "max_file_bytes": self.max_file_bytes,
            "max_output_bytes": self.max_output_bytes,
            "wall_timeout_sec": float(self.wall_timeout_sec),
        }


@dataclass(frozen=True)
class RestrictedWorkerPolicy:
    """What one restricted launch applies.

    ``require_network_isolation`` fails closed: when the kernel network layer
    is not active, the candidate never starts and the result carries
    ``restricted_worker_network_isolation_unavailable``. The Python socket
    guard alone never satisfies it.
    """

    limits: RestrictedWorkerLimits = field(default_factory=RestrictedWorkerLimits)
    network: str = NETWORK_DENY
    require_network_isolation: bool = False
    env_allowlist: tuple[str, ...] = ()
    keep_tmpdir: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.limits, RestrictedWorkerLimits):
            raise RestrictedWorkerConfigError("limits must be RestrictedWorkerLimits")
        if self.network not in NETWORK_POLICIES:
            raise RestrictedWorkerConfigError(f"network must be one of {list(NETWORK_POLICIES)}")
        if not isinstance(self.require_network_isolation, bool):
            raise RestrictedWorkerConfigError("require_network_isolation must be a bool")
        if self.require_network_isolation and self.network != NETWORK_DENY:
            raise RestrictedWorkerConfigError("require_network_isolation needs network='deny'")
        allow = tuple(self.env_allowlist)
        for name in allow:
            if not isinstance(name, str) or _ENV_NAME_RE.fullmatch(name) is None:
                raise RestrictedWorkerConfigError(f"env_allowlist entry {name!r} is not a variable name")
        object.__setattr__(self, "env_allowlist", allow)


# ---------------------------------------------------------------------------
# Environment scrubbing
# ---------------------------------------------------------------------------


def _looks_like_credential(name: str, value: str) -> bool:
    if _CREDENTIAL_NAME_RE.search(name):
        return True
    return redact_sensitive_text(value) != value


def scrub_environment(
    env: Mapping[str, str] | None,
    *,
    allowlist: Sequence[str] = (),
    tmpdir: Path | None = None,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Return ``(child_env, record)``.

    Keeps only :data:`BASE_ENV_ALLOWLIST` plus ``allowlist``, then drops any
    kept variable whose name or value looks like a credential. The record
    lists kept names only, never values.
    """

    source = dict(os.environ if env is None else env)
    windows = os.name == "nt"
    allowed = {name.upper() if windows else name for name in (*BASE_ENV_ALLOWLIST, *allowlist)}
    child: dict[str, str] = {}
    dropped_credentials = 0
    dropped_other = 0
    for name, value in source.items():
        key = name.upper() if windows else name
        if key not in allowed or not isinstance(value, str):
            dropped_other += 1
            continue
        if _looks_like_credential(name, value):
            dropped_credentials += 1
            continue
        child[name] = value
    if tmpdir is not None:
        for name in ("HOME", "TMPDIR", "TEMP", "TMP"):
            child[name] = str(tmpdir)
        if windows:
            child["USERPROFILE"] = str(tmpdir)
    child["PYTHONDONTWRITEBYTECODE"] = "1"
    child["PYTHONNOUSERSITE"] = "1"
    record = {
        "status": LAYER_ACTIVE,
        "mechanism": "allowlist_and_credential_filter",
        "kept_names": sorted(child),
        "dropped_credential_like": dropped_credentials,
        "dropped_not_allowlisted": dropped_other,
    }
    return child, record


# ---------------------------------------------------------------------------
# Child bootstrap
# ---------------------------------------------------------------------------

# Runs as ``python -I -B -c _BOOTSTRAP <config-json>``. It is single-threaded,
# which ``unshare(CLONE_NEWUSER)`` requires. It writes one JSON line naming the
# layers it applied to the status fd (marked close-on-exec), then either execs
# the target or, in Python mode, installs the socket guard and runs the script.
_BOOTSTRAP = r"""
import json, os, sys
_cfg = json.loads(sys.argv[1])
_layers = {}
_fd = _cfg.get('status_fd')
_spath = _cfg.get('status_path')
def _status(payload):
    data = (json.dumps(payload) + '\n').encode()
    if _spath is not None:
        try:
            with open(_spath, 'ab') as _h:
                _h.write(data)
        except OSError:
            pass
        return
    if _fd is None:
        return
    try:
        while data:
            data = data[os.write(_fd, data):]
    except OSError:
        pass
if _fd is not None:
    os.set_inheritable(_fd, False)
_userns = False
if _cfg['network'] == 'deny':
    if sys.platform.startswith('linux'):
        _mech = 'unshare(CLONE_NEWUSER|CLONE_NEWNET)'
        try:
            import ctypes
            _libc = ctypes.CDLL(None, use_errno=True)
            if _libc.unshare(0x10000000 | 0x40000000) == 0:
                _userns = True
                _layers['network_namespace'] = {'status': 'active', 'mechanism': _mech}
            else:
                _layers['network_namespace'] = {'status': 'unavailable', 'mechanism': _mech,
                    'detail': os.strerror(ctypes.get_errno())}
        except Exception as _exc:
            _layers['network_namespace'] = {'status': 'unavailable', 'mechanism': _mech,
                'detail': type(_exc).__name__}
    else:
        _layers['network_namespace'] = {'status': 'unavailable',
            'detail': 'no unprivileged network namespace on ' + sys.platform}
else:
    _layers['network_namespace'] = {'status': 'not_configured', 'detail': 'network allowed by policy'}
_rl = _cfg.get('rlimits') or {}
if os.name != 'nt':
    import resource
    for _layer, (_name, _value) in sorted(_rl.items()):
        _which = getattr(resource, _name, None)
        if _which is None:
            _layers[_layer] = {'status': 'unavailable', 'mechanism': 'setrlimit ' + _name,
                'detail': 'resource constant missing'}
            continue
        try:
            _soft0, _hard0 = resource.getrlimit(_which)
            _hard = _value + 1 if _name == 'RLIMIT_CPU' else _value
            if _hard0 != resource.RLIM_INFINITY:
                _hard = min(_hard, _hard0)
            _soft = min(_value, _hard)
            resource.setrlimit(_which, (_soft, _hard))
            _entry = {'status': 'active', 'mechanism': 'setrlimit ' + _name,
                'soft': _soft, 'hard': _hard}
            if _name == 'RLIMIT_NPROC':
                _entry['scope'] = 'private_user_namespace' if _userns else 'all_processes_of_real_uid'
            _layers[_layer] = _entry
        except (OSError, ValueError) as _exc:
            _layers[_layer] = {'status': 'unavailable', 'mechanism': 'setrlimit ' + _name,
                'detail': type(_exc).__name__}
def _marker(tag):
    try:
        os.write(2, ('\n@@LIBREEVOLVE_RESTRICTED_WORKER:' + tag + '@@\n').encode())
    except OSError:
        pass
if _cfg['require_network_isolation'] and _layers['network_namespace']['status'] != 'active':
    _status({'layers': _layers, 'refused': 'network_isolation_unavailable'})
    os._exit(125)
if _cfg['mode'] == 'exec':
    _layers['python_socket_guard'] = {'status': 'not_applicable', 'detail': 'target is not run in this interpreter'}
    _status({'layers': _layers})
    import signal
    for _sig in ('SIGPIPE', 'SIGXFSZ'):
        if hasattr(signal, _sig):
            signal.signal(getattr(signal, _sig), signal.SIG_DFL)
    _target = _cfg['argv']
    try:
        os.execv(_target[0], _target)
    except OSError as _exc:
        _status({'exec_error': type(_exc).__name__ + ': ' + (_exc.strerror or '')})
        os._exit(127)
if _cfg['network'] == 'deny':
    import socket as _sm
    _unix = getattr(_sm, 'AF_UNIX', None)
    _base = _sm.socket
    def _deny(*args, **kwargs):
        _marker('network_denied')
        raise PermissionError(13, 'network access denied by LibreEvolve restricted worker')
    class _GuardedSocket(_base):
        def __init__(self, family=-1, type=-1, proto=-1, fileno=None):
            _family = _sm.AF_INET if family == -1 else family
            if fileno is None and (_unix is None or _family != _unix):
                _deny()
            _base.__init__(self, family, type, proto, fileno)
    _sm.socket = _GuardedSocket
    _sm.SocketType = _GuardedSocket
    for _attr in ('create_connection', 'create_server', 'getaddrinfo', 'gethostbyname',
                  'gethostbyname_ex', 'gethostbyaddr', 'getnameinfo', 'fromfd'):
        if hasattr(_sm, _attr):
            setattr(_sm, _attr, _deny)
    _layers['python_socket_guard'] = {'status': 'active', 'mechanism': 'socket_module_interposition',
        'detail': 'defence in depth only; bypassable by native code'}
else:
    _layers['python_socket_guard'] = {'status': 'not_configured', 'detail': 'network allowed by policy'}
_status({'layers': _layers})
if _fd is not None:
    try:
        os.close(_fd)
    except OSError:
        pass
import errno, runpy
_script = _cfg['script']
sys.argv = [_script] + list(_cfg['args'])
sys.path.insert(0, os.path.dirname(os.path.abspath(_script)))
try:
    runpy.run_path(_script, run_name='__main__')
except MemoryError:
    _marker('memory_exceeded')
    os._exit(3)
except BlockingIOError as _exc:
    if _exc.errno == errno.EAGAIN:
        _marker('process_limit_exceeded')
        os._exit(3)
    raise
except OSError as _exc:
    if _exc.errno in (errno.EMFILE, errno.ENFILE):
        _marker('open_files_exceeded')
        os._exit(3)
    if _exc.errno == errno.EFBIG:
        _marker('file_size_exceeded')
        os._exit(3)
    raise
"""


# ---------------------------------------------------------------------------
# Windows Job Object
# ---------------------------------------------------------------------------

_CREATE_SUSPENDED = 0x00000004
_JOB_OBJECT_LIMIT_PROCESS_TIME = 0x00000002
_JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
_JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
_JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9


class _WindowsJob:
    """Kill-on-close Job Object with per-process limits (Windows only)."""

    def __init__(self, limits: RestrictedWorkerLimits) -> None:
        import ctypes
        from ctypes import wintypes

        class _Basic(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _Io(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )]

        class _Extended(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _Basic),
                ("IoInfo", _Io),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        self._ctypes = ctypes
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._ntdll = ctypes.WinDLL("ntdll")
        k = self._kernel32
        k.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        k.CreateJobObjectW.restype = ctypes.c_void_p
        k.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k.SetInformationJobObject.restype = wintypes.BOOL
        k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k.AssignProcessToJobObject.restype = wintypes.BOOL
        k.TerminateJobObject.argtypes = [ctypes.c_void_p, wintypes.UINT]
        k.TerminateJobObject.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        k.CloseHandle.restype = wintypes.BOOL
        k.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.POINTER(ctypes.c_uint64)] * 4
        k.GetProcessTimes.restype = wintypes.BOOL
        self._ntdll.NtResumeProcess.argtypes = [ctypes.c_void_p]
        self._ntdll.NtResumeProcess.restype = ctypes.c_long
        self.handle: int | None = None
        self.record: dict[str, Any] = {"status": LAYER_UNAVAILABLE, "mechanism": "job_object"}
        handle = k.CreateJobObjectW(None, None)
        if not handle:
            self.record["detail"] = f"CreateJobObjectW failed: {ctypes.get_last_error()}"
            return
        info = _Extended()
        flags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | _JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION
        applied: dict[str, Any] = {"kill_on_job_close": True}
        if limits.cpu_seconds is not None:
            flags |= _JOB_OBJECT_LIMIT_PROCESS_TIME
            info.BasicLimitInformation.PerProcessUserTimeLimit = int(limits.cpu_seconds) * 10_000_000
            applied["per_process_user_time_sec"] = limits.cpu_seconds
        if limits.memory_bytes is not None:
            flags |= _JOB_OBJECT_LIMIT_PROCESS_MEMORY
            info.ProcessMemoryLimit = int(limits.memory_bytes)
            applied["process_memory_bytes"] = limits.memory_bytes
        if limits.max_processes is not None:
            flags |= _JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            info.BasicLimitInformation.ActiveProcessLimit = int(limits.max_processes)
            applied["active_process_limit"] = limits.max_processes
        info.BasicLimitInformation.LimitFlags = flags
        if not k.SetInformationJobObject(
            handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS, ctypes.byref(info), ctypes.sizeof(info)
        ):
            self.record["detail"] = f"SetInformationJobObject failed: {ctypes.get_last_error()}"
            k.CloseHandle(handle)
            return
        self.handle = int(handle)
        self.record["applied"] = applied

    def assign_and_resume(self, proc: subprocess.Popen) -> None:
        process_handle = int(proc._handle)  # type: ignore[attr-defined]
        if self.handle is not None:
            if self._kernel32.AssignProcessToJobObject(self.handle, process_handle):
                self.record["status"] = LAYER_ACTIVE
            else:
                self.record["detail"] = f"AssignProcessToJobObject failed: {self._ctypes.get_last_error()}"
        status = self._ntdll.NtResumeProcess(process_handle)
        if status != 0:
            raise OSError(f"NtResumeProcess failed: {status:#x}")

    def user_cpu_seconds(self, proc: subprocess.Popen) -> float | None:
        values = [self._ctypes.c_uint64() for _ in range(4)]
        if not self._kernel32.GetProcessTimes(
            int(proc._handle), *[self._ctypes.byref(v) for v in values]  # type: ignore[attr-defined]
        ):
            return None
        return values[3].value / 10_000_000

    def terminate(self) -> bool:
        if self.handle is None:
            return False
        return bool(self._kernel32.TerminateJobObject(self.handle, 1))

    def close(self) -> None:
        if self.handle is not None:
            self._kernel32.CloseHandle(self.handle)
            self.handle = None


# ---------------------------------------------------------------------------
# Launch
# ---------------------------------------------------------------------------


@dataclass
class RestrictedWorkerResult:
    """Outcome of one restricted launch."""

    returncode: int | None
    stdout: str
    stderr: str
    elapsed_sec: float
    isolation: dict[str, Any]
    failure_reason: str | None = None
    timed_out: bool = False
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    network_attempts_blocked: int = 0
    cpu_time_sec: float | None = None
    spawn_error: str | None = None

    @property
    def ok(self) -> bool:
        return self.failure_reason is None and self.returncode == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": RESTRICTED_WORKER_RESULT_SCHEMA,
            "returncode": self.returncode,
            "failure_reason": self.failure_reason,
            "timed_out": self.timed_out,
            "elapsed_sec": round(self.elapsed_sec, 6),
            "cpu_time_sec": None if self.cpu_time_sec is None else round(self.cpu_time_sec, 3),
            "stdout_truncated": self.stdout_truncated,
            "stderr_truncated": self.stderr_truncated,
            "network_attempts_blocked": self.network_attempts_blocked,
            "spawn_error": self.spawn_error,
            "isolation": self.isolation,
        }


def _posix_rlimits(limits: RestrictedWorkerLimits) -> tuple[dict[str, list], dict[str, dict]]:
    """Return ``(rlimits for the child, parent-decided layer records)``."""

    requested: dict[str, list] = {}
    decided: dict[str, dict] = {}
    pairs = (
        ("rlimit_cpu", "RLIMIT_CPU", limits.cpu_seconds),
        ("rlimit_open_files", "RLIMIT_NOFILE", limits.max_open_files),
        ("rlimit_processes", "RLIMIT_NPROC", limits.max_processes),
        ("rlimit_file_size", "RLIMIT_FSIZE", limits.max_file_bytes),
    )
    for layer, name, value in pairs:
        if value is None:
            decided[layer] = {"status": LAYER_NOT_CONFIGURED}
        else:
            requested[layer] = [name, int(value)]
    if limits.memory_bytes is None:
        decided["rlimit_address_space"] = {"status": LAYER_NOT_CONFIGURED}
    elif sys.platform.startswith("linux"):
        requested["rlimit_address_space"] = ["RLIMIT_AS", int(limits.memory_bytes)]
    else:
        decided["rlimit_address_space"] = {
            "status": LAYER_UNAVAILABLE,
            "mechanism": "setrlimit RLIMIT_AS",
            "detail": f"RLIMIT_AS is not enforced on {sys.platform}",
        }
    return requested, decided


def _resolve_executable(argv0: str, env: Mapping[str, str]) -> str | None:
    if os.path.dirname(argv0):
        return argv0 if os.path.isfile(argv0) else None
    return shutil.which(argv0, path=env.get("PATH") or env.get("Path") or os.defpath)


class _Reader(threading.Thread):
    def __init__(self, stream: Any, budget: "_OutputBudget") -> None:
        super().__init__(daemon=True)
        self._stream = stream
        self._budget = budget
        self.chunks: list[bytes] = []
        self.truncated = False

    def run(self) -> None:
        try:
            while True:
                chunk = self._stream.read1(_READ_CHUNK) if hasattr(self._stream, "read1") else self._stream.read(_READ_CHUNK)
                if not chunk:
                    return
                keep = self._budget.take(len(chunk))
                if keep:
                    self.chunks.append(chunk[:keep])
                if keep < len(chunk):
                    self.truncated = True
        except (OSError, ValueError):
            return


class _OutputBudget:
    def __init__(self, limit: int, on_exceeded: Any) -> None:
        self._limit = limit
        self._used = 0
        self._lock = threading.Lock()
        self._on_exceeded = on_exceeded
        self.exceeded = False

    def take(self, size: int) -> int:
        with self._lock:
            keep = max(0, min(size, self._limit - self._used))
            self._used += size
            fire = self._used > self._limit and not self.exceeded
            if fire:
                self.exceeded = True
        if fire:
            self._on_exceeded()
        return keep


def _strip_markers(text: str) -> tuple[str, list[str]]:
    tags = _MARKER_RE.findall(text)
    if not tags:
        return text, []
    cleaned = _MARKER_RE.sub("", text)
    cleaned = re.sub(r"\n{2,}", "\n", cleaned) if cleaned.strip() else cleaned.strip()
    return cleaned, tags


def _heuristic_reason(stderr: str) -> str | None:
    if "MemoryError" in stderr or "std::bad_alloc" in stderr or "Cannot allocate memory" in stderr:
        return "restricted_worker_memory_exceeded"
    if "Too many open files" in stderr:
        return "restricted_worker_open_files_exceeded"
    if "File too large" in stderr:
        return "restricted_worker_file_size_exceeded"
    return None


def _launch(
    mode: str,
    target: dict[str, Any],
    *,
    policy: RestrictedWorkerPolicy,
    cwd: str | os.PathLike[str] | None,
    env: Mapping[str, str] | None,
    stdin_bytes: bytes | None,
) -> RestrictedWorkerResult:
    limits = policy.limits
    started = time.perf_counter()
    tmpdir = Path(tempfile.mkdtemp(prefix="le-rw-"))
    try:
        os.chmod(tmpdir, 0o700)
    except OSError:
        pass
    tmpdir = tmpdir.resolve()
    child_env, env_record = scrub_environment(env, allowlist=policy.env_allowlist, tmpdir=tmpdir)
    layers: dict[str, dict] = {name: {"status": LAYER_UNKNOWN} for name in ISOLATION_LAYERS}
    layers["seccomp_filter"] = {
        "status": LAYER_UNAVAILABLE,
        "detail": "no seccomp filter is installed (no standard-library binding)",
    }
    layers["environment_scrub"] = env_record
    layers["private_tmpdir"] = {"status": LAYER_ACTIVE, "mechanism": "mkdtemp_0700_home_and_tmp",
                                "removed_after": not policy.keep_tmpdir}
    layers["output_cap"] = {"status": LAYER_ACTIVE, "mechanism": "parent_bounded_reader",
                            "max_output_bytes": limits.max_output_bytes}
    layers["wall_timeout"] = {"status": LAYER_ACTIVE, "mechanism": "parent_kill_process_tree",
                              "wall_timeout_sec": float(limits.wall_timeout_sec)}
    windows = os.name == "nt"
    rlimits: dict[str, list] = {}
    if windows:
        for name in ("rlimit_cpu", "rlimit_address_space", "rlimit_open_files", "rlimit_processes", "rlimit_file_size"):
            layers[name] = {"status": LAYER_NOT_APPLICABLE, "detail": "POSIX only; see windows_job_object"}
        if policy.network == NETWORK_DENY:
            layers["network_namespace"] = {"status": LAYER_UNAVAILABLE,
                                           "detail": "no unprivileged network namespace on win32"}
        else:
            layers["network_namespace"] = {"status": LAYER_NOT_CONFIGURED, "detail": "network allowed by policy"}
    else:
        layers["windows_job_object"] = {"status": LAYER_NOT_APPLICABLE, "detail": "Windows only"}
        rlimits, decided = _posix_rlimits(limits)
        layers.update(decided)

    def finish(**kwargs: Any) -> RestrictedWorkerResult:
        if not policy.keep_tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
        isolation = {
            "schema": RESTRICTED_WORKER_ISOLATION_SCHEMA,
            "platform": sys.platform,
            "mode": mode,
            "network_policy": policy.network,
            "require_network_isolation": policy.require_network_isolation,
            "kernel_network_isolation": layers["network_namespace"].get("status") == LAYER_ACTIVE,
            "security_sandbox": False,
            "boundary_note": (
                "best-effort local restrictions; not a security sandbox: no seccomp, no "
                "filesystem namespace, host files readable by the invoking user"
            ),
            "limits": limits.to_dict(),
            "layers": {name: layers[name] for name in ISOLATION_LAYERS},
            "kept_tmpdir": str(tmpdir) if policy.keep_tmpdir else None,
        }
        kwargs.setdefault("stdout", "")
        kwargs.setdefault("stderr", "")
        kwargs.setdefault("returncode", None)
        return RestrictedWorkerResult(elapsed_sec=time.perf_counter() - started, isolation=isolation, **kwargs)

    workdir = Path(cwd) if cwd is not None else tmpdir
    config: dict[str, Any] | None = None
    if windows and policy.require_network_isolation:
        # No kernel network layer exists on Windows; refuse before spawning.
        layers["python_socket_guard"] = {"status": LAYER_NOT_APPLICABLE,
                                         "detail": "candidate was not started"}
        layers["windows_job_object"] = {"status": LAYER_NOT_APPLICABLE,
                                        "detail": "candidate was not started"}
        return finish(failure_reason="restricted_worker_network_isolation_unavailable")
    if mode == "exec" and windows:
        resolved = _resolve_executable(target["argv"][0], child_env)
        if resolved is None:
            return finish(failure_reason="restricted_worker_spawn_error",
                          spawn_error=f"executable not found: {os.path.basename(target['argv'][0])}")
        layers["python_socket_guard"] = {"status": LAYER_NOT_APPLICABLE,
                                         "detail": "target is not run in this interpreter"}
        argv = [resolved, *target["argv"][1:]]
    else:
        config = {
            "mode": mode,
            "network": policy.network,
            "require_network_isolation": policy.require_network_isolation,
            "rlimits": rlimits,
            "status_fd": None,
        }
        if mode == "exec":
            resolved = _resolve_executable(target["argv"][0], child_env)
            if resolved is None:
                return finish(failure_reason="restricted_worker_spawn_error",
                              spawn_error=f"executable not found: {os.path.basename(target['argv'][0])}")
            config["argv"] = [resolved, *target["argv"][1:]]
        else:
            config["script"] = str(Path(target["script"]).resolve())
            config["args"] = list(target["args"])
        argv = [sys.executable, "-I", "-B", "-c", _BOOTSTRAP]

    status_r: int | None = None
    status_w: int | None = None
    # Windows has no fd passing through Popen, so the bootstrap appends its
    # status to a file in a parent-owned directory outside the candidate's
    # private tmpdir. The candidate could still find and rewrite it; the
    # POSIX pipe closes before the candidate runs.
    status_dir: Path | None = None
    popen_kwargs: dict[str, Any] = {
        "cwd": str(workdir),
        "env": child_env,
        "stdin": subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    job: _WindowsJob | None = None
    if windows:
        try:
            job = _WindowsJob(limits)
        except (OSError, AttributeError) as exc:
            layers["windows_job_object"] = {"status": LAYER_UNAVAILABLE, "detail": type(exc).__name__}
            job = None
        # Start suspended only when a job wrapper exists to resume it, so the
        # candidate cannot run before its limits are attached.
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | (
            _CREATE_SUSPENDED if job is not None else 0
        )
    else:
        status_r, status_w = os.pipe()
        popen_kwargs["start_new_session"] = True
        popen_kwargs["pass_fds"] = (status_w,)
    if config is not None:
        config["status_fd"] = status_w
        if windows:
            status_dir = Path(tempfile.mkdtemp(prefix="le-rw-status-"))
            config["status_path"] = str(status_dir / "status.jsonl")
        argv = [*argv, json.dumps(config)]

    try:
        proc = subprocess.Popen(argv, **popen_kwargs)  # noqa: S603 - argv list, no shell
    except OSError as exc:
        for fd in (status_r, status_w):
            if fd is not None:
                os.close(fd)
        if job is not None:
            job.close()
        if status_dir is not None:
            shutil.rmtree(status_dir, ignore_errors=True)
        return finish(failure_reason="restricted_worker_spawn_error",
                      spawn_error=f"{type(exc).__name__}: {exc.strerror or exc}")
    if status_w is not None:
        os.close(status_w)
    if job is not None:
        try:
            job.assign_and_resume(proc)
        except OSError as exc:
            proc.kill()
            proc.wait()
            job.close()
            if status_dir is not None:
                shutil.rmtree(status_dir, ignore_errors=True)
            return finish(failure_reason="restricted_worker_spawn_error", spawn_error=str(exc))
        layers["windows_job_object"] = job.record

    killed_by: list[str] = []
    kill_lock = threading.Lock()

    def kill(reason: str) -> None:
        with kill_lock:
            if killed_by:
                return
            killed_by.append(reason)
        try:
            if windows:
                if job is None or not job.terminate():
                    proc.kill()
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass

    budget = _OutputBudget(limits.max_output_bytes, lambda: kill("restricted_worker_output_exceeded"))
    out_reader = _Reader(proc.stdout, budget)
    err_reader = _Reader(proc.stderr, budget)
    out_reader.start()
    err_reader.start()
    status_lines: list[str] = []
    status_thread: threading.Thread | None = None
    if status_r is not None:
        def read_status() -> None:
            with os.fdopen(status_r, "rb") as handle:
                data = handle.read(1 << 20)
            status_lines.extend(data.decode("utf-8", "replace").splitlines())
        status_thread = threading.Thread(target=read_status, daemon=True)
        status_thread.start()
    if stdin_bytes is not None and proc.stdin is not None:
        def feed() -> None:
            try:
                proc.stdin.write(stdin_bytes)
            except OSError:
                pass
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
        threading.Thread(target=feed, daemon=True).start()

    deadline = started + float(limits.wall_timeout_sec)
    cpu_time: float | None = None
    try:
        if windows:
            returncode = _wait_windows(proc, deadline, kill)
        else:
            returncode, cpu_time = _wait_posix(proc, deadline, kill)
    except BaseException:
        kill("interrupted")
        try:
            proc.wait(timeout=_KILL_WAIT_SEC)
        except (subprocess.TimeoutExpired, ChildProcessError):
            pass
        raise
    finally:
        if not windows:
            # The candidate may have left descendants in its session.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
    if job is not None:
        cpu_time = job.user_cpu_seconds(proc)
        job.close()
    for reader in (out_reader, err_reader):
        reader.join(timeout=_KILL_WAIT_SEC)
    if status_thread is not None:
        status_thread.join(timeout=_KILL_WAIT_SEC)
    if status_dir is not None:
        try:
            status_lines.extend(
                (status_dir / "status.jsonl").read_text(encoding="utf-8", errors="replace").splitlines()
            )
        except OSError:
            pass
        shutil.rmtree(status_dir, ignore_errors=True)
    for stream in (proc.stdout, proc.stderr):
        try:
            stream.close()
        except (OSError, AttributeError):
            pass

    refused = None
    exec_error = None
    for line in status_lines:
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict):
            child_layers = payload.get("layers")
            if isinstance(child_layers, dict):
                for name, entry in child_layers.items():
                    if name in layers and isinstance(entry, dict):
                        layers[name] = entry
            refused = payload.get("refused", refused)
            exec_error = payload.get("exec_error", exec_error)
    for name in ISOLATION_LAYERS:
        if layers[name].get("status") == LAYER_UNKNOWN:
            layers[name] = {"status": LAYER_UNKNOWN, "detail": "child did not report this layer"}

    stdout = b"".join(out_reader.chunks).decode("utf-8", "replace")
    stderr_raw = b"".join(err_reader.chunks).decode("utf-8", "replace")
    stderr, tags = _strip_markers(stderr_raw)
    blocked = tags.count("network_denied")

    reason: str | None = None
    spawn_error = None
    if killed_by and killed_by[0] in RESTRICTED_WORKER_FAILURE_REASONS:
        reason = killed_by[0]
    elif refused == "network_isolation_unavailable":
        reason = "restricted_worker_network_isolation_unavailable"
    elif exec_error is not None:
        reason = "restricted_worker_spawn_error"
        spawn_error = str(exec_error)
    elif returncode != 0:
        reason = _classify_exit(returncode, tags, stderr, limits, cpu_time, windows)
    return finish(
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        failure_reason=reason,
        timed_out=bool(killed_by) and killed_by[0] == "restricted_worker_wall_timeout",
        stdout_truncated=out_reader.truncated,
        stderr_truncated=err_reader.truncated,
        network_attempts_blocked=blocked,
        cpu_time_sec=cpu_time,
        spawn_error=spawn_error,
    )


def _wait_windows(proc: subprocess.Popen, deadline: float, kill: Any) -> int:
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            kill("restricted_worker_wall_timeout")
            return proc.wait(timeout=_KILL_WAIT_SEC)
        try:
            return proc.wait(timeout=min(remaining, 0.05))
        except subprocess.TimeoutExpired:
            continue


def _wait_posix(proc: subprocess.Popen, deadline: float, kill: Any) -> tuple[int, float | None]:
    """Reap the child with ``wait4`` so its own CPU time is known."""

    flags = os.WNOHANG
    while True:
        try:
            pid, status, usage = os.wait4(proc.pid, flags)
        except ChildProcessError:
            return proc.wait(timeout=_KILL_WAIT_SEC), None
        if pid:
            returncode = os.waitstatus_to_exitcode(status)
            proc.returncode = returncode
            return returncode, float(usage.ru_utime + usage.ru_stime)
        if flags and time.perf_counter() >= deadline:
            kill("restricted_worker_wall_timeout")
            flags = 0
            continue
        time.sleep(0.02)


def _classify_exit(
    returncode: int,
    tags: list[str],
    stderr: str,
    limits: RestrictedWorkerLimits,
    cpu_time: float | None,
    windows: bool,
) -> str:
    cpu_spent = (
        limits.cpu_seconds is not None
        and cpu_time is not None
        and cpu_time >= float(limits.cpu_seconds) * 0.95
    )
    if not windows and returncode < 0:
        sig = -returncode
        if sig == getattr(signal, "SIGXCPU", None):
            return "restricted_worker_cpu_time_exceeded"
        # The hard CPU limit (soft + 1 s) ends with SIGKILL if SIGXCPU was
        # caught or ignored; only count it when the CPU time shows it.
        if sig == signal.SIGKILL and cpu_spent:
            return "restricted_worker_cpu_time_exceeded"
        if sig == getattr(signal, "SIGXFSZ", None):
            return "restricted_worker_file_size_exceeded"
    if windows and cpu_spent:
        return "restricted_worker_cpu_time_exceeded"
    for tag in tags:
        if tag in _MARKER_REASONS and tag != "network_denied":
            return _MARKER_REASONS[tag]
    heuristic = _heuristic_reason(stderr)
    if heuristic is not None:
        return heuristic
    if "network_denied" in tags:
        return "restricted_worker_network_denied"
    return "restricted_worker_nonzero_exit"


def launch_restricted(
    argv: Sequence[str],
    *,
    policy: RestrictedWorkerPolicy | None = None,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    stdin_bytes: bytes | None = None,
) -> RestrictedWorkerResult:
    """Run ``argv`` in a restricted child. ``env`` defaults to ``os.environ``
    and is always scrubbed. ``cwd`` defaults to the private temporary dir."""

    items = [str(item) for item in argv]
    if not items:
        raise RestrictedWorkerConfigError("argv must not be empty")
    return _launch("exec", {"argv": items}, policy=policy or RestrictedWorkerPolicy(),
                   cwd=cwd, env=env, stdin_bytes=stdin_bytes)


def launch_restricted_python(
    script: str | os.PathLike[str],
    args: Sequence[str] = (),
    *,
    policy: RestrictedWorkerPolicy | None = None,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    stdin_bytes: bytes | None = None,
) -> RestrictedWorkerResult:
    """Run a Python script with this interpreter in a restricted child.

    Adds the in-process socket guard and turns ``MemoryError`` and
    open-file/process/file-size ``OSError`` escaping the script into typed
    failure reasons.
    """

    return _launch("python", {"script": str(script), "args": [str(a) for a in args]},
                   policy=policy or RestrictedWorkerPolicy(), cwd=cwd, env=env,
                   stdin_bytes=stdin_bytes)


@functools.lru_cache(maxsize=1)
def probe_isolation_capabilities() -> dict[str, Any]:
    """Launch one trivial restricted child and return its isolation record.

    Cached per process. Use it for preflight and to decide which layers a
    test may assert; it reflects this host now, not a guarantee.
    """

    script = "import sys; sys.exit(0)"
    policy = RestrictedWorkerPolicy(
        limits=RestrictedWorkerLimits(max_processes=None, wall_timeout_sec=60.0)
    )
    result = launch_restricted([sys.executable, "-I", "-B", "-c", script], policy=policy)
    return result.isolation


def layer_status(isolation: Mapping[str, Any], layer: str) -> str:
    """Return the status string of ``layer`` in an isolation record."""

    entry = (isolation.get("layers") or {}).get(layer) or {}
    return str(entry.get("status", LAYER_UNKNOWN))
