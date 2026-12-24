"""Failure-path checks use only this interpreter and owned temporary files."""

import os
import subprocess
import sys

import pytest

from tests.owned_processes import owned_processes


@pytest.mark.parametrize("outcome", ["success", "timeout", "partial_spawn", "assertion"])
def test_owned_processes_reaps_every_child_and_preserves_failure(tmp_path, outcome):
    children = []
    expected = {"timeout": subprocess.TimeoutExpired,
                "partial_spawn": FileNotFoundError, "assertion": AssertionError}

    def exercise():
        with owned_processes() as spawn:
            for _ in range(2):
                children.append(spawn(
                    [sys.executable, "-I", "-c", "import time; time.sleep(60)"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                ))
            if outcome == "timeout":
                children[0].communicate(timeout=0.01)
            elif outcome == "partial_spawn":
                spawn([str(tmp_path / "nonexistent-executable")])
            elif outcome == "assertion":
                raise AssertionError("original failure")
            else:
                # Include both an already-reaped child and live owned children.
                done = spawn([sys.executable, "-I", "-c", "pass"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                children.append(done)
                done.communicate(timeout=5)
                assert done.returncode == 0

    if outcome == "success":
        exercise()
    else:
        with pytest.raises(expected[outcome]):
            exercise()
    assert len(children) == (3 if outcome == "success" else 2)
    for child in children:
        assert child.returncode is not None
        assert child.stdout.closed and child.stderr.closed
        if os.name == "posix":
            with pytest.raises(ChildProcessError):
                os.waitpid(child.pid, os.WNOHANG)


@pytest.mark.parametrize("failure", ["unreaped", "active_reader"])
def test_cleanup_failure_does_not_block_pipe_close_or_later_children(monkeypatch, failure):
    import threading
    import time
    import tests.owned_processes as cleanup

    monkeypatch.setattr(cleanup, "CLEANUP_TIMEOUT_SECONDS", 0.1)
    original = AssertionError("original body failure")
    children = []
    reader = None
    release_reader = threading.Event()
    real_kill = None
    watchdog = None
    try:
        with pytest.raises(ExceptionGroup) as raised:
            with owned_processes() as spawn:
                child = spawn(
                    [sys.executable, "-I", "-c", "import time; time.sleep(60)"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                children.append(child)
                real_kill = child.kill
                later = spawn(
                    [sys.executable, "-I", "-c", "import time; time.sleep(60)"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                children.append(later)
                ready = threading.Event()

                def read_pipe():
                    ready.set()
                    child.stdout.read()
                    release_reader.wait(timeout=3)

                reader = threading.Thread(target=read_pipe, daemon=True)
                # Match Popen's Windows communicate-reader attribute.
                child.stdout_thread = reader
                reader.start()
                assert ready.wait(timeout=1)
                if failure == "unreaped":
                    def failed_kill():
                        raise PermissionError("injected owned-child kill failure")
                    monkeypatch.setattr(child, "kill", failed_kill)
                # Bound this regression even if the helper reintroduces the bug.
                # The watchdog only signals this still-owned Popen handle.
                watchdog = threading.Timer(3, real_kill)
                watchdog.start()
                started = time.monotonic()
                raise original
        assert time.monotonic() - started < 2
        assert raised.value.__context__ is original
        assert any("not safely closed" in str(exc) for exc in raised.value.exceptions)
        if failure == "unreaped":
            assert any(isinstance(exc, PermissionError) for exc in raised.value.exceptions)
            assert any(isinstance(exc, subprocess.TimeoutExpired) for exc in raised.value.exceptions)
            assert child.returncode is None
        else:
            assert child.returncode is not None
        assert not child.stdout.closed
        assert later.returncode is not None
        assert later.stdout.closed and later.stderr.closed
    finally:
        if watchdog is not None:
            watchdog.cancel()
            watchdog.join(timeout=4)
        if children and children[0].poll() is None:
            real_kill()
        for process in children:
            if process is not children[0] and process.poll() is None:
                process.kill()
            process.wait(timeout=5)
        release_reader.set()
        if reader is not None:
            reader.join(timeout=5)
            assert not reader.is_alive()
        for process in children:
            for stream in (process.stdout, process.stderr):
                stream.close()
    for process in children:
        assert process.returncode is not None
        assert process.stdout.closed and process.stderr.closed
        if os.name == "posix":
            with pytest.raises(ChildProcessError):
                os.waitpid(process.pid, os.WNOHANG)
