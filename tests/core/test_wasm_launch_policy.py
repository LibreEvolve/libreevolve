"""Offline launch policy tests; no Wasmtime installation is needed."""

import hashlib
import subprocess
import sys
import time
from pathlib import Path

import pytest

from libreevolve.core.sandbox_wasm import (
    WasmCandidateRunner,
    WasmRuntimeUnavailableError,
    WasmSandboxConfig,
    WasmSandboxError,
)

MODULE = b"\0asm\x01\0\0\0"
DIGEST = hashlib.sha256(MODULE).hexdigest()


def config(**overrides):
    return WasmSandboxConfig(**{"fuel_limit": 123, "memory_limit_mb": 2,
                                "module_sha256": DIGEST, **overrides})


class FakeProcess:
    def __init__(self, result=None):
        self.calls = []
        self.result = result or subprocess.CompletedProcess([], 0, "ok", "")

    def __call__(self, argv, **kwargs):
        stdin = kwargs["stdin"]
        self.stdin_bytes = stdin.read() if hasattr(stdin, "read") else None
        self.calls.append((argv, kwargs, Path(argv[-1]).read_bytes()))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


@pytest.fixture
def executable(tmp_path):
    path = tmp_path / "wasmtime"
    assert path.is_absolute()
    return str(path)


def test_exact_launch_and_snapshot(executable):
    process = FakeProcess()
    runner = WasmCandidateRunner(config(allow_wasi_stdio=True), which=lambda _: executable,
                                 run_process=process)
    result = runner.run(MODULE, timeout_sec=3, stdin_text="hello")
    argv, kwargs, data = process.calls[0]
    assert argv == [executable, "run", "-W", "fuel=123,max-memory-size=2097152",
                    "-S", "inherit-network=n,tcp=n,udp=n,inherit-env=n", "--", argv[-1]]
    assert not Path(argv[-1]).exists()
    assert data == MODULE
    assert process.stdin_bytes == b"hello"
    assert kwargs["stdin"].closed
    assert {k: v for k, v in kwargs.items() if k != "stdin"} == {"stdout": subprocess.PIPE,
                      "stderr": subprocess.PIPE, "text": True, "encoding": "utf-8",
                      "errors": "replace", "timeout": 3.0, "env": {}}
    assert result.stdout == "ok" and result.failure_reason is None


def test_no_stdio(executable):
    process = FakeProcess(subprocess.CompletedProcess([], 0, None, None))
    WasmCandidateRunner(config(), which=lambda _: executable, run_process=process).run(
        MODULE, timeout_sec=1)
    kwargs = process.calls[0][1]
    assert kwargs["stdin"] == kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL


@pytest.mark.parametrize("overrides", [
    {"fuel_limit": 0}, {"fuel_limit": True}, {"fuel_limit": -1},
    {"fuel_limit": 2**64}, {"memory_limit_mb": 0}, {"memory_limit_mb": True},
    {"memory_limit_mb": 2**64}, {"module_sha256": "no"},
    {"module_sha256": DIGEST.upper()}, {"runtime": "other"},
    {"deny_fs": False}, {"deny_network": False}, {"allow_wasi_stdio": 1},
    {"deny_fs": 1}, {"deny_network": 1}, {"env": {"X": "y"}},
    {"directories": ["/"]},
])
def test_reject_config_before_launch(overrides, executable):
    process = FakeProcess()
    with pytest.raises((ValueError, TypeError)):
        WasmCandidateRunner(config(**overrides), which=lambda _: executable, run_process=process)
    assert process.calls == []


@pytest.mark.parametrize("module,timeout,stdin", [
    (b"different", 1, None), (MODULE, 0, None), (MODULE, float("inf"), None),
    (MODULE, True, None), (MODULE, 1, "forbidden"), ("not bytes", 1, None),
])
def test_reject_input_before_launch(module, timeout, stdin, executable):
    process = FakeProcess()
    with pytest.raises((ValueError, TypeError, WasmSandboxError)):
        WasmCandidateRunner(config(), which=lambda _: executable, run_process=process).run(
            module, timeout_sec=timeout, stdin_text=stdin)
    assert process.calls == []


