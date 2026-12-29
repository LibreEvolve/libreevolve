import ctypes
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from libreevolve.core.candidate_runner import ProcessOutcome
from libreevolve.runners.ctypes_jit import NativeCompileError, compile_kernel
import libreevolve.runners.ctypes_jit as native


def test_unsupported_platform_rejected_before_work(tmp_path, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(native, "os", SimpleNamespace(name="nt"))
    with pytest.raises(NativeCompileError, match="POSIX"):
        with compile_kernel("x", "f", [], ctypes.c_int, scratch_parent=tmp_path):
            pytest.fail("unsupported platform launched")
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(os.name != "posix", reason="native compilation requires POSIX")
def test_denial_precedes_launch_and_scratch(tmp_path):
    def launch(*args):
        pytest.fail("denied compiler launched")

    with pytest.raises(NativeCompileError, match="blocked"):
        with compile_kernel("int f(void) {return 1;}", "f", [], ctypes.c_int,
                            compiler=sys.executable, policy={"mode": "deny"},
                            scratch_parent=tmp_path, process_runner=launch):
            pass
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="native compilation requires POSIX")
@pytest.mark.parametrize("outcome, message", [
    (ProcessOutcome(None, "", "secret /private/path", timed_out=True), "timed out"),
    (ProcessOutcome(1, "", "secret /private/path" * 1000), "failed"),
    (ProcessOutcome(None, "", "", spawn_error="secret /private/path"), "launch"),
])
def test_failures_redacted_and_cleaned(tmp_path, outcome, message):
    seen = []
    def launch(argv, cwd, timeout, env):
        seen.append(cwd)
        assert isinstance(argv, list) and timeout == 2
        assert "SECRET" not in env
        assert (cwd / "kernel.c").exists()
        assert all(env[key] == str(cwd) for key in ("TMPDIR", "TMP", "TEMP"))
        assert cwd.is_absolute()
        if outcome.timed_out:
            (Path(env["TMPDIR"]) / "compiler-intermediate.s").write_text("intermediate")
        return outcome
    with pytest.raises(NativeCompileError, match=message) as error:
        with compile_kernel("source", "f", [], ctypes.c_int, compiler=sys.executable,
                            timeout=2, scratch_parent=tmp_path, process_runner=launch):
            pass
    assert "secret" not in str(error.value) and "/private/path" not in str(error.value)
    assert len(str(error.value)) < 200
    assert seen and not seen[0].exists()


@pytest.mark.skipif(os.name != "posix", reason="native compilation requires POSIX")
def test_missing_symbol_and_success_cleanup(tmp_path, monkeypatch):
    dirs = []
    def launch(argv, cwd, timeout, env):
        assert timeout == 10.0  # Check the default independently of real compiler speed.
        dirs.append(cwd)
        return ProcessOutcome(0, "", "")
    class Library:
        def __init__(self, path):
            self.f = lambda: 7
            self._handle = 123
        def __getitem__(self, name):
            if name != "f":
                raise AttributeError(name)
            return self.f
    monkeypatch.setattr(ctypes, "CDLL", Library)
    with pytest.raises(NativeCompileError, match="symbol"):
        with compile_kernel("source", "_handle", [], ctypes.c_int, compiler=sys.executable,
                            scratch_parent=tmp_path, process_runner=launch):
            pass
    with compile_kernel("source", "f", [], ctypes.c_int, compiler=sys.executable,
                        scratch_parent=tmp_path, process_runner=launch) as f:
        assert f() == 7
        assert f.argtypes == [] and f.restype is ctypes.c_int
        assert dirs[-1].exists()
    assert all(not path.exists() for path in dirs)


@pytest.mark.skipif(os.name != "posix", reason="native compilation requires POSIX")
def test_policy_allowlist_and_timeout_cap(tmp_path):
    def launch(argv, cwd, timeout, env):
        assert argv[0] == sys.executable
        assert argv[1:] == ["-shared", "-fPIC", "kernel.c", "-o", "kernel.so"]
        assert timeout == 1
        assert set(env) <= {"PATH", "SystemRoot", "WINDIR", "TMPDIR", "TEMP", "TMP"}
        assert all(env[key] == str(cwd) for key in ("TMPDIR", "TMP", "TEMP"))
        return ProcessOutcome(1, "", "")
    with pytest.raises(NativeCompileError, match="failed"):
        with compile_kernel("x", "f", [], ctypes.c_int, compiler=sys.executable,
                            policy={"command_allowlist": [Path(sys.executable).name],
                                    "child_timeout_sec": 1}, timeout=5,
                            scratch_parent=tmp_path, process_runner=launch):
            pass


@pytest.mark.skipif(os.name != "posix", reason="native compilation requires POSIX")
@pytest.mark.parametrize("timeout, child_timeout, expected", [
    (10**400, None, 30.0),
    (31, None, 30.0),
    (31, 0.25, 0.25),
    (0.125, 0.25, 0.125),
])
def test_effective_compile_timeout(tmp_path, timeout, child_timeout, expected):
    observed = []

    def launch(argv, cwd, actual_timeout, env):
        observed.append(actual_timeout)
        return ProcessOutcome(1, "", "")

    policy = {} if child_timeout is None else {"child_timeout_sec": child_timeout}
    with pytest.raises(NativeCompileError, match="failed"):
        with compile_kernel("x", "f", [], ctypes.c_int, compiler=sys.executable,
                            timeout=timeout, policy=policy, scratch_parent=tmp_path,
                            process_runner=launch):
            pass
    assert observed == [expected]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="native compilation requires POSIX")
