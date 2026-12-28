"""Internal, unregistered Wasmtime CLI launcher for pinned module bytes.

Targets Wasmtime 24.0.0's ``run -W ... -S ...`` interface:
https://github.com/bytecodealliance/wasmtime/blob/v24.0.0/crates/cli-flags/src/lib.rs
The CLI enforces these limits; this wrapper does not audit the runtime. The
memory limit applies to each linear memory, not total process memory. Only a
trusted runtime executable should be supplied by the resolver. No directories,
environment variables, sockets or extra CLI options are passed to the guest.
Fuel exhaustion is identified from the CLI diagnostic and is not authoritative
against a guest that can write stderr. With stdio disabled, traps are general
failures because stderr is discarded. Captured output is truncated in results;
subprocess capture itself is not a bound on host memory consumption.
"""

from __future__ import annotations

import hashlib
import math
import re
import shutil
import subprocess
import tempfile
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

_MAX_DIAGNOSTIC = 4096
_MAX_U64 = 2**64 - 1


class WasmSandboxError(RuntimeError):
    """The module cannot be launched under the requested policy."""


class WasmRuntimeUnavailableError(WasmSandboxError):
    """The requested runtime was not found."""


@dataclass(frozen=True)
class WasmSandboxConfig:
    fuel_limit: int
    memory_limit_mb: int
    module_sha256: str
    runtime: str = "wasmtime"
    allow_wasi_stdio: bool = False
    deny_fs: bool = True
    deny_network: bool = True

    def __post_init__(self) -> None:
        if self.runtime != "wasmtime":
            raise ValueError("only the Wasmtime CLI is supported")
        for name, limit in (("fuel_limit", _MAX_U64), ("memory_limit_mb", _MAX_U64 // (1024 * 1024))):
            value = getattr(self, name)
            if type(value) is not int or not 0 < value <= limit:
                raise ValueError(f"{name} must be a positive integer within runtime limits")
        if not isinstance(self.module_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", self.module_sha256):
            raise ValueError("module_sha256 must be 64 lowercase hexadecimal characters")
        if type(self.allow_wasi_stdio) is not bool:
            raise ValueError("allow_wasi_stdio must be boolean")
        if self.deny_fs is not True or self.deny_network is not True:
            raise ValueError("filesystem and network grants are unsupported")


@dataclass(frozen=True)
class WasmRunResult:
    returncode: int | None
    stdout: str
    stderr: str
    failure_reason: str | None = None


def _bounded(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value[:_MAX_DIAGNOSTIC].decode("utf-8", errors="replace")[:_MAX_DIAGNOSTIC]
    return str(value)[:_MAX_DIAGNOSTIC]


class WasmCandidateRunner:
    def __init__(self, config: WasmSandboxConfig, *, which: Callable = shutil.which,
                 run_process: Callable = subprocess.run) -> None:
        if not isinstance(config, WasmSandboxConfig):
            raise TypeError("config must be a WasmSandboxConfig")
        self._config = config
        self._which = which
        self._run_process = run_process

    def run(self, module: bytes, *, timeout_sec: float, stdin_text: str | None = None) -> WasmRunResult:
        if not isinstance(module, bytes):
            raise TypeError("module must be bytes")
        if hashlib.sha256(module).hexdigest() != self._config.module_sha256:
            raise WasmSandboxError("module digest mismatch")
        if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)) or not math.isfinite(timeout_sec) or timeout_sec <= 0:
            raise ValueError("timeout_sec must be positive and finite")
        if stdin_text is not None and (not self._config.allow_wasi_stdio or not isinstance(stdin_text, str)):
            raise ValueError("stdin requires enabled WASI stdio and text input")
        executable = self._which(self._config.runtime)
        if not isinstance(executable, str) or not executable or not Path(executable).is_absolute() or "\x00" in executable:
            raise WasmRuntimeUnavailableError("Wasmtime runtime not found at an absolute path")
        config = self._config
        with tempfile.TemporaryDirectory(prefix="libreevolve-wasm-") as directory:
            module_path = Path(directory) / "candidate.wasm"
            module_path.write_bytes(module)
            argv = [executable, "run", "-W", f"fuel={config.fuel_limit},max-memory-size={config.memory_limit_mb * 1024 * 1024}",
                    "-S", "inherit-network=n,tcp=n,udp=n,inherit-env=n", "--", str(module_path)]
            stream = subprocess.PIPE if config.allow_wasi_stdio else subprocess.DEVNULL
            try:
                # A pipe can block while Windows writes input before starting its
                # timed wait. A seekable file lets the timeout supervise the child.
                with (tempfile.TemporaryFile() if stdin_text is not None
                      else nullcontext(subprocess.DEVNULL)) as stdin:
                    if stdin_text is not None:
                        stdin.write(stdin_text.encode("utf-8", errors="replace"))
                        stdin.seek(0)
                    completed = self._run_process(
                        argv, stdin=stdin, stdout=stream, stderr=stream,
                        text=True, encoding="utf-8", errors="replace",
                        timeout=float(timeout_sec), env={},
                    )
            except subprocess.TimeoutExpired as exc:
                return WasmRunResult(None, _bounded(exc.stdout), _bounded(exc.stderr), "wasm_timeout")
            except (OSError, subprocess.SubprocessError):
                return WasmRunResult(None, "", "", "wasm_runtime_failure")
            reason = None
            if completed.returncode != 0:
                reason = "wasm_fuel_exhausted" if "all fuel consumed by WebAssembly" in (completed.stderr or "") else "wasm_runtime_failure"
            return WasmRunResult(completed.returncode, _bounded(completed.stdout), _bounded(completed.stderr), reason)