def test_missing_runtime_and_launch_error(executable):
    process = FakeProcess()
    with pytest.raises(WasmRuntimeUnavailableError):
        WasmCandidateRunner(config(), which=lambda _: None, run_process=process).run(MODULE, timeout_sec=1)
    assert process.calls == []
    process = FakeProcess(OSError("missing"))
    result = WasmCandidateRunner(config(), which=lambda _: executable, run_process=process).run(
        MODULE, timeout_sec=1)
    assert result.failure_reason == "wasm_runtime_failure"


@pytest.mark.parametrize("outcome,reason", [
    (subprocess.CompletedProcess([], 1, "", "wasm trap: all fuel consumed by WebAssembly"), "wasm_fuel_exhausted"),
    (subprocess.CompletedProcess([], 2, "", "unknown option"), "wasm_runtime_failure"),
    (subprocess.TimeoutExpired("wasmtime", 1, output=b"out", stderr=b"err"), "wasm_timeout"),
])
def test_failure_classification(outcome, reason, executable):
    result = WasmCandidateRunner(config(allow_wasi_stdio=True), which=lambda _: executable,
                                 run_process=FakeProcess(outcome)).run(MODULE, timeout_sec=1)
    assert result.failure_reason == reason


def test_diagnostics_are_bounded(executable):
    process = FakeProcess(subprocess.CompletedProcess([], 1, "x" * 9000, "y" * 9000))
    result = WasmCandidateRunner(config(allow_wasi_stdio=True), which=lambda _: executable,
                                 run_process=process).run(MODULE, timeout_sec=1)
    assert len(result.stdout) <= 4096 and len(result.stderr) <= 4096


def test_fuel_diagnostic_after_output_limit(executable):
    stderr = "y" * 4096 + "wasm trap: all fuel consumed by WebAssembly"
    process = FakeProcess(subprocess.CompletedProcess([], 1, "x" * 9000, stderr))
    result = WasmCandidateRunner(config(allow_wasi_stdio=True), which=lambda _: executable,
                                 run_process=process).run(MODULE, timeout_sec=1)
    assert result.failure_reason == "wasm_fuel_exhausted"
    assert result.stdout == "x" * 4096
    assert result.stderr == "y" * 4096


def test_relative_runtime_is_rejected():
    process = FakeProcess()
    with pytest.raises(WasmRuntimeUnavailableError):
        WasmCandidateRunner(config(), which=lambda _: "wasmtime", run_process=process).run(
            MODULE, timeout_sec=1)
    assert process.calls == []


def test_large_stdin_does_not_block_timeout():
    # Use the Python interpreter as an offline stand-in that never reads stdin.
    def run_child(argv, **kwargs):
        return subprocess.run([sys.executable, "-c", "import time; time.sleep(8)"], **kwargs)

    runner = WasmCandidateRunner(config(allow_wasi_stdio=True),
                                 which=lambda _: sys.executable, run_process=run_child)
    started = time.monotonic()
    result = runner.run(MODULE, timeout_sec=0.2, stdin_text="x" * (4 * 1024 * 1024))
    assert result.failure_reason == "wasm_timeout"
    assert time.monotonic() - started < 5


def test_stdin_utf8_round_trip():
    def run_child(argv, **kwargs):
        return subprocess.run([sys.executable, "-c",
                               "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"],
                              **kwargs)

    runner = WasmCandidateRunner(config(allow_wasi_stdio=True),
                                 which=lambda _: sys.executable, run_process=run_child)
    result = runner.run(MODULE, timeout_sec=5, stdin_text="héllo\n")
    assert result.failure_reason is None
    assert result.stdout == "héllo\n"