@pytest.mark.parametrize("timeout, policy", [
    (True, None),
    (0, None),
    (-0.1, None),
    (float("nan"), None),
    (float("inf"), None),
    (1, {"child_timeout_sec": float("nan")}),
])
def test_invalid_compile_timeout_precedes_lookup_and_launch(
    tmp_path, monkeypatch, timeout, policy
):
    def lookup(*args, **kwargs):
        pytest.fail("invalid timeout reached compiler lookup")

    def launch(*args):
        pytest.fail("invalid timeout reached compiler launch")

    monkeypatch.setattr(native.shutil, "which", lookup)
    with pytest.raises(ValueError):
        with compile_kernel("x", "f", [], ctypes.c_int, timeout=timeout,
                            policy=policy, scratch_parent=tmp_path,
                            process_runner=launch):
            pass
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.name != "posix" or shutil.which("gcc") is None, reason="gcc required")
def test_dot_product_in_disposable_worker(tmp_path):
    code = '''
import ctypes, sys
from libreevolve.runners.ctypes_jit import compile_kernel
src = "double dot(const double *a, const double *b, int n) { double s=0; for(int i=0;i<n;i++) s+=a[i]*b[i]; return s; }"
p = ctypes.POINTER(ctypes.c_double)
# Hosted macOS compiles can exceed the default. Use the compiler cap for this smoke test.
with compile_kernel(src, "dot", [p, p, ctypes.c_int], ctypes.c_double,
                    timeout=30, scratch_parent=sys.argv[1]) as dot:
    a = (ctypes.c_double * 3)(1, 2, 3)
    b = (ctypes.c_double * 3)(4, 5, 6)
    assert dot(a, b, 3) == 32
'''
    # Leave time for worker startup and cleanup outside the compiler deadline.
    subprocess.run([sys.executable, "-c", code, str(tmp_path)], check=True, timeout=50)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="native compilation requires POSIX")
def test_allowlist_denies_before_launch(tmp_path):
    def launch(*args):
        pytest.fail("denied compiler launched")
    with pytest.raises(NativeCompileError, match="blocked"):
        with compile_kernel("x", "f", [], ctypes.c_int, compiler=sys.executable,
                            policy={"command_allowlist": ["never-this-compiler"]},
                            scratch_parent=tmp_path, process_runner=launch):
            pass
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(os.name != "posix", reason="native compilation requires POSIX")
def test_cleanup_on_worker_error_and_load_failure(tmp_path, monkeypatch):
    def launch(argv, cwd, timeout, env):
        return ProcessOutcome(0, "", "")
    def bad_load(path):
        raise OSError("private compiler path")
    monkeypatch.setattr(ctypes, "CDLL", bad_load)
    with pytest.raises(NativeCompileError, match="could not be loaded") as error:
        with compile_kernel("x", "f", [], ctypes.c_int, compiler=sys.executable,
                            scratch_parent=tmp_path, process_runner=launch):
            pass
    assert "private" not in str(error.value)
    assert not list(tmp_path.iterdir())
    class Library:
        def __init__(self, path):
            self.f = lambda: 1
        def __getitem__(self, name):
            return self.f
    monkeypatch.setattr(ctypes, "CDLL", Library)
    with pytest.raises(RuntimeError, match="worker error"):
        with compile_kernel("x", "f", [], ctypes.c_int, compiler=sys.executable,
                            scratch_parent=tmp_path, process_runner=launch):
            raise RuntimeError("worker error")
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(os.name != "posix", reason="native compilation requires POSIX")
def test_concurrent_invocations_have_distinct_scratch(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    barrier = threading.Barrier(2)
    roots = []
    def launch(argv, cwd, timeout, env):
        roots.append(cwd)
        barrier.wait(timeout=5)
        assert (cwd / "kernel.c").exists()
        return ProcessOutcome(0, "", "")
    class Library:
        def __init__(self, path):
            self.f = lambda: 1
        def __getitem__(self, name):
            return self.f
    monkeypatch.setattr(ctypes, "CDLL", Library)
    def run():
        with compile_kernel("x", "f", [], ctypes.c_int, compiler=sys.executable,
                            scratch_parent=tmp_path, process_runner=launch) as f:
            assert f() == 1
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: run(), range(2)))
    assert len(set(roots)) == 2 and not list(tmp_path.iterdir())


def test_posix_cases_are_skipped_on_windows(monkeypatch):
    # Re-evaluate the test module as if imported on Windows, so skip conditions
    # are checked without requiring a Windows host.
    source = Path(__file__).read_text(encoding="utf-8")
    namespace = {"__file__": __file__, "__name__": "_windows_marker_check"}
    with monkeypatch.context() as patch:
        patch.setattr(os, "name", "nt")
        exec(compile(source, __file__, "exec"), namespace)

    posix_cases = (
        "test_denial_precedes_launch_and_scratch",
        "test_failures_redacted_and_cleaned",
        "test_missing_symbol_and_success_cleanup",
        "test_policy_allowlist_and_timeout_cap",
        "test_effective_compile_timeout",
        "test_invalid_compile_timeout_precedes_lookup_and_launch",
        "test_allowlist_denies_before_launch",
        "test_cleanup_on_worker_error_and_load_failure",
        "test_concurrent_invocations_have_distinct_scratch",
        "test_dot_product_in_disposable_worker",
    )
    for name in posix_cases:
        marks = getattr(namespace[name], "pytestmark", [])
        assert any(mark.name == "skipif" and mark.args[0] for mark in marks), name
    marks = getattr(namespace["test_unsupported_platform_rejected_before_work"], "pytestmark", [])
    assert not any(mark.name == "skipif" and mark.args[0] for mark in marks)
