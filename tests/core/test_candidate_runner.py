"""Offline tests for core/candidate_runner.py: declarations, host and OCI runs."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.candidate_runner import (
    CandidateRunnerConfigError,
    CandidateRunnerExecutor,
    ProcessOutcome,
    authorize_host_command,
    normalize_build_systems,
    normalize_execution_environment,
    normalize_language_runners,
    run_owned_host_process,
    validate_stage_bindings,
)
from libreevolve.core.sandbox_oci import (
    OciCandidateRunner,
    OciRunResult,
    OciRuntime,
    OciRuntimeUnavailableError,
    OciSandboxConfig,
)

DIGEST_IMAGE = "docker.io/library/python@sha256:" + "6d" * 32
EXEC = "executable_local_subprocess"


def _oci_environment(**overrides):
    return {
        "type": "oci_container_v1",
        "runtime_candidates": ["podman", "docker"],
        "image": DIGEST_IMAGE,
        **overrides,
    }


def _oci_build(**overrides):
    return {
        "name": "python_bytecode_oci",
        "build_files": ["solution.py"],
        "build_command": ["{toolchain}", "-m", "py_compile", "solution.py"],
        "artifact_patterns": [],
        "toolchain_candidates": ["python3", "python"],
        "execution_environment": _oci_environment(),
        "execution_status": EXEC,
        **overrides,
    }


def _oci_language(**overrides):
    return {
        "language": "python_oci",
        "file_patterns": ["solution.py"],
        "runner_command": ["python3", "{primary}"],
        "execution_status": EXEC,
        **overrides,
    }


# --- declarations -----------------------------------------------------------


def test_host_environment_is_the_default():
    assert normalize_execution_environment("env", None) == {"type": "host_subprocess_v1"}
    with pytest.raises(CandidateRunnerConfigError, match="only accepts the type"):
        normalize_execution_environment("env", {"type": "host_subprocess_v1", "image": "x"})


def test_oci_environment_requires_digest_pinned_image_and_enforced_values():
    normalized = normalize_execution_environment("env", _oci_environment())
    assert normalized["image"] == DIGEST_IMAGE
    assert normalized["network"] == "none" and normalized["pull_policy"] == "never"
    assert normalized["runtime_candidates"] == ["podman", "docker"]
    for bad, match in (
        ({"image": "docker.io/library/python:3.12"}, "immutable OCI image"),
        ({"image": "docker.io/library/python@sha256:" + "A" * 64}, "immutable OCI image"),
        ({"pull_policy": "if_missing"}, "pull_policy must be 'never'"),
        ({"network": "bridge"}, "network must be 'none'"),
        ({"read_only_rootfs": False}, "read_only_rootfs"),
        ({"require_rootless": False}, "require_rootless"),
        ({"runtime_candidates": ["/usr/bin/podman"]}, "'podman' or 'docker'"),
        ({"runtime_candidates": ["runc"]}, "'podman' or 'docker'"),
        ({"memory_mb": 8}, "memory_mb"),
        ({"cpus": 0}, "cpus"),
        ({"privileged": True}, "unknown key"),
    ):
        with pytest.raises(CandidateRunnerConfigError, match=match):
            normalize_execution_environment("env", _oci_environment(**bad))


def test_language_runner_declarations_are_strict():
    normalized = normalize_language_runners([_oci_language(language="Python_OCI")])
    assert normalized[0]["language"] == "python_oci"
    for bad, match in (
        ({"runner_command": []}, "runner_command is required"),
        ({"runner_command": ["{interpreter}", "x"]}, "unknown placeholder"),
        ({"runner_command": ["{toolchain}"]}, "must not start with"),
        ({"file_patterns": ["../escape.py"]}, "relative workspace glob"),
        ({"file_patterns": ["/abs.py"]}, "relative workspace glob"),
        ({"notes": "token sk-" + "a" * 40}, "secret-like"),
        ({"execution_status": "maybe"}, "execution_status"),
        ({"shell": True}, "unknown key"),
    ):
        with pytest.raises(CandidateRunnerConfigError, match=match):
            normalize_language_runners([_oci_language(**bad)])
    with pytest.raises(CandidateRunnerConfigError, match="duplicate"):
        normalize_language_runners([_oci_language(), _oci_language(language="PYTHON_OCI")])
    # Metadata-only declarations need no command.
    assert normalize_language_runners([{"language": "rust"}])[0]["runner_command"] == []


def test_build_system_declarations_enforce_toolchain_contract():
    normalized = normalize_build_systems([_oci_build()])[0]
    assert normalized["toolchain_version_command"] == ["{toolchain}", "--version"]
    for bad, match in (
        ({"toolchain_candidates": []}, "no toolchain_candidates"),
        ({"toolchain_executable_sha256": "a" * 64}, "unsupported for oci_container_v1"),
        ({"toolchain_version_command": ["python", "--version"]}, "must begin with"),
        ({"build_command": ["{python}", "-m", "py_compile", "solution.py"]}, "'{python}'"),
        ({"dependency_lock_sha256": {"../lock": "a" * 64}}, "unsafe path"),
        ({"dependency_lock_sha256": {"toolchain.lock": "nothex"}}, "sha256"),
    ):
        with pytest.raises(CandidateRunnerConfigError, match=match):
            normalize_build_systems([_oci_build(**bad)])
    host = normalize_build_systems([{
        "name": "copy", "build_command": ["{python}", "-c", "pass"], "execution_status": EXEC,
        "toolchain_version_output_sha256": None,
    }])[0]
    assert host["execution_environment"] == {"type": "host_subprocess_v1"}


def test_stage_bindings_reference_executable_declarations():
    languages = normalize_language_runners([_oci_language(), {"language": "meta"}])
    builds = normalize_build_systems([_oci_build()])
    stage = {"name": "s", "mode": "candidate_runner",
             "language_runner": "PYTHON_OCI", "build_system": "Python_Bytecode_OCI"}
    validate_stage_bindings([stage], languages, builds, validator_network_policy="host")
    assert stage["language_runner"] == "python_oci"
    assert stage["build_system"] == "python_bytecode_oci"
    for bad, match in (
        ({"language_runner": None}, "language_runner is required"),
        ({"language_runner": "nope"}, "unknown candidate language runner"),
        ({"language_runner": "meta"}, EXEC),
        ({"build_system": "nope"}, "unknown candidate build system"),
    ):
        with pytest.raises(CandidateRunnerConfigError, match=match):
            validate_stage_bindings([{**stage, **bad}], languages, builds,
                                    validator_network_policy="host")
    with pytest.raises(CandidateRunnerConfigError, match="validator_network_policy"):
        validate_stage_bindings([dict(stage)], languages, builds, validator_network_policy="deny")
    python_runner = normalize_language_runners([_oci_language(runner_command=["{python}", "x"])])
    with pytest.raises(CandidateRunnerConfigError, match="host"):
        validate_stage_bindings([dict(stage)], python_runner, builds,
                                validator_network_policy="host")


# --- host process ownership -------------------------------------------------


def test_run_owned_host_process_success_and_spawn_error(tmp_path):
    ok = run_owned_host_process(
        [sys.executable, "-I", "-c", "print('hi')"], tmp_path, 30, dict(os.environ)
    )
    assert ok.returncode == 0 and ok.stdout.strip() == "hi" and not ok.timed_out
    missing = run_owned_host_process(
        [str(tmp_path / "no-such-binary")], tmp_path, 30, dict(os.environ)
    )
    assert missing.returncode is None and missing.spawn_error


@pytest.mark.skipif(os.name != "posix", reason="process-group kill is POSIX-specific")
def test_run_owned_host_process_timeout_kills_descendants(tmp_path):
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    started = time.perf_counter()
    outcome = run_owned_host_process(
        [sys.executable, "-I", "-c", script], tmp_path, 2, dict(os.environ)
    )
    assert outcome.timed_out is True
    assert outcome.cleanup["method"] in {"killpg", "already_exited"}
    assert time.perf_counter() - started < 20
    grandchild = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            break
        # A zombie re-parented to init still answers kill(0); check its state.
        try:
            state = Path(f"/proc/{grandchild}/stat").read_text().split()[2]
        except OSError:
            break
        if state == "Z":
            break
        time.sleep(0.05)
    else:
        pytest.fail("grandchild survived the owned process-group kill")


def test_authorize_host_command_mirrors_policy_order(tmp_path):
    env = {"PATH": str(tmp_path)}
    assert authorize_host_command(["x"], None, env=env) is None
    assert authorize_host_command(["x"], {"mode": "deny"}, env=env) == "policy_denied"
    assert authorize_host_command(
        ["/opt/bin/gcc"], {"mode": "allow", "command_allowlist": ["gcc"]}, env=env
    ) is None
    assert authorize_host_command(
        ["cc"], {"mode": "allow", "command_allowlist": ["gcc"]}, env=env
    ) == "command_not_allowlisted"
    assert authorize_host_command(
        ["missing"], {"mode": "allow", "path_allowlist": [str(tmp_path / "*")]}, env=env,
        which=lambda *a, **k: None,
    ) == "path_not_allowlisted"


# --- OCI execution with injected fakes (no container runtime needed) --------


class _FakeOciRunner(OciCandidateRunner):
    def __init__(self, config, calls, *, available=True, returncodes=None):
        super().__init__(config, run_process=self._never)
        self.calls = calls
        self.available = available
        self.returncodes = returncodes or {}

    @staticmethod
    def _never(*args, **kwargs):
        raise AssertionError("fake runner must not launch processes")

    def runtime(self):
        if not self.available:
            raise OciRuntimeUnavailableError(f"{self.config.runtime} missing")
        return OciRuntime(name=self.config.runtime, executable=self.config.runtime,
                          rootless=True, version="fake 1")

    def run(self, workspace_dir, command, *, timeout_sec, stdin_text=None):
        self.calls.append({
            "runtime": self.config.runtime,
            "writable": self.config.workspace_writable,
            "command": list(command),
            "workspace": Path(workspace_dir),
        })
        if command[-1] == "--version":
            return OciRunResult(0, "Python 3.12.0\n", "", tuple(command), "c")
        if "py_compile" in command:
            (Path(workspace_dir) / "__pycache__").mkdir(exist_ok=True)
            (Path(workspace_dir) / "__pycache__" / "solution.pyc").write_bytes(b"pyc")
        return OciRunResult(
            self.returncodes.get(command[0], 0), "42\n", "", tuple(command), "c",
            boundary={"schema": "libreevolve.oci_sandbox_boundary.v1", "network": "none"},
        )


def _oci_executor(calls, *, available=None, host_calls=None):
    available = available if available is not None else {"podman": True, "docker": True}

    def factory(config: OciSandboxConfig):
        assert config.strict_image_digest and config.require_rootless
        return _FakeOciRunner(config, calls, available=available[config.runtime])

    def host_runner(*args):
        if host_calls is not None:
            host_calls.append(args)
        raise AssertionError("OCI stages must never fall back to host execution")

    return CandidateRunnerExecutor(
        normalize_language_runners([_oci_language()]),
        normalize_build_systems([_oci_build(artifact_patterns=["__pycache__/*.pyc"])]),
        host_process_runner=host_runner,
        oci_runner_factory=factory,
    )


def _oci_stage():
    return {"mode": "candidate_runner", "language_runner": "python_oci",
            "build_system": "python_bytecode_oci"}


def test_oci_stage_builds_writable_runs_read_only_with_container_paths(tmp_path):
    calls: list[dict] = []
    record = _oci_executor(calls).execute(
        CandidateWorkspace(files={"solution.py": "print(42)"}, primary_file="solution.py"),
        _oci_stage(), tmp_path / "candidate", timeout_sec=30, env={},
    )
    assert record.ok, record.failure_detail
    data = record.to_dict()
    assert data["execution_environment"]["type"] == "oci_container_v1"
    assert data["execution_environment"]["image"] == DIGEST_IMAGE
    assert data["execution_environment"]["runtime"]["name"] == "podman"
    assert data["toolchain"]["selected"]["executable_basename"] == "python3"
    assert data["toolchain"]["selected"]["executable_sha256"] is None
    assert data["artifacts"][0]["path"] == "__pycache__/solution.pyc"
    probe, build, run = calls
    assert probe["command"] == ["python3", "--version"] and probe["writable"] is False
    assert build["command"] == ["python3", "-m", "py_compile", "solution.py"]
    assert build["writable"] is True
    assert run["command"] == ["python3", "/workspace/solution.py"]
    assert run["writable"] is False


def test_oci_runtime_fallback_order_and_fail_closed(tmp_path):
    calls: list[dict] = []
    record = _oci_executor(calls, available={"podman": False, "docker": True}).execute(
        CandidateWorkspace(files={"solution.py": "print(42)"}, primary_file="solution.py"),
        _oci_stage(), tmp_path / "a", timeout_sec=30, env={},
    )
    assert record.ok and {c["runtime"] for c in calls} == {"docker"}

    host_calls: list = []
    record = _oci_executor(
        [], available={"podman": False, "docker": False}, host_calls=host_calls
    ).execute(
        CandidateWorkspace(files={"solution.py": "print(42)"}, primary_file="solution.py"),
        _oci_stage(), tmp_path / "b", timeout_sec=30, env={},
    )
    assert record.failure_reason == "candidate_runner_oci_runtime_unavailable"
    assert "refusing host fallback" in record.failure_detail
    assert host_calls == []
    assert record.build is None and record.runner is None


def test_host_executor_uses_injected_runner_and_bounds_output(tmp_path):
    seen: list[list[str]] = []

    def runner(argv, cwd, timeout_sec, env):
        seen.append(argv)
        assert Path(cwd) == tmp_path / "c" and timeout_sec > 0
        return ProcessOutcome(0, "x" * 50, "", elapsed_sec=0.01)

    executor = CandidateRunnerExecutor(
        normalize_language_runners([{
            "language": "py", "runner_command": ["{python}", "{primary}"],
            "execution_status": EXEC,
        }]),
        [],
        host_process_runner=runner,
        output_max_chars=10,
        python_executable="/fake/python",
    )
    record = executor.execute(
        CandidateWorkspace(files={"pkg/main.py": "x"}, primary_file="pkg/main.py"),
        {"language_runner": "py"}, tmp_path / "c", timeout_sec=5, env={},
    )
    assert record.ok
    assert seen == [["/fake/python", str(tmp_path / "c" / "pkg" / "main.py")]]
    assert record.runner["stdout"] == "x" * 10 and record.runner["stdout_truncated"] is True


def test_subprocess_module_is_not_shell_invoked(monkeypatch, tmp_path):
    captured = {}
    real_popen = subprocess.Popen

    def spy(argv, **kwargs):
        captured.update(kwargs)
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", spy)
    run_owned_host_process([sys.executable, "-I", "-c", "pass"], tmp_path, 30, dict(os.environ))
    assert "shell" not in captured
    if os.name == "posix":
        assert captured["start_new_session"] is True
