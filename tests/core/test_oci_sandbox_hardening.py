"""Offline checks for OCI resource-limit launch policy."""

import os
import subprocess

import pytest

import libreevolve.core.sandbox_oci as sandbox
from libreevolve.core.oci_command_policy import OciCommandPolicyError

IMAGE = "python@sha256:" + "a" * 64


def fake_exe(name):
    """Return a platform-native absolute path for a mocked runtime."""
    return os.path.abspath(os.path.join(os.sep, "usr", "bin", name))


@pytest.mark.parametrize("field,value", [
    ("ulimit_core", -1), ("ulimit_core", True), ("ulimit_core", 1.5),
    ("ulimit_core", None), ("ulimit_nofile", 0), ("ulimit_nofile", -1),
    ("ulimit_nofile", False), ("ulimit_nofile", 2.5),
])
def test_invalid_limits(field, value):
    with pytest.raises(ValueError):
        sandbox.OciSandboxConfig(image=IMAGE, **{field: value})


@pytest.mark.parametrize("runtime_name", ["podman", "docker"])
@pytest.mark.parametrize("limits,expected", [
    ({}, ["--ulimit=core=0:0"]),
    ({"ulimit_core": 12, "ulimit_nofile": 128},
     ["--ulimit=core=12:12", "--ulimit=nofile=128:128"]),
])
def test_fake_launch_passes_limits(tmp_path, runtime_name, limits, expected):
    calls = []
    def fake(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    config = sandbox.OciSandboxConfig(image=IMAGE, **limits)
    runtime = sandbox.OciRuntime(runtime_name, fake_exe(runtime_name), True)
    result = sandbox.OciCandidateRunner(config, runtime, run_process=fake).run(
        tmp_path, ["echo", "--ulimit=core=999:999"], timeout_sec=1)
    before = result.argv[:result.argv.index(IMAGE)]
    assert [arg for arg in before if arg.startswith("--ulimit")] == expected
    assert list(result.argv[result.argv.index(IMAGE) + 1:]) == ["echo", "--ulimit=core=999:999"]
    assert calls == [list(result.argv)]


@pytest.mark.parametrize("runtime_name", ["podman", "docker"])
@pytest.mark.parametrize("mutation", ["missing_core", "missing_nofile", "duplicate_core", "duplicate_nofile", "conflict_core", "conflict_nofile", "unrequested", "split"])
def test_invalid_limits_refused_before_launch(tmp_path, monkeypatch, runtime_name, mutation):
    config = sandbox.OciSandboxConfig(image=IMAGE, ulimit_nofile=128)
    runtime = sandbox.OciRuntime(runtime_name, fake_exe(runtime_name), True)
    original = sandbox.build_oci_run_command
    def altered(*args, **kwargs):
        argv = list(original(*args, **kwargs))
        if mutation.startswith("missing_"):
            kind = mutation.removeprefix("missing_")
            argv.remove(next(a for a in argv if a.startswith(f"--ulimit={kind}=")))
        else:
            extra = {
                "duplicate_core": "--ulimit=core=0:0",
                "duplicate_nofile": "--ulimit=nofile=128:128",
                "conflict_core": "--ulimit=core=1:1",
                "conflict_nofile": "--ulimit=nofile=256:256",
                "unrequested": "--ulimit=nproc=100:100",
                "split": "--ulimit",
            }[mutation]
            argv.insert(argv.index(IMAGE), extra)
        return tuple(argv)
    monkeypatch.setattr(sandbox, "build_oci_run_command", altered)
    calls = []
    runner = sandbox.OciCandidateRunner(config, runtime, run_process=lambda *a, **kw: calls.append(a))
    expected = {
        "missing_core": "missing required isolation options:.*--ulimit=core=0:0",
        "missing_nofile": "missing required isolation options:.*--ulimit=nofile=128:128",
        "duplicate_core": "unexpected or repeated OCI limit '--ulimit=core=0:0'",
        "duplicate_nofile": "unexpected or repeated OCI limit '--ulimit=nofile=128:128'",
        "conflict_core": "unexpected or repeated OCI limit '--ulimit=core=1:1'",
        "conflict_nofile": "unexpected or repeated OCI limit '--ulimit=nofile=256:256'",
        "unrequested": "unexpected or repeated OCI limit '--ulimit=nproc=100:100'",
        "split": "unexpected or repeated OCI limit '--ulimit'",
    }[mutation]
    with pytest.raises(OciCommandPolicyError, match=expected):
        runner.run(tmp_path, ["true"], timeout_sec=1)
    assert calls == []


def test_unconfigured_nofile_is_refused(tmp_path, monkeypatch):
    config = sandbox.OciSandboxConfig(image=IMAGE)
    runtime = sandbox.OciRuntime("podman", fake_exe("podman"), True)
    original = sandbox.build_oci_run_command

    def altered(*args, **kwargs):
        argv = list(original(*args, **kwargs))
        argv.insert(argv.index(IMAGE), "--ulimit=nofile=128:128")
        return tuple(argv)

    monkeypatch.setattr(sandbox, "build_oci_run_command", altered)
    calls = []
    runner = sandbox.OciCandidateRunner(config, runtime, run_process=lambda *a, **kw: calls.append(a))
    with pytest.raises(OciCommandPolicyError, match="unexpected or repeated OCI limit '--ulimit=nofile=128:128'"):
        runner.run(tmp_path, ["true"], timeout_sec=1)
    assert calls == []
