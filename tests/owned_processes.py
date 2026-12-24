"""Bounded cleanup for synthetic, directly owned test processes only."""

from contextlib import contextmanager
import subprocess


CLEANUP_TIMEOUT_SECONDS = 5


@contextmanager
def owned_processes():
    """Register each successful spawn before starting another or waiting.

    Callers retain their communicate timeouts and assertions. Only Popen handles
    created here are signalled; no PID-file or process-group targeting is used.
    Fixtures using this helper must not spawn descendants of their own.
    """
    processes = []

    def spawn(*args, **kwargs):
        process = subprocess.Popen(*args, **kwargs)
        processes.append(process)
        return process

    try:
        yield spawn
    finally:
        errors = []
        # Stop every live child before waiting so one failed wait cannot prevent
        # cleanup attempts for the other children.
        for process in processes:
            try:
                if process.poll() is None:
                    process.kill()
            except OSError as exc:
                errors.append(exc)
        for process in processes:
            reaped = False
            try:
                process.wait(timeout=CLEANUP_TIMEOUT_SECONDS)
                reaped = True
            except (OSError, subprocess.TimeoutExpired) as exc:
                errors.append(exc)
            # Windows communicate() leaves buffered-pipe reader threads alive
            # on timeout. close() can block on their I/O lock, even after a
            # failed bounded wait. Never close a live/unreaped child's pipes,
            # or race a still-active communicate reader after successful reap.
            readers = [getattr(process, name, None)
                       for name in ("stdout_thread", "stderr_thread")]
            if reaped:
                for reader in readers:
                    if reader is not None:
                        reader.join(timeout=CLEANUP_TIMEOUT_SECONDS)
            active_readers = any(reader is not None and reader.is_alive()
                                 for reader in readers)
            open_streams = [stream for stream in
                            (process.stdin, process.stdout, process.stderr)
                            if stream is not None and not stream.closed]
            if open_streams and (not reaped or active_readers):
                errors.append(RuntimeError(
                    f"Owned child {process.pid}: {len(open_streams)} pipe(s) "
                    "not safely closed (unreaped child or active reader); "
                    "caller must finish cleanup after termination/readers exit"
                ))
                continue
            for stream in open_streams:
                try:
                    stream.close()
                except OSError as exc:
                    errors.append(exc)
        if errors:
            raise ExceptionGroup("Owned test process cleanup failed", errors)
