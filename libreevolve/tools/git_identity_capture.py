"""Bounded local Git identity capture; existing provenance callers are separate.

Only fixed local Git commands are exposed. Captured bytes must not be
logged: callers receive sanitized errors and the parsed identity only.
"""
from __future__ import annotations

import os
import locale
from pathlib import Path
import signal
import subprocess
import threading
import time

from libreevolve.tools.git_identity_contract import IncompleteGitIdentity, parse_git_identity


class GitIdentityCaptureError(ValueError):
    """A local identity could not be captured completely."""


def _capture(process: subprocess.Popen, *, limit: int, timeout: float):
    """Drain both pipes concurrently while retaining at most limit bytes each."""
    buffers = [bytearray(), bytearray()]
    complete = [False, False]
    failures = []

    def drain(stream, index):
        dropped = False
        try:
            while chunk := stream.read(8192):
                remaining = max(0, limit - len(buffers[index]))
                buffers[index].extend(chunk[:remaining])
                dropped |= len(chunk) > remaining
            complete[index] = not dropped
        except (OSError, ValueError):
            failures.append(True)
        finally:
            stream.close()

    threads = [threading.Thread(target=drain, args=(pipe, i), daemon=True)
               for i, pipe in enumerate((process.stdout, process.stderr))]
    deadline = time.monotonic() + timeout
    for thread in threads:
        thread.start()
    try:
        process.wait(timeout=max(0, deadline - time.monotonic()))
        for thread in threads:
            thread.join(max(0, deadline - time.monotonic()))
        if any(thread.is_alive() for thread in threads):
            raise subprocess.TimeoutExpired('git identity', timeout)
    except subprocess.TimeoutExpired:
        # The fixed command is started in a new session on POSIX, so children
        # that inherited the pipes are stopped too.
        if os.name == 'posix':
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            process.kill()
        process.wait()
        for thread in threads:
            thread.join(timeout=1)
        raise GitIdentityCaptureError('Git identity capture timed out') from None
    if failures or not all(complete):
        raise GitIdentityCaptureError('Git identity output was incomplete or oversized')
    if process.returncode:
        raise GitIdentityCaptureError('Git identity command failed')
    return bytes(buffers[0])


def capture_git_identity(root: str | Path, *, max_bytes: int = 128, timeout: float = 5.0) -> str:
    """Return a complete local HEAD object ID, or a sanitized failure.

    Both stdout and stderr have independent byte limits. No shell is used.
    """
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError('max_bytes must be a positive integer')
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout < float('inf'):
        raise ValueError('timeout must be finite and positive')
    try:
        process = subprocess.Popen(['git', 'rev-parse', '--verify', 'HEAD'], cwd=root,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=(os.name == 'posix'))
    except OSError:
        raise GitIdentityCaptureError('Unable to start Git identity command') from None
    output = _capture(process, limit=max_bytes, timeout=timeout)
    try:
        return parse_git_identity(output, complete=True, max_bytes=max_bytes)
    except IncompleteGitIdentity:
        raise GitIdentityCaptureError('Git identity output was invalid') from None


def _capture_fixed_git(args: list[str], cwd: str | Path, *, limit: int) -> bytes:
    """Capture a module-owned fixed command without exposing its output on failure."""
    try:
        process = subprocess.Popen(['git', *args], cwd=cwd, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   start_new_session=(os.name == 'posix'))
    except OSError:
        raise GitIdentityCaptureError('Unable to start Git command') from None
    return _capture(process, limit=limit, timeout=5.0)


def capture_git_root(cwd: str | Path) -> Path:
    output = _capture_fixed_git(['rev-parse', '--show-toplevel'], cwd, limit=8192)
    if not output.endswith(b'\n') or b'\n' in output[:-1] or b'\0' in output:
        raise GitIdentityCaptureError('Git root output was invalid')
    root = os.fsdecode(output[:-1].removesuffix(b'\r'))
    if not root or not os.path.isabs(root):
        raise GitIdentityCaptureError('Git root output was invalid')
    return Path(root)


def capture_git_status(root: str | Path) -> str:
    # Keep the runtime's existing status scope, including untracked entries.
    output = _capture_fixed_git(['status', '--porcelain'], root, limit=1_000_000)
    if output and not output.endswith(b'\n'):
        raise GitIdentityCaptureError('Git status output was incomplete')
    try:
        return output.decode(locale.getpreferredencoding(False))
    except UnicodeDecodeError:
        raise GitIdentityCaptureError('Git status output was invalid') from None
