"""Internal native kernel helper for trusted, disposable evaluation workers.

Call this only inside the worker, never in the controller. Loading a shared
library can execute its constructors immediately, and native code has full host
access. Neither the compiler policy nor a temporary directory is a sandbox.
The caller must own and terminate the worker, and must not retain the binding
beyond the context. Process exit is the portable library-unloading boundary.
There is no persistent compilation cache or evaluator integration here.
This helper supports POSIX only: Windows cannot reliably remove a loaded DLL.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
import ctypes
import math
import os
from pathlib import Path
import shutil
import tempfile

from libreevolve.core.candidate_runner import (
    HostProcessRunner,
    authorize_host_command,
    run_owned_host_process,
)
from libreevolve.core.external_command_policy import normalize_external_command_policy


class NativeCompileError(RuntimeError):
    """A bounded diagnostic which never includes source or compiler output."""


def _effective_compile_timeout(timeout: object, child_timeout_sec: object) -> float:
    """Validate and cap the compiler deadline before any external work."""
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or timeout <= 0
    ):
        raise ValueError("timeout must be finite and positive")
    if isinstance(timeout, int):
        effective_timeout = 30.0 if timeout >= 30 else float(timeout)
    else:
        if not math.isfinite(timeout):
            raise ValueError("timeout must be finite and positive")
        effective_timeout = min(timeout, 30.0)

    if child_timeout_sec is not None:
        if (
            isinstance(child_timeout_sec, bool)
            or not isinstance(child_timeout_sec, (int, float))
            or not math.isfinite(child_timeout_sec)
            or child_timeout_sec <= 0
        ):
            raise ValueError("child timeout must be finite and positive")
        effective_timeout = min(effective_timeout, float(child_timeout_sec))
    return effective_timeout


@contextmanager
def compile_kernel(
    source: str,
    symbol: str,
    argtypes: Sequence[object],
    restype: object,
    *,
    compiler: str = "gcc",
    policy: Mapping[str, object] | None = None,
    timeout: float = 10.0,
    scratch_parent: str | Path | None = None,
    process_runner: HostProcessRunner = run_owned_host_process,
) -> Iterator[object]:
    """Compile and bind one symbol for use during a trusted worker's lifetime.

    The timeout is capped at 30 seconds and the policy's child timeout. Only
    the compiler launch is authorized; compiler descendants and loaded native
    code retain host privileges. Diagnostics deliberately omit compiler output.
    """
    if os.name != "posix":
        raise NativeCompileError("native compilation requires POSIX")
    if not isinstance(symbol, str) or not symbol.isidentifier() or not symbol.isascii():
        raise ValueError("symbol must be an ASCII identifier")
    normalized = normalize_external_command_policy(policy)
    effective_timeout = _effective_compile_timeout(
        timeout, normalized["child_timeout_sec"]
    )
    env = {key: os.environ[key] for key in ("PATH", "SystemRoot", "WINDIR")
           if key in os.environ}
    executable = shutil.which(compiler, path=env.get("PATH", os.defpath))
    if executable is None:
        raise NativeCompileError("compiler unavailable")
    executable = os.path.abspath(executable)
    argv = [executable, "-shared", "-fPIC", "kernel.c", "-o", "kernel.so"]
    if authorize_host_command(argv, normalized, env=env) is not None:
        raise NativeCompileError("compiler blocked by policy")
    with tempfile.TemporaryDirectory(prefix="libreevolve-native-", dir=scratch_parent) as directory:
        root = Path(directory).resolve()
        env.update({key: str(root) for key in ("TMPDIR", "TMP", "TEMP")})
        try:
            (root / "kernel.c").write_text(source, encoding="utf-8")
            outcome = process_runner(argv, root, effective_timeout, env)
        except OSError:
            raise NativeCompileError("compiler launch failed") from None
        if outcome.timed_out:
            raise NativeCompileError("compiler timed out")
        if outcome.spawn_error is not None:
            raise NativeCompileError("compiler launch failed")
        if outcome.returncode != 0:
            raise NativeCompileError("compilation failed")
        try:
            library = ctypes.CDLL(str(root / "kernel.so"))
        except OSError:
            raise NativeCompileError("compiled library could not be loaded") from None
        try:
            function = library[symbol]
        except AttributeError:
            raise NativeCompileError("requested symbol unavailable") from None
        function.argtypes = list(argtypes)
        function.restype = restype
        yield function
